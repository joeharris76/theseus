from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from . import capacity, credentials, providers
from .absence import AUTH, EMPTY, ERROR, INCOMPLETE, INVALID, QUOTA, published_detail
from .policy import Reviewer
from .recovery import RETRY, STOP, Recovery

PASS = "pass"
FAIL = "fail"
ABSENT = "absent"
REVIEW = "review"
PENDING = "pending"
BRIEF_MODES = ("inline", "file-list", "oversize")
QUOTA_BACKOFF = timedelta(hours=1)
JOB_FAILURE_DETAIL = "the reviewer job did not finish"
RETRYABLE_ABSENCES = frozenset({INCOMPLETE, EMPTY, ERROR})
MAX_ATTEMPTS_PER_REVIEWER = 2


@dataclass(frozen=True)
class Attempt:
    slot: int
    reviewer: str
    outcome: str
    absence: str = ""
    detail: str = ""
    reset_at: datetime | None = None
    provider: str = ""
    unread: tuple[str, ...] = ()
    recovery: Recovery | None = None
    target: str = ""
    nominal: str = ""
    unseen: tuple[tuple[str, str, int, int], ...] = ()
    answered_by: str = ""


@dataclass(frozen=True)
class PoolBlock:
    until: datetime
    provider: str
    recorded_at: datetime
    primary: bool = False
    models: tuple[str, ...] = ()
    expiries: tuple[tuple[str, datetime], ...] = ()

    def expiry(self, model: str) -> datetime:
        return dict(self.expiries).get(model, effective_until(self))

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "until": self.until.isoformat(),
            "provider": self.provider,
            "recorded_at": self.recorded_at.isoformat(),
        }
        if self.primary:
            data["primary"] = True
        if self.models:
            data["models"] = list(self.models)
        if self.expiries:
            data["expiries"] = {model: until.isoformat() for model, until in self.expiries}
        return data

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> PoolBlock:
        return cls(
            datetime.fromisoformat(data["until"]),
            str(data.get("provider") or ""),
            datetime.fromisoformat(data["recorded_at"]),
            bool(data.get("primary")),
            tuple(str(item) for item in data.get("models") or ()),
            tuple(
                sorted(
                    (str(model), datetime.fromisoformat(until)) for model, until in (data.get("expiries") or {}).items()
                )
            ),
        )


@dataclass(frozen=True)
class Step:
    kind: str
    reviewer: Reviewer | None = None
    reasons: tuple[str, ...] = ()
    stopped: bool = False
    oversize: bool = False
    unavailable: bool = False
    resolution: providers.Resolution | None = None


@dataclass(frozen=True)
class SelectionInput:
    chain: Sequence[Reviewer]
    brief_mode: str
    max_attempts: int
    now: datetime
    pool_blocked_until: Mapping[str, PoolBlock] = field(default_factory=dict)
    load_tokens: int = 0
    capacities: Mapping[str, int] = field(default_factory=dict)
    capacity_error: str = ""
    candidates: Mapping[str, Sequence[str]] = field(default_factory=dict)
    served: providers.Served | None = None
    served_error: str = ""
    windows: Mapping[str, int] = field(default_factory=dict)
    pool_providers: Mapping[str, str] = field(default_factory=dict)

    @property
    def availability(self) -> bool:
        return bool(self.candidates) and (self.served is not None or bool(self.served_error))

    @classmethod
    def from_plan(cls, plan: Mapping[str, Any], now: datetime) -> SelectionInput:
        return cls(
            chain=[Reviewer.from_json(item) for item in plan["chain"]],
            brief_mode=plan["brief_mode"],
            max_attempts=int(plan["max_attempts"]),
            now=now,
            pool_blocked_until={
                pool: PoolBlock.from_json(value) for pool, value in plan.get("pool_blocked_until", {}).items()
            },
            load_tokens=int(plan.get(capacity.LOAD_KEY) or 0),
            capacities={str(name): int(value) for name, value in (plan.get(capacity.CAPACITY_KEY) or {}).items()},
            capacity_error=str(plan.get(capacity.ERROR_KEY) or ""),
            candidates={str(name): tuple(items) for name, items in (plan.get("candidates") or {}).items()},
            served=providers.Served.from_json(plan["served"]) if plan.get("served") else None,
            served_error=str(plan.get("served_error") or ""),
            windows={str(name): int(value) for name, value in (plan.get("model_windows") or {}).items()},
            pool_providers={str(pool): str(name) for pool, name in (plan.get("pool_providers") or {}).items()},
        )


def _source(provider: str) -> str:
    return provider or "an unknown provider"


def effective_until(block: PoolBlock) -> datetime:
    return min(block.until, block.recorded_at + QUOTA_BACKOFF)


def active_blocks(blocks: Mapping[str, PoolBlock], now: datetime, *, same_head: bool = True) -> dict[str, PoolBlock]:
    return {
        pool: block for pool, block in blocks.items() if effective_until(block) > now and (same_head or block.primary)
    }


def needs_recovery(attempt: Attempt) -> bool:
    return attempt.outcome == ABSENT and attempt.absence == INVALID and attempt.detail != JOB_FAILURE_DETAIL


def stop_reason(attempt: Attempt) -> str:
    detail = published_detail(attempt.detail, credentials.known())
    return f"stopped: the process is blocked ({detail})"


def provider_failed(attempt: Attempt) -> bool:
    return attempt.outcome == ABSENT and attempt.absence in (AUTH, ERROR) and bool(attempt.provider)


def excluded_providers(attempts: Sequence[Attempt]) -> frozenset[str]:
    return frozenset(attempt.provider for attempt in attempts if provider_failed(attempt))


def _substituted_away(attempt: Attempt) -> bool:
    return (
        (provider_failed(attempt) or attempt.absence == QUOTA)
        and bool(attempt.target)
        and providers.provider_of(attempt.target) == attempt.provider
    )


def attempt_number(earlier: Sequence[Attempt], reviewer: str) -> int:
    return 1 + sum(item.reviewer == reviewer and not _substituted_away(item) for item in earlier)


def _may_retry(history: Sequence[Attempt]) -> bool:
    last = history[-1]
    if last.outcome != ABSENT or last.detail == JOB_FAILURE_DETAIL:
        return False
    if attempt_number(history, last.reviewer) > MAX_ATTEMPTS_PER_REVIEWER:
        return False
    if _substituted_away(last):
        return True
    if needs_recovery(last):
        return last.recovery is not None and last.recovery.choice == RETRY
    return last.absence in RETRYABLE_ABSENCES


def retry_gap(
    attempts: Sequence[Attempt], reviewer: str, slot: int
) -> tuple[tuple[str, ...], tuple[tuple[str, str, int, int], ...]]:
    history = sorted(
        (item for item in attempts if item.reviewer == reviewer and item.slot < slot), key=lambda a: a.slot
    )
    if not history or not _may_retry(history):
        return (), ()
    reviewed = next((item for item in reversed(history) if not _substituted_away(item)), None)
    if reviewed is None or reviewed.absence != INCOMPLETE:
        return (), ()
    return reviewed.unread, reviewed.unseen


def _quota_models(selection: SelectionInput, attempt: Attempt) -> frozenset[str]:
    options = selection.candidates.get(attempt.reviewer, ())
    if not selection.availability or not options:
        return frozenset()
    models = [item for item in (*options, attempt.target) if item]
    if attempt.provider and providers.provider_of(attempt.target) == attempt.provider:
        models = [item for item in models if providers.provider_of(item) == attempt.provider]
    return frozenset(providers.strip_effort(item) for item in models)


def _spent_models(selection: SelectionInput, quota_attempts: Sequence[Attempt]) -> frozenset[str]:
    spent = {model for attempt in quota_attempts for model in _quota_models(selection, attempt)}
    for block in selection.pool_blocked_until.values():
        spent.update(model for model in block.models if block.expiry(model) > selection.now)
    return frozenset(spent)


def _pool_wide(
    reviewer: Reviewer, selection: SelectionInput, unscoped_pools: frozenset[str], block: PoolBlock | None
) -> bool:
    return (
        not reviewer.model.startswith("@")
        or not selection.availability
        or not selection.candidates.get(reviewer.name)
        or reviewer.pool in unscoped_pools
        or (block is not None and not block.models)
    )


def _all_spent(options: Sequence[str], spent: frozenset[str]) -> bool:
    return bool(options) and all(providers.strip_effort(item) in spent for item in options)


def _skip_reason(
    reviewer: Reviewer,
    selection: SelectionInput,
    attempted: Mapping[str, Sequence[Attempt]],
    quota_pools: Mapping[str, str],
    excluded: frozenset[str],
    spent: frozenset[str],
    unscoped_pools: frozenset[str],
) -> tuple[str | None, providers.Resolution | None]:
    history = attempted.get(reviewer.name, ())
    if history and not _may_retry(history):
        attempt = history[-1]
        return f"absent ({attempt.absence}{': ' + attempt.detail if attempt.detail else ''})", None
    if not reviewer.enabled:
        return f"disabled ({reviewer.disabled_reason})", None
    options = selection.candidates.get(reviewer.name, ())
    if reviewer.pool in quota_pools and (
        _pool_wide(reviewer, selection, unscoped_pools, None) or _all_spent(options, spent)
    ):
        return (
            f"skipped: {reviewer.pool} pool blocked in this run, {_source(quota_pools[reviewer.pool])} returned a quota error",
            None,
        )
    block = selection.pool_blocked_until.get(reviewer.pool)
    pool_wide = _pool_wide(reviewer, selection, unscoped_pools, block)
    if block is not None and effective_until(block) > selection.now and (pool_wide or _all_spent(options, spent)):
        models = () if pool_wide else {providers.strip_effort(item) for item in options} & set(block.models)
        until = min((block.expiry(model) for model in models), default=effective_until(block))
        return (
            f"skipped: {reviewer.pool} pool blocked until {until.isoformat()}, "
            f"{_source(block.provider)} returned a quota error at {block.recorded_at.isoformat()}",
            None,
        )
    limit = selection.capacities.get(reviewer.name)
    if selection.load_tokens:
        if limit is None:
            return capacity.unknown_text(selection.capacity_error), None
        if selection.load_tokens > limit:
            return capacity.skip_text(selection.load_tokens, limit), None
    rewritable = reviewer.model.startswith("@")
    if not rewritable and options and providers.strip_effort(options[0]) in spent:
        return f"skipped: {providers.strip_effort(options[0])} {providers.QUOTA_SPENT}", None
    if rewritable and _all_spent(options, spent):
        return f"skipped: every candidate model {providers.QUOTA_SPENT}", None
    resolution: providers.Resolution | None = None
    if selection.availability:
        resolution = providers.resolve(
            options,
            selection.served,
            selection.served_error,
            excluded,
            selection.windows,
            selection.load_tokens,
            spent if rewritable else (),
        )
        if resolution.target is None:
            return resolution.reason, resolution
    if selection.brief_mode == "oversize":
        return "skipped: the brief exceeds the size cap even without the diff", resolution
    if selection.brief_mode == "file-list" and not (reviewer.read_only == "hard" and reviewer.reads_files):
        return (
            "skipped: the diff exceeds the brief cap and only hard read-only reviewers that read files may review it",
            resolution,
        )
    return None, resolution


def next_step(selection: SelectionInput, attempts: Sequence[Attempt]) -> Step:
    ordered = sorted(attempts, key=lambda attempt: attempt.slot)
    by_name = {reviewer.name: reviewer for reviewer in selection.chain}
    for attempt in ordered:
        if attempt.outcome == FAIL:
            return Step(FAIL, by_name.get(attempt.reviewer), (f"{attempt.reviewer}: did not clear the change",))
        if attempt.outcome == PASS:
            return Step(PASS, by_name.get(attempt.reviewer), (f"{attempt.reviewer}: cleared the change",))
    if ordered and needs_recovery(ordered[-1]):
        last = ordered[-1]
        if last.recovery is not None and last.recovery.choice == STOP:
            return Step(PENDING, None, (stop_reason(last),), stopped=True)
        if last.recovery is None and len(ordered) < selection.max_attempts:
            return Step(PENDING, None, (f"{last.reviewer}: absent (invalid): the recovery is not recorded",))
    attempted: dict[str, list[Attempt]] = {}
    for attempt in ordered:
        attempted.setdefault(attempt.reviewer, []).append(attempt)
    quota_attempts = [attempt for attempt in ordered if attempt.absence == "quota" and attempt.reviewer in by_name]
    quota_pools = {by_name[attempt.reviewer].pool: attempt.provider for attempt in quota_attempts}
    unscoped_pools = frozenset(
        by_name[attempt.reviewer].pool for attempt in quota_attempts if not _quota_models(selection, attempt)
    )
    spent = _spent_models(selection, quota_attempts)
    excluded = excluded_providers(ordered)
    reasons: list[str] = []
    too_large = False
    blocked_otherwise = False
    only_availability = True
    for reviewer in selection.chain:
        reason, resolution = _skip_reason(reviewer, selection, attempted, quota_pools, excluded, spent, unscoped_pools)
        if reason is None and len(ordered) >= selection.max_attempts:
            reason = "skipped: no attempt slot left in this run"
        if reason is not None:
            reasons.append(f"{reviewer.name}: {reason}")
            if reason.startswith(capacity.SKIP_PREFIX):
                too_large = True
            elif not reason.startswith("disabled"):
                blocked_otherwise = True
                if not reason.startswith((providers.UNAVAILABLE_PREFIX, providers.DEGRADED_CAPACITY_PREFIX)):
                    only_availability = False
            continue
        return Step(REVIEW, reviewer, resolution=resolution)
    if too_large and not blocked_otherwise:
        return Step(PENDING, None, (*reasons, capacity.SPLIT_INSTRUCTION), oversize=True)
    return Step(PENDING, None, tuple(reasons), unavailable=not ordered and blocked_otherwise and only_availability)


def pool_resets(selection: SelectionInput, attempts: Sequence[Attempt]) -> dict[str, PoolBlock]:
    by_name = {reviewer.name: reviewer for reviewer in selection.chain}
    resets = active_blocks(selection.pool_blocked_until, selection.now)
    for attempt in attempts:
        if attempt.absence == "quota" and attempt.reviewer in by_name:
            pool = by_name[attempt.reviewer].pool
            primary = bool(attempt.provider) and selection.pool_providers.get(pool) == attempt.provider
            requested = attempt.reset_at if primary and attempt.reset_at else selection.now + QUOTA_BACKOFF
            models = tuple(sorted(_quota_models(selection, attempt)))
            block = PoolBlock(
                min(requested, selection.now + QUOTA_BACKOFF), attempt.provider, selection.now, primary, models
            )
            kept = resets.get(pool)
            if kept is None or (primary and not kept.primary):
                resets[pool] = block
                continue
            if kept.primary and not primary:
                continue
            expiries: dict[str, datetime] = {}
            if kept.models and models:
                expiries = {model: kept.expiry(model) for model in kept.models if kept.expiry(model) > selection.now}
                for model in models:
                    expiries[model] = max(block.until, expiries.get(model, block.until))
            winner = block if block.until >= effective_until(kept) else kept
            latest = effective_until(winner)
            resets[pool] = replace(
                winner,
                models=tuple(sorted(expiries)),
                expiries=tuple(sorted((model, until) for model, until in expiries.items() if until < latest)),
            )
    return resets
