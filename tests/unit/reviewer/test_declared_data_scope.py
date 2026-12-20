from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import capacity, classify, cli, protocol
from theseus_reviewer._vendor import yaml
from theseus_reviewer.classifier import ChangedFile, soundness_scope
from theseus_reviewer.inert_paths import InertMatcher
from theseus_reviewer.matchers import Matchers, load_matchers
from theseus_reviewer.policy import INLINE_BRIEF_MAX_BYTES, Policy, parse_policy
from theseus_reviewer.review_check import path_matcher

from .conftest import POLICY_PATH
from .test_protocol import _found, _marker_record

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TEXT_DATA = "contracts/output_contracts.txt"
JSON_DATA = "tests/data/released_output_contracts.json"
CODE = "benchbox/core/equivalence/checker.py"
DATA_SENTINEL = "DATA-PAYLOAD-SENTINEL"
CODE_SENTINEL = "CODE-PAYLOAD-SENTINEL"
MODES = ("100644", "1" * 40), ("100644", "2" * 40)
# the actual benchbox-datagen inert manifest: an exempt README glob and the two exact data declarations
DATAGEN_INERT = f"glob\tREADME.md\ndata\t{TEXT_DATA}\ndata\t{JSON_DATA}\n"
BROAD_EXEMPTION = ["tests/data/*.json", "contracts/*.txt"]


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.github, "issue_comments", lambda *_args: [])
    monkeypatch.setattr(cli.github, "review_threads", lambda *_args: [])


def _policy(*, exempt: Sequence[str] = (), floor: int | None = None) -> Policy:
    raw = copy.deepcopy(yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8")))
    raw["classifier"]["exempt_paths"] = list(exempt)
    if floor is not None:
        raw["classifier"]["size_floor"] = {"min_lines": floor}
    return parse_policy(raw)


def _matchers(policy: Policy, inert: str = DATAGEN_INERT) -> Matchers:
    return replace(load_matchers(policy.consumer, POLICY_PATH.parents[1]), inert=InertMatcher.from_text(inert))


def _diff(path: str, sentinel: str, rows: int = 1, *, header: str = "") -> str:
    body = f"+{sentinel}\n" + "".join(f"+{'x' * 200} {n}\n" for n in range(rows - 1))
    return f"diff --git a/{path} b/{path}\n{header}--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,{rows + 1} @@\n old\n{body}"


class Change:
    """One pull request: ChangedFile rows, their modes and the diff the host would return."""

    def __init__(self) -> None:
        self.files: list[ChangedFile] = []
        self.states: list[protocol.FileState] | None = []
        self.diff = ""

    def add(
        self,
        path: str,
        sentinel: str,
        rows: int = 1,
        *,
        status: str = "modified",
        previous: str | None = None,
        modes: tuple[Any, Any] = MODES,
        diff: str | None = None,
    ) -> Change:
        assert self.states is not None
        self.files.append(ChangedFile(path, previous, rows, 0, status=status))
        self.states.append(protocol.file_state(path, previous, *modes))
        self.diff += diff if diff is not None else _diff(path, sentinel, rows)
        return self


def _plan(
    change: Change,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    policy: Policy | None = None,
    inert: str = DATAGEN_INERT,
    found: protocol.History | None = None,
    since: Any = None,
) -> dict[str, Any]:
    policy = policy or _policy()
    matchers = _matchers(policy, inert)
    scope = soundness_scope(change.files, policy.classifier, matchers)
    assert scope.soundness, "the change must be in review scope before any evidence is planned"
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    plan = cli._base_plan(policy, "owner/repo", 7, "1")
    plan.update({"base_sha": "b" * 40, "base_ref": "develop", "head_sha": "a" * 40})
    inputs = cli.RoundInputs(
        files=change.files,
        in_scope=set(scope.paths),
        full_diff=change.diff,
        states=change.states,
        found=found or protocol.History(records=[]),
        previous_strikes=0,
        pool_blocks={},
        manual=False,
        event_name="pull_request_target",
        base_changed_at=None,
        base_change_unreadable=False,
        since_diff=since,
    )
    assert cli.plan_decision(plan, policy, tmp_path, inputs, matchers) == 0
    return plan


def _staged(tmp_path: Path) -> str:
    return (tmp_path / cli.DIFF_FILE).read_text(encoding="utf-8")


def _both_data(change: Change, rows: int = 1) -> Change:
    return change.add(TEXT_DATA, DATA_SENTINEL, rows).add(JSON_DATA, DATA_SENTINEL, rows)


@pytest.mark.parametrize("exempt", [[], BROAD_EXEMPTION], ids=["no-exemption", "overlapping-exemption"])
@pytest.mark.parametrize("with_code", [False, True], ids=["data-alone", "with-code"])
def test_the_planner_and_the_hosted_gate_both_review_the_declared_data_paths(
    exempt: list[str], with_code: bool
) -> None:
    policy = _policy(exempt=exempt)
    matchers = _matchers(policy)
    change = _both_data(Change())
    if with_code:
        change.add(CODE, CODE_SENTINEL)
    scope = soundness_scope(change.files, policy.classifier, matchers)
    hosted = path_matcher(
        len(change.files), len(change.files), matchers, policy.classifier.exempt_paths, policy.classifier.gate_paths
    )
    assert scope.soundness and hosted([item.path for item in change.files])
    assert {TEXT_DATA, JSON_DATA} <= set(scope.paths)
    for path in (TEXT_DATA, JSON_DATA):
        assert hosted([path])


def test_an_ordinary_exemption_and_an_unlisted_data_file_stay_exempt() -> None:
    policy = _policy(exempt=BROAD_EXEMPTION)
    matchers = _matchers(policy)
    hosted = path_matcher(3, 3, matchers, policy.classifier.exempt_paths, policy.classifier.gate_paths)
    assert not hosted(["README.md", "contracts/other.txt", "tests/data/other.json"])
    files = [ChangedFile("README.md", None, 3, 0), ChangedFile("tests/data/other.json", None, 3, 0)]
    assert not soundness_scope(files, policy.classifier, matchers).soundness


def test_a_data_rule_the_manifest_excepts_is_still_reviewed() -> None:
    policy = _policy(exempt=BROAD_EXEMPTION)
    matchers = _matchers(policy, f"data\t{JSON_DATA}\nexcept\ttests/data/*\nglob\ttests/**\n")
    assert path_matcher(1, 1, matchers, policy.classifier.exempt_paths, ())([JSON_DATA])
    assert soundness_scope([ChangedFile(JSON_DATA, None, 1, 0)], policy.classifier, matchers).soundness


@pytest.mark.parametrize("exempt", [[], BROAD_EXEMPTION], ids=["no-exemption", "overlapping-exemption"])
def test_declared_data_alone_is_reviewed_with_its_counts_and_without_its_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exempt: list[str]
) -> None:
    change = _both_data(Change(), rows=50)
    plan = _plan(change, tmp_path, monkeypatch, policy=_policy(exempt=exempt))
    assert plan["decision"] == "review"
    assert plan["evidence_files"] == [] and plan["declared_data_files"] == [TEXT_DATA, JSON_DATA]
    assert [(item["path"], item["additions"]) for item in plan["reviewed_files"]] == [(TEXT_DATA, 50), (JSON_DATA, 50)]
    assert DATA_SENTINEL not in _staged(tmp_path) and DATA_SENTINEL not in (plan["diff_inline"] or "")
    assert plan[capacity.LOAD_KEY] > 0


@pytest.mark.parametrize("rows", [2, 700], ids=["inline", "file-list"])
def test_declared_data_leaves_the_code_hunks_and_the_size_floor_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    change = Change().add(CODE, CODE_SENTINEL, rows)
    _both_data(change, rows=1_000)
    plan = _plan(change, tmp_path, monkeypatch, policy=_policy(floor=500))
    assert plan["brief_mode"] == ("inline" if rows == 2 else "file-list")
    assert plan["evidence_files"] == [CODE] and plan["declared_data_files"] == [TEXT_DATA, JSON_DATA]
    shown = _staged(tmp_path)
    assert CODE_SENTINEL in shown and DATA_SENTINEL not in shown
    assert len((plan["diff_inline"] or "").encode()) <= INLINE_BRIEF_MAX_BYTES
    assert DATA_SENTINEL not in (plan["diff_inline"] or "")
    assert (CODE_SENTINEL in (plan["diff_inline"] or "")) == (rows == 2)
    classification = cli.Classification(
        size_bucket="small",
        capability="routine",
        template=next(iter(cli.TEMPLATES)),
        confidence=1,
        gate_flags=(),
        files=(),
    )
    brief = cli.compose_brief(plan, tmp_path, classification, (), (), None, False, cli.BRIEF_MAX_BYTES)
    assert "payloads omitted from the supplied diff" in brief
    assert "inert, exempt or deleted files" not in brief
    assert f"{JSON_DATA} (+1000/-0, modified)" in brief
    assert DATA_SENTINEL not in brief
    floor = plan["classifier_size_floor"]
    assert {TEXT_DATA, JSON_DATA} <= set(floor["exclude"])
    assert classify.changed_lines(cli._plan_stats(plan), floor["exclude"]) == rows


def test_declared_data_does_not_count_toward_the_reviewer_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain = Change().add(CODE, CODE_SENTINEL, 700)
    with_data = _both_data(Change().add(CODE, CODE_SENTINEL, 700), rows=20_000)
    baseline = _plan(plain, tmp_path / "plain", monkeypatch)
    plan = _plan(with_data, tmp_path / "data", monkeypatch)
    assert plan["brief_mode"] == baseline["brief_mode"] == "file-list"
    assert plan[capacity.LOAD_KEY] - baseline[capacity.LOAD_KEY] < 5_000


def test_the_since_review_patch_omits_declared_data_and_keeps_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    change = _both_data(Change().add(CODE, CODE_SENTINEL))
    latest = _marker_record(decision="SHIP", coverage=1, patch_map={}, head_sha="c" * 40)
    since_text = _diff(CODE, CODE_SENTINEL) + _diff(TEXT_DATA, DATA_SENTINEL) + _diff(JSON_DATA, DATA_SENTINEL)
    plan = _plan(change, tmp_path, monkeypatch, found=_found(latest), since=lambda _previous: since_text)
    staged = (tmp_path / plan["since_review"]["file"]).read_text(encoding="utf-8")
    assert CODE_SENTINEL in staged and DATA_SENTINEL not in staged


def _binary(path: str) -> str:
    return f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\nBinary files a/{path} and b/{path} differ\n"


EXECUTABLE = ("100644", "1" * 40), ("100755", "2" * 40)
SYMLINK = ("100644", "1" * 40), ("120000", "2" * 40)
DELETED = ("100644", "1" * 40), None
ADDED = None, ("100644", "2" * 40)


@pytest.mark.parametrize(
    ("path", "options"),
    [
        (JSON_DATA, {"modes": EXECUTABLE}),
        (JSON_DATA, {"modes": SYMLINK}),
        (JSON_DATA, {"modes": DELETED, "status": "removed"}),
        (JSON_DATA, {"previous": "tests/data/old.json", "status": "renamed"}),
        (JSON_DATA, {"diff": _binary(JSON_DATA)}),
    ],
    ids=["executable", "symlink", "deletion", "rename", "binary"],
)
def test_declared_data_that_is_not_a_plain_text_change_stays_a_required_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, options: dict[str, Any]
) -> None:
    change = Change().add(CODE, CODE_SENTINEL).add(path, DATA_SENTINEL, **options)
    plan = _plan(change, tmp_path, monkeypatch)
    assert "declared_data_files" not in plan
    assert (path in plan["evidence_files"]) == (options.get("status") != "removed")
    assert f"diff --git a/{path} b/{path}" in _staged(tmp_path)


def test_declared_data_with_unreadable_modes_stays_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    change = _both_data(Change().add(CODE, CODE_SENTINEL))
    change.states = None
    plan = _plan(change, tmp_path, monkeypatch)
    assert {TEXT_DATA, JSON_DATA} <= set(plan["evidence_files"]) and "declared_data_files" not in plan
    assert DATA_SENTINEL in _staged(tmp_path)


@pytest.mark.parametrize(
    ("data", "inert"),
    [
        ("tests/data/answers.json", "data\ttests/data/answers.json\n"),
        ("benchbox/core/equivalence/expected.json", "data\tbenchbox/core/equivalence/expected.json\n"),
        ("_sources/tpc-h/dbgen/answers/q1.json", "data\t_sources/tpc-h/dbgen/answers/q1.json\n"),
        (".github/review.yml", "data\t.github/review.yml\n"),
        ("tests/data/run.py", "data\ttests/data/run.py\n"),
        ("tests/data/table.parquet", "data\ttests/data/table.parquet\n"),
        (JSON_DATA, f"data\t{JSON_DATA}\nexcept\ttests/data/*\n"),
    ],
    ids=["logic-path", "equivalence-logic", "classifier-data", "gate", "code-suffix", "unlisted-format", "excepted"],
)
def test_declared_data_that_is_gate_logic_code_or_conflicted_stays_a_required_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: str, inert: str
) -> None:
    raw = copy.deepcopy(yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8")))
    raw["classifier"]["logic_paths"] = [*raw["classifier"]["logic_paths"], "tests/data/answers.json"]
    policy = parse_policy(raw)
    plan = _plan(Change().add(data, DATA_SENTINEL), tmp_path, monkeypatch, policy=policy, inert=inert)
    assert data in plan["evidence_files"] and "declared_data_files" not in plan
    assert DATA_SENTINEL in _staged(tmp_path)


@pytest.mark.parametrize("clipped", [False, True], ids=["exact-path", "clipped-legacy-path"])
def test_declared_data_anchoring_an_open_finding_stays_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clipped: bool
) -> None:
    recorded = "…" + JSON_DATA[len(JSON_DATA) // 2 :] if clipped else JSON_DATA
    defect = {"id": "D1", "severity": "High", "file": recorded, "line": 2, "end_line": None, "title": "Drops a row"}
    latest = _marker_record(
        decision="SHIP_WITH_FIXES", coverage=1, patch_map={}, head_sha="c" * 40, open_defects=[defect]
    )
    change = Change().add(CODE, CODE_SENTINEL).add(JSON_DATA, DATA_SENTINEL)
    plan = _plan(change, tmp_path, monkeypatch, found=_found(latest))
    assert JSON_DATA in plan["evidence_files"] and "declared_data_files" not in plan
    assert DATA_SENTINEL in _staged(tmp_path)


def test_declared_data_whose_diff_block_is_not_recognised_stays_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unparsed = _diff(TEXT_DATA, DATA_SENTINEL).replace("diff --git", "diff  --git")
    change = Change().add(CODE, CODE_SENTINEL).add(TEXT_DATA, DATA_SENTINEL, diff=unparsed)
    plan = _plan(change, tmp_path, monkeypatch)
    assert TEXT_DATA in plan["evidence_files"] and "declared_data_files" not in plan
    assert DATA_SENTINEL in _staged(tmp_path)
