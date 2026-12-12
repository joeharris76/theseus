from __future__ import annotations

import pytest

from theseus_reviewer._vendor import yaml
from theseus_reviewer.render import REQUIRED_READS_HEADER, UNREAD_MARK, retry_note

from .harness import ALPHA_ROOT, CHECKER, POLICY, Harness, ReviewRun

pytestmark = [pytest.mark.integration, pytest.mark.medium]

CELLS = "benchbox/core/equivalence/cells.py"
NOTES = "docs/notes.md"
GUIDE = "docs/guide.md"
FONT = "assets/fonts/ui.woff2"
FAKE_FONT = "assets/fonts/fake.woff2"
LOGO = "assets/logo.png"
FEEDBACK = "Earlier attempt feedback: "
FEEDBACK_NONE = f"{FEEDBACK}none"
FILLER = "".join(f"CELL_{number:05d} = {number}\n" for number in range(25000))
LARGE_CHECKER = "def checker(a, b):\n    return a == b\n" + FILLER
BINARY = b"\x00\x01\x02 glyph table\x00" * 8
SHIP = {"decision": "SHIP", "summary": "The change keeps checker semantics; no defects.", "files_examined": [CHECKER]}
WHOLE = ":1-100000"
READ_CHECKER = {**SHIP, "reads": [f"{CHECKER}{WHOLE}"]}
FULL_READ = {**SHIP, "files_examined": [CHECKER, CELLS], "reads": [f"{CHECKER}{WHOLE}", f"{CELLS}{WHOLE}"]}
INERT_WITHOUT_MARKDOWN = (
    "\n".join(
        line
        for line in (ALPHA_ROOT / ".github" / "inert-paths.txt").read_text(encoding="utf-8").splitlines()
        if line not in ("glob\t*.md", "glob\tdocs/**")
    )
    + "\n"
)


@pytest.mark.parametrize("ordering", ["ci-first", "review-first"])
def test_dispatch_after_attestation_on_an_oversized_head(harness: Harness, ordering: str) -> None:
    metadata = "seed/inventory.json"
    payload = "seed/data/run.json"
    check = "results-data"
    policy = yaml.safe_load(harness.policy_file.read_text(encoding="utf-8"))
    policy["evidence"]["validated_additions"] = [
        {
            "name": "seeds",
            "added": ["seed/data/*.json"],
            "reviewed": [metadata],
            "attested_by": check,
            "attestation_workflow": ".github/workflows/ci.yml",
        }
    ]
    trusted = yaml.safe_dump(policy, sort_keys=False)
    harness.policy_file.write_text(trusted, encoding="utf-8")
    validate = {
        "name": "Validate ${{ github.event.pull_request.base.sha }}...${{ github.event.pull_request.head.sha }}",
        "run": "./validate",
    }
    validator = yaml.safe_dump(
        {"on": "pull_request", "jobs": {"validate": {"name": check, "runs-on": "ubuntu-latest", "steps": [validate]}}}
    )
    harness.write(
        {POLICY: trusted, metadata: "0\n", ".github/workflows/ci.yml": validator},
        "require CI validation of new results",
    )
    large = '"' + "x" * 2_500_000 + '"\n'
    head = harness.branch("feat/seeds", {metadata: "1\n", payload: large}, "add results")
    pull = harness.github.open_pull(88, "feat/seeds")
    state_name = "review-verdict-state-88"
    if ordering == "review-first":
        first = harness.review(88)
        assert set(first.plan["evidence_files"]) == {metadata, payload}
        assert harness.github.artifact_json(state_name, "state.json")["pending_cause"] == "oversize"

    repo = {"full_name": harness.github.slug, "id": 17, "url": f"https://api.github.com/repos/{harness.github.slug}"}
    attached = {key: {**pull[key], "repo": repo} for key in ("head", "base")}
    harness.github.rulesets.extend(
        [
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [{"context": check, "integration_id": 15368}],
                },
            },
            {
                "type": "workflows",
                "parameters": {
                    "workflows": [
                        {"path": ".github/workflows/ci.yml", "repository_id": 17, "ref": "refs/heads/develop"}
                    ]
                },
            },
        ]
    )
    ci = harness.github.add_run(
        "ci.yml",
        event="pull_request",
        pr=88,
        head_sha=head,
        head_branch=pull["head"]["ref"],
        pull_requests=[{"number": 88, **attached}],
        repository=repo,
        head_repository=repo,
    )
    harness.github.complete_run(ci, "success")
    job = harness.github.jobs[ci["id"]]["jobs"][0]
    job.update(
        name=check,
        head_sha=head,
        status="completed",
        conclusion="success",
        steps=[{"name": f"Validate {pull['base']['sha']}...{head}", "status": "completed", "conclusion": "success"}],
    )
    if ordering == "ci-first":
        first = harness.review(88)
        assert set(first.plan["evidence_files"]) == {metadata, payload}
        assert harness.github.artifact_json(state_name, "state.json")["pending_cause"] == "oversize"
    for event, options in (
        ("workflow_dispatch", {"inputs": {"head": head, "reason": check}}),
        ("pull_request_target", {"action": "synchronize", "plan_env": {"GITHUB_RUN_ATTEMPT": "2"}}),
    ):
        replay = harness.review(88, event_name=event, **options)
        assert replay.plan["decision"] == "skip" and not replay.attempts()
    assert harness.github.review_statuses(head)[-1]["state"] == "pending"
    harness.gate(88)
    assert harness.github.gate_statuses(head)[-1]["state"] != "success"


def _line(prompt: str, path: str) -> str:
    return next(row for row in prompt.splitlines() if row.startswith(f"{path} (") or row == path)


def test_a_file_list_brief_names_the_required_reads_and_a_retry_marks_the_missed_file(harness: Harness) -> None:
    harness.branch(
        "feat/large",
        {CHECKER: LARGE_CHECKER, CELLS: FILLER, NOTES: "A note about the cells.\n"},
        "add the cell table",
    )
    harness.github.open_pull(81, "feat/large")
    harness.script_omp([READ_CHECKER, FULL_READ])

    run = harness.review(81)

    assert run.plan["brief_mode"] == "file-list"
    assert run.plan["evidence_files"] == [CELLS, CHECKER]
    first, second = harness.omp_prompts()
    required, _, others = first.partition("BEGIN CHANGE DATA")[2].partition("Not required reads")
    assert REQUIRED_READS_HEADER.strip() in required
    assert CHECKER in required and CELLS in required and NOTES not in required
    assert NOTES in others
    assert FEEDBACK_NONE in first and UNREAD_MARK not in _line(first, CELLS)
    assert UNREAD_MARK in _line(second, CELLS) and UNREAD_MARK not in _line(second, CHECKER)
    assert f"{FEEDBACK}{retry_note(1)}" in second
    assert CELLS not in second.partition(FEEDBACK)[2].partition("\n")[0]
    attempts = run.attempts()
    assert [(item["outcome"], (item["absence"] or {}).get("kind")) for item in attempts] == [
        ("absent", "incomplete"),
        ("verdict", None),
    ]
    assert attempts[0]["absence"]["unread"] == [CELLS]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["success"]


def test_the_next_reviewer_after_two_incomplete_attempts_gets_a_brief_without_the_retry_marks(
    harness: Harness,
) -> None:
    head = harness.branch("feat/large", {CHECKER: LARGE_CHECKER, CELLS: FILLER}, "add the cell table")
    harness.github.open_pull(82, "feat/large")
    harness.script_omp([SHIP, SHIP, FULL_READ])

    run = harness.review(82)

    first, retry, escalated = harness.omp_prompts()
    assert FEEDBACK_NONE in first and FEEDBACK_NONE not in retry and UNREAD_MARK in _line(retry, CELLS)
    assert FEEDBACK_NONE in escalated and UNREAD_MARK not in _line(escalated, CELLS)
    assert [(item["reviewer"], item["outcome"]) for item in run.attempts()] == [
        ("medium", "absent"),
        ("medium", "absent"),
        ("large", "verdict"),
    ]
    assert [item["state"] for item in harness.github.review_statuses(head)] == ["success"]


def _large_review(
    harness: Harness, pr: int, extra: dict[str, str | bytes], plan_env: dict[str, str] | None = None
) -> ReviewRun:
    harness.branch(f"feat/exempt-{pr}", {CHECKER: LARGE_CHECKER, **extra}, "change the checker and its companions")
    harness.github.open_pull(pr, f"feat/exempt-{pr}")
    harness.script_omp([READ_CHECKER])
    return harness.review(pr, plan_env=plan_env)


def test_a_content_confirmed_font_is_exempt_from_the_required_reads(harness: Harness) -> None:
    run = _large_review(harness, 83, {FONT: BINARY})

    assert run.plan["evidence_files"] == [FONT, CHECKER]
    assert [(item["outcome"], item["absence"]) for item in run.attempts()] == [("verdict", None)]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["success"]


@pytest.mark.parametrize(
    ("path", "content"),
    [(LOGO, BINARY), (FAKE_FONT, "a text file that only carries a font name\n")],
    ids=["image", "text-named-like-a-font"],
)
def test_a_binary_that_is_not_a_confirmed_font_still_needs_a_read(
    harness: Harness, path: str, content: str | bytes
) -> None:
    run = _large_review(harness, 84, {path: content})

    assert path in run.plan["evidence_files"]
    assert [item["absence"]["kind"] for item in run.attempts()] == ["incomplete"] * 5
    assert path in run.attempts()[0]["absence"]["detail"]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["pending"]


def test_prose_is_exempt_only_when_it_is_not_source_or_soundness(harness: Harness) -> None:
    (harness.trusted / ".github" / "inert-paths.txt").write_text(INERT_WITHOUT_MARKDOWN, encoding="utf-8")

    run = _large_review(harness, 85, {GUIDE: "How the checker is used.\n"})

    assert run.plan["evidence_files"] == [CHECKER, GUIDE]
    assert [(item["outcome"], item["absence"]) for item in run.attempts()] == [("verdict", None)]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["success"]


def test_soundness_prose_and_source_stay_required(harness: Harness) -> None:
    readme = "benchbox/core/equivalence/README.md"
    run = _large_review(harness, 86, {readme: "How equality is decided.\n"})

    assert readme in run.plan["evidence_files"]
    assert [item["absence"]["kind"] for item in run.attempts()] == ["incomplete"] * 5
    assert readme in run.attempts()[0]["absence"]["detail"]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["pending"]


def test_a_branch_cannot_add_its_own_exemption(harness: Harness) -> None:
    policy = yaml.safe_load((ALPHA_ROOT / ".github" / "review.yml").read_text(encoding="utf-8"))
    policy.setdefault("evidence", {}).setdefault("exempt_paths", []).append("assets/*.dat")
    widened = yaml.safe_dump(policy, sort_keys=False)

    run = _large_review(harness, 87, {".github/review.yml": widened, "assets/table.dat": "1,2,3\n"})

    assert "assets/table.dat" in run.plan["evidence_files"]
    assert [item["absence"]["kind"] for item in run.attempts()] == ["incomplete"] * 5
    assert "assets/table.dat" in run.attempts()[0]["absence"]["detail"]
    assert [item["state"] for item in harness.github.review_statuses(run.plan["head_sha"])] == ["pending"]
