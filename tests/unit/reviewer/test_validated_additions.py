from __future__ import annotations

import argparse
import copy
import json
import zipfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import cli, derived, driver, gate, github, protocol, retry, review_check, status_text, validated
from theseus_reviewer._vendor import yaml
from theseus_reviewer.classifier import ChangedFile
from theseus_reviewer.classify import Classification
from theseus_reviewer.matchers import load_matchers
from theseus_reviewer.policy import Policy, PolicyError, parse_policy
from theseus_reviewer.render import VALIDATED_FILES_HEADER

from .conftest import POLICY_PATH
from .test_attempts import _v
from .test_cli_plan import _env
from .test_driver import _environment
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


PROOF = {
    "run": 99,
    "attempt": 1,
    "artifact": 100,
    "base": BASE,
    "validator_sha": BASE,
    "producer_sha": MERGE_BASE,
    "receipt_sha256": "d" * 64,
}


def _plan(
    scenario: Scenario,
    policy: Policy,
    out_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    prove: Any = lambda entry, paths: dict(PROOF),
    **over: Any,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    matchers = load_matchers(policy.consumer, POLICY_PATH.parents[1])
    plan = cli._base_plan(policy, REPO, 7, "1")
    plan.update({"base_sha": BASE, "base_ref": "develop", "head_sha": HEAD})
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    inputs = cli.RoundInputs(
        files=scenario.files,
        in_scope={item.path for item in scenario.files},
        full_diff=scenario.diff,
        states=scenario.states,
        found=protocol.History(records=[]),
        previous_strikes=0,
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
    for text in (
        (tmp_path / cli.DIFF_FILE).read_text(encoding="utf-8"),
        plan["diff_inline"],
    ):
        for path in REVIEWED:
            assert f"new metadata for {path}" in text
        assert BUNDLE_A not in text and BUNDLE_B not in text and '"data"' not in text
    assert derived.record_of(plan) == {
        "entry": "seed-corpus",
        "digest": entry.digest(),
        "paths": [BUNDLE_A, BUNDLE_B],
        "proof": derived.proof_identity(PROOF),
    }


def test_without_a_proof_the_change_is_a_full_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan(Scenario(), _policy(), tmp_path / "a", monkeypatch, prove=lambda entry, paths: "no receipt")
    assert "derived" not in plan
    assert {BUNDLE_A, BUNDLE_B} <= set(plan["evidence_files"])
    local = _plan(Scenario(), _policy(), tmp_path / "b", monkeypatch, prove=None)
    assert "derived" not in local
    refused = _plan(Scenario(), _policy(), tmp_path / "c", monkeypatch, allow_derived=False)
    assert "derived" not in refused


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
def test_a_change_that_does_not_fit_is_a_full_review_and_asks_for_no_proof(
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
def test_added_files_matching_classifier_paths_are_a_full_review(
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


def test_added_files_matching_the_soundness_matchers_are_a_full_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from theseus_reviewer import cli as cli_module

    monkeypatch.setattr(cli_module.Matchers, "is_protected", lambda self, path: path == BUNDLE_B)
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch)
    assert "derived" not in plan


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


def test_the_brief_says_validated_not_reproduced_and_keeps_the_metadata_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(Scenario(), _policy(), tmp_path, monkeypatch)
    classification = Classification("small", "routine", "standard", 1.0, (), ())
    brief = cli.compose_brief(plan, tmp_path, classification, (), (), None, False, 400_000)
    assert "validated, not reproduced" in brief and "do not open" in brief
    assert all(f"`{path}`" in brief for path in REVIEWED)
    plan["brief_mode"], plan["diff_inline"] = "file-list", None
    listed = cli.compose_brief(plan, tmp_path, classification, (), (), None, False, 400_000)
    assert "Required reads: every changed hunk of each file listed here" in listed
    assert all(path in listed[: listed.index(VALIDATED_FILES_HEADER)] for path in REVIEWED)
    assert BUNDLE_A in listed[listed.index(VALIDATED_FILES_HEADER) :]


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
    assert final.description == f"SHIP · no open findings · {expected}"
    assert final.review is not None and f"\n{expected}\n" in final.review["body"]
    assert _record(final)["derived"] == {
        "entry": "seed-corpus",
        "digest": entry.digest(),
        "paths": [BUNDLE_A],
        "proof": derived.proof_identity(PROOF),
    }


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
            "id": 100,
            "name": f"verified-seed-{HEAD}",
            "expired": False,
            "workflow_run": {"id": 99},
        }
        self.live_head = HEAD
        self.live_base = BASE
        self.duplicate_artifact = False
        self.on_base = True
        self.runs: list[dict[str, Any]] | None = None
        for key, value in over.items():
            getattr(self, key).update(value) if isinstance(value, dict) else setattr(self, key, value)

    def get_json(self, path: str) -> Any:
        if "/runs?" in path:
            return {"workflow_runs": [self.run] if self.runs is None else self.runs}
        if path.endswith("/pulls/7"):
            return _attached(
                head={**_attached()["head"], "sha": self.live_head},
                base={**_attached()["base"], "sha": self.live_base},
            )
        if "/artifacts?" in path:
            return {"artifacts": [self.artifact] * (2 if self.duplicate_artifact else 1)}
        raise AssertionError(path)

    def download(self, path: str) -> bytes:
        assert path == f"repos/{REPO}/actions/artifacts/{self.artifact['id']}/zip"
        output = BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("seed-receipt.json", json.dumps(self.receipt))
        return output.getvalue()

    def api(self) -> validated.Api:
        return validated.Api(
            self.get_json,
            lambda repo, sha, base: self.on_base,
            self.download,
            lambda repo, run: self.pulls,
            lambda repo, base, head: MERGE_BASE,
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
    fake = Github()
    proof = _prove(fake)
    assert isinstance(proof, dict)
    assert {key: value for key, value in proof.items() if key != "receipt_sha256"} == {
        key: value for key, value in PROOF.items() if key != "receipt_sha256"
    }
    assert _prove(fake) == proof
    fake.artifact["id"] += 1
    assert _prove(fake) != proof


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
        ({"run": {"conclusion": None}}, "not a successful"),
        ({"run": {"path": ".github/workflows/other.yml"}}, "not the verifier workflow"),
        ({"run": {"event": "pull_request"}}, "not a pull_request_target"),
        ({"run": {"event": "workflow_dispatch"}}, "not a pull_request_target"),
        ({"run": {"run_attempt": 2}}, "not the first verifier attempt"),
        ({"run": {"repository": {"full_name": "evil/repo"}}}, "not from this repository"),
        ({"run": {"head_repository": {"full_name": "fork/repo"}}}, "same-repository"),
        ({"run": {"head_branch": "other"}}, "head branch"),
        ({"run": {"head_sha": BASE}}, "run head commit"),
        ({"run": {"head_sha": "d" * 40}}, "run head commit"),
        ({"run": {"pull_requests": None}}, "malformed pull request attachments"),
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
        ({"duplicate_artifact": True}, "no single unexpired"),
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
    fake.download = lambda path: b""  # type: ignore[method-assign]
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


def test_a_newer_run_for_an_older_head_is_skipped() -> None:
    fake = Github()
    fake.runs = [{**fake.run, "id": 100, "head_sha": BASE}, fake.run]
    assert isinstance(_prove(fake), dict)


def test_the_artifact_name_is_bound_to_the_head() -> None:
    fake = Github(artifact={"name": f"verified-seed-{BASE}"})
    assert isinstance(_prove(fake, head=HEAD), str)


def test_unattached_run_needs_an_unambiguous_timeline() -> None:
    fake = Github(run={"pull_requests": []})
    assert isinstance(_prove(fake), dict)
    fake.pulls.append(github.HeadPull(8, fake.pulls[0].created_at, "develop", None))
    assert "unique pull request" in _prove(fake)


@pytest.mark.parametrize("change", ["run", "artifact", "attempt"])
def test_proof_refuses_replacement_during_download(change: str) -> None:
    fake = Github()
    download = fake.download

    def replacing_download(path: str) -> bytes:
        receipt = download(path)
        if change == "run":
            fake.runs = [{**fake.run, "id": 101}, fake.run]
        elif change == "artifact":
            fake.artifact["id"] += 1
        else:
            fake.run["run_attempt"] += 1
        return receipt

    fake.download = replacing_download  # type: ignore[method-assign]
    assert "changed while the receipt was read" in _prove(fake)


def _scope_record(fake: Github) -> dict[str, Any]:
    (entry,) = _policy().evidence.validated_additions
    return {
        "entry": entry.name,
        "digest": entry.digest(),
        "paths": [BUNDLE_A, BUNDLE_B],
        "proof": derived.proof_identity(_prove(fake)),
    }


@pytest.mark.parametrize("replacement", ["current", "base", "expired", "unavailable", "new-artifact", "ambiguous"])
def test_a_replaced_or_unavailable_proof_cannot_clear_the_gate_but_a_later_full_review_can(
    replacement: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = Github()
    policy = _policy()
    record = {
        "v": protocol.MARKER_VERSION,
        "cycle": 1,
        "round": 1,
        "kind": protocol.FIRST,
        "decision": protocol.SHIP,
        "head_sha": HEAD,
        "base_ref": "develop",
        "reviewer": "large",
        "tier": "large",
        "strikes_after": 0,
        "open_defects": [],
        "next_id": 1,
        "patch_digest": "d" * 32,
        "carried": False,
        "summary": "",
        "run_uuid": "1" * 32,
        "derived": _scope_record(fake),
    }
    if replacement == "base":
        fake.live_base = "d" * 40
    elif replacement == "expired":
        fake.artifact["expired"] = True
    elif replacement == "unavailable":
        fake.runs = []
    elif replacement == "new-artifact":
        fake.artifact["id"] += 1
    elif replacement == "ambiguous":
        fake.duplicate_artifact = True

    def check(
        current: dict[str, Any], note: str, *, later_unowned: bool = False, in_notes: bool = False, post: bool = False
    ) -> int:
        bot = {"login": f"{policy.bot_login}[bot]", "user_type": "Bot"}
        now = "2026-12-01T11:00:00Z"
        status = {
            **bot,
            "context": "review-verdict",
            "state": "success",
            "created_at": now,
            "description": status_text.with_run_suffix(f"SHIP{note}", current["run_uuid"]),
        }
        body = f"### review-verdict: success for `{HEAD}`\n\n"
        if note:
            body += f"{status_text.VALIDATED_NOTE}\n\n"
        if in_notes:
            body += f"Reviewer notes:\n\n{status_text.VALIDATED_NOTE}\n\n"
        review = {
            **bot,
            "commit_id": HEAD,
            "state": "COMMENTED",
            "submitted_at": now,
            "last_edited_at": None,
            "includes_created_edit": False,
            "body": body + protocol.encode_marker(current),
        }
        statuses = [status]
        if later_unowned:
            statuses.append(
                {
                    **status,
                    "created_at": "2026-12-01T11:01:00Z",
                    "description": status_text.with_run_suffix(f"SHIP · {status_text.VALIDATED_NOTE}", "3" * 32),
                }
            )
        if post:
            config = gate.GateConfig(
                policy, ".github/review.yml", load_matchers(policy.consumer, POLICY_PATH.parents[1]), "develop"
            )
            pull = {**fake.get_json(f"repos/{REPO}/pulls/7"), "changed_files": 2, "state": "open"}
            posted: list[tuple[int, str]] = []
            replies: list[str | None] = []
            revalidate = validated.revalidate

            def expire_after_check(*args: Any) -> str | None:
                refusal = revalidate(*args, api=fake.api())
                replies.append(refusal)
                fake.artifact["expired"] = True
                return refusal

            with monkeypatch.context() as patch:
                patch.setattr(validated, "revalidate", expire_after_check)
                patch.setattr(gate, "fetch_pull", lambda *_: pull)
                patch.setattr(gate, "fetch_open_pulls", lambda *_: [pull])
                patch.setattr(
                    gate,
                    "fetch_files",
                    lambda *_: [{"filename": path, "status": "added"} for path in (BUNDLE_A, BUNDLE_B)],
                )
                patch.setattr(gate, "path_matcher", lambda *_: lambda _: True)
                patch.setattr(gate, "fetch_statuses", lambda *_: statuses)
                patch.setattr(gate, "fetch_base_change_date", lambda *_: None)
                patch.setattr(gate, "fetch_comments", lambda *_: [])
                patch.setattr(gate, "fetch_reviews", lambda *_: [review])
                patch.setattr(gate, "annotate_receipt", lambda *_: None)
                patch.setattr(gate, "fetch_bump_refusals", lambda *_, **__: [])
                patch.setattr(gate, "fetch_promotion_refusals", lambda *_, **__: (False, []))
                patch.setattr(
                    gate, "post_status", lambda token, repo, head, state, message: posted.append((state, message))
                )
                code = gate.post_gate(
                    argparse.Namespace(
                        repo=REPO, pr=7, no_post=False, pending_first=False, serialized_head=HEAD, policy_commit=BASE
                    ),
                    "app",
                    config,
                )
            [(state, message)] = posted
            assert replies == [None, "no single unexpired receipt artifact"]
            assert state == review_check.WAITING and "unexpired" in message
            return code
        return review_check.decide(
            HEAD,
            [BUNDLE_A],
            statuses,
            lambda _: True,
            binding=policy.binding(),
            reviews=[review],
            validate_proof=lambda current: validated.revalidate(
                current["derived"], policy.evidence.validated_additions, REPO, 7, HEAD, "develop", api=fake.api()
            ),
        )[0]

    assert check(record, f" · {status_text.VALIDATED_NOTE}") == (
        review_check.PASS if replacement == "current" else review_check.WAITING
    )
    legacy = {**record, "derived": {key: value for key, value in record["derived"].items() if key != "proof"}}
    assert check(legacy, f" · {status_text.VALIDATED_NOTE}") == review_check.WAITING
    full = {key: value for key, value in record.items() if key != "derived"}
    assert check({**full, "cycle": 2, "run_uuid": "2" * 32}, "") == review_check.PASS
    assert check(full, "", in_notes=True, later_unowned=True) == review_check.PASS
    assert check(legacy, "", in_notes=True) == review_check.PASS
    if replacement == "current":
        assert check(record, f" · {status_text.VALIDATED_NOTE}", post=True) == review_check.WAITING


@pytest.mark.parametrize(
    ("prior", "available", "trigger", "expected"),
    [
        ("success", True, "ready_for_review", "scoped"),
        ("oversize", True, "ready_for_review", "scoped"),
        ("oversize", True, "reopened", "scoped"),
        ("oversize", False, "ready_for_review", "skip"),
        ("success", False, "ready_for_review", "skip"),
        ("full", True, "ready_for_review", "skip"),
        ("success", False, "/review", "full"),
    ],
)
def test_same_head_retry_requires_a_fresh_proof_to_override_an_automatic_refusal(
    prior: str, available: bool, trigger: str, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = _policy()
    record = {
        "decision": protocol.SHIP,
        "head_sha": HEAD,
        "base_ref": "develop",
        "cycle": 1,
        "round": 1,
        "derived": _scope_record(Github()),
    }
    if prior == "full":
        del record["derived"]
        monkeypatch.setattr(cli, "_dispute_step", lambda *_args, **_kwargs: pytest.fail("ordinary retry was reopened"))
    current_base = "d" * 40
    fresh = Github(
        live_base=current_base,
        run={"pull_requests": []},
        receipt={"base": current_base, "validator_sha": current_base},
        artifact={"id": 101},
    )
    if not available:
        fresh.runs = []
    scenario = Scenario()
    if trigger == "/review":
        event = {"action": "created", "issue": {"number": 7, "pull_request": {}}, "comment": {"body": "/review"}}
        _env(monkeypatch, tmp_path, "issue_comment", event, "refs/heads/develop")
    else:
        _env(monkeypatch, tmp_path, "pull_request_target", {"action": trigger}, "refs/heads/develop")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(cli, "load_policy", lambda _: policy)
    monkeypatch.setattr(cli, "load_matchers", lambda *_: load_matchers(policy.consumer, POLICY_PATH.parents[1]))
    monkeypatch.setattr(cli, "_initial_scope_stop", lambda *_: ({item.path for item in scenario.files}, False))
    monkeypatch.setattr(cli, "_plan_history", lambda *_: protocol.History([record]))
    monkeypatch.setattr(cli, "_base_changed_at", lambda *_: (None, False))
    monkeypatch.setattr(cli, "_file_states", lambda *_: scenario.states)
    monkeypatch.setattr(cli.gitdiff, "build", lambda *_: cli.gitdiff.BuiltDiff(scenario.diff, frozenset()))
    monkeypatch.setattr(cli.gitdiff, "verify_paths", lambda *_: None)
    monkeypatch.setattr(github, "merge_base", lambda *_: MERGE_BASE)
    monkeypatch.setattr(
        github,
        "latest_state",
        lambda *_: retry.State(
            7,
            HEAD,
            retry.PENDING if prior == "oversize" else retry.SUCCESS,
            datetime(2026, 12, 1, tzinfo=UTC),
            pending_cause=retry.OVERSIZE if prior == "oversize" else None,
        ),
    )
    monkeypatch.setattr(github, "get_json", lambda path: {**fresh.get_json(path), "state": "open"})
    monkeypatch.setattr(
        github,
        "get_paginated",
        lambda path: [
            {"filename": item.path, "status": item.status, "additions": 1, "deletions": 0} for item in scenario.files
        ],
    )
    prove = validated.prove
    monkeypatch.setattr(validated, "prove", lambda entry, subject: prove(entry, subject, fresh.api()))

    out = tmp_path / "plan"
    assert cli.command_plan(argparse.Namespace(policy=str(POLICY_PATH), pr="7", out=str(out))) == 0
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    if expected == "skip":
        assert plan["decision"] == cli.SKIP and "derived" not in plan
    else:
        assert plan["decision"] == cli.REVIEW and plan["protocol"]["cycle"] == 2
        if expected == "scoped":
            assert plan["derived"]["proof"]["base"] == current_base
            assert set(plan["evidence_files"]) == set(REVIEWED)
        else:
            assert "derived" not in plan
            assert {BUNDLE_A, BUNDLE_B} <= set(plan["evidence_files"])


@pytest.mark.parametrize("decision", [cli.REVIEW, cli.CARRY, cli.REPOST])
def test_publish_refuses_expired_proof_for_every_scoped_result(
    decision: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy, fake = _policy(), Github()
    env = _environment(tmp_path)
    plan = _plan(Scenario(), policy, env.layout.plan, monkeypatch, prove=lambda entry, paths: _prove(fake))
    plan["decision"] = decision
    env.layout.plan_file.write_text(json.dumps(plan), encoding="utf-8")
    fake.artifact["expired"] = True
    monkeypatch.setattr(driver, "load_policy", lambda _: policy)
    monkeypatch.setattr(cli, "guard_decision", lambda _: (0, False))
    revalidate = validated.revalidate
    monkeypatch.setattr(validated, "revalidate", lambda *args: revalidate(*args, api=fake.api()))
    posted: list[str] = []
    monkeypatch.setattr(driver, "_post", lambda *_: posted.append(decision))
    assert driver.publish(env, argparse.Namespace()) == 1
    assert posted == []
