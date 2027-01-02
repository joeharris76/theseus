from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import cli, github, status_text, sweep
from theseus_reviewer.retry import State

from .test_cli_plan import (
    COMMENT_EVENT,
    HEAD,
    SOUNDNESS,
    FakeGitHub,
    _decisive_state,
    _due_state,
    _plan,
    _pull,
    _stateless_fake,
    _surfaced_sweep,
    _sweep,
    _verdict_run,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.usefixtures("consumer_cwd")]

MANIFEST = ".github/soundness-paths.txt"
FORK_REPO = {"sha": HEAD, "repo": {"full_name": "someone/fork"}}


def _retry_event(reason: str | None = sweep.STATELESS_RETRY_REASON) -> dict[str, Any]:
    return {"inputs": {"pr": "7", "head": HEAD, **({"reason": reason} if reason else {})}}


def _moved_base(state: State | None = None, **pull: Any) -> FakeGitHub:
    fake = FakeGitHub(_pull(**pull), SOUNDNESS, state)
    fake.live_base = "c" * 40
    fake.base_files[MANIFEST] = b"changed on the base branch\n"
    return fake


def _held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake: FakeGitHub, **event: Any
) -> tuple[bool, str, dict[str, Any]]:
    code, values, plan = _plan(monkeypatch, tmp_path, fake, **event)
    assert code == 0 and values["decision"] == "hold" and values["post"] == "true", plan["decision_reason"]
    out = tmp_path / "final"
    argv = ["finalize", "--plan", str(tmp_path / "plan" / "plan.json"), "--attempts-dir", str(tmp_path)]
    assert cli.main([*argv, "--out-dir", str(out)]) == 0
    assert not (out / "state").exists() and not (out / "attempt").exists()
    status = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "pending"
    return plan.get("fail_for_retry", False), status["description"], plan


def _swept(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *runs: dict[str, Any]) -> FakeGitHub:
    fake = FakeGitHub(_pull(), SOUNDNESS)
    fake.runs = list(runs)
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    return fake


def _held_run(fails: bool, **over: Any) -> dict[str, Any]:
    conclusion = "failure" if fails else "success"
    return _verdict_run(7, **{"event": "pull_request_target", "conclusion": conclusion, **over})


def test_a_queued_review_held_by_a_policy_change_is_replaced_by_the_next_sweep(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fails, description, _ = _held(monkeypatch, tmp_path, _moved_base())
    assert description == status_text.POLICY_RETRY_COMING
    fake = _swept(monkeypatch, tmp_path, _held_run(fails))
    assert fake.dispatched == [7] and fake.heads == [HEAD] and fake.reasons == [sweep.STATELESS_RETRY_REASON]


def test_a_replacement_held_again_asks_for_a_manual_review_and_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fails, description, _ = _held(
        monkeypatch, tmp_path, _moved_base(), event_name="workflow_dispatch", event=_retry_event()
    )
    assert fails and description == status_text.POLICY_RETRY_MANUAL
    runs = (
        _held_run(True, age=timedelta(hours=2)),
        _held_run(fails, event="workflow_dispatch", age=timedelta(hours=1)),
    )
    fake = _stateless_fake(*runs)
    fake.failed = {runs[1]["id"]: ["Stop for a policy change"]}
    assert _surfaced_sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == []
    (entry,) = fake.posted
    assert entry[1]["description"] == status_text.sweep_failure(["Stop for a policy change"])


@pytest.mark.parametrize(
    "state",
    [_due_state(), _decisive_state("success")],
    ids=["all-absent", "decided"],
)
def test_a_head_with_saved_state_is_held_as_a_finished_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: State
) -> None:
    fails, description, _ = _held(
        monkeypatch, tmp_path, _moved_base(state), event_name="workflow_dispatch", event=_retry_event(None)
    )
    assert not fails and description == status_text.POLICY_RETRY_MANUAL


@pytest.mark.parametrize(
    ("event_name", "event"),
    [("issue_comment", COMMENT_EVENT), ("workflow_dispatch", {"inputs": {"pr": "7"}})],
    ids=["comment", "dispatch-without-head"],
)
def test_a_run_the_sweep_cannot_tie_to_the_head_promises_no_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event_name: str, event: dict[str, Any]
) -> None:
    fails, description, _ = _held(monkeypatch, tmp_path, _moved_base(), event_name=event_name, event=event)
    assert not fails and description == status_text.POLICY_RETRY_MANUAL


def test_a_head_with_a_decisive_status_but_no_state_promises_no_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _moved_base()
    monkeypatch.setattr(cli, "_has_decisive_status", lambda *args: True)
    fails, description, _ = _held(monkeypatch, tmp_path, fake)
    assert not fails and description == status_text.POLICY_RETRY_MANUAL


def test_unreadable_state_promises_no_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = _moved_base()
    fake.state_error = github.GitHubError("down")
    fails, description, _ = _held(monkeypatch, tmp_path, fake)
    assert not fails and description == status_text.POLICY_RETRY_MANUAL


def test_a_fork_hold_promises_no_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fails, description, _ = _held(monkeypatch, tmp_path, _moved_base(head=FORK_REPO))
    assert not fails and description == status_text.FORK


def test_an_unconfirmed_policy_change_is_held_as_before(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = _moved_base()

    def unreadable(repo: str, ref: str, path: str) -> bytes:
        raise github.GitHubError("down")

    fake._file_at = unreadable
    fails, description, plan = _held(monkeypatch, tmp_path, fake)
    assert not fails and description == status_text.not_reviewed_reason(plan["decision_reason"])


@pytest.mark.parametrize("held", [True, False], ids=["policy-hold", "crash"])
@pytest.mark.parametrize("edited_after", [timedelta(seconds=1), timedelta(minutes=50)], ids=["while-queued", "later"])
def test_a_title_edit_does_not_hide_a_run_that_reviewed_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: bool, edited_after: timedelta
) -> None:
    failed = _held_run(_held(monkeypatch, tmp_path, _moved_base())[0] if held else True, age=timedelta(hours=1))
    edit = _verdict_run(7, event="pull_request_target")
    edit["created_at"] = (datetime.fromisoformat(failed["created_at"]) + edited_after).isoformat()
    fake = _stateless_fake(edit, failed)
    fake.reviewer_ran = {edit["id"]: False}
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == [7]


def test_a_successful_review_still_settles_the_head(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    reviewed = _verdict_run(7, age=timedelta(minutes=10))
    edit = _verdict_run(7, event="pull_request_target", age=timedelta(minutes=5))
    fake = _stateless_fake(edit, reviewed, _held_run(True, age=timedelta(hours=1)))
    fake.reviewer_ran = {edit["id"]: False, reviewed["id"]: True}
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == []


def test_an_unreadable_job_listing_dispatches_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _stateless_fake(_verdict_run(7, age=timedelta(minutes=5)), _held_run(True, age=timedelta(hours=1)))
    fake.jobs_error = github.GitHubError("down")
    assert _sweep(monkeypatch, tmp_path, fake) == 0
    assert fake.dispatched == []
    assert "could not be read: down" in capsys.readouterr().out


@pytest.mark.parametrize("narrow_listing_works", [True, False], ids=["recent-runs-listed", "no-runs-listed"])
def test_a_sweep_that_cannot_list_the_runs_tells_a_held_head_to_rerun(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, narrow_listing_works: bool
) -> None:
    fake = FakeGitHub(_pull(), SOUNDNESS)
    fake.runs = [_held_run(True)]
    fake.runs_error = github.GitHubError("gh api failed: Bad Gateway")
    fake.runs_error_wide_only = narrow_listing_works
    fake.derive_verdict_statuses = False
    fake.statuses = [
        {
            "context": "review-verdict",
            "state": "pending",
            "description": status_text.POLICY_RETRY_COMING + " [run 9]",
            "target_url": "u",
            "creator": {"login": "benchbox-review[bot]", "type": "Bot"},
        }
    ]
    assert _sweep(monkeypatch, tmp_path, fake) == 1
    assert fake.dispatched == []
    ((_, posted),) = fake.posted
    assert posted["description"] == status_text.POLICY_RETRY_MANUAL + " [run 9]"
    assert posted["head_sha"] == HEAD and posted["target_url"] == "u"
