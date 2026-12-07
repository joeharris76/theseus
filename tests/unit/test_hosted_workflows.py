from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer._vendor import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
EXAMPLES = ROOT / "examples" / "consumer" / ".github" / "workflows"
CALLEES = ("review.yml", "gate.yml")
SECRET_JOBS = {"review.yml": ("review", "sweep", "health", "publish"), "gate.yml": ("gate", "sweep")}
FULL_SHA = re.compile(r"[0-9a-f]{40}")
SECRET = re.compile(r"secrets\.(\w+)")
PLACEHOLDER = "THESEUS_COMMIT_SHA"
PERMISSION_RANK = {"none": 0, "read": 1, "write": 2}


def load(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["on"] = document.pop(True, document.get("on"))
    return document


def steps_of(document: dict[str, Any], job: str) -> list[dict[str, Any]]:
    return document["jobs"][job]["steps"]


def step_named(document: dict[str, Any], job: str, name: str) -> dict[str, Any]:
    return next(step for step in steps_of(document, job) if step["name"] == name)


def index_of(document: dict[str, Any], job: str, name: str) -> int:
    return [step["name"] for step in steps_of(document, job)].index(name)


def all_steps(document: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [(job, step) for job, body in document["jobs"].items() for step in body.get("steps", [])]


@pytest.fixture(params=CALLEES)
def callee(request: pytest.FixtureRequest) -> tuple[str, dict[str, Any]]:
    return request.param, load(WORKFLOWS / request.param)


def test_the_attempt_and_capture_artifacts_are_retained_for_thirty_days() -> None:
    document = load(WORKFLOWS / "review.yml")
    uploads = {
        step["with"]["name"]: step["with"]["retention-days"]
        for _, step in all_steps(document)
        if step.get("uses", "").startswith("actions/upload-artifact@")
    }
    attempts = {name: days for name, days in uploads.items() if name.startswith("review-verdict-attempt-")}
    assert sorted(attempts) == [f"review-verdict-attempt-{number}" for number in range(1, 6)]
    assert set(attempts.values()) == {30}
    assert uploads["review-verdict-capture"] == 30


def test_every_action_in_every_workflow_is_pinned_to_a_full_commit_sha() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for _, step in all_steps(load(path)):
            if "uses" in step:
                _, _, ref = step["uses"].partition("@")
                assert FULL_SHA.fullmatch(ref), f"{path.name}: {step['uses']}"


def test_the_callees_are_workflow_call_only_without_workflow_level_concurrency(
    callee: tuple[str, dict[str, Any]],
) -> None:
    name, document = callee
    assert set(document["on"]) == {"workflow_call"}
    assert document["permissions"] == {}
    assert "concurrency" not in document
    assert "run-name" not in document
    assert {job for job, body in document["jobs"].items() if "concurrency" in body} == (
        {"gate"} if name == "gate.yml" else {"publish"}
    )


def test_no_callee_asks_for_an_oidc_token_inherits_secrets_or_runs_on_a_candidate_trigger(
    callee: tuple[str, dict[str, Any]],
) -> None:
    name, document = callee
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert "id-token" not in text
    assert all(line.strip() != "secrets: inherit" for line in text.splitlines())
    assert all("secrets" not in body for body in document["jobs"].values())
    assert "pull_request_target" not in yaml.safe_dump(document["on"])
    for body in document["jobs"].values():
        assert set(body.get("permissions", {})) <= {"actions", "contents", "pull-requests"}


def test_the_guard_job_is_read_only_with_no_environment_or_secrets(callee: tuple[str, dict[str, Any]]) -> None:
    name, document = callee
    guard = document["jobs"]["guard"]
    expected = {"contents": "read", **({"pull-requests": "read"} if name == "gate.yml" else {})}
    assert guard["permissions"] == expected
    assert "environment" not in guard
    assert "secrets." not in yaml.safe_dump(guard)
    for job, body in document["jobs"].items():
        if job != "guard":
            assert body.get("needs") == (["guard", "review"] if job == "publish" else "guard")
    command = step_named(document, "guard", guard["steps"][0]["name"])["run"]
    assert "[0-9a-f]{40}" in command
    assert "GATED_BASE" in guard["steps"][0]["env"]
    assert "$REPOSITORY/.github/workflows/$CALLER_WORKFLOW@" in command
    assert "github.workflow_ref" in guard["steps"][0]["env"]["WORKFLOW_REF"]


LOCK_STEP = "Refuse a pin that differs from the trusted consumer lock"
LOCK_CHECKOUT = "Check out the trusted copy of the consumer lock"
LOCK_FILE = ".github/theseus-lock.json"
PIN_A = "a" * 40
PIN_B = "b" * 40
TRUSTED_LOCK_REF = {"review.yml": "${{ github.sha }}", "gate.yml": "${{ steps.base.outputs.base }}"}


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _commit_lock(root: Path, lock: dict[str, str] | None) -> str:
    target = root / LOCK_FILE
    if lock is None:
        (root / "marker").write_text("no lock", encoding="utf-8")
    else:
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(lock), encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "state")
    return _git(root, "rev-parse", "HEAD")


def _pin_lock(workflow: str, source: str | None = None) -> dict[str, str]:
    return {"workflow_sha": workflow, "source_commit": source or workflow}


def _lock_check(name: str, root: Path, pin: str) -> subprocess.CompletedProcess[str]:
    document = load(WORKFLOWS / name)
    run = step_named(document, "guard", LOCK_STEP)["run"]
    return subprocess.run(
        ["bash", "-c", run],
        cwd=root.parent,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "THESEUS_REF": pin,
            "HOME": str(root.parent),
            "GITHUB_OUTPUT": str(root.parent / "github-output"),
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def trusted(tmp_path: Path) -> Path:
    root = tmp_path / "trusted"
    root.mkdir()
    _git(root, "init", "-q")
    return root


@pytest.mark.parametrize("name", CALLEES)
def test_the_guard_runs_when_the_pin_equals_the_trusted_lock_workflow_sha_and_source_commit(
    name: str, trusted: Path
) -> None:
    _commit_lock(trusted, _pin_lock(PIN_A))
    done = _lock_check(name, trusted, PIN_A)
    assert done.returncode == 0, done.stderr
    written = (trusted.parent / "github-output").read_text(encoding="utf-8")
    assert written == f"trusted_commit={_git(trusted, 'rev-parse', 'HEAD')}\n"


@pytest.mark.parametrize("name", CALLEES)
def test_the_guard_refuses_a_pin_that_differs_from_the_lock_workflow_sha(name: str, trusted: Path) -> None:
    _commit_lock(trusted, _pin_lock(PIN_A))
    done = _lock_check(name, trusted, PIN_B)
    assert done.returncode == 2
    assert f"theseus_ref {PIN_B} is not the trusted lock workflow_sha {PIN_A}" in done.stderr


@pytest.mark.parametrize("name", CALLEES)
def test_the_guard_refuses_a_lock_whose_source_commit_differs_from_the_pin(name: str, trusted: Path) -> None:
    _commit_lock(trusted, _pin_lock(PIN_A, PIN_B))
    done = _lock_check(name, trusted, PIN_A)
    assert done.returncode == 2
    assert f"source_commit {PIN_B}" in done.stderr


@pytest.mark.parametrize("name", CALLEES)
def test_the_guard_refuses_when_the_trusted_commit_has_no_lock(name: str, trusted: Path) -> None:
    _commit_lock(trusted, None)
    done = _lock_check(name, trusted, PIN_A)
    assert done.returncode == 2
    assert "no .github/theseus-lock.json at trusted commit" in done.stderr


@pytest.mark.parametrize("name", CALLEES)
@pytest.mark.parametrize("raw", ["not json", "[]", '{"workflow_sha": "' + PIN_A + '"}'])
def test_the_guard_refuses_an_unreadable_or_incomplete_lock(name: str, raw: str, trusted: Path) -> None:
    (trusted / ".github").mkdir()
    (trusted / LOCK_FILE).write_text(raw, encoding="utf-8")
    _git(trusted, "add", "-A")
    _git(trusted, "commit", "-q", "-m", "state")
    done = _lock_check(name, trusted, PIN_A)
    assert done.returncode == 2
    assert "trusted consumer lock is unreadable" in done.stderr


@pytest.mark.parametrize("name", CALLEES)
def test_a_pull_request_head_lock_with_a_matching_pin_does_not_satisfy_the_guard(name: str, trusted: Path) -> None:
    base = _commit_lock(trusted, _pin_lock(PIN_A))
    _commit_lock(trusted, _pin_lock(PIN_B))
    _git(trusted, "checkout", "-q", base)
    assert json.loads((trusted / LOCK_FILE).read_text(encoding="utf-8"))["workflow_sha"] == PIN_A
    done = _lock_check(name, trusted, PIN_B)
    assert done.returncode == 2
    assert f"workflow_sha {PIN_A}" in done.stderr


def test_the_guard_reads_the_lock_from_the_trusted_commit_object_not_the_working_tree(trusted: Path) -> None:
    _commit_lock(trusted, _pin_lock(PIN_A))
    (trusted / LOCK_FILE).write_text(json.dumps(_pin_lock(PIN_B)), encoding="utf-8")
    assert _lock_check("review.yml", trusted, PIN_B).returncode == 2
    assert _lock_check("review.yml", trusted, PIN_A).returncode == 0


@pytest.mark.parametrize("name", CALLEES)
def test_the_lock_comes_from_the_trusted_ref_and_precedes_nothing_secret_bearing(name: str) -> None:
    document = load(WORKFLOWS / name)
    checkout = step_named(document, "guard", LOCK_CHECKOUT)
    assert checkout["with"]["ref"] == TRUSTED_LOCK_REF[name]
    assert "pull_request" not in checkout["with"]["ref"] and "head" not in checkout["with"]["ref"]
    assert checkout["with"]["path"] == "trusted"
    assert checkout["with"]["persist-credentials"] is False
    names = [step["name"] for step in steps_of(document, "guard")]
    assert names.index(LOCK_CHECKOUT) < names.index(LOCK_STEP)
    assert names[0] == "Refuse a malformed pin or a foreign caller"
    assert step_named(document, "guard", LOCK_STEP)["env"] == {"THESEUS_REF": "${{ inputs.theseus_ref }}"}
    assert "inputs.theseus_ref" in yaml.safe_dump(step_named(document, "guard", LOCK_STEP))
    for job, body in document["jobs"].items():
        if job != "guard":
            assert "guard" in body["needs"]


@pytest.mark.parametrize("name", CALLEES)
def test_a_refused_guard_writes_no_trusted_commit_output(name: str, trusted: Path) -> None:
    _commit_lock(trusted, _pin_lock(PIN_A))
    assert _lock_check(name, trusted, PIN_B).returncode == 2
    assert not (trusted.parent / "github-output").exists()


def test_the_lock_never_travels_through_the_environment() -> None:
    for name in CALLEES:
        step = step_named(load(WORKFLOWS / name), "guard", LOCK_STEP)
        assert "LOCK_JSON" not in step["run"] and "export" not in step["run"]
        assert set(step["env"]) == {"THESEUS_REF"}


def test_the_guard_exports_the_resolved_trusted_commit_and_the_gate_jobs_check_out_exactly_it() -> None:
    outputs = {
        "trusted_commit": "${{ steps.lock.outputs.trusted_commit }}",
        "gated": "${{ steps.base.outputs.gated }}",
        "base": "${{ steps.base.outputs.base }}",
    }
    gate = load(WORKFLOWS / "gate.yml")
    assert gate["jobs"]["guard"]["outputs"] == {**outputs, "head": "${{ steps.head.outputs.sha }}"}
    assert step_named(gate, "guard", LOCK_STEP)["id"] == "lock"
    for job in ("gate", "sweep"):
        checkout = step_named(gate, job, "Check out the trusted gated-branch copy")
        expected = "steps.live.outputs.sha || " if job == "gate" else ""
        assert checkout["with"]["ref"] == "${{ " + expected + "needs.guard.outputs.trusted_commit }}"
        assert "gated_base" not in checkout["with"]["ref"]
    review = load(WORKFLOWS / "review.yml")
    assert review["jobs"]["guard"]["outputs"] == outputs


def test_secrets_are_read_only_in_jobs_bound_to_the_caller_environment(callee: tuple[str, dict[str, Any]]) -> None:
    name, document = callee
    for job, body in document["jobs"].items():
        mentions = SECRET.findall(yaml.safe_dump(body))
        if job in SECRET_JOBS[name]:
            assert body["environment"] == "${{ inputs.environment }}"
            assert mentions
        else:
            assert mentions == [], job
    assert set(document["on"]["workflow_call"]) == {"inputs", "secrets"}


def test_job_level_env_holds_only_derived_booleans_and_the_policy_path(callee: tuple[str, dict[str, Any]]) -> None:
    name, document = callee
    for job in SECRET_JOBS[name]:
        for key, value in document["jobs"][job]["env"].items():
            allowed = {"HAS_APP", "HAS_TAILNET", "REPO", "POLICY_PATH", "REVIEW_TRUSTED_BASE"}
            assert key in (allowed | {"PR_NUMBER"} if job == "publish" else allowed), key
            if "secrets." in value:
                assert value.endswith(" != '' }}") or " != '' && " in value, (key, value)


def test_every_checkout_drops_credentials_and_the_candidate_checkout_names_no_secret() -> None:
    for name in CALLEES:
        document = load(WORKFLOWS / name)
        for job, step in all_steps(document):
            if str(step.get("uses", "")).startswith("actions/checkout"):
                assert step["with"]["persist-credentials"] is False, (name, job, step["name"])
    review = load(WORKFLOWS / "review.yml")
    head = step_named(review, "review", "Check out the pull request head for reading only")
    assert head["with"]["path"] == "workspace"
    assert "secrets." not in yaml.safe_dump(head)
    assert "env" not in head


def test_the_reviewer_pin_comes_from_the_trusted_base_commit_and_precedes_every_reviewer_step() -> None:
    review = load(WORKFLOWS / "review.yml")
    names = [step["name"] for step in steps_of(review, "review")]
    pin = step_named(review, "review", "Install the reviewer pin from the trusted base lock")
    trusted = step_named(review, "review", "Check out the trusted gated-branch copy")
    assert trusted["with"]["ref"] == "${{ github.sha }}"
    assert pin["env"]["TRUSTED_SHA"] == "${{ github.sha }}"
    assert '--repo trusted --commit "$TRUSTED_SHA"' in pin["run"]
    assert "latest" not in pin["run"] and "HEAD" not in pin["run"]
    assert names.index(pin["name"]) < names.index("Prepare the review")
    assert names.index("Check out the pull request head for reading only") > names.index(pin["name"])
    for _, step in all_steps(review):
        if "run" in step and step["name"] not in (
            pin["name"],
            "Install the gate pin from the current gated-branch lock",
            "Install the publication pin from the verified policy commit",
        ):
            assert "bootstrap.py" not in step["run"] and "BOOTSTRAP" not in step["run"]
    bootstrap = step_named(review, "review", "Check out the pinned Theseus bootstrap")
    assert bootstrap["with"]["ref"] == "${{ inputs.theseus_ref }}"
    assert bootstrap["with"]["sparse-checkout"] == "src/theseus_reviewer/bootstrap.py"


def test_the_gate_pin_resolves_the_current_gated_tip_into_a_separate_install_and_process() -> None:
    review = load(WORKFLOWS / "review.yml")
    checkout = step_named(review, "review", "Check out the current gated-branch gate")
    pin = step_named(review, "review", "Install the gate pin from the current gated-branch lock")
    publish = step_named(review, "review", "Post the result")
    reviewer = step_named(review, "review", "Install the reviewer pin from the trusted base lock")
    assert checkout["with"]["ref"] == "${{ needs.guard.outputs.base }}"
    assert checkout["with"]["path"] == "gate"
    assert "git -C gate rev-parse HEAD" in pin["run"]
    assert '--repo gate --commit "$GATE_SHA"' in pin["run"]
    assert "GITHUB_PATH" not in pin["run"]
    assert pin["env"]["INSTALL_CACHE"] != reviewer["env"]["INSTALL_CACHE"]
    assert pin["continue-on-error"] is True
    assert publish["env"]["THESEUS_GATE_COMMAND"] == "${{ steps.gate_pin.outputs.command }}"
    assert publish["env"]["THESEUS_GATE_ROOT"] == "${{ github.workspace }}/gate"
    assert set(publish["env"]) == {
        "GH_TOKEN",
        "CHECKS_TOKEN",
        "ISSUES_TOKEN",
        "JOB_TOKEN",
        "THESEUS_GATE_COMMAND",
        "THESEUS_GATE_ROOT",
    }
    names = [step["name"] for step in steps_of(review, "review")]
    assert names.index(checkout["name"]) < names.index(pin["name"]) < names.index(publish["name"])


def test_the_app_is_minted_only_after_the_reviewer_has_run_and_the_result_is_finalised() -> None:
    review = load(WORKFLOWS / "review.yml")
    names = [step["name"] for step in steps_of(review, "review")]
    mint = names.index("Mint the App token")
    for name in names:
        step = step_named(review, "review", name)
        if "REVIEW_APP" in yaml.safe_dump(step):
            assert name in {
                "Mint the App token",
                "Mint the check-run token",
                "Mint the classifier issue token",
                APP_REFUSAL,
            }
    assert mint > max(i for i, name in enumerate(names) if "attempt loop" in name or "Run the attempt" in name)
    assert mint > names.index("Decide the verdict and redact every secret value from the results")
    assert mint < names.index("Post the result")
    checks = step_named(review, "review", "Mint the check-run token")
    assert checks["continue-on-error"] is True and checks["with"]["permission-checks"] == "write"
    assert set(checks["with"]) == {"app-id", "private-key", "permission-checks"}
    assert names.index("Mint the check-run token") < names.index("Post the result")
    issues = step_named(review, "review", "Mint the classifier issue token")
    assert issues["continue-on-error"] is True and set(issues["with"]) == {"app-id", "private-key", "permission-issues"}
    assert issues["with"]["permission-issues"] == "write" and "classifier_issue == 'true'" in issues["if"]
    assert mint < names.index("Mint the classifier issue token") < names.index("Post the result")
    assert "REVIEW_APP_PRIVATE_KEY" not in yaml.safe_dump(
        [step.get("env") for _, step in all_steps(review) if "env" in step]
    )


def test_gateway_and_provider_secrets_reach_only_the_phases_that_use_them() -> None:
    review = load(WORKFLOWS / "review.yml")
    gateway = {"REVIEW_GATEWAY_TOKEN", "REVIEW_GATEWAY_URL"}
    for step in steps_of(review, "review"):
        used = set(SECRET.findall(yaml.safe_dump(step.get("env", {}))))
        if used & gateway:
            assert step["name"].startswith(("Run the attempt loop", "Resume the attempt loop", "Decide the verdict"))
    for step in steps_of(review, "review"):
        if step["name"].startswith(("Check out", "Install", "Upload", "Record", "Fail", "Dispatch")):
            assert not SECRET.findall(yaml.safe_dump(step.get("env", {})))


def test_every_reviewer_phase_runs_theseus_with_the_trusted_policy_from_the_trusted_checkout() -> None:
    review = load(WORKFLOWS / "review.yml")
    for step in steps_of(review, "review"):
        if "drive" in step.get("run", ""):
            assert re.fullmatch(r'theseus drive --policy "\$POLICY_PATH" \w+', step["run"].strip()), step["name"]
            assert step["working-directory"] == "trusted"


def test_a_gate_failure_ends_the_run_after_the_state_and_dispatch_steps_have_run() -> None:
    review = load(WORKFLOWS / "review.yml")
    names = [step["name"] for step in steps_of(review, "review")]
    failing = step_named(review, "review", "Fail the run when the gate was not posted from it")
    assert names[-1] == failing["name"]
    assert failing["if"] == "always() && steps.publish.outputs.gate_failed == 'true'"
    assert names.index("Dispatch the gate for the reviewed head") < len(names) - 1


def test_the_bridge_matches_the_review_workflow_name_not_its_file_name() -> None:
    gate = load(WORKFLOWS / "gate.yml")
    inputs = gate["on"]["workflow_call"]["inputs"]
    condition = gate["jobs"]["bridge"]["if"]
    assert inputs["review_workflow_name"]["default"] == "review-request"
    assert "github.event.workflow_run.name == inputs.review_workflow_name" in condition
    assert "github.event.workflow_run.repository.full_name == github.repository" in condition
    assert "path" not in condition
    assert "secrets." not in yaml.safe_dump(gate["jobs"]["bridge"])
    assert "environment" not in gate["jobs"]["bridge"]
    steps = steps_of(gate, "bridge")
    assert [step["uses"].partition("@")[0] for step in steps if "uses" in step] == ["actions/checkout"]
    assert steps[0]["with"]["ref"] == "${{ inputs.theseus_ref }}"
    assert steps[0]["with"]["sparse-checkout"] == "src/theseus_reviewer/bases.py"


def test_the_review_and_gate_jobs_run_only_for_a_gated_ref_resolved_by_the_guard() -> None:
    review = load(WORKFLOWS / "review.yml")
    gate = load(WORKFLOWS / "gate.yml")
    for document, job in ((review, "review"), (review, "sweep"), (review, "health"), (gate, "gate"), (gate, "sweep")):
        assert "needs.guard.outputs.gated == 'true'" in document["jobs"][job]["if"], job
        assert "inputs.gated_base" not in document["jobs"][job]["if"], job
    for document in (review, gate):
        assert "if" not in document["jobs"]["guard"]


def test_the_guard_resolves_gated_bases_with_the_pinned_matcher_before_any_trusted_checkout() -> None:
    for name in CALLEES:
        document = load(WORKFLOWS / name)
        names = [step["name"] for step in steps_of(document, "guard")]
        matcher = step_named(document, "guard", "Check out the pinned Theseus base matcher")
        resolve = step_named(document, "guard", "Resolve whether this ref is a gated base")
        assert matcher["with"]["ref"] == "${{ inputs.theseus_ref }}"
        assert matcher["with"]["sparse-checkout"] == "src/theseus_reviewer/bases.py"
        assert resolve["id"] == "base"
        assert resolve["env"] == {
            "GATED_BASES": "${{ inputs.gated_base }}",
            "EVENT_NAME": "${{ github.event_name }}",
            "CURRENT_REF": "${{ github.ref }}",
        }
        assert resolve["run"] == "python3 -I -S theseus-bootstrap/src/theseus_reviewer/bases.py resolve"
        assert names.index(matcher["name"]) < names.index(resolve["name"]) < names.index(LOCK_CHECKOUT)
        assert step_named(document, "guard", LOCK_CHECKOUT)["if"] == "steps.base.outputs.gated == 'true'"
        assert step_named(document, "guard", LOCK_STEP)["if"] == "steps.base.outputs.gated == 'true'"


def test_a_gate_comment_on_another_gated_bases_pull_request_is_handed_to_that_bases_workflow() -> None:
    gate = load(WORKFLOWS / "gate.yml")
    handoff = step_named(gate, "gate", "Hand a comment on another gated base's pull request to that base's workflow")
    assert handoff["if"] == "github.event_name == 'issue_comment' && steps.resolve.outputs.pr != ''"
    assert handoff["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert handoff["env"]["REVIEW_TRUSTED_BASE"] == "${{ needs.guard.outputs.base }}"
    assert 'check "$GATED_BASES" "$PR_BASE"' in handoff["run"]
    assert 'gh workflow run "$CALLER_WORKFLOW" --repo "$REPO" --ref "$PR_BASE"' in handoff["run"]
    assert gate["jobs"]["gate"]["permissions"]["actions"] == "write"
    bootstrap = step_named(gate, "gate", "Check out the pinned Theseus bootstrap")
    assert "src/theseus_reviewer/bases.py" in bootstrap["with"]["sparse-checkout"]
    names = [step["name"] for step in steps_of(gate, "gate")]
    assert names.index("Resolve the pull request") < names.index(handoff["name"]) < names.index("Mint the App token")


def test_every_python_phase_of_a_gated_job_knows_the_base_its_policy_was_read_from() -> None:
    review = load(WORKFLOWS / "review.yml")
    for job in ("sweep", "health", "review"):
        assert review["jobs"][job]["env"]["REVIEW_TRUSTED_BASE"] == "${{ needs.guard.outputs.base }}"
    gate = load(WORKFLOWS / "gate.yml")
    assert step_named(gate, "gate", "Post the gate for the head")["env"]["REVIEW_TRUSTED_BASE"] == (
        "${{ needs.guard.outputs.base }}"
    )
    sweep = step_named(gate, "sweep", "Gate every open pull request targeting a gated branch")
    assert sweep["env"]["REVIEW_TRUSTED_BASE"] == "${{ needs.guard.outputs.base }}"


def callee_needs(callee_name: str) -> dict[str, str]:
    needed: dict[str, str] = {}
    for body in load(WORKFLOWS / callee_name)["jobs"].values():
        for key, level in body.get("permissions", {}).items():
            if PERMISSION_RANK[level] > PERMISSION_RANK[needed.get(key, "none")]:
                needed[key] = level
    return needed


@pytest.mark.parametrize(
    ("example", "callee_name", "name", "group"),
    [
        ("review-verdict.yml", "review.yml", "review-verdict", "review-verdict-"),
        ("review-gate.yml", "gate.yml", "review-gate", "review-gate-"),
    ],
)
def test_the_example_callers_keep_protocol_names_pin_the_callee_and_grant_the_permission_ceiling(
    example: str, callee_name: str, name: str, group: str
) -> None:
    caller = load(EXAMPLES / example)
    assert caller["name"] == name
    assert caller["permissions"] == {}
    assert caller["concurrency"]["group"].startswith(group)
    assert set(caller["on"]) >= {"schedule", "workflow_dispatch", "pull_request_target"}
    (job,) = caller["jobs"].values()
    declared_secrets = load(WORKFLOWS / callee_name)["on"]["workflow_call"]["secrets"]
    assert job["secrets"] != "inherit" and "steps" not in job
    assert job["secrets"] == {name: f"${{{{ secrets.{name} }}}}" for name in declared_secrets}
    uses, _, ref = job["uses"].partition("@")
    assert uses == f"joeharris76/theseus/.github/workflows/{callee_name}"
    assert ref == job["with"]["theseus_ref"] == PLACEHOLDER
    assert job["with"]["environment"] == "review" and job["with"]["gated_base"] == "main"
    declared = set(load(WORKFLOWS / callee_name)["on"]["workflow_call"]["inputs"])
    assert set(job["with"]) <= declared
    required = {
        key for key, spec in load(WORKFLOWS / callee_name)["on"]["workflow_call"]["inputs"].items() if spec["required"]
    }
    assert required <= set(job["with"])
    for key, level in callee_needs(callee_name).items():
        assert PERMISSION_RANK[job["permissions"].get(key, "none")] >= PERMISSION_RANK[level], key


def test_the_example_callers_use_distinct_noncolliding_concurrency_groups() -> None:
    groups = {
        load(EXAMPLES / name)["concurrency"]["group"].split("${{")[0].strip('"')
        for name in ("review-verdict.yml", "review-gate.yml")
    }
    assert groups == {"review-verdict-", "review-gate-"}
    assert "ci-" not in "".join(groups)


def test_the_example_bridge_trigger_names_the_workflow_that_the_review_event_caller_declares() -> None:
    gate = load(EXAMPLES / "review-gate.yml")
    review = load(EXAMPLES / "review-request.yml")
    assert gate["on"]["workflow_run"]["workflows"] == [review["name"]] == ["review-request"]
    assert gate["on"]["workflow_run"]["types"] == ["completed"]
    assert review["permissions"] == {}
    assert set(review["on"]) == {"pull_request_review"}
    assert not any("uses" in step or "secrets." in yaml.safe_dump(step) for _, step in all_steps(review))
    assert (
        load(WORKFLOWS / "gate.yml")["on"]["workflow_call"]["inputs"]["review_workflow_name"]["default"]
        == review["name"]
    )


def test_the_callee_caller_workflow_defaults_match_the_example_file_names() -> None:
    review_inputs = load(WORKFLOWS / "review.yml")["on"]["workflow_call"]["inputs"]
    gate_inputs = load(WORKFLOWS / "gate.yml")["on"]["workflow_call"]["inputs"]
    assert (
        review_inputs["caller_workflow"]["default"] == "review-verdict.yml"
        and (EXAMPLES / "review-verdict.yml").is_file()
    )
    assert gate_inputs["caller_workflow"]["default"] == "review-gate.yml" and (EXAMPLES / "review-gate.yml").is_file()


GUARD_STEP = "Refuse a malformed pin or a foreign caller"


def _guard_with_tag(tag: str, **inputs: str) -> subprocess.CompletedProcess[str]:
    run = step_named(load(WORKFLOWS / "review.yml"), "guard", GUARD_STEP)["run"]
    return subprocess.run(
        ["bash", "-c", run],
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "THESEUS_REF": "a" * 40,
            "GATED_BASE": "main",
            "CALLER_WORKFLOW": "review-verdict.yml",
            "TAILSCALE_TAG": tag,
            "WORKFLOW_REF": "o/r/.github/workflows/review-verdict.yml@refs/heads/main",
            "REPOSITORY": "o/r",
            "EVENT_NAME": "push",
            "CURRENT_REF": "refs/heads/main",
            **inputs,
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("inputs", "code"),
    [
        ({"SWEEP_INPUT": "true"}, 0),
        ({"SWEEP_INPUT": "false", "PR_INPUT": "7", "HEAD_INPUT": "a" * 40}, 0),
        ({"SWEEP_INPUT": "true", "PR_INPUT": "7"}, 2),
        ({"SWEEP_INPUT": "true", "HEAD_INPUT": "a" * 40}, 2),
    ],
)
def test_the_guard_refuses_a_sweep_dispatch_that_names_a_pull_request(inputs: dict[str, str], code: int) -> None:
    result = _guard_with_tag("tag:review-ci", **inputs)
    assert result.returncode == code, result.stderr
    if code:
        assert "a sweep dispatch must not name a pull request or head" in result.stderr


def test_a_sweep_dispatch_run_title_never_names_a_pull_request() -> None:
    title = load(EXAMPLES / "review-verdict.yml")["run-name"]
    assert "pr=${{ (inputs.sweep && 'sweep') ||" in title
    assert "${{ !inputs.sweep && (github.event.pull_request.head.sha || inputs.head)" in title


def test_the_guard_reads_the_sweep_pr_and_head_inputs_only_from_a_workflow_dispatch() -> None:
    env = step_named(load(WORKFLOWS / "review.yml"), "guard", GUARD_STEP)["env"]
    dispatch = "github.event_name == 'workflow_dispatch' && "
    assert env["SWEEP_INPUT"] == "${{ " + dispatch + "format('{0}', github.event.inputs.sweep) || '' }}"
    assert env["PR_INPUT"] == "${{ " + dispatch + "github.event.inputs.pr || '' }}"
    assert env["HEAD_INPUT"] == "${{ " + dispatch + "github.event.inputs.head || '' }}"


def test_the_review_callee_requires_a_tailscale_tag_and_has_no_default_identity() -> None:
    document = load(WORKFLOWS / "review.yml")
    spec = document["on"]["workflow_call"]["inputs"]["tailscale_tag"]
    assert spec["required"] is True and spec["type"] == "string" and "default" not in spec
    assert step_named(document, "guard", GUARD_STEP)["env"]["TAILSCALE_TAG"] == "${{ inputs.tailscale_tag }}"
    join = step_named(document, "review", "Join the tailnet to reach the credential gateway")
    assert join["with"]["tags"] == "${{ inputs.tailscale_tag }}"
    assert "tag:" not in yaml.safe_dump(document["jobs"]).replace("tag:[a-z0-9-]", "")


@pytest.mark.parametrize("tag", ["tag:review-ci", "tag:theseus-ci", "tag:a1-b2"])
def test_the_guard_accepts_a_well_formed_tailscale_tag(tag: str) -> None:
    assert _guard_with_tag(tag).returncode == 0


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "review-ci",
        "tag:",
        "tag:Review",
        "tag:a_b",
        "tag:a b",
        "tag:a,tag:b",
        "tag:a\nx",
        "tag:a\n",
        "tag:ok\ntag:evil",
    ],
)
def test_the_guard_refuses_a_malformed_tailscale_tag(tag: str) -> None:
    result = _guard_with_tag(tag)
    assert result.returncode == 2
    assert "tailscale_tag must match" in result.stderr


APP_REFUSAL = "Refuse a caller that did not pass the App secrets"
OPTIONAL_SECRETS = frozenset({"OPENAI_API_KEY"})
APP_JOBS = [("review.yml", "sweep"), ("review.yml", "review"), ("gate.yml", "gate"), ("gate.yml", "sweep")]


@pytest.mark.parametrize(("name", "job"), APP_JOBS)
def test_a_secret_bearing_job_fails_loudly_first_when_the_app_secrets_are_empty(name: str, job: str) -> None:
    document = load(WORKFLOWS / name)
    first = steps_of(document, job)[0]
    assert first["name"] == APP_REFUSAL
    assert first["if"] == "env.HAS_APP != 'true'"
    result = subprocess.run(
        ["bash", "-c", first["run"]],
        env={"PATH": "/usr/bin:/bin", "ENVIRONMENT": "review"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout.startswith("::error::")
    assert "environment review" in result.stdout
    declared = document["on"]["workflow_call"]["secrets"]
    assert all(secret in result.stdout for secret in declared if secret not in OPTIONAL_SECRETS)
    assert "inherit" not in result.stdout
    assert "map each secret by name" in result.stdout
    assert "non-empty values" in result.stdout


def test_the_gate_no_longer_has_a_quiet_path_without_the_app() -> None:
    text = (WORKFLOWS / "gate.yml").read_text(encoding="utf-8")
    assert "--no-post" not in text
    assert "::notice::" not in text


@pytest.mark.parametrize("name", CALLEES)
def test_each_callee_declares_exactly_the_secrets_it_references_and_all_are_required(name: str) -> None:
    document = load(WORKFLOWS / name)
    declared = document["on"]["workflow_call"]["secrets"]
    referenced = set(SECRET.findall((WORKFLOWS / name).read_text(encoding="utf-8")))
    assert set(declared) == referenced
    assert all(spec["required"] is (name not in OPTIONAL_SECRETS) for name, spec in declared.items())


def test_the_callees_declare_the_secrets_the_docs_list() -> None:
    declared = load(WORKFLOWS / "review.yml")["on"]["workflow_call"]["secrets"]
    assert set(declared) == {
        "REVIEW_APP_ID",
        "REVIEW_APP_PRIVATE_KEY",
        "REVIEW_GATEWAY_TOKEN",
        "REVIEW_GATEWAY_URL",
        "TS_OAUTH_CI_CLIENT_ID",
        "TS_OAUTH_CI_SECRET",
        "TYPESAFE_API_KEY",
        "OPENAI_API_KEY",
    }
    assert set(load(WORKFLOWS / "gate.yml")["on"]["workflow_call"]["secrets"]) == {
        "REVIEW_APP_ID",
        "REVIEW_APP_PRIVATE_KEY",
    }


@pytest.mark.parametrize(
    ("example", "callee_name"), [("review-verdict.yml", "review.yml"), ("review-gate.yml", "gate.yml")]
)
def test_an_example_caller_that_maps_the_secrets_by_name_satisfies_the_callee_exactly(
    example: str, callee_name: str
) -> None:
    (job,) = load(EXAMPLES / example)["jobs"].values()
    declared = load(WORKFLOWS / callee_name)["on"]["workflow_call"]["secrets"]
    assert set(job["secrets"]) == set(declared)
    assert all(spec["required"] is (name not in OPTIONAL_SECRETS) for name, spec in declared.items())
    assert all(job["secrets"][name] == f"${{{{ secrets.{name} }}}}" for name in declared)
    inputs = load(WORKFLOWS / callee_name)["on"]["workflow_call"]["inputs"]
    required = {name for name, spec in inputs.items() if spec["required"]}
    assert required <= set(job["with"])


def test_the_review_secrets_are_the_declared_names_and_no_callee_declares_the_retired_ones() -> None:
    review = load(WORKFLOWS / "review.yml")["on"]["workflow_call"]["secrets"]
    assert {name for name in review if name.startswith("REVIEW_")} == {
        "REVIEW_APP_ID",
        "REVIEW_APP_PRIVATE_KEY",
        "REVIEW_GATEWAY_TOKEN",
        "REVIEW_GATEWAY_URL",
    }
    assert "OMP_GATEWAY_TOKEN" not in review
    for path in [*WORKFLOWS.glob("*.yml"), *EXAMPLES.glob("*.yml")]:
        text = CONTAINS.sub("", STARTS_WITH.sub("", path.read_text(encoding="utf-8")))
        assert "oracle" not in text.lower()


def test_the_tailscale_tag_is_a_required_input_without_a_default_and_keeps_its_validation() -> None:
    spec = load(WORKFLOWS / "review.yml")["on"]["workflow_call"]["inputs"]["tailscale_tag"]
    assert spec["required"] is True and "default" not in spec
    guard = steps_of(load(WORKFLOWS / "review.yml"), "guard")[0]["run"]
    assert "^tag:[a-z0-9-]+$" in guard


def test_the_default_consumer_files_and_caller_names_use_the_review_vocabulary() -> None:
    review = load(WORKFLOWS / "review.yml")["on"]["workflow_call"]["inputs"]
    gate = load(WORKFLOWS / "gate.yml")["on"]["workflow_call"]["inputs"]
    assert review["policy_path"]["default"] == gate["policy_path"]["default"] == ".github/review.yml"
    assert review["caller_workflow"]["default"] == "review-verdict.yml"
    assert gate["caller_workflow"]["default"] == "review-gate.yml"
    assert gate["review_workflow_name"]["default"] == "review-request"
    assert load(EXAMPLES / "review-request.yml")["name"] == "review-request"


COMMAND_PREFIXES = {"/review", "review adjudication:"}
STANDIN_PREFIXES = {"stand-in review: approve"}
ADJUDICATION_PREFIXES = {"review adjudication: "}
STARTS_WITH = re.compile(r"startsWith\(github\.event\.(?:comment\.body|changes\.body\.from), '([^']*)'\)")


def _prefixes(text: str) -> set[str]:
    return {item.lower() for item in STARTS_WITH.findall(text)}


def _starts(prefixes: set[str], body: str) -> bool:
    return any(body.lower().startswith(prefix) for prefix in prefixes)


def test_the_comment_expressions_group_only_exact_prefix_commands() -> None:
    for path in (WORKFLOWS / "review.yml", EXAMPLES / "review-verdict.yml"):
        text = path.read_text(encoding="utf-8")
        assert "contains(github.event.comment.body" not in text
        assert _prefixes(text) == COMMAND_PREFIXES
    prefixes = COMMAND_PREFIXES
    for body in (
        "/review",
        "/Review",
        "Review adjudication: WITHDRAW D1 - x",
    ):
        assert _starts(prefixes, body)
    for body in (
        "/cc please re-review",
        "> /review",
        "Owner instruction: see Review adjudication:",
        "see /review",
        "/oracle-review",
        "oracle adjudication: WITHDRAW D1 - x",
        "",
    ):
        assert not _starts(prefixes, body)


def test_the_gate_expressions_match_only_exact_prefix_attestations() -> None:
    for path in (WORKFLOWS / "gate.yml", EXAMPLES / "review-gate.yml"):
        text = path.read_text(encoding="utf-8")
        assert _prefixes(text) == STANDIN_PREFIXES | ADJUDICATION_PREFIXES
    prefixes = STANDIN_PREFIXES | ADJUDICATION_PREFIXES
    assert _starts(prefixes, "Stand-In Review: APPROVE " + "a" * 40)
    assert not _starts(prefixes, "Stand-in oracle review: APPROVE " + "a" * 40)
    assert not _starts(prefixes, "> Stand-in review: APPROVE " + "a" * 40)


CONTAINS = re.compile(r"contains\(github\.event\.(comment\.body|changes\.body\.from), '([^']*)'\)")


def test_the_gate_expressions_tolerate_leading_whitespace_when_a_comment_is_edited_or_deleted() -> None:
    wanted = STANDIN_PREFIXES | ADJUDICATION_PREFIXES
    for path in (WORKFLOWS / "gate.yml", EXAMPLES / "review-gate.yml"):
        text = path.read_text(encoding="utf-8")
        assert "startsWith(github.event.changes.body.from" not in text
        edited = {lit.lower() for src, lit in CONTAINS.findall(text) if src == "changes.body.from"}
        assert edited - {"omp candidate check: "} == wanted
        start = text.index("github.event.action == 'deleted'")
        deleted_text = text[start : text.index("github.event.action == 'edited'", start)]
        deleted = {lit.lower() for src, lit in CONTAINS.findall(deleted_text) if src == "comment.body"}
        assert deleted == wanted
        for body in (
            "  Stand-in review: APPROVE x",
            "\n\nReview adjudication: WITHDRAW D1 - r",
        ):
            assert any(item in body.lower() for item in deleted)
        assert not any(item in "> unrelated comment".lower() for item in deleted)


def _run_gate_step(
    tmp_path: Path, exit_code: int, *, report: bool = True, summary_path: Path | None = None
) -> tuple[subprocess.CompletedProcess[str], str]:
    step = step_named(load(WORKFLOWS / "gate.yml"), "gate", "Post the gate for the head")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "theseus"
    record = f'echo {exit_code} > "$REVIEW_GATE_RESULT_FILE"; '
    fake.write_text(f"#!/bin/sh\n{record if report else ''}exit {exit_code}\n", encoding="utf-8")
    fake.chmod(0o755)
    summary = summary_path or tmp_path / "summary.md"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "REPO": "o/r",
        "POLICY_PATH": ".github/review.yml",
        "PR_NUMBER": "7",
        "KNOWN_HEAD": "a" * 40,
        "SERIALIZED_HEAD": "",
        "SERIALIZED_BASE": "",
        "HEAD_CHANGED": "false",
        "GITHUB_STEP_SUMMARY": str(summary),
        "RUNNER_TEMP": str(tmp_path),
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]], env=env, cwd=tmp_path, capture_output=True, text=True, check=False
    )
    return result, summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_the_gate_step_succeeds_silently_when_the_gate_passes(tmp_path: Path) -> None:
    result, summary = _run_gate_step(tmp_path, 0)
    assert result.returncode == 0
    assert "waiting" not in summary


def test_the_gate_step_succeeds_with_a_waiting_summary_when_the_review_is_pending(tmp_path: Path) -> None:
    result, summary = _run_gate_step(tmp_path, 3)
    assert result.returncode == 0
    assert "posted, waiting" in summary
    assert "not a pass" in summary


def test_the_gate_step_fails_on_exit_three_the_gate_did_not_report(tmp_path: Path) -> None:
    result, summary = _run_gate_step(tmp_path, 3, report=False)
    assert result.returncode == 1
    assert "waiting" not in summary


def test_a_failed_summary_write_turns_the_waiting_job_red(tmp_path: Path) -> None:
    result, _ = _run_gate_step(tmp_path, 3, summary_path=tmp_path / "missing-dir" / "summary.md")
    assert result.returncode != 0


@pytest.mark.parametrize("code", [1, 2, 4, 127])
def test_the_gate_step_fails_on_every_other_exit_code(tmp_path: Path, code: int) -> None:
    result, summary = _run_gate_step(tmp_path, code)
    assert result.returncode == code
    assert "waiting" not in summary


def test_the_gate_workflow_has_exactly_one_gate_invocation_outside_the_sweep() -> None:
    document = load(WORKFLOWS / "gate.yml")
    invoking = [
        (job, step["name"])
        for job, step in all_steps(document)
        if "theseus gate" in step.get("run", "") and job != "sweep"
    ]
    assert invoking == [("gate", "Post the gate for the head")]


def test_only_opted_in_gate_writers_share_a_non_cancelling_head_queue() -> None:
    gate = load(WORKFLOWS / "gate.yml")
    review = load(WORKFLOWS / "review.yml")
    for document in (gate, review):
        assert document["on"]["workflow_call"]["inputs"]["serialize_gate_by_head"]["default"] is False
    queue = gate["jobs"]["gate"]["concurrency"]
    assert queue["cancel-in-progress"] is False and queue["queue"] == "max"
    assert "format('theseus-review-gate-head-{0}', needs.guard.outputs.head)" in queue["group"]
    assert "github.run_id" in queue["group"]
    write = step_named(gate, "gate", "Post the gate for the head")
    assert write["env"]["SERIALIZED_HEAD"] == "${{ needs.guard.outputs.head }}"
    assert '--serialized-head "$SERIALIZED_HEAD" --policy-commit "$SERIALIZED_BASE"' in write["run"]
    sweep = step_named(gate, "sweep", "Gate every open pull request targeting a gated branch")["run"]
    serialized = sweep.split('if [ "$SERIALIZE_GATE_BY_HEAD" = true ]; then', 1)[1].split(
        'if [ "$PR_BASE" != "$REVIEW_TRUSTED_BASE" ]; then', 1
    )[0]
    assert 'gh workflow run "$CALLER_WORKFLOW"' in serialized and "continue" in serialized
    assert "theseus gate" not in serialized
    publisher = review["jobs"]["publish"]
    assert publisher["concurrency"] == {
        "group": "theseus-review-gate-head-${{ needs.review.outputs.head }}",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "concurrency" not in review["jobs"]["review"]
    inline = step_named(review, "review", "Post the result")
    assert "!inputs.serialize_gate_by_head" in inline["if"]
    dispatched = step_named(review, "publish", "Dispatch the gate for the published verdict")
    assert "steps.publish.outcome == 'success'" in dispatched["if"]
    staged = step_named(review, "review", "Stage the redacted verdict for the serialized publisher")
    received = step_named(review, "publish", "Download the exact finalized verdict from the review job")
    assert review["jobs"]["review"]["outputs"]["publication_artifact"] == (
        f"${{{{ steps.{staged['id']}.outputs.artifact-id }}}}"
    )
    assert received["with"]["artifact-ids"] == "${{ needs.review.outputs.publication_artifact }}"
    assert received["with"]["github-token"] == "${{ github.token }}"
    assert received["with"]["run-id"] == "${{ github.run_id }}" and "name" not in received["with"]
    assert index_of(review, "publish", dispatched["name"]) < index_of(review, "publish", "Record the retry attempt")
    assert index_of(review, "publish", dispatched["name"]) < index_of(review, "publish", "Upload the retry state")
    assert staged["with"]["path"] == "${{ runner.temp }}/review-publication.json"


def test_a_sweep_dispatch_runs_the_sweep_and_health_jobs_and_never_a_review() -> None:
    review = load(WORKFLOWS / "review.yml")
    sweep = "(github.event_name == 'workflow_dispatch' && format('{0}', github.event.inputs.sweep) == 'true')"
    for job in ("sweep", "health"):
        assert sweep in " ".join(review["jobs"][job]["if"].split())
    reviewed = " ".join(review["jobs"]["review"]["if"].split())
    assert reviewed.startswith(
        "needs.guard.outputs.gated == 'true' && ((github.event_name == 'workflow_dispatch' && "
        "format('{0}', github.event.inputs.sweep) != 'true' && format('{0}', github.event.inputs.pr) != '') ||"
    )
    assert reviewed.endswith(")))") and reviewed.count("(") == reviewed.count(")")
    caller = load(EXAMPLES / "review-verdict.yml")
    inputs = caller["on"]["workflow_dispatch"]["inputs"]
    assert inputs["sweep"] == {
        "description": inputs["sweep"]["description"],
        "required": False,
        "type": "boolean",
        "default": False,
    }
    assert inputs["pr"]["required"] is False and "repository_dispatch" not in caller["on"]
    assert "(github.event_name == 'workflow_dispatch' && inputs.sweep)) && 'sweep'" in caller["concurrency"]["group"]
