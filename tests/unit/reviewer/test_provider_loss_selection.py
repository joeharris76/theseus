from __future__ import annotations

import argparse
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import attempts as attempt_files
from theseus_reviewer import cli, local, providers, report, retry, status_text, unavailable
from theseus_reviewer._vendor import yaml
from theseus_reviewer.absence import AUTH, ERROR, Absence, classify
from theseus_reviewer.classify import SIZE_BUCKETS, fallback_classification
from theseus_reviewer.jev import JevError
from theseus_reviewer.policy import PolicyError, RetryRules, parse_policy
from theseus_reviewer.recovery import JEV, RETRY, Recovery
from theseus_reviewer.selection import (
    ABSENT,
    PENDING,
    REVIEW,
    Attempt,
    PoolBlock,
    SelectionInput,
    next_step,
    pool_resets,
    retry_gap,
)

from .conftest import POLICY_PATH
from .test_selection import NOW, _reviewer

pytestmark = [pytest.mark.unit, pytest.mark.fast]

OPUS = ["anthropic/claude-opus-5-5:medium", "openai-codex/gpt-6.1-sol:high", "google-antigravity/gemini-4-argon:medium"]
SONNET = ["anthropic/claude-sonnet-5-5:high", "openai-codex/gpt-6.1-sol:medium"]
WINDOWS = {
    "anthropic/claude-opus-5-5": 872_000,
    "anthropic/claude-sonnet-5-5": 872_000,
    "openai-codex/gpt-6.1-sol": 372_000,
    "google-antigravity/gemini-4-argon": 983_040,
}
CHAIN = [_reviewer("large", model="@review"), _reviewer("huge", model="@plan")]
CANDIDATES = {"large": OPUS, "huge": OPUS}


def _served(*models: str) -> providers.Served:
    return providers.Served(frozenset(models))


def _input(**overrides: Any) -> SelectionInput:
    base = SelectionInput(
        chain=CHAIN,
        brief_mode="inline",
        max_attempts=5,
        now=NOW,
        load_tokens=100_000,
        capacities={"large": 872_000, "huge": 872_000},
        candidates=CANDIDATES,
        served=_served(*(providers.strip_effort(item) for item in OPUS)),
        windows=WINDOWS,
        pool_providers={"pool": "anthropic"},
    )
    return SelectionInput(**{**base.__dict__, **overrides})


def test_a_fully_served_chain_runs_the_first_reviewer_on_its_primary() -> None:
    step = next_step(_input(), [])
    assert step.kind == REVIEW and step.reviewer is not None and step.reviewer.name == "large"
    assert step.resolution is not None and step.resolution.target == OPUS[0] and not step.resolution.substituted


def test_the_reviewer_runs_its_first_served_substitute_when_the_primary_is_not_served() -> None:
    served = _served("openai-codex/gpt-6.1-sol", "google-antigravity/gemini-4-argon")
    step = next_step(_input(served=served), [])
    assert step.reviewer is not None and step.reviewer.name == "large"
    assert step.resolution is not None and step.resolution.target == OPUS[1] and step.resolution.substituted


def test_the_capacity_of_the_substitute_not_the_primary_decides() -> None:
    served = _served("openai-codex/gpt-6.1-sol", "google-antigravity/gemini-4-argon")
    step = next_step(_input(served=served, load_tokens=500_000), [])
    assert step.resolution is not None and step.resolution.target == OPUS[2]


def test_a_load_no_served_candidate_holds_is_capacity_degraded_unavailable_and_not_oversize() -> None:
    served = _served("openai-codex/gpt-6.1-sol")
    step = next_step(_input(served=served, load_tokens=500_000), [])
    assert step.kind == PENDING and step.unavailable and not step.oversize
    assert all("capacity-degraded" in reason for reason in step.reasons)


def test_a_load_above_every_nominal_window_stays_oversize() -> None:
    served = _served("openai-codex/gpt-6.1-sol")
    step = next_step(_input(served=served, load_tokens=900_000), [])
    assert step.kind == PENDING and step.oversize and not step.unavailable


def test_nothing_served_is_pending_unavailable_naming_each_reviewer() -> None:
    step = next_step(_input(served=_served()), [])
    assert step.kind == PENDING and step.unavailable
    assert [reason.split(":")[0] for reason in step.reasons] == ["large", "huge"]


def test_an_unknown_served_set_is_pending_unavailable_with_the_probe_error() -> None:
    step = next_step(_input(served=None, served_error="gateway unreachable"), [])
    assert step.kind == PENDING and step.unavailable
    assert all("gateway unreachable" in reason for reason in step.reasons)


def test_an_attempt_that_ran_makes_a_later_pending_all_absent_not_unavailable() -> None:
    first = Attempt(1, "large", ABSENT, "timeout", target=OPUS[0], nominal=OPUS[0])
    step = next_step(_input(served=_served()), [first])
    assert step.kind == PENDING and not step.unavailable


def test_a_request_time_provider_failure_excludes_the_provider_and_does_not_spend_the_retry() -> None:
    failed = Attempt(1, "large", ABSENT, ERROR, "503", provider="anthropic", target=OPUS[0], nominal=OPUS[0])
    step = next_step(_input(), [failed])
    assert step.reviewer is not None and step.reviewer.name == "large"
    assert step.resolution is not None and step.resolution.target == OPUS[1]
    second = Attempt(2, "large", ABSENT, ERROR, "503", provider="openai-codex", target=OPUS[1], nominal=OPUS[0])
    third = next_step(_input(), [failed, second])
    assert third.reviewer is not None and third.resolution is not None and third.resolution.target == OPUS[2]


@pytest.mark.parametrize("kind", [AUTH, ERROR])
def test_an_attributed_failure_on_a_provider_the_attempt_did_not_choose_keeps_the_usual_limit(kind: str) -> None:
    walked = Attempt(1, "large", ABSENT, kind, "x", provider="google-antigravity", target=OPUS[0], nominal=OPUS[0])
    step = next_step(_input(), [walked])
    assert step.reviewer is not None and step.resolution is not None and step.resolution.target == OPUS[0]
    twice = Attempt(2, "large", ABSENT, kind, "x", provider="google-antigravity", target=OPUS[0], nominal=OPUS[0])
    assert next_step(_input(), [walked, twice]).reviewer.name == "huge"


def test_a_failure_without_an_attributed_provider_is_not_free() -> None:
    plain = Attempt(1, "large", ABSENT, AUTH, "401")
    assert next_step(_input(), [plain]).reviewer.name == "huge"


def test_every_candidate_excluded_ends_the_reviewer_without_a_further_attempt() -> None:
    history = [
        Attempt(1, "large", ABSENT, ERROR, "x", provider="anthropic", target=OPUS[0], nominal=OPUS[0]),
        Attempt(2, "large", ABSENT, ERROR, "x", provider="openai-codex", target=OPUS[1], nominal=OPUS[0]),
        Attempt(3, "large", ABSENT, ERROR, "x", provider="google-antigravity", target=OPUS[2], nominal=OPUS[0]),
    ]
    step = next_step(_input(), history)
    assert step.kind == PENDING and not step.unavailable


def test_a_replayed_attempt_that_ran_another_model_than_the_policy_selects_is_refused() -> None:
    served = _served("openai-codex/gpt-6.1-sol")
    selection_input = _input(served=served)
    forged = Attempt(1, "large", ABSENT, "timeout", target=OPUS[0], nominal=OPUS[0])
    assert any("ran anthropic/claude-opus-5-5" in item for item in attempt_files.replay(selection_input, [forged]))
    honest = Attempt(1, "large", ABSENT, "timeout", target=OPUS[1], nominal=OPUS[0])
    assert attempt_files.replay(selection_input, [honest]) == []


def test_the_pool_block_is_primary_only_for_the_provider_the_pool_leads_with() -> None:
    from theseus_reviewer.selection import pool_resets

    chain = [_reviewer("a", pool="pool")]
    quota = Attempt(1, "a", ABSENT, "quota", reset_at=NOW + timedelta(minutes=20), provider="anthropic")
    held = pool_resets(_input(chain=chain), [quota])
    assert held["pool"].primary
    other = pool_resets(_input(chain=chain, pool_providers={"pool": "openai-codex"}), [quota])
    assert not other["pool"].primary


def _terminal(status: int, provider: str = "anthropic") -> str:
    message = {
        "role": "assistant",
        "content": [],
        "stopReason": "error",
        "errorMessage": "boom",
        "errorStatus": status,
        "provider": provider,
    }
    return json.dumps({"type": "message_end", "message": message})


@pytest.mark.parametrize(("status", "kind"), [(401, AUTH), (404, ERROR), (500, ERROR), (503, ERROR), (529, ERROR)])
def test_the_provider_comes_from_the_structured_terminal_error_for_auth_not_found_and_server_failures(
    status: int, kind: str
) -> None:
    missing = classify("omp", 1, _terminal(status), "", timed_out=False, now=NOW)
    assert (missing.kind, missing.provider) == (kind, "anthropic")


@pytest.mark.parametrize("status", [400, 422, 413])
def test_other_client_errors_do_not_name_a_provider_to_exclude(status: int) -> None:
    assert classify("omp", 1, _terminal(status), "", timed_out=False, now=NOW).provider == ""


def test_a_provider_named_only_in_model_text_is_never_attributed() -> None:
    text = json.dumps(
        {
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "anthropic 503"}]},
        }
    )
    assert classify("omp", 1, text, "anthropic 503 Service Unavailable", timed_out=False, now=NOW) == Absence(
        ERROR, "exit code 1"
    )


RULES = RetryRules(daily_budget=6, backoff_start_minutes=60, sweep_max_dispatches=5)
HEAD = "a" * 40


def _unavailable_state(retries: int = 0, at: datetime = NOW) -> retry.State:
    return retry.State(
        7, HEAD, retry.PENDING, at, tuple(at - timedelta(hours=i + 1) for i in range(retries)), {}, retry.UNAVAILABLE
    )


def test_an_unavailable_result_spends_no_retry_even_when_the_run_was_a_manual_retry() -> None:
    state = retry.next_state(
        previous=None,
        pr=7,
        head_sha=HEAD,
        outcome=retry.PENDING,
        manual=True,
        now=NOW,
        pool_blocked_until={},
        pending_cause=retry.UNAVAILABLE,
    )
    assert state.retries == () and state.pending_cause == retry.UNAVAILABLE
    absent = retry.next_state(
        previous=None,
        pr=7,
        head_sha=HEAD,
        outcome=retry.PENDING,
        manual=True,
        now=NOW,
        pool_blocked_until={},
        pending_cause=retry.ALL_ABSENT,
    )
    assert absent.retries == (NOW,)


@pytest.mark.parametrize("spent", [0, 1, 4])
def test_an_unavailable_head_is_retried_after_a_flat_backoff_however_many_retries_were_spent(spent: int) -> None:
    state = _unavailable_state(retries=spent)
    early = NOW + timedelta(minutes=59)
    late = NOW + timedelta(minutes=61)
    assert not retry.due_for_retry(state, HEAD, early, RULES)
    assert retry.due_for_retry(state, HEAD, late, RULES)


def test_an_unavailable_pending_state_is_swept_while_other_pending_causes_are_not() -> None:
    state = _unavailable_state()
    assert retry.due_for_retry(state, HEAD, NOW + timedelta(hours=1), RULES)
    stopped = retry.State(7, HEAD, retry.PENDING, NOW, (), {}, retry.STOPPED)
    assert not retry.due_for_retry(stopped, HEAD, NOW + timedelta(hours=9), RULES)


def _minimal_plan(bucket: str | None) -> dict[str, Any]:
    return {
        "repo": "owner/repo",
        "pr": 7,
        "head_sha": HEAD,
        "base_sha": "b" * 40,
        "run_id": "1",
        "chain": [item.to_json() for item in CHAIN],
        "buckets": {name: "large" for name in SIZE_BUCKETS},
        "brief_mode": "inline",
        "max_attempts": 5,
        "reviewed_files": [{"path": "a.py", "additions": 1, "deletions": 0, "status": "modified"}],
        "gate_path_list": ["gate/*"],
        "classifier_unavailable_bucket": bucket,
    }


def _select(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, plan: dict[str, Any], error: Exception) -> dict[str, Any]:
    def broken(_: Any) -> Any:
        raise error

    monkeypatch.setattr(cli, "_classify_plan", broken)
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out.txt"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    args = argparse.Namespace(
        plan=str(tmp_path / "plan.json"),
        attempts_dir=str(tmp_path / "attempts"),
        slot=1,
        classification=str(tmp_path / "classification.json"),
        workspace=None,
        classify_only=True,
    )
    assert cli.command_select(args) == 0
    path = tmp_path / "classification.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


@pytest.mark.parametrize("bucket", ["trivial", "medium", "max"])
def test_a_classifier_outage_falls_back_to_the_policy_bucket_with_the_deep_template(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bucket: str
) -> None:
    held = _select(monkeypatch, tmp_path, _minimal_plan(bucket), JevError(503, "down"))
    assert held["size_bucket"] == bucket and held["template"] == "deep" and held["capability"] == "deep"
    assert held["backend"] == "unavailable" and held["files"] == []


@pytest.mark.parametrize(("bucket", "expected"), [("small", "large"), ("max", "max")])
def test_the_fallback_never_goes_below_the_gate_floor_and_uses_the_gate_template(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bucket: str, expected: str
) -> None:
    plan = _minimal_plan(bucket)
    plan["reviewed_files"] = [{"path": "gate/x.py", "additions": 1, "deletions": 0, "status": "modified"}]
    held = _select(monkeypatch, tmp_path, plan, JevError(None, "unreachable"))
    assert held["size_bucket"] == expected and held["template"] == "gate" and held["gate_flags"] == ["gate/x.py"]


def test_a_missing_classifier_key_falls_back_to_the_policy_bucket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    held = _select(monkeypatch, tmp_path, _minimal_plan("max"), JevError(None, "no key", reason="unkeyed"))
    assert (held["backend"], held["size_bucket"], held["degraded_from"]) == ("unavailable", "max", "TypeSafe unkeyed")


def test_a_policy_without_the_key_keeps_the_pending_behaviour(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _select(monkeypatch, tmp_path, _minimal_plan(None), JevError(503, "down")) == {}


def test_a_malformed_classifier_answer_is_an_outage_and_falls_back_to_the_policy_bucket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Malformed(_AnswersSizeThenFails):
        def ask(self, state: object, questions: dict[str, Any]) -> dict[str, Any]:
            return {"size": {"choice": "colossal", "probabilities": {"colossal": 1.0}, "confidence": 1.0}}

    monkeypatch.setattr(cli, "JevSession", lambda: Malformed("large"))
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out.txt"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    (tmp_path / "plan.json").write_text(json.dumps(_minimal_plan("max")), encoding="utf-8")
    args = argparse.Namespace(
        plan=str(tmp_path / "plan.json"),
        attempts_dir=str(tmp_path / "attempts"),
        slot=1,
        classification=str(tmp_path / "classification.json"),
        workspace=None,
        classify_only=True,
    )
    assert cli.command_select(args) == 0
    held = json.loads((tmp_path / "classification.json").read_text(encoding="utf-8"))
    assert (held["backend"], held["size_bucket"]) == ("unavailable", "max")
    assert held["degraded_from"] == "TypeSafe answered unusable content"


def test_the_fallback_classification_round_trips_with_its_backend() -> None:
    held = fallback_classification("large", [])
    from theseus_reviewer.classify import Classification

    assert Classification.from_json(held.to_json()).backend == "unavailable"
    assert Classification.from_json({**held.to_json(), "backend": "jev"}).backend == "jev"


def _policy(**classifier: Any) -> Any:
    data = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))
    data["classifier"] = {**data["classifier"], **classifier}
    return parse_policy(data)


def test_the_policy_key_is_optional_and_accepts_every_size_bucket() -> None:
    assert _policy().classifier.unavailable_bucket is None
    assert [_policy(unavailable_bucket=bucket).classifier.unavailable_bucket for bucket in SIZE_BUCKETS] == list(
        SIZE_BUCKETS
    )


@pytest.mark.parametrize("value", ["gigantic", 3, ""])
def test_the_policy_key_refuses_anything_but_a_size_bucket(value: Any) -> None:
    with pytest.raises(PolicyError, match="unavailable_bucket"):
        _policy(unavailable_bucket=value)


def _final(description: str, degraded: str) -> report.Final:
    return report.Final("success", description + degraded, "", None, "large", degraded=degraded)


def test_the_run_suffix_never_cuts_the_degraded_suffix_of_a_success_status() -> None:
    degraded = " \u00b7 degraded: google-antigravity"
    base = "large: " + "x" * 200
    final = _final(status_text.hard_clip(base, status_text.SUCCESS_LIMIT - len(degraded)), degraded)
    payload = report.status_payload({"status_context": "review-verdict", "run_uuid": "r" * 36}, final, "https://x")
    assert len(payload["description"]) <= status_text.DESCRIPTION_LIMIT
    assert degraded in payload["description"] and payload["description"].endswith(f"[run {'r' * 36}]")


@pytest.mark.parametrize("status", [None, 400, 401, 402, 403, 404, 422, 429, 500, 503])
def test_every_classifier_error_falls_back_to_the_policy_bucket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int | None
) -> None:
    held = _select(monkeypatch, tmp_path, _minimal_plan("large"), JevError(status, "down"))
    assert held["size_bucket"] == "large" and held["backend"] == "unavailable"


class _AnswersSizeThenFails:
    model = "jev-1.14.0"

    def __init__(self, size: str) -> None:
        self.size = size

    def __enter__(self) -> _AnswersSizeThenFails:
        return self

    def __exit__(self, *ignored: object) -> None:
        return None

    def ask(self, state: object, questions: dict[str, Any]) -> dict[str, Any]:
        if "size" not in questions:
            raise JevError(503, "down")
        return {
            "size": {"choice": self.size, "probabilities": {self.size: 1.0}, "confidence": 1.0},
            "capability": {"choice": "routine", "probabilities": {"routine": 1.0}, "confidence": 1.0},
            "template": {"choice": "deep", "probabilities": {"deep": 1.0}, "confidence": 1.0},
        }


@pytest.mark.parametrize(
    ("answered", "bucket", "expected"),
    [("huge", "large", "huge"), ("max", "medium", "max"), ("small", "large", "large")],
)
def test_a_per_file_failure_after_the_size_answer_keeps_the_larger_bucket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answered: str, bucket: str, expected: str
) -> None:
    monkeypatch.setattr(cli, "JevSession", lambda: _AnswersSizeThenFails(answered))
    plan = _minimal_plan(bucket)
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out.txt"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    args = argparse.Namespace(
        plan=str(tmp_path / "plan.json"),
        attempts_dir=str(tmp_path / "attempts"),
        slot=1,
        classification=str(tmp_path / "classification.json"),
        workspace=None,
        classify_only=True,
    )
    assert cli.command_select(args) == 0
    held = json.loads((tmp_path / "classification.json").read_text(encoding="utf-8"))
    assert held["size_bucket"] == expected and held["backend"] == "unavailable"


def _next(previous: retry.State | None, now: datetime, cause: str, head: str = HEAD, **extra: Any) -> retry.State:
    return retry.next_state(
        previous=previous,
        pr=7,
        head_sha=head,
        outcome=retry.PENDING,
        manual=True,
        now=now,
        pool_blocked_until={},
        pending_cause=cause,
        **extra,
    )


def test_unavailable_runs_are_recorded_for_a_dispatch_and_kept_for_a_later_state_on_the_same_head() -> None:
    first = _next(None, NOW, retry.UNAVAILABLE, dispatched=True)
    later = NOW + timedelta(hours=2)
    second = _next(first, later, retry.ALL_ABSENT)
    assert first.unavailable_runs == (NOW,) and second.unavailable_runs == (NOW,) and second.retries == (later,)
    assert retry.State.from_json(second.to_json()).unavailable_runs == (NOW,)
    assert retry.State.from_json({**second.to_json(), "unavailable_runs": []}).unavailable_runs == ()
    assert retry.recent_unavailable(second, NOW + timedelta(hours=25)) == ()


def test_a_review_comment_during_an_outage_adds_no_entry_because_it_is_not_a_dispatch() -> None:
    assert _next(None, NOW, retry.UNAVAILABLE).unavailable_runs == ()
    assert _next(None, NOW, retry.UNAVAILABLE, dispatched=False).unavailable_runs == ()


@pytest.mark.parametrize("outcome", [retry.SUCCESS, retry.FAILURE, retry.PENDING])
def test_entries_of_another_head_are_never_inherited(outcome: str) -> None:
    other = retry.State(7, "c" * 40, outcome, NOW, (), {}, None, 0, None, (NOW,))
    assert _next(other, NOW + timedelta(hours=1), retry.ALL_ABSENT).unavailable_runs == ()
    assert _next(other, NOW + timedelta(hours=1), retry.UNAVAILABLE, dispatched=True).unavailable_runs == (
        NOW + timedelta(hours=1),
    )


def test_more_recorded_entries_than_dispatches_never_make_the_spent_count_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = _dispatches(2, HEAD, NOW)
    state = retry.State(
        7,
        HEAD,
        retry.PENDING,
        NOW,
        (),
        {},
        retry.ALL_ABSENT,
        0,
        None,
        tuple(NOW - timedelta(hours=i) for i in range(9)),
    )
    assert _bounded(monkeypatch, state, runs) == "its retry is due"


def _dispatches(count: int, head: str, now: datetime) -> tuple[Any, ...]:
    from theseus_reviewer import sweep

    return tuple(
        sweep.Run(
            id=index,
            pr=7,
            event=sweep.DISPATCH_EVENT,
            status=sweep.COMPLETED,
            conclusion="success",
            created_at=now - timedelta(hours=index + 1),
            head=head,
        )
        for index in range(count)
    )


def _bounded(monkeypatch: pytest.MonkeyPatch, state: retry.State, runs: tuple[Any, ...]) -> str | None:
    monkeypatch.setattr(cli, "_already_surfaced", lambda *args: False)
    return cli._bounded_retry(
        "o/r", 7, HEAD, runs, state.updated_at, RULES, NOW, "review-verdict", "bot", "t", None, state
    )


def test_an_outage_longer_than_the_daily_dispatch_cap_keeps_being_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = _dispatches(9, HEAD, NOW)
    state = retry.State(
        7, HEAD, retry.PENDING, NOW, (), {}, retry.UNAVAILABLE, 0, None, tuple(r.created_at for r in runs)
    )
    assert _bounded(monkeypatch, state, runs) == "its retry is due"


def test_the_dispatches_of_an_outage_do_not_use_up_the_all_absent_budget_after_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = _dispatches(7, HEAD, NOW)
    recorded = tuple(r.created_at for r in runs)
    recovered = retry.State(7, HEAD, retry.PENDING, NOW, (), {}, retry.ALL_ABSENT, 0, None, recorded)
    assert _bounded(monkeypatch, recovered, runs) == "its retry is due"
    unrecorded = retry.State(7, HEAD, retry.PENDING, NOW, (), {}, retry.ALL_ABSENT)
    assert _bounded(monkeypatch, unrecorded, runs) is None


SMOL = [
    "openai-codex/gpt-6-luna:xhigh",
    "anthropic/claude-sonnet-5-5:medium",
    "google-antigravity/gemini-3.8-flash:medium",
]
WINDOWS.update({"openai-codex/gpt-6-luna": 144_000, "google-antigravity/gemini-3.8-flash": 936_000})
ALL_SERVED = tuple(providers.strip_effort(item) for item in (*OPUS, *SMOL))


@pytest.mark.parametrize(
    "served",
    [
        ALL_SERVED,
        tuple(item for item in ALL_SERVED if not item.startswith("anthropic/")),
        tuple(item for item in ALL_SERVED if item.startswith("google-antigravity/")),
        tuple(item for item in ALL_SERVED if item.startswith("openai-codex/")),
        (),
    ],
)
@pytest.mark.parametrize("load", [900_000, 950_000])
def test_a_load_above_every_nominal_window_is_oversize_whatever_is_served(served: tuple[str, ...], load: int) -> None:
    step = next_step(_input(served=_served(*served), load_tokens=load), [])
    assert step.kind == PENDING and step.oversize and not step.unavailable and step.reviewer is None


def test_a_950k_load_with_the_primary_unserved_never_runs_on_the_larger_substitute() -> None:
    served = _served("openai-codex/gpt-6.1-sol", "google-antigravity/gemini-4-argon")
    step = next_step(_input(served=served, load_tokens=950_000), [])
    assert step.kind == PENDING and step.oversize and step.resolution is None


def test_a_load_above_the_primary_window_escalates_a_bucket_instead_of_substituting() -> None:
    chain = [_reviewer("small", model="@smol"), _reviewer("medium", model="@default")]
    held = _input(
        chain=chain,
        candidates={"small": SMOL, "medium": SONNET},
        capacities={"small": 144_000, "medium": 872_000},
        load_tokens=200_000,
        served=_served(*(providers.strip_effort(item) for item in (*SONNET, *SMOL[1:]))),
    )
    step = next_step(held, [])
    assert step.reviewer is not None and step.reviewer.name == "medium"
    assert step.resolution is not None and step.resolution.target == SONNET[0] and not step.resolution.substituted
    alone = next_step(replace(held, chain=chain[:1]), [])
    assert alone.kind == PENDING and alone.oversize


def test_an_unknown_primary_capacity_fails_closed_even_when_a_substitute_would_fit() -> None:
    served = _served("openai-codex/gpt-6.1-sol")
    step = next_step(_input(served=served, capacities={}, capacity_error="catalog unreadable"), [])
    assert step.kind == PENDING and not step.unavailable
    assert all("capacity cannot be determined" in reason for reason in step.reasons)


def test_a_substitute_with_a_smaller_window_than_the_load_is_skipped_for_the_next_one() -> None:
    served = _served("openai-codex/gpt-6.1-sol", "google-antigravity/gemini-4-argon")
    step = next_step(_input(served=served, load_tokens=400_000), [])
    assert step.resolution is not None and step.resolution.target == OPUS[2]


def test_a_replayed_attempt_on_a_substitute_for_an_oversize_load_is_refused() -> None:
    served = _served("openai-codex/gpt-6.1-sol", "google-antigravity/gemini-4-argon")
    forged = Attempt(1, "large", ABSENT, "timeout", target=OPUS[2], nominal=OPUS[0])
    errors = attempt_files.replay(_input(served=served, load_tokens=950_000), [forged])
    assert errors and "policy selects pending" in errors[0]


def _small_then_medium(**overrides: Any) -> SelectionInput:
    chain = [_reviewer("small", model="@smol"), _reviewer("medium", model="@default")]
    return _input(
        chain=chain,
        candidates={"small": SMOL, "medium": SONNET},
        capacities={"small": 144_000, "medium": 872_000},
        load_tokens=200_000,
        **overrides,
    )


def test_an_outage_with_a_too_small_slot_and_an_unavailable_higher_tier_is_unavailable() -> None:
    step = next_step(_small_then_medium(served=None, served_error="gateway unreachable"), [])
    assert step.kind == PENDING and step.unavailable and not step.oversize
    assert any("small: skipped: the change needs about 200000" in reason for reason in step.reasons)
    assert any("medium: unavailable: gateway unreachable" in reason for reason in step.reasons)


def test_a_partial_outage_with_a_too_small_slot_and_an_unavailable_higher_tier_is_unavailable() -> None:
    served = _served("openai-codex/gpt-6-luna", "google-antigravity/gemini-3.8-flash")
    step = next_step(_small_then_medium(served=served), [])
    assert step.kind == PENDING and step.unavailable and not step.oversize


FABLE = ["anthropic/claude-fable-5-5:high", "openai-codex/gpt-6.1-astra:high"]
ASTRA = ["openai-codex/gpt-6.1-astra:medium"]
POOL_CHAIN = [
    _reviewer("medium", pool="claude", model="@medium"),
    _reviewer("large", pool="claude", model="@review"),
    _reviewer("huge", pool="claude", model="@plan"),
    _reviewer("max", pool="claude", model="@max"),
]
POOL_CANDIDATES = {"medium": SONNET, "large": FABLE, "huge": OPUS, "max": ASTRA}
POOL_SERVED = _served(*(providers.strip_effort(item) for item in (*OPUS, *SONNET, *FABLE, *ASTRA)))


def _pool_input(**overrides: Any) -> SelectionInput:
    base: dict[str, Any] = {
        "chain": POOL_CHAIN,
        "candidates": POOL_CANDIDATES,
        "served": POOL_SERVED,
        "capacities": {"medium": 872_000, "large": 872_000, "huge": 872_000, "max": 872_000},
    }
    return _input(**{**base, **overrides})


def test_a_quota_on_one_reviewer_leaves_untried_models_of_its_pool_selectable() -> None:
    step = next_step(_pool_input(), [Attempt(1, "medium", ABSENT, "quota", provider="anthropic")])
    assert step.kind == REVIEW and step.reviewer is not None and step.reviewer.name == "large"
    assert step.resolution is not None and step.resolution.target == FABLE[0]


def test_models_spent_on_a_quota_are_not_retried_by_another_reviewer() -> None:
    attempts = [Attempt(1, "huge", ABSENT, "quota", provider="google-antigravity", target=OPUS[2])]
    step = next_step(_pool_input(), attempts)
    assert step.reviewer is not None and step.reviewer.name == "medium"
    assert step.resolution is not None and step.resolution.target == SONNET[0]
    sonnet_spent = [Attempt(1, "huge", ABSENT, "quota", provider="anthropic"), Attempt(2, "medium", ABSENT, "quota")]
    later = next_step(_pool_input(), sonnet_spent)
    assert later.reviewer is not None and later.reviewer.name == "large"


def test_a_shared_model_spent_in_the_run_is_dropped_from_the_next_reviewers_chain() -> None:
    attempts = [Attempt(1, "huge", ABSENT, "quota", provider="openai-codex")]
    step = next_step(_pool_input(candidates={**POOL_CANDIDATES, "large": [SONNET[0], *ASTRA]}), attempts)
    assert step.reviewer is not None and step.reviewer.name == "medium"
    assert step.resolution is not None and step.resolution.target == SONNET[0]


def test_a_reviewer_whose_every_candidate_is_spent_is_skipped_naming_the_quota() -> None:
    chain = [POOL_CHAIN[2], _reviewer("again", pool="claude", model="@plan")]
    step = next_step(
        _pool_input(chain=chain, candidates={"huge": OPUS, "again": OPUS}),
        [Attempt(1, "huge", ABSENT, "quota", provider="google-antigravity")],
    )
    assert step.kind == PENDING
    assert (
        step.reasons[1] == "again: skipped: claude pool blocked in this run, google-antigravity returned a quota error"
    )
    assert not step.unavailable


def test_a_quota_without_candidate_data_still_blocks_the_whole_pool() -> None:
    step = next_step(
        _pool_input(candidates={}, served=None),
        [Attempt(1, "medium", ABSENT, "quota", provider="anthropic")],
    )
    assert step.kind == PENDING
    assert all("pool blocked in this run" in reason for reason in step.reasons[1:])


def test_a_quota_on_a_reviewer_without_candidates_blocks_its_whole_pool() -> None:
    candidates = {"large": FABLE, "huge": OPUS, "max": ASTRA}
    step = next_step(
        _pool_input(candidates=candidates),
        [Attempt(1, "medium", ABSENT, "quota", provider="anthropic")],
    )
    assert step.kind == PENDING
    assert all("pool blocked in this run" in reason for reason in step.reasons[1:])


def _shared_primary_input(first: str, **overrides: Any) -> SelectionInput:
    chains = {
        name: [f"anthropic/claude-opus-5-6:{effort}", f"openai-codex/gpt-6.3-astra:{effort}", f"openai-codex/{backup}"]
        for name, effort, backup in (
            ("large", "medium", "gpt-6.2-sol:high"),
            ("huge", "xhigh", "gpt-6.2-sol:max"),
            ("max", "max", "gpt-6.2-sol:max"),
        )
    }
    names = list(chains)[list(chains).index(first) :]
    windows = {providers.strip_effort(item): 872_000 for chain in chains.values() for item in chain}
    return _input(
        **{
            "chain": [_reviewer(name, pool="claude", model=f"@{name}") for name in names],
            "candidates": {name: chains[name] for name in names},
            "served": _served(*windows),
            "capacities": dict.fromkeys(names, 872_000),
            "windows": windows,
            "pool_providers": {"claude": "anthropic"},
            **overrides,
        }
    )


@pytest.mark.parametrize("name", ["large", "huge", "max"])
def test_a_quota_with_no_fallback_reruns_the_reviewer_on_its_next_provider(name: str) -> None:
    selection = _shared_primary_input(name)
    failed = Attempt(1, name, ABSENT, "quota", provider="anthropic", target=selection.candidates[name][0])
    step = next_step(selection, [failed])
    assert step.kind == REVIEW and step.reviewer is not None and step.resolution is not None
    assert (step.reviewer.name, step.resolution.target) == (name, selection.candidates[name][1])


@pytest.mark.parametrize("name", ["large", "max"])
def test_a_quota_on_every_provider_still_waits(name: str) -> None:
    selection = _shared_primary_input(name)
    attempts = [
        Attempt(1, name, ABSENT, "quota", provider="anthropic", target=selection.candidates[name][0]),
        Attempt(2, name, ABSENT, "quota", provider="openai-codex", target=selection.candidates[name][1]),
    ]
    assert next_step(selection, attempts).kind == PENDING


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_fallback_providers_quota_keeps_the_primary_providers_block(order: tuple[int, int]) -> None:
    selection = _shared_primary_input("large")
    attempts = [
        Attempt(1, "large", ABSENT, "quota", provider="anthropic", target=selection.candidates["large"][0]),
        Attempt(2, "large", ABSENT, "quota", provider="openai-codex", target=selection.candidates["large"][1]),
    ]
    block = pool_resets(selection, [attempts[index] for index in order])["claude"]
    assert (block.provider, block.primary, block.models) == ("anthropic", True, ("anthropic/claude-opus-5-6",))


def test_a_fallback_providers_quota_does_not_extend_the_primary_providers_block() -> None:
    held = PoolBlock(
        NOW + timedelta(minutes=10), "anthropic", NOW - timedelta(minutes=50), True, ("anthropic/claude-opus-5-6",)
    )
    selection = _shared_primary_input("large", pool_blocked_until={"claude": held})
    failed = Attempt(1, "large", ABSENT, "quota", provider="openai-codex", target=selection.candidates["large"][1])
    assert pool_resets(selection, [failed]) == {"claude": held}


def test_a_new_pool_block_records_the_spent_models_and_a_later_run_skips_only_those() -> None:
    attempts = [Attempt(1, "medium", ABSENT, "quota", provider="openai-codex", target=SONNET[0])]
    selection = _pool_input()
    block = pool_resets(selection, attempts)["claude"]
    assert block.models == tuple(sorted(providers.strip_effort(item) for item in SONNET))
    assert PoolBlock.from_json(block.to_json()) == block
    later = _pool_input(pool_blocked_until={"claude": block})
    step = next_step(later, [])
    assert step.reviewer is not None and step.reviewer.name == "large"
    assert step.resolution is not None and step.resolution.target == FABLE[0]
    medium_only = next_step(replace(later, chain=POOL_CHAIN[:1]), [])
    assert medium_only.kind == PENDING
    assert medium_only.reasons[0].startswith("medium: skipped: claude pool blocked until")


def test_a_block_does_not_let_a_reviewer_retry_a_blocked_model_through_its_own_chain() -> None:
    block = PoolBlock(NOW + timedelta(minutes=30), "openai-codex", NOW, False, ("openai-codex/gpt-6.1-sol",))
    step = next_step(_pool_input(pool_blocked_until={"claude": block}), [])
    assert step.reviewer is not None and step.reviewer.name == "medium"
    assert step.resolution is not None and step.resolution.target == SONNET[0]
    assert step.resolution.followers == ()


def test_a_block_written_before_models_were_recorded_still_blocks_the_whole_pool() -> None:
    legacy = PoolBlock.from_json(
        {
            "until": (NOW + timedelta(minutes=30)).isoformat(),
            "provider": "anthropic",
            "recorded_at": NOW.isoformat(),
        }
    )
    assert legacy.models == ()
    step = next_step(_pool_input(pool_blocked_until={"claude": legacy}), [])
    assert step.kind == PENDING
    assert all("pool blocked until" in reason for reason in step.reasons)


def test_merged_resets_keep_models_only_when_both_blocks_name_them() -> None:
    selection = _pool_input(pool_blocked_until={"claude": PoolBlock(NOW + timedelta(minutes=30), "x", NOW)})
    attempts = [Attempt(1, "medium", ABSENT, "quota", provider="anthropic")]
    assert pool_resets(selection, attempts)["claude"].models == ()


def test_a_reviewer_on_a_concrete_model_keeps_the_pool_skip_after_a_quota_in_its_pool() -> None:
    chain = [_reviewer("first", pool="claude", model=OPUS[0]), _reviewer("second", pool="claude", model=OPUS[0])]
    candidates = {"first": OPUS, "second": [OPUS[0], SONNET[0]]}
    selection = _input(chain=chain, candidates=candidates, served=POOL_SERVED, capacities={})
    step = next_step(selection, [Attempt(1, "first", ABSENT, "quota", provider="anthropic")])
    assert step.kind == PENDING
    assert step.reasons[1].startswith("second: skipped: claude pool blocked in this run")
    block = PoolBlock(NOW + timedelta(minutes=30), "anthropic", NOW, False, (providers.strip_effort(OPUS[0]),))
    blocked = next_step(replace(selection, pool_blocked_until={"claude": block}), [])
    assert blocked.kind == PENDING
    assert all("pool blocked until" in reason for reason in blocked.reasons)


def test_models_blocked_in_one_pool_are_excluded_for_a_reviewer_of_another_pool() -> None:
    block = PoolBlock(NOW + timedelta(minutes=30), "anthropic", NOW, False, (providers.strip_effort(FABLE[0]),))
    chain = [_reviewer("large", pool="other", model="@review")]
    step = next_step(
        _input(
            chain=chain,
            candidates={"large": FABLE},
            served=POOL_SERVED,
            capacities={},
            load_tokens=0,
            pool_blocked_until={"claude": block},
        ),
        [],
    )
    assert step.reviewer is not None and step.resolution is not None
    assert step.resolution.target == FABLE[1] and step.resolution.substituted


def test_a_reviewer_on_a_concrete_model_spent_in_another_pool_is_skipped_not_substituted() -> None:
    block = PoolBlock(NOW + timedelta(minutes=30), "anthropic", NOW, False, (providers.strip_effort(FABLE[0]),))
    selection = _input(
        chain=[_reviewer("concrete", pool="other", model=FABLE[0])],
        candidates={"concrete": FABLE},
        served=POOL_SERVED,
        capacities={},
        load_tokens=0,
        pool_blocked_until={"claude": block},
    )
    step = next_step(selection, [])
    assert step.kind == PENDING
    assert step.reasons == (f"concrete: skipped: {providers.strip_effort(FABLE[0])} returned a quota error",)
    assert unavailable.causes(step, [], {}) == (unavailable.QUOTA,)
    role = next_step(replace(selection, chain=[_reviewer("concrete", pool="other", model="@review")]), [])
    assert role.resolution is not None and role.resolution.target == FABLE[1]
    spent = PoolBlock(NOW + timedelta(minutes=30), "anthropic", NOW, False, tuple(map(providers.strip_effort, FABLE)))
    exhausted = next_step(
        replace(
            selection,
            chain=[_reviewer("concrete", pool="other", model="@review")],
            pool_blocked_until={"claude": spent},
        ),
        [],
    )
    assert exhausted.reasons == ("concrete: skipped: every candidate model returned a quota error",)
    assert unavailable.causes(exhausted, [], {}) == (unavailable.QUOTA,)
    held = next_step(replace(selection, pool_blocked_until={}), [])
    assert held.reviewer is not None and held.resolution is not None and held.resolution.target == FABLE[0]


SCOPED_OPUS = "anthropic/claude-opus-5-5"
SCOPED_SONNET = "anthropic/claude-sonnet-5-5"


def _two_model_input(*names: str, **overrides: Any) -> SelectionInput:
    models = {"large": SCOPED_OPUS, "medium": SCOPED_SONNET}
    return _input(
        **{
            "chain": [_reviewer(name, pool="claude", model=f"@{name}") for name in names],
            "candidates": {name: [models[name]] for name in names},
            "served": _served(SCOPED_OPUS, SCOPED_SONNET),
            "capacities": dict.fromkeys(names, 872_000),
            "pool_providers": {"claude": "anthropic"},
            **overrides,
        }
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [(("large", 5), ("medium", 50)), (("medium", 50), ("large", 5))],
)
def test_each_model_in_a_pool_block_becomes_available_at_its_own_time(
    first: tuple[str, int], second: tuple[str, int]
) -> None:
    blocks: dict[str, PoolBlock] = {}
    for name, minutes in (first, second):
        attempt = Attempt(1, name, ABSENT, "quota", reset_at=NOW + timedelta(minutes=minutes), provider="anthropic")
        blocks = pool_resets(_two_model_input("large", "medium", pool_blocked_until=blocks), [attempt])
    block = blocks["claude"]
    assert block.expiry(SCOPED_OPUS) == NOW + timedelta(minutes=5)
    assert block.expiry(SCOPED_SONNET) == NOW + timedelta(minutes=50)
    assert PoolBlock.from_json(block.to_json()) == block

    def chosen(name: str, minutes: int) -> str:
        at = NOW + timedelta(minutes=minutes)
        return next_step(_two_model_input(name, pool_blocked_until=blocks, now=at), []).kind

    assert (chosen("large", 1), chosen("medium", 1)) == (PENDING, PENDING)
    assert (chosen("large", 6), chosen("medium", 6)) == (REVIEW, PENDING)
    assert chosen("medium", 51) == REVIEW
    blocked = next_step(_two_model_input("large", pool_blocked_until=blocks), [])
    assert f"pool blocked until {(NOW + timedelta(minutes=5)).isoformat()}" in blocked.reasons[0]


def test_a_shorter_quota_does_not_shorten_the_block_on_the_same_model() -> None:
    held = PoolBlock(NOW + timedelta(minutes=50), "anthropic", NOW, True, (SCOPED_OPUS,))
    again = Attempt(1, "large", ABSENT, "quota", reset_at=NOW + timedelta(minutes=5), provider="anthropic")
    block = pool_resets(_two_model_input("large", pool_blocked_until={"claude": held}), [again])["claude"]
    assert block.expiry(SCOPED_OPUS) == NOW + timedelta(minutes=50)


def test_an_old_block_past_the_hour_cap_does_not_outlast_a_newer_one() -> None:
    recorded = NOW - timedelta(minutes=50)
    held = PoolBlock(NOW + timedelta(hours=5), "anthropic", recorded, True, (SCOPED_OPUS,))
    fresh = Attempt(1, "medium", ABSENT, "quota", reset_at=NOW + timedelta(minutes=30), provider="anthropic")
    block = pool_resets(_two_model_input("medium", pool_blocked_until={"claude": held}), [fresh])["claude"]
    assert block.expiry(SCOPED_OPUS) == NOW + timedelta(minutes=10)
    assert block.expiry(SCOPED_SONNET) == NOW + timedelta(minutes=30)


def test_a_later_quota_does_not_revive_a_model_whose_block_already_ended() -> None:
    held = PoolBlock(
        NOW + timedelta(minutes=30),
        "anthropic",
        NOW - timedelta(minutes=10),
        True,
        (SCOPED_OPUS, SCOPED_SONNET),
        ((SCOPED_OPUS, NOW - timedelta(minutes=1)),),
    )
    selection = _two_model_input("large", "medium", pool_blocked_until={"claude": held})
    block = pool_resets(selection, [Attempt(1, "medium", ABSENT, "quota", provider="anthropic")])["claude"]
    assert block.models == (SCOPED_SONNET,)


@pytest.mark.parametrize("reader", ["hosted", "local"])
def test_pool_blocks_load_from_the_old_format_and_round_trip_in_the_new_one(reader: str, tmp_path: Path) -> None:
    until = NOW + timedelta(minutes=50)
    stored = {
        "until": until.isoformat(),
        "provider": "anthropic",
        "recorded_at": NOW.isoformat(),
        "primary": True,
        "models": [SCOPED_OPUS, SCOPED_SONNET],
    }
    scoped = PoolBlock(
        until,
        "anthropic",
        NOW,
        True,
        (SCOPED_OPUS, SCOPED_SONNET),
        ((SCOPED_OPUS, NOW + timedelta(minutes=5)),),
    )

    def load(value: dict[str, Any]) -> PoolBlock:
        if reader == "local":
            local._store_pool_blocks(tmp_path / "blocks.json", {"claude": value})
            return local._load_pool_blocks(tmp_path / "blocks.json")["claude"]
        data = {"pr": 7, "head_sha": "a" * 40, "outcome": "pending", "updated_at": NOW.isoformat()}
        return retry.State.from_json({**data, "pool_blocked_until": {"claude": value}}).pool_blocked_until["claude"]

    old = load(stored)
    assert (old.expiry(SCOPED_OPUS), old.expiry(SCOPED_SONNET)) == (until, until)
    assert load(scoped.to_json()) == scoped


def test_a_provider_switch_keeps_the_files_and_spans_the_earlier_attempt_did_not_read() -> None:
    unseen = (("a.py", "diff.patch", 1, 9),)
    history = [
        Attempt(1, "large", ABSENT, "incomplete", unread=("a.py",), unseen=unseen),
        Attempt(2, "large", ABSENT, "quota", provider="anthropic", target=OPUS[0]),
    ]
    assert retry_gap(history, "large", 3) == (("a.py",), unseen)


def test_a_provider_switch_between_two_invalid_answers_leaves_two_counted_attempts() -> None:
    retried = Recovery(RETRY, JEV, "formatting", 0.9, 0.9)
    invalid = Attempt(1, "large", ABSENT, "invalid", recovery=retried)
    switched = Attempt(2, "large", ABSENT, "quota", provider="anthropic", target=OPUS[0])
    selection = _input()
    step = next_step(selection, [invalid, switched])
    assert step.reviewer is not None and step.reviewer.name == "large"
    step = next_step(selection, [invalid, switched, replace(invalid, slot=3)])
    assert step.reviewer is not None and step.reviewer.name == "huge"


def test_exhausting_every_candidate_stops_selection_within_the_attempt_limit() -> None:
    selection = _input(served=_served(*(providers.strip_effort(item) for item in OPUS)))
    attempts: list[Attempt] = []
    while (step := next_step(selection, attempts)).kind == REVIEW:
        assert step.reviewer is not None and step.resolution is not None
        target = step.resolution.target
        attempts.append(
            Attempt(
                len(attempts) + 1,
                step.reviewer.name,
                ABSENT,
                "quota",
                provider=providers.provider_of(target),
                target=target,
            )
        )
        assert len(attempts) <= selection.max_attempts
    assert step.kind == PENDING
    assert attempts
