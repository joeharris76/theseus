from __future__ import annotations

import argparse
import copy
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import cli, derived, github, local, protocol, report, status_text, validated
from theseus_reviewer._vendor import yaml
from theseus_reviewer.classifier import ChangedFile
from theseus_reviewer.classify import Classification
from theseus_reviewer.matchers import load_matchers
from theseus_reviewer.policy import Policy, PolicyError, parse_policy
from theseus_reviewer.render import VALIDATED_FILES_HEADER

from .conftest import POLICY_PATH
from .test_attempts import _v
from .test_rounds import _final, _protocol_plan, _record

pytestmark = [pytest.mark.unit, pytest.mark.fast]

INVENTORY = "results-data/corpus-inventory.json"
COMPLIANCE = "results-data/compliance-classes.json"
LEDGER = "publication/ledger-seed.json"
REVIEWED = [INVENTORY, COMPLIANCE, LEDGER]
BUNDLE_A = "results-data/bundles/a.manifest.json"
BUNDLE_B = "results-data/bundles/b.manifest.json"
WORKFLOW = ".github/workflows/verify-seed-intake.yml"
OLD = ("100644", "1" * 40)
NEW = ("100644", "2" * 40)
HEAD = "a" * 40
BASE = "b" * 40
MERGE_BASE = "c" * 40
REPO = "owner/repo"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a validated-additions test reached the GitHub API")

    monkeypatch.setattr(cli.github, "_run_api", refuse)
    monkeypatch.setattr(cli.github, "issue_comments", lambda *_args: [])
    monkeypatch.setattr(cli.github, "review_threads", lambda *_args: [])


def _entry(**over: Any) -> dict[str, Any]:
    return {
        "name": "seed-corpus",
        "added": ["results-data/bundles/*.json"],
        "reviewed": list(REVIEWED),
        "verifier": {"workflow": WORKFLOW, "artifact": "verified-seed-{head}", "receipt": "seed-receipt.json"},
        **over,
    }


def _raw(*entries: Any, derived_paths: list[Any] | None = None) -> dict[str, Any]:
    raw = copy.deepcopy(yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8")))
    raw["evidence"]["validated_additions"] = list(entries)
    if derived_paths is not None:
        raw["evidence"]["derived_paths"] = derived_paths
    return raw


def _policy(*entries: Any) -> Policy:
    return parse_policy(_raw(*(entries or (_entry(),))))


def test_a_policy_parses_a_validated_entry() -> None:
    (entry,) = _policy().evidence.validated_additions
    assert entry.name == "seed-corpus"
    assert entry.added == ("results-data/bundles/*.json",)
    assert entry.reviewed == tuple(REVIEWED)
    assert entry.verifier.artifact_name(HEAD) == f"verified-seed-{HEAD}"
    assert parse_policy(_raw()).evidence.validated_additions == ()


def test_the_digest_follows_every_field_and_is_not_a_derived_digest() -> None:
    (base,) = _policy().evidence.validated_additions
    (other,) = _policy(_entry(reviewed=[INVENTORY, LEDGER])).evidence.validated_additions
    (workflow,) = _policy(
        _entry(verifier={**_entry()["verifier"], "workflow": ".github/workflows/other.yml"})
    ).evidence.validated_additions
    (reordered,) = _policy(_entry(reviewed=list(reversed(REVIEWED)))).evidence.validated_additions
    assert len({base.digest(), other.digest(), workflow.digest()}) == 3
    assert base.digest() == reordered.digest()


@pytest.mark.parametrize("field", ["name", "added", "reviewed", "verifier"])
def test_an_entry_requires_every_field(field: str) -> None:
    entry = _entry()
    entry.pop(field)
    with pytest.raises(PolicyError, match=f"missing '{field}'"):
        _policy(entry)


def test_an_entry_refuses_unknown_keys() -> None:
    with pytest.raises(PolicyError, match="unknown key 'summary'"):
        _policy(_entry(summary="x.md"))


@pytest.mark.parametrize(
    "added",
    [
        ["results-data/**/*.json"],
        ["results-data/bundles/*.py"],
        ["results-data/bundles/*"],
        [".github/data/*.json"],
        ["/results-data/*.json"],
        ["results-data/../x/*.json"],
        ["results-data/[!a]*.json"],
        [],
        ["a/*.json", "a/*.json"],
    ],
)
def test_added_globs_must_be_safe_json_globs(added: list[str]) -> None:
    with pytest.raises(PolicyError):
        _policy(_entry(added=added))


@pytest.mark.parametrize(
    "reviewed",
    [
        [],
        ["results-data/*.json"],
        ["tools/check.py"],
        [".github/workflows/x.json"],
        ["results-data/bundles/a.json"],
        [INVENTORY, INVENTORY],
        [f"r/{n}.json" for n in range(9)],
        ["../x.json"],
    ],
)
def test_reviewed_paths_must_be_exact_non_code_and_not_added_data(reviewed: list[str]) -> None:
    with pytest.raises(PolicyError):
        _policy(_entry(reviewed=reviewed))


@pytest.mark.parametrize(
    "verifier",
    [
        {"workflow": WORKFLOW, "artifact": "verified-seed-{head}"},
        {"workflow": WORKFLOW, "artifact": "verified-seed-{head}", "receipt": "r.json", "event": "push"},
        {"workflow": "scripts/verify.yml", "artifact": "a-{head}", "receipt": "r.json"},
        {"workflow": WORKFLOW, "artifact": "no-placeholder", "receipt": "r.json"},
        {"workflow": WORKFLOW, "artifact": "{head}-{head}", "receipt": "r.json"},
        {"workflow": WORKFLOW, "artifact": "a/{head}", "receipt": "r.json"},
        {"workflow": WORKFLOW, "artifact": "a-{head}", "receipt": "../r.json"},
        {"workflow": WORKFLOW, "artifact": "a-{head}", "receipt": "r.txt"},
        "workflow",
    ],
)
def test_the_verifier_is_exact(verifier: Any) -> None:
    with pytest.raises(PolicyError):
        _policy(_entry(verifier=verifier))


def test_names_are_unique_across_both_kinds() -> None:
    with pytest.raises(PolicyError, match="unique"):
        _policy(_entry(), _entry())
    derived_entry = {
        "name": "seed-corpus",
        "files": ["data/x.json"],
        "summary": "data/SUMMARY.md",
        "attested_by": "A check",
    }
    with pytest.raises(PolicyError, match="unique"):
        parse_policy(_raw(_entry(), derived_paths=[derived_entry]))


def _diff(path: str, *, added: bool = False) -> str:
    header = f"diff --git a/{path} b/{path}\n"
    if added:
        return f'{header}new file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,2 @@\n+{{"data": 1}}\n+{{"data": 2}}\n'
    return f"{header}--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,2 @@\n old {path}\n+new metadata for {path}\n"


class Scenario:
    def __init__(self) -> None:
        self.files = [ChangedFile(path, None, 1, 0, status="modified") for path in REVIEWED]
        self.files += [ChangedFile(path, None, 2, 0, status="added") for path in (BUNDLE_A, BUNDLE_B)]
        self.states: list[protocol.FileState] | None = [
            protocol.file_state(item.path, None, None if item.status == "added" else OLD, NEW) for item in self.files
        ]
        self.diff = "".join(_diff(item.path, added=item.status == "added") for item in self.files)

    def add(self, item: ChangedFile, old: tuple[str, str] | None = OLD) -> None:
        assert self.states is not None
        self.files.append(item)
        self.states.append(protocol.file_state(item.path, item.previous_path, old, NEW))
        self.diff += _diff(item.path, added=item.status == "added")

    def drop(self, path: str) -> None:
        assert self.states is not None
        self.files = [item for item in self.files if item.path != path]
        self.states = [state for state in self.states if state.new_path != path]
        self.diff = "".join(_diff(item.path, added=item.status == "added") for item in self.files)


PROOF = {"run": 99, "validator_sha": BASE, "producer_sha": MERGE_BASE}


def _plan(
    scenario: Scenario,
    policy: Policy,
    out_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    prove: Any = lambda entry, paths: dict(PROOF),
    pr: int | None = 7,
    base_sha: str = BASE,
    found: protocol.History | None = None,
    in_scope: set[str] | None = None,
    previous_strikes: int = 0,
    **over: Any,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    matchers = load_matchers(policy.consumer, POLICY_PATH.parents[1])
    plan = cli._base_plan(policy, REPO, pr, "1")
    plan.update({"base_sha": base_sha, "base_ref": "develop", "head_sha": HEAD})
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    inputs = cli.RoundInputs(
        files=scenario.files,
        in_scope={item.path for item in scenario.files} if in_scope is None else in_scope,
        full_diff=scenario.diff,
        states=scenario.states,
        found=found or protocol.History(),
        previous_strikes=previous_strikes,
        pool_blocks={},
        manual=False,
        event_name="pull_request_target",
        base_changed_at=None,
        base_change_unreadable=False,
        prove=prove,
        **over,
    )
    assert cli.plan_decision(plan, policy, out_dir, inputs, matchers) == 0
    return plan


def test_a_proven_change_is_planned_as_validated_with_the_metadata_diffs_in_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch)
    (entry,) = _policy().evidence.validated_additions
    assert plan["decision"] == "review"
    assert plan["evidence_files"] == sorted(REVIEWED)
    assert set(REVIEWED) <= set(plan["evidence_protected_files"])
    held = plan["derived"]
    assert held["kind"] == "validated" and held["entry"] == "seed-corpus" and held["digest"] == entry.digest()
    assert held["paths"] == [BUNDLE_A, BUNDLE_B] and held["required"] == REVIEWED and held["proof"] == PROOF
    diff = (tmp_path / cli.DIFF_FILE).read_text(encoding="utf-8")
    for path in REVIEWED:
        assert f"new metadata for {path}" in diff
    assert BUNDLE_A not in diff and BUNDLE_B not in diff and '"data"' not in diff
    assert derived.record_of(plan) == {"entry": "seed-corpus", "digest": entry.digest(), "paths": [BUNDLE_A, BUNDLE_B]}


def test_bulk_bytes_do_not_use_the_metadata_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = Scenario()
    count = 187_624
    payload = _diff(BUNDLE_A, added=True).split("@@", 1)[0]
    payload += f"@@ -0,0 +1,{count} @@\n" + '+{"omitted_payload_sentinel": true}\n' * count
    scenario.diff = payload + "".join(
        _diff(item.path, added=item.status == "added") for item in scenario.files if item.path != BUNDLE_A
    )
    for path in REVIEWED:
        large_metadata = (
            _diff(path)
            .replace("+1,2", "+1,281")
            .replace(f"+new metadata for {path}\n", (f"+new metadata for {path} " + "x" * 240 + "\n") * 280)
        )
        scenario.diff = scenario.diff.replace(_diff(path), large_metadata)
    plan = _plan(scenario, _policy(), tmp_path, monkeypatch)
    diff = (tmp_path / cli.DIFF_FILE).read_text(encoding="utf-8")
    assert plan["brief_mode"] == "file-list"
    assert cli.INLINE_BRIEF_MAX_BYTES < len(diff.encode()) < cli.BRIEF_MAX_BYTES
    assert "omitted_payload_sentinel" not in diff
    assert all(f"new metadata for {path}" in diff for path in REVIEWED)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", "--template=", str(checkout)], check=True)
    artifacts: dict[str, Path] = {}
    brief = cli._assemble_prompt(
        plan, tmp_path, Classification("small", "routine", "standard", 1.0, (), ()), checkout, artifacts=artifacts
    )
    assert cli.STAGED_DIFF_NAME in brief
    assert artifacts[cli.STAGED_DIFF_NAME].read_text(encoding="utf-8") == diff


@pytest.mark.parametrize("offset", (-1, 0))
def test_validated_review_holds_on_an_unreadable_metadata_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    scenario = Scenario()
    # The diff's deletion marker is one byte; an exact-limit line is readable.
    line = "é" * (cli.SCOPED_LINE_MAX_BYTES // 2 + offset) + "x"
    original = _diff(INVENTORY)
    replaced = original.replace("+1,2", "+1,1").replace(f" old {INVENTORY}", f"-{line}")
    scenario.diff = scenario.diff.replace(original, replaced)
    plan = _plan(scenario, _policy(), tmp_path, monkeypatch)
    if offset < 0:
        assert plan["decision"] == "review"
    else:
        assert plan["decision"] == "hold"
        assert "validated review patch has a line larger than 36864 bytes" in plan["decision_reason"]


@pytest.mark.parametrize("content", (None, "\n"))
def test_validated_review_requires_the_current_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch)
    patch = tmp_path / cli.DIFF_FILE
    if content is None:
        patch.unlink()
    else:
        patch.write_text(content, encoding="utf-8")
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", "--template=", str(checkout)], check=True)
    with pytest.raises(cli.DiffNotStagedError, match="could not be staged"):
        cli._assemble_prompt(plan, tmp_path, Classification("small", "routine", "standard", 1.0, (), ()), checkout)


@pytest.mark.parametrize("prove", [None, lambda entry, paths: "no receipt", lambda entry, paths: {}])
def test_without_valid_proof_the_projected_change_holds(
    prove: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch, prove=prove)
    assert plan["decision"] == cli.HOLD
    assert plan["scope_requested"] is True
    assert any(word in plan["decision_reason"] for word in ("proof", "receipt"))
    assert "derived" not in plan
    assert not (tmp_path / cli.DIFF_FILE).exists()


def test_a_pre_pr_scope_report_does_not_run_or_record_a_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any) -> Any:
        pytest.fail("the pre-PR scope report tried to validate the payload")

    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch, prove=refuse, pr=None, local_advisory=True)
    assert plan["decision"] == cli.SKIP and plan["payload_advisory"]
    assert plan["decision_reason"] == status_text.PAYLOAD_ADVISORY
    assert "derived" not in plan
    assert not (tmp_path / cli.DIFF_FILE).exists()


def test_unchanged_metadata_needs_an_existing_regular_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = Scenario()
    scenario.drop(LEDGER)
    accepted = _plan(
        scenario, _policy(), tmp_path / "accepted", monkeypatch, unchanged_regular=lambda path: path == LEDGER
    )
    assert accepted["decision"] == cli.REVIEW
    assert accepted["evidence_files"] == sorted([INVENTORY, COMPLIANCE])
    assert accepted["derived"]["required"] == [INVENTORY, COMPLIANCE]
    patch = (tmp_path / "accepted" / cli.DIFF_FILE).read_text(encoding="utf-8")
    assert patch == _diff(INVENTORY) + _diff(COMPLIANCE)
    assert _plan(scenario, _policy(), tmp_path / "missing", monkeypatch)["decision"] == cli.HOLD


def test_a_proven_payload_without_any_metadata_hunks_cannot_get_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    for path in REVIEWED:
        scenario.drop(path)
    plan = _plan(scenario, _policy(), tmp_path, monkeypatch, unchanged_regular=lambda path: True)
    assert plan["decision"] == cli.HOLD
    assert not (tmp_path / cli.DIFF_FILE).exists()


def test_scoped_followup_rechecks_clearance_and_never_stages_prior_only_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    policy = _policy()
    previous = _plan(scenario, policy, tmp_path / "first", monkeypatch)
    prior = {
        **previous["protocol"],
        "derived": derived.record_of(previous),
        "head_sha": "d" * 40,
        "reviewer": "small",
        "decision": protocol.SHIP_WITH_FIXES,
        "coverage": cli.coverage.VERSION,
        "open_defects": [{"id": "D1", "file": INVENTORY, "line": 1, "severity": "High", "title": "Wrong"}],
        "next_id": 2,
    }
    scenario.drop(BUNDLE_B)
    delta = _diff(BUNDLE_B, added=True) + _diff(INVENTORY)
    plan = _plan(
        scenario, policy, tmp_path / "next", monkeypatch, found=protocol.History([prior]), since_diff=lambda _: delta
    )
    assert plan["decision"] == cli.REVIEW and plan["protocol"]["kind"] == protocol.FOLLOW_UP
    assert plan["protocol"]["prior"] == prior["open_defects"]
    assert (tmp_path / "next" / cli.SINCE_DIFF_FILE).read_text(encoding="utf-8") == _diff(INVENTORY)


def test_same_head_with_fresh_proof_does_not_repost_previous_base_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    policy = _policy()
    previous = _plan(scenario, policy, tmp_path / "first", monkeypatch)
    prior = {
        **previous["protocol"],
        "derived": derived.record_of(previous),
        "head_sha": HEAD,
        "reviewer": "small",
        "decision": protocol.SHIP,
        "coverage": cli.coverage.VERSION,
        "open_defects": [],
    }
    plan = _plan(scenario, policy, tmp_path / "next", monkeypatch, found=protocol.History([prior]), base_sha="f" * 40)
    assert plan["decision"] == cli.REVIEW and plan["protocol"]["kind"] == protocol.FOLLOW_UP


def _prior_record(plan: dict[str, Any], **changes: Any) -> dict[str, Any]:
    rules = plan["protocol"]
    record = {
        "v": protocol.MARKER_VERSION,
        "kind": rules["kind"],
        "cycle": rules["cycle"],
        "round": rules["round"],
        "decision": protocol.SHIP,
        "head_sha": plan["head_sha"],
        "base_ref": rules["base_ref"],
        "patch_digest": rules["patch_digest"],
        "patch_map": rules["patch_map"],
        "reviewer": "small",
        "tier": "small",
        "summary": "Reviewed",
        "next_id": 1,
        "strikes_after": 0,
        "carried": False,
        "coverage": cli.coverage.VERSION,
        "derived": derived.record_of(plan),
        "open_defects": [],
        **changes,
    }
    checked = protocol.checked_record(record)
    assert checked is not None
    return checked


@pytest.mark.parametrize("exhausted", [False, True])
def test_scoped_clearance_refresh_preserves_same_head_dispute_rules(
    exhausted: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    policy = _policy()
    previous = _plan(scenario, policy, tmp_path / "prior", monkeypatch)
    finding = {"id": "D1", "file": INVENTORY, "line": 1, "end_line": None, "severity": "High", "title": "Wrong"}
    prior = _prior_record(previous, decision=protocol.SHIP_WITH_FIXES, open_defects=[finding], next_id=2)
    records = [prior]
    if exhausted:
        records.extend(
            _prior_record(
                previous,
                kind=protocol.FOLLOW_UP,
                round=number + 2,
                forced=True,
                decision=protocol.SHIP_WITH_FIXES,
                open_defects=[finding],
                next_id=2,
            )
            for number in range(protocol.FORCED_ROUND_LIMIT)
        )
    plan = _plan(
        scenario,
        policy,
        tmp_path / "next",
        monkeypatch,
        found=protocol.History(records),
        disputes=[{"id": "D1", "cycle": prior["cycle"]}],
    )
    if exhausted:
        assert plan["decision"] == cli.SKIP
        assert "already had" in plan["decision_reason"] and "dispute re-reviews" in plan["decision_reason"]
        assert not (tmp_path / "next" / cli.DIFF_FILE).exists()
    else:
        assert plan["decision"] == cli.REVIEW
        assert plan["protocol"]["forced"] is True and plan["protocol"]["prior"] == [finding]


def test_a_scoped_round_cannot_recover_from_a_strike_without_the_omitted_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    policy = _policy()
    previous = _plan(scenario, policy, tmp_path / "prior", monkeypatch)
    prior = _prior_record(previous, decision=protocol.DO_NOT_SHIP, head_sha="d" * 40, strikes_after=1)
    plan = _plan(scenario, policy, tmp_path / "next", monkeypatch, found=protocol.History([prior]))
    assert plan["decision"] == cli.HOLD
    assert "DO NOT SHIP" in plan["decision_reason"] and "full review" in plan["decision_reason"]
    assert plan["scope_requested"] is True
    assert "derived" not in plan and not (tmp_path / "next" / cli.DIFF_FILE).exists()


def test_a_finding_on_omitted_payload_holds_even_after_that_payload_leaves_the_current_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    policy = _policy()
    previous = _plan(scenario, policy, tmp_path / "prior", monkeypatch)
    finding = {"id": "D1", "file": BUNDLE_B, "line": 1, "end_line": None, "severity": "High", "title": "Wrong"}
    prior = _prior_record(previous, decision=protocol.SHIP_WITH_FIXES, open_defects=[finding], head_sha="d" * 40)
    scenario.drop(BUNDLE_B)
    plan = _plan(scenario, policy, tmp_path / "next", monkeypatch, found=protocol.History([prior]))
    assert plan["decision"] == cli.HOLD
    assert "open finding" in plan["decision_reason"]
    assert not (tmp_path / "next" / cli.DIFF_FILE).exists()


@pytest.mark.parametrize("readable", [False, True])
def test_leaving_scope_requires_current_previously_omitted_files_even_when_exempt(
    readable: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    previous = _plan(scenario, _policy(), tmp_path / "prior", monkeypatch)
    prior = _prior_record(previous, head_sha="d" * 40)
    scenario.drop(BUNDLE_B)
    if not readable:
        scenario.diff = scenario.diff.replace(_diff(BUNDLE_A, added=True), "")
    raw = _raw()
    raw["evidence"]["exempt_paths"] = ["results-data/bundles/*.json"]
    out = tmp_path / "next"
    plan = _plan(
        scenario,
        parse_policy(raw),
        out,
        monkeypatch,
        found=protocol.History([prior]),
        in_scope={INVENTORY},
        since_diff=lambda _: _diff(BUNDLE_B, added=True) + _diff(BUNDLE_A, added=True) + _diff(INVENTORY),
    )
    assert "scope_requested" not in plan and "derived" not in plan
    if not readable:
        assert plan["decision"] == cli.HOLD
        assert "lack a reviewable full patch" in plan["decision_reason"]
        assert not (out / cli.DIFF_FILE).exists()
    else:
        assert plan["decision"] == cli.REVIEW and plan["scope"] == "full"
        assert BUNDLE_A in plan["evidence_files"] and BUNDLE_A in plan["evidence_protected_files"]
        assert (out / cli.DIFF_FILE).read_text(encoding="utf-8") == scenario.diff
        assert (out / cli.SINCE_DIFF_FILE).read_text(encoding="utf-8") == _diff(INVENTORY)


def test_a_full_restart_after_a_scoped_strike_keeps_the_strike_and_reviews_current_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    previous = _plan(scenario, _policy(), tmp_path / "prior", monkeypatch)
    prior = _prior_record(previous, decision=protocol.DO_NOT_SHIP, head_sha="d" * 40, strikes_after=1)
    scenario.drop(BUNDLE_B)
    out = tmp_path / "next"
    plan = _plan(
        scenario,
        parse_policy(_raw()),
        out,
        monkeypatch,
        found=protocol.History([prior]),
        in_scope={INVENTORY},
        since_diff=lambda _: _diff(BUNDLE_B, added=True),
    )
    assert plan["decision"] == cli.REVIEW and plan["scope"] == "full"
    assert plan["protocol"]["kind"] == protocol.FIRST and plan["protocol"]["strikes"] == 1
    assert BUNDLE_A in plan["evidence_files"] and BUNDLE_A in plan["evidence_protected_files"]
    assert plan["restart_summary"] == prior["summary"]
    assert (out / cli.DIFF_FILE).read_text(encoding="utf-8") == scenario.diff
    assert not (out / cli.SINCE_DIFF_FILE).exists()


def test_oversize_optional_scoped_history_is_not_offered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = Scenario()
    policy = _policy()
    previous = _plan(scenario, policy, tmp_path / "first", monkeypatch)
    prior = {
        **previous["protocol"],
        "derived": derived.record_of(previous),
        "head_sha": "d" * 40,
        "reviewer": "small",
        "decision": protocol.SHIP,
        "coverage": cli.coverage.VERSION,
        "open_defects": [],
    }
    wide = _diff(INVENTORY).replace(f"+new metadata for {INVENTORY}", "+" + "x" * cli.SCOPED_LINE_MAX_BYTES)
    plan = _plan(
        scenario, policy, tmp_path / "next", monkeypatch, found=protocol.History([prior]), since_diff=lambda _: wide
    )
    assert plan["decision"] == cli.REVIEW and "since_review" not in plan
    assert not (tmp_path / "next" / cli.SINCE_DIFF_FILE).exists()


def test_scoped_proof_does_not_reset_the_strike_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = _policy()
    plan = _plan(Scenario(), policy, tmp_path, monkeypatch, previous_strikes=policy.protocol.max_do_not_ship)
    assert plan["decision"] == cli.REFUSED
    assert not (tmp_path / cli.DIFF_FILE).exists()


def test_scoped_local_outcome_cannot_be_deserialized_as_a_cache_hit() -> None:
    outcome = local.Outcome(False, "no blocking metadata findings", "small", "", (), scoped=True)
    assert local.Outcome.from_json(outcome.to_json()) is None


@pytest.mark.parametrize("pr, proof", [(None, None), (7, None), (7, PROOF)])
def test_local_planning_uses_the_hosted_projection(
    pr: int | None, proof: dict[str, Any] | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    scenario.drop(LEDGER)
    policy = _policy()
    layout = local.driver.Layout.local(tmp_path / "local")
    layout.plan.mkdir(parents=True)
    env = local.LocalEnvironment(
        layout=layout,
        policy=POLICY_PATH,
        pr=str(pr or ""),
        repo=REPO,
        root=tmp_path,
        trusted=POLICY_PATH.parents[1],
        base_ref="origin/develop",
        head=HEAD,
        state=tmp_path / "state",
        scan_roots=(),
        scan_excludes=(),
        proxy="",
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setattr(
        local,
        "_git",
        lambda root, command, *_args: {
            "merge-base": MERGE_BASE,
            "rev-parse": BASE,
            "branch": "seed",
            "--literal-pathspecs": f"100644 blob {'2' * 40}\t{LEDGER}",
            "log": "",
        }[command],
    )
    monkeypatch.setattr(local, "changed_files", lambda *_args: scenario.files)
    monkeypatch.setattr(local, "file_states", lambda *_args: scenario.states)
    monkeypatch.setattr(local.gitdiff, "local_diff", lambda *_args: scenario.diff)
    monkeypatch.setattr(cli, "_plan_history", lambda *_args: protocol.History())
    monkeypatch.setattr(cli, "_base_changed_at", lambda *_args: (None, False))
    subjects: list[validated.Subject] = []

    def prove(entry: derived.ValidatedEntry, subject: validated.Subject) -> dict[str, Any] | str:
        assert entry.name == "seed-corpus"
        subjects.append(subject)
        return proof or "wrong head"

    monkeypatch.setattr(validated, "prove", prove)
    assert env._plan(policy, layout.plan, pr) == 0
    plan = json.loads((layout.plan / cli.PLAN_FILE).read_text(encoding="utf-8"))
    patch = layout.plan / cli.DIFF_FILE
    if pr is None:
        assert not subjects and plan["payload_advisory"]
        assert not patch.exists() and "derived" not in plan
        return
    assert subjects == [validated.Subject(REPO, pr, HEAD, "seed", BASE, "develop", MERGE_BASE, (BUNDLE_A, BUNDLE_B))]
    if proof is None:
        assert plan["decision"] == cli.HOLD and "wrong head" in plan["decision_reason"]
        assert not patch.exists()
        return
    hosted = tmp_path / "hosted"
    hosted_plan = _plan(scenario, policy, hosted, monkeypatch, unchanged_regular=lambda path: path == LEDGER)
    assert plan["derived"] == hosted_plan["derived"]
    assert plan["evidence_files"] == hosted_plan["evidence_files"]
    assert patch.read_bytes() == (hosted / cli.DIFF_FILE).read_bytes()


def _modified_payload(scenario: Scenario) -> None:
    scenario.files = [
        ChangedFile(item.path, None, 1, 0, status="modified") if item.path == BUNDLE_A else item
        for item in scenario.files
    ]
    assert scenario.states is not None
    scenario.states = [
        protocol.file_state(BUNDLE_A, None, OLD, NEW) if state.new_path == BUNDLE_A else state
        for state in scenario.states
    ]


def _missing_metadata(scenario: Scenario) -> None:
    scenario.drop(LEDGER)


def _code(scenario: Scenario) -> None:
    scenario.add(ChangedFile("results-data/bundles/run.py", None, 1, 0, status="added"), None)


def _policy_file(scenario: Scenario) -> None:
    scenario.add(ChangedFile(".github/review.yml", None, 1, 0, status="modified"))


def _other_file(scenario: Scenario) -> None:
    scenario.add(ChangedFile("docs/notes.md", None, 1, 0, status="modified"))


def _nested_bundle(scenario: Scenario) -> None:
    scenario.add(ChangedFile("results-data/bundles/sub/c.json", None, 1, 0, status="added"), None)


def _non_json_added(scenario: Scenario) -> None:
    scenario.add(ChangedFile("results-data/bundles/c.txt", None, 1, 0, status="added"), None)


def _renamed(scenario: Scenario) -> None:
    scenario.add(ChangedFile("results-data/bundles/c.json", "results-data/bundles/old.json", 1, 0, status="renamed"))


def _deleted_metadata(scenario: Scenario) -> None:
    scenario.files = [
        ChangedFile(item.path, None, 0, 1, status="removed") if item.path == LEDGER else item for item in scenario.files
    ]


def _only_metadata(scenario: Scenario) -> None:
    scenario.drop(BUNDLE_A)
    scenario.drop(BUNDLE_B)


def _symlink(scenario: Scenario) -> None:
    assert scenario.states is not None
    scenario.states = [
        protocol.file_state(BUNDLE_A, None, None, ("120000", "3" * 40)) if state.new_path == BUNDLE_A else state
        for state in scenario.states
    ]


def _unknown_modes(scenario: Scenario) -> None:
    scenario.states = None


@pytest.mark.parametrize(
    "mutate",
    [
        _modified_payload,
        _missing_metadata,
        _code,
        _policy_file,
        _other_file,
        _nested_bundle,
        _non_json_added,
        _renamed,
        _deleted_metadata,
        _only_metadata,
        _symlink,
        _unknown_modes,
    ],
)
def test_a_change_that_does_not_fit_never_asks_for_proof(
    mutate: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    mutate(scenario)
    asked: list[str] = []

    def prove(entry: derived.ValidatedEntry, paths: tuple[str, ...]) -> str:
        asked.append(entry.name)
        return "unexpected"

    plan = _plan(scenario, _policy(), tmp_path, monkeypatch, prove=prove)
    assert "derived" not in plan
    assert asked == []
    assert plan["decision"] == (cli.REVIEW if mutate == _only_metadata else cli.HOLD)
    assert (tmp_path / cli.DIFF_FILE).exists() == (mutate == _only_metadata)


def test_a_gate_path_may_be_a_reviewed_file_but_never_unread_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _raw(_entry())
    raw["classifier"]["gate_paths"] = [*raw["classifier"].get("gate_paths", []), LEDGER]
    plan = _plan(Scenario(), parse_policy(raw), tmp_path, monkeypatch)
    assert plan["derived"]["kind"] == "validated"
    assert LEDGER in plan["evidence_protected_files"]
    raw["classifier"]["gate_paths"].append("results-data/bundles/a.manifest.json")
    with pytest.raises(PolicyError, match="overlaps the gate path"):
        parse_policy(raw)


@pytest.mark.parametrize(
    ("section", "pattern"),
    [
        ("logic_paths", "results-data/bundles/*"),
        ("data_paths", "results-data/bundles/*.manifest.json"),
        ("gate_paths", "results-data/bundles/b.*"),
    ],
)
def test_added_files_matching_classifier_paths_are_not_omitted(
    section: str, pattern: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _raw(_entry(added=["results-data/bundles/a.manifest.json", "results-data/bundles/b.manifest.json"]))
    if section == "gate_paths":
        raw["classifier"][section] = [*raw["classifier"].get(section, []), "results-data/bundles/zz.json"]
    else:
        raw["classifier"][section] = [*raw["classifier"].get(section, []), pattern]
    plan = _plan(Scenario(), parse_policy(raw), tmp_path, monkeypatch, prove=lambda entry, paths: dict(PROOF))
    if section == "gate_paths":
        assert plan["derived"]["kind"] == "validated"
    else:
        assert "derived" not in plan
        assert plan["decision"] == cli.HOLD


def test_added_files_matching_the_soundness_matchers_are_not_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from theseus_reviewer import cli as cli_module

    monkeypatch.setattr(cli_module.Matchers, "is_protected", lambda self, path: path == BUNDLE_B)
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch)
    assert "derived" not in plan
    assert plan["decision"] == cli.HOLD


def test_a_plain_derived_entry_wins_before_a_proof_is_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = Scenario()
    scenario.files = [item for item in scenario.files if item.path in REVIEWED[:1]]
    scenario.drop(COMPLIANCE)
    scenario.drop(LEDGER)
    scenario.drop(BUNDLE_A)
    scenario.drop(BUNDLE_B)
    scenario.add(ChangedFile("results-data/SUMMARY.md", None, 1, 0, status="modified"))
    raw = _raw(
        derived_paths=[
            {
                "name": "inventory",
                "files": [INVENTORY],
                "summary": "results-data/SUMMARY.md",
                "attested_by": "Inventory check",
            }
        ]
    )
    plan = _plan(scenario, parse_policy(raw), tmp_path, monkeypatch, prove=lambda entry, paths: "unexpected")
    assert plan["derived"]["entry"] == "inventory" and "kind" not in plan["derived"]
    assert "scope_requested" not in plan


@pytest.mark.parametrize("template", ("standard", "deep", "gate"))
def test_the_brief_says_validated_not_reproduced_and_keeps_the_metadata_reads(
    template: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch)
    plan.update(scope="changed", unchanged_files=["unchanged.txt"])
    diff_file = tmp_path / cli.DIFF_FILE
    wide = f"+new metadata for {INVENTORY}" + "x" * 900
    diff = diff_file.read_text(encoding="utf-8").replace(f"+new metadata for {INVENTORY}", wide)
    diff_file.write_text(diff, encoding="utf-8")
    line = diff.splitlines().index(wide) + 1
    classification = Classification("small", "routine", template, 1.0, (), ())
    brief = cli.compose_brief(
        plan,
        tmp_path,
        classification,
        [INVENTORY],
        [(INVENTORY, cli.STAGED_DIFF_NAME, line, line)],
        tmp_path / cli.STAGED_DIFF_NAME,
        True,
        400_000,
    )
    trusted, data = brief.split("-BEGIN CHANGE DATA\n", 1)
    assert "validated, not reproduced" in trusted and "`review_context`" in trusted
    assert "Never open them." in trusted and "files listed as identical since review" in trusted
    assert f"`{cli.STAGED_DIFF_NAME}`" in trusted and f"`{cli.SINCE_STAGED_NAME}`" in trusted
    assert '"start":1,"end":200' in trusted and f"{cli.STAGED_DIFF_NAME} lines {line}" in data
    assert str(tmp_path) not in brief and ":raw" not in brief and "working directory" not in data
    assert "read-only checkout" not in trusted
    assert "Never open them." not in data and all(f"`{path}`" in data for path in REVIEWED)
    assert BUNDLE_A in data[data.index(VALIDATED_FILES_HEADER) :]


@pytest.mark.parametrize("collision", (False, True))
def test_review_only_offers_patches_staged_by_this_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collision: bool
) -> None:
    plan_dir = tmp_path / "plan"
    policy = _policy()
    plan = _plan(Scenario(), policy, plan_dir, monkeypatch)
    reviewer = next(iter(policy.reviewers.values()))
    plan.update(since_review=True, chain=[reviewer.to_json()])
    (plan_dir / cli.PLAN_FILE).write_text(json.dumps(plan), encoding="utf-8")
    delta = (plan_dir / cli.DIFF_FILE).read_bytes()
    (plan_dir / cli.SINCE_DIFF_FILE).write_bytes(delta)
    classification = Classification("small", "routine", "standard", 1.0, (), ())
    classification_file = plan_dir / cli.CLASSIFICATION_FILE
    classification_file.write_text(json.dumps(classification.to_json()), encoding="utf-8")
    workspace = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", "--template=", str(workspace)], check=True)
    current = workspace / cli.STAGED_DIFF_NAME
    since = workspace / cli.SINCE_STAGED_NAME
    if collision:
        since.write_bytes(b"not a staged patch")

    def review(_reviewer: Any, *, artifacts: dict[str, Path], prompt: str, **_kwargs: Any) -> cli.runner.ReviewOutcome:
        assert current.read_bytes() == delta
        if collision:
            assert cli.SINCE_STAGED_NAME not in prompt
            assert artifacts == {cli.STAGED_DIFF_NAME: current}
            assert since.read_bytes() == b"not a staged patch"
        else:
            assert f"`{cli.SINCE_STAGED_NAME}`" in prompt and since.read_bytes() == delta
            assert artifacts == {cli.STAGED_DIFF_NAME: current, cli.SINCE_STAGED_NAME: since}
        return cli.runner.ReviewOutcome(None, cli.Absence(cli.ERROR, "offline review"), "")

    monkeypatch.setattr(cli.runner, "review", review)
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    args = argparse.Namespace(
        plan=str(plan_dir / cli.PLAN_FILE),
        reviewer=reviewer.name,
        harness=reviewer.harness,
        classification=str(classification_file),
        workspace=str(workspace),
        out_dir=str(tmp_path / "out"),
        scratch=str(tmp_path / "scratch"),
        slot=1,
    )
    assert cli.command_review(args) == 0


def test_the_capacity_inputs_leave_the_added_data_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch)
    assert {path for path, *_ in cli._plan_stats(plan)} == set(REVIEWED)


def test_status_and_verdict_say_validated_not_reproduced(policy: Policy, tmp_path: Path) -> None:
    (entry,) = _policy().evidence.validated_additions
    held = {
        "kind": "validated",
        "entry": "seed-corpus",
        "digest": entry.digest(),
        "paths": [BUNDLE_A],
        "summary": INVENTORY,
        "required": REVIEWED,
        "attested_by": "seed-corpus",
        "proof": PROOF,
    }
    final = _final(policy, tmp_path, {**_protocol_plan(policy), "derived": held}, _v("fine"))
    expected = "validated, not reproduced · added data not read"
    assert final.judgement is not None and final.judgement.decision == protocol.SHIP
    assert final.state == "pending" and final.description == f"{status_text.SCOPE_OBSERVATION} · {expected}"
    assert final.review is not None and f"\n{expected}\n" in final.review["body"]
    assert "no merge clearance" in final.review["body"]
    assert "<!-- review-verdict:" not in final.review["body"]
    assert _record(final)["derived"] == {"entry": "seed-corpus", "digest": entry.digest(), "paths": [BUNDLE_A]}


def test_reposting_a_scoped_ship_keeps_the_rendered_result_nonclearing() -> None:
    plan = {
        "head_sha": HEAD,
        "status_context": "review-verdict",
        "repost": {"label": "SHIP", "state": "success", "description": f"SHIP · {status_text.VALIDATED_NOTE}"},
    }

    final = report.reposted(plan)
    status = report.status_payload(plan, final, "https://example.invalid")

    assert final.state == status["state"] == "pending"
    assert status_text.SCOPE_OBSERVATION in status["description"]
    assert "<!-- review-verdict:" not in final.body


def test_a_finding_on_a_reviewed_metadata_file_stays_there(policy: Policy, tmp_path: Path) -> None:
    (entry,) = _policy().evidence.validated_additions
    held = {
        "kind": "validated",
        "entry": "seed-corpus",
        "digest": entry.digest(),
        "paths": [BUNDLE_A],
        "summary": INVENTORY,
        "required": REVIEWED,
        "attested_by": "seed-corpus",
        "proof": PROOF,
    }
    plan = {**_protocol_plan(policy), "derived": held}
    verdict = _v("bad", [{"severity": "High", "file": LEDGER, "line": 1, "title": "Wrong", "detail": "Because."}])
    final = _final(policy, tmp_path, plan, verdict)
    assert final.judgement is not None
    (defect,) = final.judgement.defects
    assert defect.file == LEDGER and defect.title == "Wrong"


@pytest.mark.parametrize("limit", [140, 84, 60])
def test_the_validated_note_survives_every_status_length(limit: int) -> None:
    text = "DO NOT SHIP · 3 open findings · owner ruling needed D1,D2,D3,D4,D5,D6"
    fitted = status_text.with_derived(text, status_text.VALIDATED, limit)
    assert fitted.endswith(status_text.VALIDATED_NOTE) and len(fitted) <= limit
    assert status_text.fit(fitted, limit) == fitted


REPO_ID = 1135770337
HEAD_REF = "chore/seed-corpus-20261201-3"


def _attached(**over: Any) -> dict[str, Any]:
    repo = {"id": REPO_ID, "url": f"https://api.github.com/repos/{REPO}", "name": "repo"}
    pull = {
        "number": 7,
        "head": {"ref": HEAD_REF, "sha": HEAD, "repo": dict(repo)},
        "base": {"ref": "develop", "sha": BASE, "repo": dict(repo)},
    }
    return {**pull, **over}


class Github:
    def __init__(self, **over: Any) -> None:
        self.run: dict[str, Any] = {
            "id": 99,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "path": WORKFLOW,
            "event": "pull_request_target",
            "repository": {"full_name": REPO, "id": REPO_ID, "url": f"https://api.github.com/repos/{REPO}"},
            "head_repository": {"full_name": REPO, "id": REPO_ID, "url": f"https://api.github.com/repos/{REPO}"},
            "head_branch": "chore/seed-corpus-20261201-3",
            "head_sha": HEAD,
            "pull_requests": [_attached()],
            "created_at": "2026-12-01T10:00:00Z",
        }
        self.receipt: dict[str, Any] = {
            "repository": REPO,
            "pr_number": 7,
            "head": HEAD,
            "base": BASE,
            "producer_sha": MERGE_BASE,
            "validator_sha": BASE,
            "added_sha256": validated.added_digest([BUNDLE_A, BUNDLE_B]),
        }
        self.pulls = [
            github.HeadPull(7, datetime(2026, 12, 1, 9, 0, tzinfo=UTC), "develop", None),
        ]
        self.artifact: dict[str, Any] = {
            "name": f"verified-seed-{HEAD}",
            "expired": False,
            "workflow_run": {"id": 99},
        }
        self.live_head = HEAD
        self.live_base = BASE
        self.live_state = "open"
        self.on_base = True
        self.runs: list[dict[str, Any]] | None = None
        for key, value in over.items():
            getattr(self, key).update(value) if isinstance(value, dict) else setattr(self, key, value)

    def get_json(self, path: str) -> Any:
        if "/runs?" in path:
            return {"workflow_runs": [self.run] if self.runs is None else self.runs}
        if path.endswith("/actions/runs/99"):
            return self.run
        if path.endswith("/pulls/7"):
            repo = {"full_name": REPO}
            return {
                "state": self.live_state,
                "head": {"repo": repo, "sha": self.live_head, "ref": HEAD_REF},
                "base": {"repo": repo, "sha": self.live_base, "ref": "develop"},
            }
        if "/artifacts?" in path:
            return {"artifacts": [self.artifact]}
        raise AssertionError(path)

    def download(self, repo: str, run: str, name: str, directory: str) -> None:
        (Path(directory) / "seed-receipt.json").write_text(json.dumps(self.receipt), encoding="utf-8")

    def api(self) -> validated.Api:
        return validated.Api(
            self.get_json, lambda repo, sha, base: self.on_base, self.download, lambda repo, run: self.pulls
        )


def _subject(**over: Any) -> validated.Subject:
    fields = {
        "repo": REPO,
        "pr": 7,
        "head": HEAD,
        "head_ref": "chore/seed-corpus-20261201-3",
        "base_sha": BASE,
        "base_ref": "develop",
        "merge_base": MERGE_BASE,
        "added": (BUNDLE_A, BUNDLE_B),
    }
    return validated.Subject(**{**fields, **over})


def _prove(fake: Github, **subject: Any) -> Any:
    (entry,) = _policy().evidence.validated_additions
    return validated.prove(entry, _subject(**subject), fake.api())


def test_an_exact_receipt_from_the_trusted_run_is_a_proof() -> None:
    assert _prove(Github()) == {"run": 99, "validator_sha": BASE, "producer_sha": MERGE_BASE}


def test_the_run_head_is_the_pull_request_head_and_the_attached_base_is_separate() -> None:
    fake = Github()
    assert fake.run["head_sha"] == HEAD != fake.run["pull_requests"][0]["base"]["sha"]
    assert isinstance(_prove(fake), dict)


def _without(pull: dict[str, Any], *path: str) -> dict[str, Any]:
    clone = json.loads(json.dumps(pull))
    node = clone
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return clone


def _nested(*path: str, value: Any) -> dict[str, Any]:
    clone = _attached()
    node = clone
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return clone


@pytest.mark.parametrize(
    ("over", "needle"),
    [
        ({"run": {"conclusion": "failure"}}, "not a successful"),
        ({"run": {"status": "in_progress"}}, "not a successful"),
        ({"run": {"run_attempt": 2}}, "first verifier attempt"),
        ({"run": {"run_attempt": True}}, "first verifier attempt"),
        ({"run": {"conclusion": None}}, "not a successful"),
        ({"run": {"path": ".github/workflows/other.yml"}}, "not the verifier workflow"),
        ({"run": {"event": "pull_request"}}, "not a pull_request_target"),
        ({"run": {"event": "workflow_dispatch"}}, "not a pull_request_target"),
        ({"run": {"repository": {"full_name": "evil/repo"}}}, "not from this repository"),
        ({"run": {"head_repository": {"full_name": "fork/repo"}}}, "same-repository"),
        ({"run": {"head_branch": "other"}}, "head branch"),
        ({"run": {"head_sha": BASE}}, "run head commit"),
        ({"run": {"head_sha": "d" * 40}}, "run head commit"),
        ({"run": {"pull_requests": []}}, "no attached pull request"),
        ({"run": {"pull_requests": [_attached(number=8)]}}, "exactly this pull request"),
        ({"run": {"pull_requests": [_attached(), _attached()]}}, "exactly this pull request"),
        ({"run": {"pull_requests": [_attached(number=True)]}}, "exactly this pull request"),
        ({"run": {"pull_requests": [_nested("head", "sha", value="d" * 40)]}}, "attached head"),
        ({"run": {"pull_requests": [_nested("head", "ref", value="other")]}}, "attached head"),
        ({"run": {"pull_requests": [_nested("base", "sha", value="d" * 40)]}}, "attached base"),
        ({"run": {"pull_requests": [_nested("base", "ref", value="main")]}}, "another base branch"),
        (
            {"run": {"pull_requests": [_attached(), _nested("base", "ref", value="main") | {"number": 8}]}},
            "base branch",
        ),
        ({"run": {"pull_requests": [_without(_attached(), "base", "sha")]}}, "attached base"),
        ({"run": {"pull_requests": [_without(_attached(), "head")]}}, "attached head"),
        ({"run": {"pull_requests": [_nested("head", "repo", "id", value=1)]}}, "attached repositories"),
        (
            {"run": {"pull_requests": [_nested("base", "repo", "url", value="https://api.github.com/repos/x/y")]}},
            "attached repositories",
        ),
        ({"run": {"pull_requests": [_without(_attached(), "base", "repo")]}}, "attached repositories"),
        ({"run": {"head_repository": {"full_name": REPO, "id": 5}}}, "attached repositories"),
        ({"run": {"repository": {"full_name": REPO}}}, "attached repositories"),
        ({"run": {"id": "99"}}, "run id"),
        ({"run": {"id": True}}, "run id"),
        ({"on_base": False}, "not on the base branch"),
        ({"artifact": {"expired": True}}, "no single unexpired"),
        ({"artifact": {"name": "verified-seed-other"}}, "no single unexpired"),
        ({"artifact": {"workflow_run": {"id": 5}}}, "no single unexpired"),
        ({"receipt": {"head": "d" * 40}}, "current head"),
        ({"receipt": {"base": "d" * 40}}, "receipt base"),
        ({"receipt": {"validator_sha": "d" * 40}}, "validator_sha"),
        ({"receipt": {"producer_sha": "d" * 40}}, "merge base"),
        ({"receipt": {"repository": "other/repo"}}, "repository"),
        ({"receipt": {"pr_number": 8}}, "pull request"),
        ({"receipt": {"pr_number": True}}, "pull request"),
        ({"receipt": {"pr_number": "7"}}, "pull request"),
        ({"live_head": "d" * 40}, "head moved"),
        ({"live_base": "d" * 40}, "base moved"),
        ({"live_state": "closed"}, "no longer open"),
        ({"runs": []}, "no successful"),
        ({"receipt": {"added_sha256": "0" * 64}}, "added files"),
        ({"receipt": {"base": "d" * 40, "validator_sha": "d" * 40}}, "current base"),
        ({"pulls": []}, "not open when the run started"),
        ({"pulls": [github.HeadPull(7, datetime(2026, 12, 1, 11, 0, tzinfo=UTC), "develop", None)]}, "not open"),
        (
            {"pulls": [github.HeadPull(7, datetime(2026, 12, 1, 9, 0, tzinfo=UTC), "main", None)]},
            "base changed or differs",
        ),
        (
            {
                "pulls": [
                    github.HeadPull(
                        7, datetime(2026, 12, 1, 9, 0, tzinfo=UTC), "develop", datetime(2026, 12, 1, 10, 5, tzinfo=UTC)
                    )
                ]
            },
            "base changed or differs",
        ),
        ({"run": {"created_at": "garbage"}}, "start time"),
    ],
)
def test_every_unbound_or_untrusted_receipt_is_refused(over: dict[str, Any], needle: str) -> None:
    refused = _prove(Github(**over))
    assert isinstance(refused, str) and needle in refused


def test_a_receipt_missing_a_key_is_refused() -> None:
    fake = Github()
    del fake.receipt["validator_sha"]
    assert "every required key" in _prove(fake)


def test_an_unreadable_receipt_is_refused_not_raised() -> None:
    fake = Github()
    fake.download = lambda repo, run, name, directory: None  # type: ignore[method-assign]
    assert "could not be read" in _prove(fake)


def test_the_added_digest_is_the_sha256_of_sorted_newline_terminated_paths() -> None:
    import hashlib

    assert validated.added_digest(["b", "a", "é"]) == hashlib.sha256("a\nb\né\n".encode()).hexdigest()
    assert validated.added_digest(["B", "a"]) == hashlib.sha256(b"B\na\n").hexdigest()


def test_an_older_valid_run_is_found_behind_an_untrusted_newer_one() -> None:
    fake = Github()
    newer = {**fake.run, "id": 100, "event": "pull_request"}
    fake.runs = [newer, fake.run]
    assert isinstance(_prove(fake), dict)


@pytest.mark.parametrize("conclusion", ["cancelled", "failure", "skipped", None])
def test_the_current_verifier_cannot_be_replaced_by_an_older_green_run(conclusion: str | None) -> None:
    fake = Github()
    fake.runs = [{**fake.run, "id": 100, "conclusion": conclusion}, fake.run]
    assert _prove(fake) == "run 100: not a successful completed run"


def test_a_newer_run_for_an_older_head_is_skipped() -> None:
    fake = Github()
    fake.runs = [{**fake.run, "id": 100, "head_sha": BASE}, fake.run]
    assert isinstance(_prove(fake), dict)


def test_the_artifact_name_is_bound_to_the_head() -> None:
    fake = Github(artifact={"name": f"verified-seed-{BASE}"})
    assert isinstance(_prove(fake, head=HEAD), str)


def test_a_base_advance_during_receipt_download_invalidates_the_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Github()
    download = fake.download

    def move_base(repo: str, run: str, name: str, directory: str) -> None:
        download(repo, run, name, directory)
        fake.live_base = "d" * 40

    monkeypatch.setattr(fake, "download", move_base)
    assert _prove(fake) == "the base moved while the receipt was read"


def test_a_rerun_during_download_invalidates_the_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Github()
    download = fake.download

    def rerun(repo: str, run: str, name: str, directory: str) -> None:
        download(repo, run, name, directory)
        fake.run["run_attempt"] = 2

    monkeypatch.setattr(fake, "download", rerun)
    assert "verifier run changed" in _prove(fake)
