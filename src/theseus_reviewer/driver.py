from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

from . import (
    capacity,
    check_run,
    cli,
    commands,
    dashboard,
    derived,
    gate,
    github,
    isolation,
    minimize,
    omp_pin,
    protocol,
    providers,
    unavailable,
    validated,
)
from ._vendor import yaml
from .policy import Consumer, PolicyError, load_policy

STATE_FILE = Path("state") / github.STATE_FILE
PUBLICATION_FILE = "review-publication.json"
PUBLICATION_FILES = (
    "comment.json",
    "review.json",
    "status.json",
    check_run.FILE,
    STATE_FILE.as_posix(),
    "attempt/state.json",
)
PUBLICATION_PLAN = ("repo", "pr", "head_sha", "base_sha", "base_ref", "bot_login", "decision", "derived")
SCAN_SECRETS = ("TYPESAFE_API_KEY", "OPENAI_API_KEY", "TS_OAUTH_CI_SECRET", "JOB_TOKEN")
REDACTED_SECRETS = ("JOB_TOKEN",)
CI = "ci"
LOCAL = "local"
VERSION_TIMEOUT_SECONDS = 60
MINIMIZE_STEP_SECONDS = 90
_T = TypeVar("_T")


@dataclass(frozen=True)
class Layout:
    plan: Path
    attempts: Path
    final: Path
    classification: Path
    workspace: Path
    home_root: Path

    @classmethod
    def ci(cls, temp: Path, workspace: Path) -> Layout:
        return cls(
            plan=temp / "review-plan",
            attempts=temp / "review-attempts",
            final=temp / "review-final",
            classification=temp / "review-classification" / cli.CLASSIFICATION_FILE,
            workspace=workspace,
            home_root=temp,
        )

    @classmethod
    def local(cls, work: Path) -> Layout:
        return cls(
            plan=work / "plan",
            attempts=work / "attempts",
            final=work / "final",
            classification=work / "classification" / cli.CLASSIFICATION_FILE,
            workspace=work / "workspace",
            home_root=work / "homes",
        )

    @property
    def plan_file(self) -> Path:
        return self.plan / cli.PLAN_FILE


class Sink(Protocol):
    def status(self, repo: str, head: str, payload: Path) -> None: ...

    def comment(self, repo: str, pr: int, payload: Path) -> None: ...

    def review(self, repo: str, pr: int, payload: Path) -> None: ...

    def dispatch_gate(self, repo: str, pr: int, head: str) -> None: ...

    def gate(self, repo: str, pr: int, head: str) -> None: ...

    def minimize_superseded(self, repo: str, pr: int, head: str, bot_login: str) -> list[str]: ...

    def check_run(self, repo: str, payload: Path) -> None: ...
    def update_dashboard(self, repo: str, pr: int, head: str, bot_login: str, record: Mapping[str, Any]) -> None: ...
    def classifier_issue(self, repo: str, bot_login: str, note: str, where: str) -> None: ...


class CredentialError(Exception):
    pass


@dataclass(frozen=True)
class GitHubSink:
    app_token: str
    job_token: str
    consumer: Consumer
    policy: Path
    checks_token: str = ""
    issues_token: str = ""

    def status(self, repo: str, head: str, payload: Path) -> None:
        github.post_status_file(repo, head, payload, self.app_token)

    def comment(self, repo: str, pr: int, payload: Path) -> None:
        github.post_file(f"repos/{repo}/issues/{pr}/comments", payload, self.app_token)

    def review(self, repo: str, pr: int, payload: Path) -> None:
        github.post_file(f"repos/{repo}/pulls/{pr}/reviews", payload, self.app_token)

    def dispatch_gate(self, repo: str, pr: int, head: str) -> None:
        base = github.pull_base_ref(repo, pr, self.app_token)
        if self.consumer.is_gated(base):
            github.dispatch_gate(repo, pr, head, self.job_token, base)

    def gate(self, repo: str, pr: int, head: str) -> None:
        github.post_gate(repo, pr, head, self.app_token, self.policy)

    def minimize_superseded(self, repo: str, pr: int, head: str, bot_login: str) -> list[str]:
        if github.pull_head_sha(repo, pr, self.app_token) != head:
            return []  # a stale run: a newer head owns the pull request's verdict now
        held = cli._threaded_findings(
            [{**thread, "resolved": False, "edited": False} for thread in github.review_threads(repo, pr)], bot_login
        )
        return github.minimize_reviews(
            minimize.superseded(github.reviews(repo, pr), bot_login, head, held), self.app_token
        )

    def check_run(self, repo: str, payload: Path) -> None:
        if not self.checks_token:
            raise github.GitHubError("no checks token: the App installation was not issued checks: write")
        github.post_check_run(
            repo, check_run.requests(json.loads(payload.read_text(encoding="utf-8"))), self.checks_token
        )

    def update_dashboard(self, repo: str, pr: int, head: str, bot_login: str, record: Mapping[str, Any]) -> None:
        if github.pull_head_sha(repo, pr, self.app_token) != head:
            return  # a stale run: a newer head owns the dashboard now
        body = dashboard.render(
            record, dashboard.thread_urls(github.review_threads(repo, pr), bot_login, record["cycle"])
        )
        found = dashboard.existing(github.issue_comments(repo, pr), bot_login)
        if found is None:
            github.post_issue_comment(repo, pr, body, self.app_token)
        elif found.get("body") != body:
            github.edit_issue_comment(repo, int(found["id"]), body, self.app_token)

    def classifier_issue(self, repo: str, bot_login: str, note: str, where: str) -> None:
        if not self.issues_token:
            if note:
                raise github.GitHubError("no issues token: the App installation was not issued issues: write")
            return
        github.sync_classifier_issue(repo, bot_login, note, where, self.issues_token)


class Environment(Protocol):
    layout: Layout
    policy: Path
    pr: str
    repo: str
    scan_roots: tuple[Path, ...]
    scan_secrets: tuple[str, ...]
    redacted_secrets: tuple[str, ...]
    scan_excludes: tuple[Path, ...]
    loopback_http: bool

    def plan(self) -> int: ...

    def sink(self) -> Sink: ...

    def session(self) -> AbstractContextManager[None]: ...

    def isolation(self) -> int: ...


@dataclass(frozen=True)
class CiEnvironment:
    layout: Layout
    policy: Path
    pr: str
    repo: str
    scan_roots: tuple[Path, ...]
    app_token: str
    job_token: str
    checks_token: str = ""
    issues_token: str = ""
    scan_secrets: tuple[str, ...] = SCAN_SECRETS
    redacted_secrets: tuple[str, ...] = REDACTED_SECRETS
    scan_excludes: tuple[Path, ...] = ()
    loopback_http: bool = False

    @classmethod
    def from_environ(cls, environ: Mapping[str, str], policy: Path) -> CiEnvironment:
        temp = Path(environ["RUNNER_TEMP"])
        workspace = Path(environ.get("GITHUB_WORKSPACE") or temp)
        scratch = environ.get("TMPDIR") or "/tmp"
        roots = (
            Path(environ.get("HOME", "/")),
            temp,
            workspace / "trusted",
            workspace / "workspace",
            Path("/tmp"),
            Path("/var/tmp"),
            Path("/dev/shm"),
            Path(scratch),
        )
        return cls(
            layout=Layout.ci(temp, workspace / "workspace"),
            policy=policy,
            pr=environ.get("PR_NUMBER", ""),
            repo=environ.get("GITHUB_REPOSITORY", ""),
            scan_roots=roots,
            app_token=environ.get("GH_TOKEN", ""),
            job_token=environ.get("JOB_TOKEN", ""),
            checks_token=environ.get("CHECKS_TOKEN", ""),
            issues_token=environ.get("ISSUES_TOKEN", ""),
        )

    def plan(self) -> int:
        return cli.command_plan(argparse.Namespace(policy=str(self.policy), pr=self.pr, out=str(self.layout.plan)))

    def sink(self) -> Sink:
        missing = [name for name, value in (("GH_TOKEN", self.app_token), ("JOB_TOKEN", self.job_token)) if not value]
        if missing:
            raise CredentialError(f"the App is configured but {', '.join(missing)} is empty")
        try:
            consumer = load_policy(self.policy).consumer
        except (OSError, PolicyError) as exc:
            raise CredentialError(f"the review policy cannot be read: {exc}") from exc
        return GitHubSink(self.app_token, self.job_token, consumer, self.policy, self.checks_token, self.issues_token)

    def session(self) -> AbstractContextManager[None]:
        return nullcontext()

    def isolation(self) -> int:
        return isolation.main()


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _scan(env: Environment) -> int:
    return cli.command_scan_disk(
        argparse.Namespace(
            root=[str(root) for root in env.scan_roots],
            env=list(env.scan_secrets),
            exclude=[str(path) for path in env.scan_excludes],
        )
    )


def plan_only(env: Environment, args: argparse.Namespace) -> int:
    return env.plan()


def prepare(env: Environment, args: argparse.Namespace) -> int:
    layout = env.layout
    code = env.plan()
    if code != 0 or _read(layout.plan_file)["decision"] != cli.REVIEW:
        return code
    try:
        cli.command_select(
            argparse.Namespace(
                plan=str(layout.plan_file),
                attempts_dir=str(layout.attempts),
                slot=1,
                classification=str(layout.classification),
                workspace=None,
                classify_only=True,
            )
        )
    except (Exception, SystemExit) as exc:
        cli._summary(f"review-verdict: classification failed: {type(exc).__name__}: {exc}")
    return 0


def _reported_version(binary: Path) -> str | None:
    result = subprocess.run(
        [str(binary), "--version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=VERSION_TIMEOUT_SECONDS,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _record_providers(plan_file: Path, plan: Mapping[str, Any], config_text: str) -> None:
    config = yaml.safe_load(config_text)
    config = config if isinstance(config, Mapping) else {}
    options = {str(item["name"]): providers.candidates(str(item["model"]), config) for item in plan["chain"]}
    pools: dict[str, str] = {}
    for item in plan["chain"]:
        first = options[str(item["name"])][:1]
        if first:
            pools.setdefault(str(item["pool"]), providers.provider_of(first[0]))
    cli._write_json(
        plan_file,
        {
            **plan,
            "candidates": {name: values for name, values in options.items() if values},
            "pool_providers": pools,
            "routed": list(providers.routed(config)),
        },
    )


def _record_capacity(
    env: Environment, binary: Path, reader: Callable[[Path, str], Mapping[str, int]] = capacity.read_catalog
) -> None:
    plan_file = env.layout.plan_file
    try:
        plan = _read(plan_file)
        config_text = Path(plan["omp_config"]).read_text(encoding="utf-8")
        _record_providers(plan_file, plan, config_text)
        plan = _read(plan_file)
        listing = reader(binary, config_text)
        held = capacity.measure(plan, config_text, lambda: listing)
        windows = capacity.model_windows(yaml.safe_load(config_text), listing)
    except (OSError, ValueError, KeyError, TypeError, capacity.CatalogError, yaml.YAMLError) as exc:
        print(f"review-verdict: reviewer capacity is unknown ({exc}); no reviewer is selected for a sized change")
        with contextlib.suppress(OSError, ValueError):
            cli._write_json(plan_file, {**_read(plan_file), capacity.ERROR_KEY: str(exc)})
        return
    unlisted = sorted(str(item["name"]) for item in plan["chain"] if str(item["name"]) not in held)
    cli._write_json(
        plan_file,
        {
            **{k: v for k, v in plan.items() if k != capacity.ERROR_KEY},
            capacity.CAPACITY_KEY: held,
            "model_windows": windows,
        },
    )
    cli._summary(f"reviewer capacity: {json.dumps(held, sort_keys=True)}")
    if unlisted:
        cli._summary(f"reviewer capacity is unknown for: {', '.join(unlisted)}; {capacity.UNLISTED_CAUSE}")


def harness(env: Environment, args: argparse.Namespace) -> int:
    try:
        binary = omp_pin.install(omp_pin.pin_from_text(env.policy.read_text(encoding="utf-8")))
        version = _reported_version(binary)
    except (OSError, omp_pin.PinError, subprocess.SubprocessError) as exc:
        print(f"review-verdict: error: {exc}", file=sys.stderr)
        version = None
    if version is None:
        print("::error::the pinned omp build could not be installed; no reviewer will run")
        cli._output({"state": cli.OMP_INSTALL_FAILED})
        return 0
    cli._summary(version)
    target = os.environ.get("GITHUB_ENV")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"{omp_pin.BINARY_ENV}={binary}\n")
    cli._output({"state": cli.OMP_INSTALLED})
    _record_capacity(env, binary)
    return 0


def scan(env: Environment, args: argparse.Namespace) -> int:
    return _scan(env)


def isolate(env: Environment, args: argparse.Namespace) -> int:
    return env.isolation()


def attempts(env: Environment, args: argparse.Namespace) -> int:
    layout = env.layout
    with env.session():
        return cli.command_attempts(
            argparse.Namespace(
                plan=str(layout.plan_file),
                attempts_dir=str(layout.attempts),
                classification=str(layout.classification),
                workspace=str(layout.workspace),
                home_root=str(layout.home_root),
                allow_loopback_http=env.loopback_http,
            )
        )


def health(env: Environment, args: argparse.Namespace) -> int:
    try:
        config = yaml.safe_load(Path(load_policy(env.policy).consumer.omp_config).read_text(encoding="utf-8"))
        routed = providers.routed(config if isinstance(config, Mapping) else {})
    except (OSError, PolicyError, yaml.YAMLError) as exc:
        print(f"::error::review gateway health: the trusted model configuration cannot be read: {exc}")
        return 1
    try:
        served = providers.probe(
            os.environ.get("REVIEW_GATEWAY_URL", ""),
            os.environ.get("OMP_GATEWAY_TOKEN", ""),
            proxy=commands.active_gateway_proxy(),
            allow_loopback_http=env.loopback_http,
        )
    except providers.ProbeError as exc:
        print(f"::error::review gateway health: {exc}")
        cli._summary(f"review gateway health: {exc}")
        return 1
    missing = [provider for provider in routed if provider not in served.providers]
    cli._summary(f"review gateway serves {', '.join(sorted(served.providers)) or 'no provider'}")
    if missing:
        print(f"::error::review gateway health: not served: {', '.join(missing)}")
        cli._summary(f"review gateway health: degraded, not served: {', '.join(missing)}")
        return 1
    cli._summary("review gateway health: every configured provider is served")
    return 0


def recover(env: Environment, args: argparse.Namespace) -> int:
    layout = env.layout
    return cli.command_recover(
        argparse.Namespace(
            plan=str(layout.plan_file), attempts_dir=str(layout.attempts), workspace=str(layout.workspace)
        )
    )


def finalize(env: Environment, args: argparse.Namespace) -> int:
    layout = env.layout
    cli.command_count_attempts(argparse.Namespace(attempts_dir=str(layout.attempts)))
    code = cli.command_finalize(
        argparse.Namespace(
            plan=str(layout.plan_file),
            attempts_dir=str(layout.attempts),
            out_dir=str(layout.final),
            classification=str(layout.classification),
            workspace=str(layout.workspace),
            omp_install=os.environ.get("OMP_INSTALL_STATE") or cli.OMP_INSTALLED,
            env=list(env.redacted_secrets),
            now=None,
        )
    )
    if code != 0:
        return code
    owned = [layout.attempts, layout.final]
    code = cli.command_redact_check(
        argparse.Namespace(
            path=[str(path) for path in owned],
            env=list(env.redacted_secrets),
            summary_file=[str(path / cli.SUMMARY_FILE) for path in owned],
        )
    )
    if code == 0 and os.environ.get("THESEUS_SERIALIZE_GATE_BY_HEAD") == "true":
        return _stage_publication(env)
    return code


def _publication_path(env: Environment) -> Path:
    return env.layout.plan.parent / PUBLICATION_FILE


def _stage_publication(env: Environment) -> int:
    plan = _read(env.layout.plan_file)
    if plan["base_sha"] != os.environ.get("THESEUS_PLAN_POLICY_COMMIT"):
        print(
            "review-verdict: the planned base differs from the policy checkout; no verdict is staged", file=sys.stderr
        )
        return 1
    protocol_plan = plan.get("protocol") or {}
    narrowed = {key: plan[key] for key in PUBLICATION_PLAN if key in plan}
    narrowed["protocol"] = {key: protocol_plan[key] for key in ("cycle", "round", "seen") if key in protocol_plan}
    if plan.get("classifier_issue"):
        classification = cli._read_classification(env.layout.classification)
        if classification is not None:
            narrowed["publication_classifier_note"] = (
                cli.classification_note(classification) if classification.degraded else ""
            )
    files = {name: _read(path) for name in PUBLICATION_FILES if (path := env.layout.final / name).is_file()}
    path = _publication_path(env)
    cli.write_private(path, json.dumps({"plan": narrowed, "files": files}))
    code = cli.command_redact_check(argparse.Namespace(path=[str(path)], env=list(env.redacted_secrets)))
    if code == 0:
        cli._output({"publication_sha": hashlib.sha256(path.read_bytes()).hexdigest()})
    return code


def _restore_publication(env: Environment) -> dict[str, Any]:
    raw = _publication_path(env).read_bytes()
    if hashlib.sha256(raw).hexdigest() != os.environ["THESEUS_PUBLICATION_SHA"]:
        raise ValueError("the finalized publication artifact digest differs")
    packet = json.loads(raw)
    plan, files = packet["plan"], packet["files"]
    if (
        plan["repo"] != env.repo
        or str(plan["pr"]) != env.pr
        or plan["head_sha"] != os.environ["THESEUS_PUBLICATION_HEAD"]
        or plan["base_sha"] != os.environ["THESEUS_PUBLICATION_BASE"]
        or plan["base_ref"] != os.environ["REVIEW_TRUSTED_BASE"]
    ):
        raise ValueError("the finalized publication does not match the locked pull request head and policy")
    if "status.json" not in files or not set(files) <= set(PUBLICATION_FILES):
        raise ValueError("the finalized publication has unexpected payloads")
    for name, payload in files.items():
        path = env.layout.final / name
        path.parent.mkdir(parents=True, exist_ok=True)
        cli.write_private(path, json.dumps(payload))
    env.layout.plan.mkdir(parents=True, exist_ok=True)
    cli.write_private(env.layout.plan_file, json.dumps(plan))
    return plan


def _repeats_notice(env: Environment, plan: Mapping[str, Any], payload: Path) -> bool:
    body = str(json.loads(payload.read_text(encoding="utf-8")).get("body") or "")
    if unavailable.MARKER_OPEN not in body:
        return False
    try:
        posts = unavailable.posts_of(
            github.issue_comments(env.repo, int(plan["pr"])), github.reviews(env.repo, int(plan["pr"]))
        )
    except (github.GitHubError, ValueError, TypeError):
        return False
    return unavailable.repeats(posts, plan["head_sha"], body, plan["bot_login"])


def _post(env: Environment, sink: Sink, plan: Mapping[str, Any], *, serialized: bool = False) -> None:
    final = env.layout.final
    pr, head = int(plan["pr"]), plan["head_sha"]
    status = final / "status.json"
    blocking = serialized and _read(status)["state"] != "success"
    if blocking:
        # A later gate run must see an interrupted blocking publication as non-passing.
        sink.status(env.repo, head, status)
    for name, send in (("comment.json", sink.comment), ("review.json", sink.review)):
        if not (final / name).is_file():
            continue
        if _repeats_notice(env, plan, final / name):
            cli._summary(f"review-verdict: head {head} already has this not-reviewed notice; it is not posted again")
            continue
        send(env.repo, pr, final / name)
    if not blocking:
        sink.status(env.repo, head, status)


def _post_gate(env: Environment, sink: Sink, plan: Mapping[str, Any]) -> None:
    try:
        sink.gate(env.repo, int(plan["pr"]), plan["head_sha"])
    except github.GitHubError as exc:
        print(f"::warning::review-gate was not posted from this run: {exc}", file=sys.stderr)
        cli._output({"gate_failed": "true"})


def _bounded(call: Callable[[], _T]) -> _T:
    """Run ``call`` for at most MINIMIZE_STEP_SECONDS; a stalled request is abandoned, never waited for."""
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(call())
        except BaseException as exc:  # noqa: BLE001 - handed to the caller below
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(MINIMIZE_STEP_SECONDS)
    if worker.is_alive():
        raise TimeoutError(f"no answer within {MINIMIZE_STEP_SECONDS} seconds")
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    return outcome[0]


def _minimize_superseded(env: Environment, sink: Sink, plan: Mapping[str, Any]) -> None:
    """Collapse earlier verdict reviews once a record-bearing review has been posted; cosmetic, so it fails open.

    Runs after the status and the gate are posted and reads nothing back into them: whatever happens here, the
    verdict, the statuses and the gate result are already final.
    """
    review = env.layout.final / "review.json"
    try:
        if not review.is_file() or not load_policy(env.policy).minimize_superseded:
            return
        if not minimize.carries_record(_read(review).get("body")):
            return
        failures = _bounded(
            lambda: sink.minimize_superseded(env.repo, int(plan["pr"]), plan["head_sha"], plan["bot_login"])
        )
    except Exception as exc:  # noqa: BLE001 - presentation only: nothing here may change the review outcome
        print(f"::warning::superseded reviews were not minimised: {exc}", file=sys.stderr)
        return
    for failure in failures:
        print(f"::warning::a superseded review was not minimised: {failure}", file=sys.stderr)


def _mirror_check_run(env: Environment, sink: Sink) -> None:
    """Publish threadless findings as check-run annotations; cosmetic, so it fails open and logs once.

    Runs after the verdict, the status and the gate are posted and reads nothing back into them.
    """
    mirror = env.layout.final / check_run.FILE
    if not mirror.is_file():
        return
    try:
        _bounded(lambda: sink.check_run(env.repo, mirror))
    except Exception as exc:  # noqa: BLE001 - presentation only: nothing here may change the review outcome
        print(f"::warning::findings were not mirrored to a check run: {exc}", file=sys.stderr)


def _update_dashboard(env: Environment, sink: Sink, plan: Mapping[str, Any]) -> None:
    """Create or edit the sticky dashboard comment after a record-bearing review; cosmetic, so it fails open.

    Runs after the status and the gate are posted and reads nothing back into them, like the minimise step.
    """
    review = env.layout.final / "review.json"
    try:
        if not review.is_file() or not load_policy(env.policy).dashboard_comment:
            return
        record = protocol.decode_marker(str(_read(review).get("body") or ""))
        if record is None:
            return
        _bounded(lambda: sink.update_dashboard(env.repo, int(plan["pr"]), plan["head_sha"], plan["bot_login"], record))
    except Exception as exc:  # noqa: BLE001 - presentation only: nothing here may change the review outcome
        print(f"::warning::the dashboard comment was not updated: {exc}", file=sys.stderr)


def _credentialed_sink(env: Environment) -> Sink | None:
    try:
        return env.sink()
    except CredentialError as exc:
        print(f"review-verdict: error: {exc}", file=sys.stderr)
        return None


def publish(env: Environment, args: argparse.Namespace) -> int:
    serialized = os.environ.get("THESEUS_SERIALIZE_GATE_BY_HEAD") == "true"
    try:
        if serialized:
            gate.check_serialized_caller(env.repo, "review.yml", allow_non_cancelling=True)
        plan = _restore_publication(env) if serialized else _read(env.layout.plan_file)
    except (OSError, KeyError, ValueError, TypeError, gate.CheckError) as exc:
        print(f"review-verdict: could not read the finalized publication: {exc}", file=sys.stderr)
        return 1
    final = env.layout.final
    has_state = (final / STATE_FILE).is_file()
    sink = _credentialed_sink(env)
    if sink is None:
        return 1
    code, skip = cli.guard_decision(plan)
    if code == 0:
        cli._output({"skip": "true" if skip else "false"})
    if code != 0 or skip:
        return code
    held = derived.record_of(plan) if plan.get("decision") in (cli.REVIEW, cli.CARRY, cli.REPOST) else None
    refusal = None
    if held is not None and "proof" in held:
        with github.read_as(os.environ.get("JOB_TOKEN")):
            refusal = validated.revalidate(
                held,
                load_policy(env.policy).evidence.validated_additions,
                env.repo,
                int(plan["pr"]),
                plan["head_sha"],
                plan["base_ref"],
            )
    try:
        if serialized:
            pull = github.get_json(f"repos/{env.repo}/pulls/{plan['pr']}")
            if not gate.owns_snapshot(pull, plan["head_sha"], plan["base_ref"], plan["base_sha"]):
                raise github.GitHubError("the live pull request does not match the finalized head and policy")
            # Invalidate an older pass under the same lock before any verdict write.
            gate.post_pending(os.environ["GH_TOKEN"], env.repo, plan["head_sha"])
        if refusal is not None:
            cli._summary(f"review-verdict: validated additions proof refused: {refusal}; no verdict is posted")
            cli._output({"skip": "true"})
            return 1
        _post(env, sink, plan, serialized=serialized)
    except (github.GitHubError, gate.CheckError, KeyError, ValueError, TypeError) as exc:
        print(f"review-verdict: error: {exc}", file=sys.stderr)
        return 1
    if not serialized:
        _post_gate(env, sink, plan)
    if has_state:
        cli._output({"state_recorded": "true"})
    _minimize_superseded(env, sink, plan)
    _mirror_check_run(env, sink)
    _update_dashboard(env, sink, plan)
    _classifier_issue(env, sink, plan)
    return 0


def _classifier_issue(env: Environment, sink: Sink, plan: Mapping[str, Any]) -> None:
    if "publication_classifier_note" in plan:
        note = plan["publication_classifier_note"]
    else:
        if not plan.get("classifier_issue"):
            return
        classification = cli._read_classification(env.layout.classification)
        if classification is None:
            return
        note = cli.classification_note(classification) if classification.degraded else ""
    where = f"#{plan['pr']} at {plan['head_sha'][:12]}"
    try:
        _bounded(lambda: sink.classifier_issue(env.repo, plan["bot_login"], note, where))
    except Exception as exc:  # noqa: BLE001 - notice only: nothing here may change the review outcome
        print(f"::warning::the classifier issue was not updated: {exc}", file=sys.stderr)


def dispatch(env: Environment, args: argparse.Namespace) -> int:
    plan = _read(env.layout.plan_file)
    sink = _credentialed_sink(env)
    if sink is None:
        return 1
    try:
        sink.dispatch_gate(env.repo, int(plan["pr"]), plan["head_sha"])
    except github.GitHubError as exc:
        print(f"review-verdict: error: {exc}", file=sys.stderr)
        return 1
    return 0


def sweep(env: Environment, args: argparse.Namespace) -> int:
    return cli.command_sweep(argparse.Namespace(policy=str(env.policy)))


Phase = Callable[[Environment, argparse.Namespace], int]
PHASES: dict[str, Phase] = {
    "plan": plan_only,
    "prepare": prepare,
    "harness": harness,
    "scan": scan,
    "isolation": isolate,
    "attempts": attempts,
    "recover": recover,
    "health": health,
    "finalize": finalize,
    "publish": publish,
    "dispatch": dispatch,
    "sweep": sweep,
}


def command_drive(args: argparse.Namespace) -> int:
    if args.environment == LOCAL:
        from . import local

        env: Environment = local.LocalEnvironment.from_environ(os.environ, Path(args.policy))
    else:
        env = CiEnvironment.from_environ(os.environ, Path(args.policy))
    return int(args.phase_handler(env, args))


def register(commands: Any) -> None:
    drive = commands.add_parser("drive")
    drive.add_argument("--policy", required=True)
    drive.add_argument("--environment", choices=(CI, LOCAL), default=CI)
    drive.set_defaults(handler=command_drive)
    phases = drive.add_subparsers(dest="phase", required=True)
    for name, handler in PHASES.items():
        phase = phases.add_parser(name)
        phase.set_defaults(phase_handler=handler)
