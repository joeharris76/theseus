from __future__ import annotations

import base64
import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import cli, derived, github, protocol, status_text, validated
from theseus_reviewer._vendor import yaml
from theseus_reviewer.classifier import ChangedFile
from theseus_reviewer.classify import Classification
from theseus_reviewer.matchers import load_matchers
from theseus_reviewer.policy import Policy, PolicyError, parse_policy
from theseus_reviewer.render import ATTESTED_ADDITIONS_FILES_HEADER, VALIDATED_FILES_HEADER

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


@pytest.mark.parametrize("field", ["name", "added", "reviewed"])
def test_an_entry_requires_every_field(field: str) -> None:
    entry = _entry()
    entry.pop(field)
    with pytest.raises(PolicyError, match=f"missing '{field}'"):
        _policy(entry)


CHECK = "Verify the seed corpus"


def _attested_entry(**over: Any) -> dict[str, Any]:
    entry = {**_entry(), "attested_by": CHECK, "attestation_workflow": WORKFLOW, **over}
    entry.pop("verifier")
    return entry


def test_a_policy_parses_an_attested_entry() -> None:
    (entry,) = _policy(_attested_entry()).evidence.validated_additions
    assert entry.verifier is None and entry.attested_by == CHECK
    (other,) = _policy(_attested_entry(attested_by="Another check")).evidence.validated_additions
    (verified,) = _policy().evidence.validated_additions
    assert len({entry.digest(), other.digest(), verified.digest()}) == 3


def test_unbound_attestation_parses_but_keeps_the_full_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _attested_entry()
    del old["attestation_workflow"]
    assert "derived" not in _plan(Scenario(), _policy(old), tmp_path, monkeypatch)
    bound = _policy(_attested_entry()).evidence.validated_additions[0]
    assert bound.digest() != _policy(old).evidence.validated_additions[0].digest()
    with pytest.raises(PolicyError, match="attestation_workflow"):
        _policy(_attested_entry(attestation_workflow="ci.yml"))


def test_an_entry_needs_exactly_one_of_verifier_and_attested_by() -> None:
    with pytest.raises(PolicyError, match="exactly one of 'verifier' and 'attested_by'"):
        _policy(_entry(attested_by=CHECK))
    neither = _entry()
    neither.pop("verifier")
    with pytest.raises(PolicyError, match="exactly one of 'verifier' and 'attested_by'"):
        _policy(neither)


@pytest.mark.parametrize("text", ["", "  ", " padded", "padded ", "two\nlines", "bell\x07", "x" * 201, 5, None])
def test_attested_by_is_one_clean_line(text: Any) -> None:
    with pytest.raises(PolicyError, match="attested_by must be one line"):
        _policy(_attested_entry(attested_by=text))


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
    attest: Any = lambda entry, paths: True,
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
        attest=attest,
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
        "base_sha": BASE,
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


def _attested_prove(entry: derived.ValidatedEntry, paths: tuple[str, ...]) -> str:
    raise AssertionError("an attested entry must not ask for a proof")


def test_an_attested_change_is_planned_without_any_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = _policy(_attested_entry())
    (entry,) = policy.evidence.validated_additions
    for name, prove in (("a", _attested_prove), ("b", None)):
        plan = _plan(Scenario(), policy, tmp_path / name, monkeypatch, prove=prove)
        assert plan["decision"] == "review"
        held = plan["derived"]
        assert held["kind"] == "validated" and held["digest"] == entry.digest() and held["check"] == CHECK
        assert held["paths"] == [BUNDLE_A, BUNDLE_B] and "proof" not in held
        text = (tmp_path / name / cli.DIFF_FILE).read_text(encoding="utf-8")
        assert BUNDLE_A not in text and BUNDLE_B not in text and '"data"' not in text
        assert all(f"new metadata for {path}" in text for path in REVIEWED)
    refused = _plan(Scenario(), policy, tmp_path / "c", monkeypatch, allow_derived=False)
    assert "derived" not in refused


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
def test_an_attested_change_that_does_not_fit_is_a_full_review(
    mutate: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    mutate(scenario)
    plan = _plan(scenario, _policy(_attested_entry()), tmp_path, monkeypatch, prove=_attested_prove)
    assert "derived" not in plan


@pytest.mark.parametrize("answer", ["check has not succeeded", False, None])
def test_an_attested_change_without_a_green_check_is_a_full_review(
    answer: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, tuple[str, ...]]] = []

    def attest(entry: derived.ValidatedEntry, paths: tuple[str, ...]) -> Any:
        asked.append((entry.attested_by, paths))
        return answer

    plan = _plan(Scenario(), _policy(_attested_entry()), tmp_path, monkeypatch, attest=attest)
    assert "derived" not in plan
    assert asked == [(CHECK, (BUNDLE_A, BUNDLE_B))]
    none = _plan(Scenario(), _policy(_attested_entry()), tmp_path / "n", monkeypatch, attest=None)
    assert "derived" not in none


def test_a_refused_attestation_does_not_hide_a_later_verifier_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    narrow = _attested_entry(name="narrow")
    plan = _plan(Scenario(), _policy(narrow, _entry()), tmp_path, monkeypatch, attest=lambda entry, paths: "no")
    assert plan["derived"]["entry"] == "seed-corpus"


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


def _live_pull(head: str = HEAD) -> dict[str, Any]:
    pull = _attached(state="open")
    pull["head"]["sha"] = head
    for key in ("base", "head"):
        pull[key]["repo"]["full_name"] = REPO
    return pull


def _checks_api(
    jobs: list[dict[str, Any]],
    head: str = HEAD,
    runs: list[dict[str, Any]] | None = None,
    *,
    strict: bool = True,
    required_app: int | None = 15368,
    required_workflow: str = WORKFLOW,
    conditional: bool = False,
    workflow_changed: bool = False,
) -> validated.Api:
    listed = [_workflow_run()] if runs is None else runs

    def get_json(path: str) -> Any:
        if path.startswith(f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100&page="):
            return {"workflow_runs": listed, "total_count": len(listed)}
        if path.startswith(f"repos/{REPO}/actions/runs/") and "/attempts/1/jobs?per_page=100&page=" in path:
            return {"jobs": jobs, "total_count": len(jobs)}
        if path.startswith(f"repos/{REPO}/contents/{WORKFLOW}?ref="):
            job = {"name": CHECK, "steps": [{"name": validated.COMPARISON_STEP, "run": "./validate"}]}
            if conditional:
                job["if"] = "github.event_name == 'pull_request'"
            content = yaml.safe_dump({"jobs": {"validate": job}})
            return {
                "type": "file",
                "sha": HEAD if workflow_changed and path.endswith(HEAD) else BASE,
                "encoding": "base64",
                "content": base64.b64encode(content.encode()).decode(),
            }
        if path == f"repos/{REPO}/rules/branches/develop?per_page=100":
            return [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "strict_required_status_checks_policy": strict,
                        "required_status_checks": [{"context": CHECK, "integration_id": required_app}],
                    },
                },
                {
                    "type": "workflows",
                    "parameters": {
                        "workflows": [
                            {"path": required_workflow, "ref": "refs/heads/develop", "repository_id": REPO_ID}
                        ]
                    },
                },
            ]
        if path == f"repos/{REPO}/pulls/7":
            return _live_pull(head)
        raise AssertionError(path)

    return validated.Api(get_json=get_json)


def _workflow_run(**over: Any) -> dict[str, Any]:
    return {
        "id": 11,
        "head_sha": HEAD,
        "path": WORKFLOW,
        "event": "pull_request",
        "head_branch": HEAD_REF,
        "run_attempt": 1,
        "status": "completed",
        "repository": {**_attached()["head"]["repo"], "full_name": REPO},
        "head_repository": {**_attached()["head"]["repo"], "full_name": REPO},
        "pull_requests": [_attached()],
        **over,
    }


def _run(**over: Any) -> dict[str, Any]:
    stamp = {"name": f"Validate {BASE}...{HEAD}", "status": "completed", "conclusion": "success"}
    return {"name": CHECK, "head_sha": HEAD, "status": "completed", "conclusion": "success", "steps": [stamp], **over}


def _attest(jobs: list[dict[str, Any]], head: str = HEAD, runs: list[dict[str, Any]] | None = None) -> Any:
    (entry,) = _policy(_attested_entry()).evidence.validated_additions
    return validated.attest(entry, _subject(), _checks_api(jobs, head, runs))


@pytest.mark.parametrize(
    "change",
    [
        {"strict": False},
        {"conditional": True},
        {"workflow_changed": True},
        {"required_app": None},
        {"required_app": 7},
        {"required_workflow": ".github/workflows/other.yml"},
    ],
)
def test_success_needs_an_unconditional_merge_enforced_workflow(change: dict[str, Any]) -> None:
    (entry,) = _policy(_attested_entry()).evidence.validated_additions
    assert validated.attest(entry, _subject(), _checks_api([_run()], **change)) is not True


def test_attest_accepts_only_a_completed_successful_check_for_the_head() -> None:
    assert _attest([_run()]) is True
    for run in (
        _run(conclusion="failure"),
        _run(conclusion=None, status="in_progress"),
        _run(conclusion="skipped"),
        _run(steps=[]),
        _run(steps=[{"name": f"Validate {MERGE_BASE}...{HEAD}", "status": "completed", "conclusion": "success"}]),
    ):
        assert isinstance(_attest([run]), str)


def test_attest_refuses_a_failure_beside_a_success() -> None:
    assert isinstance(_attest([_run(), _run(conclusion="failure")]), str)


@pytest.mark.parametrize("job", [_run(name="Other"), _run(head_sha="f" * 40)])
def test_attest_ignores_a_job_that_is_not_the_named_job_for_the_head(job: dict[str, Any]) -> None:
    assert "no workflow job named" in _attest([job])
    assert "no workflow job named" in _attest([])


@pytest.mark.parametrize(
    "run",
    [
        _workflow_run(head_sha="f" * 40),
        _workflow_run(repository={"full_name": "fork/repo"}),
        _workflow_run(head_repository={"full_name": "fork/repo"}),
        _workflow_run(head_repository=None),
        _workflow_run(id=True),
        _workflow_run(path=".github/workflows/other.yml"),
        _workflow_run(event="push"),
    ],
)
def test_attest_ignores_a_workflow_run_for_another_head_or_repository(run: dict[str, Any]) -> None:
    assert "no workflow job named" in _attest([_run()], runs=[run])


@pytest.mark.parametrize(
    "change",
    [
        {"pull_requests": []},
        {"pull_requests": [_attached(number=8)]},
        {"pull_requests": [_attached(), _attached(number=8)]},
        {"pull_requests": [_attached(base={**_attached()["base"], "sha": "d" * 40})]},
        {"status": "queued", "run_attempt": 2},
    ],
)
def test_an_older_success_does_not_cover_an_unbound_or_superseding_run(change: dict[str, Any]) -> None:
    assert _attest([_run()], runs=[_workflow_run(), _workflow_run(id=12, **change)]) is not True


def test_attest_reads_every_page_and_refuses_what_it_cannot_read_in_full() -> None:
    (entry,) = _policy(_attested_entry()).evidence.validated_additions
    first = [_run(name="Other") for _ in range(100)]
    second = [_run(conclusion="failure")]

    def paged(total: int) -> validated.Api:
        def get_json(path: str) -> Any:
            if "/actions/runs?" in path:
                return {"workflow_runs": [_workflow_run()], "total_count": 1}
            if path == f"repos/{REPO}/pulls/7":
                return _live_pull()
            page = int(path.rsplit("page=", 1)[1])
            return {"jobs": {1: first, 2: second}.get(page, []), "total_count": total}

        return validated.Api(get_json=get_json)

    assert "has not succeeded" in validated.attest(entry, _subject(), paged(101))
    assert "more than" in validated.attest(entry, _subject(), paged(10_000))


def test_attest_refuses_when_the_head_moved_or_the_api_fails() -> None:
    assert "head moved" in _attest([_run()], head="e" * 40)

    def boom(path: str) -> Any:
        raise github.GitHubError("down")

    (entry,) = _policy(_attested_entry()).evidence.validated_additions
    assert "could not be read" in validated.attest(entry, _subject(), validated.Api(get_json=boom))


def test_an_attested_entry_does_not_hide_a_later_verifier_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    narrow = _attested_entry(name="narrow", added=["results-data/other/*.json"])
    plan = _plan(Scenario(), _policy(narrow, _entry()), tmp_path, monkeypatch)
    assert plan["derived"]["entry"] == "seed-corpus" and plan["derived"]["proof"] == PROOF


def test_the_attested_brief_names_the_check_and_keeps_the_metadata_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(Scenario(), _policy(_attested_entry()), tmp_path, monkeypatch)
    classification = Classification("small", "routine", "standard", 1.0, (), ())
    brief = cli.compose_brief(plan, tmp_path, classification, (), (), None, False, 400_000)
    assert f"attested by the project check `{CHECK}`" in brief and "validated by a trusted" not in brief
    assert all(f"`{path}`" in brief for path in REVIEWED)
    plan["brief_mode"], plan["diff_inline"] = "file-list", None
    listed = cli.compose_brief(plan, tmp_path, classification, (), (), None, False, 400_000)
    assert BUNDLE_A in listed[listed.index(ATTESTED_ADDITIONS_FILES_HEADER) :]


def test_attested_status_and_verdict_name_the_check(policy: Policy, tmp_path: Path) -> None:
    (entry,) = _policy(_attested_entry()).evidence.validated_additions
    held = {
        "kind": "validated",
        "entry": "seed-corpus",
        "digest": entry.digest(),
        "paths": [BUNDLE_A],
        "summary": INVENTORY,
        "required": REVIEWED,
        "attested_by": "seed-corpus",
        "check": CHECK,
    }
    final = _final(policy, tmp_path, {**_protocol_plan(policy), "base_sha": BASE, "derived": held}, _v("fine"))
    expected = f"metadata reviewed · data attested by {CHECK}, not read"
    assert status_text.derived_note(status_text.AttestedAdditions(CHECK)) == expected
    assert "summary only" not in expected
    assert final.description == f"SHIP · {expected}"
    assert final.review is not None and f"\n{expected}\n" in final.review["body"]
    assert "validated, not reproduced" not in final.review["body"]
    assert _record(final)["derived"] == {
        "entry": "seed-corpus",
        "digest": entry.digest(),
        "paths": [BUNDLE_A],
        "base_sha": BASE,
    }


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
        "base_sha": _protocol_plan(policy)["base_sha"],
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


class Github:
    def __init__(self, **over: Any) -> None:
        self.run: dict[str, Any] = {
            "id": 99,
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
        self.on_base = True
        self.runs: list[dict[str, Any]] | None = None
        for key, value in over.items():
            getattr(self, key).update(value) if isinstance(value, dict) else setattr(self, key, value)

    def get_json(self, path: str) -> Any:
        if "/runs?" in path:
            return {"workflow_runs": [self.run] if self.runs is None else self.runs}
        if path.endswith("/pulls/7"):
            return {"head": {"sha": self.live_head}}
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


def test_a_newer_run_for_an_older_head_is_skipped() -> None:
    fake = Github()
    fake.runs = [{**fake.run, "id": 100, "head_sha": BASE}, fake.run]
    assert isinstance(_prove(fake), dict)


def test_the_artifact_name_is_bound_to_the_head() -> None:
    fake = Github(artifact={"name": f"verified-seed-{BASE}"})
    assert isinstance(_prove(fake, head=HEAD), str)


@pytest.mark.parametrize("limit", [140, 84, 60, 50])
def test_the_attested_note_keeps_its_lead_at_every_status_length(limit: int) -> None:
    text = "DO NOT SHIP · 3 open findings · owner ruling needed D1,D2,D3,D4,D5,D6"
    fitted = status_text.with_derived(text, status_text.AttestedAdditions("n" * 150), limit)
    assert "metadata reviewed" in fitted and "summary only" not in fitted and len(fitted) <= limit
    assert status_text.fit(fitted, limit) == fitted


def _derived_entry(**over: Any) -> dict[str, Any]:
    return _attested_entry(**{"reviewed": [COMPLIANCE, LEDGER], "derived": [INVENTORY], **over})


def test_a_policy_parses_derived_files_and_the_digest_follows_them() -> None:
    (entry,) = _policy(_derived_entry()).evidence.validated_additions
    assert entry.derived == (INVENTORY,) and entry.reviewed == (COMPLIANCE, LEDGER)
    other = "results-data/other.json"
    (two,) = _policy(_derived_entry(derived=[INVENTORY, other])).evidence.validated_additions
    (reordered,) = _policy(_derived_entry(derived=[other, INVENTORY])).evidence.validated_additions
    (narrow,) = _policy(_derived_entry(derived=[])).evidence.validated_additions
    (plain,) = _policy(_attested_entry(reviewed=[COMPLIANCE, LEDGER])).evidence.validated_additions
    assert two.digest() == reordered.digest()
    assert narrow.digest() == plain.digest()
    assert len({entry.digest(), two.digest(), plain.digest()}) == 3
    assert plain.derived == ()


@pytest.mark.parametrize(
    "derived_files",
    [
        [COMPLIANCE],
        [INVENTORY, INVENTORY],
        ["results-data/*.json"],
        ["tools/check.py"],
        ["Makefile"],
        ["docs/review-guidance.md"],
        [".github/workflows/x.json"],
        ["results-data/bundles/a.json"],
        ["../x.json"],
        [f"r/{n}.json" for n in range(9)],
        "results-data/corpus-inventory.json",
    ],
)
def test_derived_files_must_be_exact_non_code_and_neither_added_nor_reviewed(derived_files: Any) -> None:
    with pytest.raises(PolicyError):
        _policy(_derived_entry(derived=derived_files))


def test_derived_files_are_planned_as_unread_data_while_reviewed_files_stay_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = _policy(_derived_entry())
    (entry,) = policy.evidence.validated_additions
    plan = _plan(Scenario(), policy, tmp_path, monkeypatch, prove=None)
    assert plan["decision"] == "review"
    held = plan["derived"]
    assert held["digest"] == entry.digest() and held["required"] == [COMPLIANCE, LEDGER]
    assert held["paths"] == sorted([BUNDLE_A, BUNDLE_B, INVENTORY])
    assert plan["evidence_files"] == sorted([COMPLIANCE, LEDGER])
    text = (tmp_path / cli.DIFF_FILE).read_text(encoding="utf-8")
    assert all(f"new metadata for {path}" in text for path in (COMPLIANCE, LEDGER))
    for path in (INVENTORY, BUNDLE_A, BUNDLE_B):
        assert path not in text
    assert derived.record_of(plan)["paths"] == held["paths"]


def test_derived_files_may_be_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = Scenario()
    scenario.drop(INVENTORY)
    plan = _plan(scenario, _policy(_derived_entry()), tmp_path, monkeypatch, prove=None)
    assert plan["derived"]["paths"] == sorted([BUNDLE_A, BUNDLE_B])


def _added_derived(scenario: Scenario) -> None:
    scenario.drop(INVENTORY)
    scenario.add(ChangedFile(INVENTORY, None, 1, 0, status="added"), None)


def _deleted_derived(scenario: Scenario) -> None:
    scenario.files = [
        ChangedFile(item.path, None, 0, 1, status="removed") if item.path == INVENTORY else item
        for item in scenario.files
    ]


def _unreviewed_compliance(scenario: Scenario) -> None:
    scenario.drop(COMPLIANCE)


def _derived_data_only(scenario: Scenario) -> None:
    scenario.drop(BUNDLE_A)
    scenario.drop(BUNDLE_B)


@pytest.mark.parametrize("mutate", [_added_derived, _deleted_derived, _unreviewed_compliance, _derived_data_only])
def test_a_derived_change_that_does_not_fit_is_a_full_review(
    mutate: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    mutate(scenario)
    plan = _plan(scenario, _policy(_derived_entry()), tmp_path, monkeypatch, prove=None)
    assert "derived" not in plan


def test_an_unlisted_metadata_file_is_still_a_full_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _plan(Scenario(), _policy(_derived_entry(derived=[])), tmp_path, monkeypatch, prove=None)
    assert "derived" not in plan


def test_a_derived_file_on_a_soundness_path_is_a_full_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = _derived_entry(reviewed=[COMPLIANCE], derived=[INVENTORY, LEDGER])
    plan = _plan(Scenario(), _policy(entry), tmp_path, monkeypatch, prove=None)
    assert "derived" not in plan


def _classified_policy(key: str) -> Policy:
    raw = _raw(_derived_entry())
    raw["classifier"][key] = [*raw["classifier"].get(key, []), "results-data/corpus-*.json"]
    return parse_policy(raw)


def test_a_derived_file_matching_a_gate_path_refuses_the_policy() -> None:
    raw = _raw(_derived_entry())
    raw["classifier"]["gate_paths"] = [*raw["classifier"]["gate_paths"], "results-data/corpus-*.json"]
    with pytest.raises(PolicyError, match="overlaps a gate path"):
        parse_policy(raw)


@pytest.mark.parametrize("key", ["logic_paths", "data_paths"])
def test_a_derived_file_matching_a_logic_or_data_path_is_a_full_review(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(Scenario(), _classified_policy(key), tmp_path, monkeypatch, prove=None)
    assert "derived" not in plan


def test_the_attestation_sees_only_the_added_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, ...]] = []

    def attest(entry: derived.ValidatedEntry, paths: tuple[str, ...]) -> bool:
        seen.append(paths)
        return True

    _plan(Scenario(), _policy(_derived_entry()), tmp_path, monkeypatch, attest=attest, prove=None)
    assert seen == [(BUNDLE_A, BUNDLE_B)]


def test_derived_files_are_refused_on_a_verifier_entry() -> None:
    with pytest.raises(PolicyError, match="derived is allowed only with attested_by"):
        _policy(_entry(reviewed=[COMPLIANCE], derived=[INVENTORY]))


def test_an_entry_without_derived_keeps_its_recorded_digest() -> None:
    entry = _policy(
        {"name": "seed-corpus", "added": ["a/*.json"], "reviewed": ["r.json"], "attested_by": "c"}
    ).evidence.validated_additions[0]
    assert entry.digest() == "e7c6bda11094686cd19da1c9d2248cbf085207f19c203341dd86e2193fe19b50"


def _symlinked_derived(scenario: Scenario) -> None:
    assert scenario.states is not None
    scenario.states = [
        protocol.file_state(INVENTORY, None, OLD, ("120000", "3" * 40)) if state.new_path == INVENTORY else state
        for state in scenario.states
    ]


def _executable_derived(scenario: Scenario) -> None:
    assert scenario.states is not None
    scenario.states = [
        protocol.file_state(INVENTORY, None, ("100755", "1" * 40), NEW) if state.new_path == INVENTORY else state
        for state in scenario.states
    ]


@pytest.mark.parametrize("mutate", [_symlinked_derived, _executable_derived])
def test_a_derived_file_with_an_unusual_mode_is_a_full_review(
    mutate: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = Scenario()
    mutate(scenario)
    plan = _plan(scenario, _policy(_derived_entry()), tmp_path, monkeypatch, prove=None)
    assert "derived" not in plan


def _bulk_added(scenario: Scenario, count: int) -> None:
    for index in range(count):
        scenario.add(ChangedFile(f"results-data/bundles/n{index}.manifest.json", None, 2, 0, status="added"), None)


def test_added_and_changed_derived_files_together_are_capped_at_the_derived_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    over = Scenario()
    _bulk_added(over, derived.DERIVED_PATHS_MAX - 2)
    assert "derived" not in _plan(over, _policy(_derived_entry()), tmp_path / "over", monkeypatch, prove=None)
    at_limit = Scenario()
    at_limit.drop(INVENTORY)
    _bulk_added(at_limit, derived.DERIVED_PATHS_MAX - 2)
    plan = _plan(at_limit, _policy(_derived_entry()), tmp_path / "at", monkeypatch, prove=None)
    assert len(plan["derived"]["paths"]) == derived.DERIVED_PATHS_MAX


def test_an_empty_derived_list_is_refused_on_a_verifier_entry() -> None:
    with pytest.raises(PolicyError, match="derived is allowed only with attested_by"):
        _policy(_entry(derived=[]))
