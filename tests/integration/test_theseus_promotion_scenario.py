from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from typing import Any

import pytest

from theseus_reviewer import promotion, protocol
from theseus_reviewer._vendor import yaml

from .fake_github import OWNER_TOKEN
from .harness import SLUG, Harness, git

pytestmark = [pytest.mark.integration, pytest.mark.medium]

OLD_COMMIT = "1" * 40
NEW_COMMIT = "2" * 40


def _build_wheel(package: str, version: str, source_tree: dict[str, bytes]) -> tuple[bytes, str]:
    norm_pkg = package.replace("-", "_")
    dist_info = f"{norm_pkg}-{version}.dist-info"
    pkg_files = {
        path.removeprefix("src/"): content
        for path, content in source_tree.items()
        if path.startswith(f"src/{norm_pkg}/")
    }
    entries: dict[str, bytes] = {
        **pkg_files,
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n".encode(),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record_lines: list[str] = []
    for name, content in sorted(entries.items()):
        b64 = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode("ascii").rstrip("=")
        record_lines.append(f"{name},sha256={b64},{len(content)}")
    record_path = f"{dist_info}/RECORD"
    record_lines.append(f"{record_path},,")
    entries[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in sorted(entries.items()):
            zf.writestr(zipfile.ZipInfo(name), content)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def _register_release(
    harness: Harness, version: str, commit: str, files: dict[str, bytes], *, gated: bool = True
) -> tuple[str, str, list[str], str, list[dict[str, Any]]]:
    harness.github.add_tarball("joeharris76/theseus", commit, files)
    harness.github.add_release("joeharris76/theseus", f"v{version}", commit, gated=gated)
    wheel_bytes, wheel_sha = _build_wheel("theseus-reviewer", version, files)
    urls = [
        f"https://github.com/joeharris76/theseus/releases/download/v{version}/theseus_reviewer-{version}-py3-none-any.whl",
        f"https://files.pythonhosted.org/packages/theseus/theseus_reviewer-{version}-py3-none-any.whl",
    ]
    for url in urls:
        harness.github.add_https_asset(url, wheel_bytes)
    dep_wheel, dep_sha = _build_wheel(
        "pyyaml",
        "6.0.3",
        {"src/pyyaml/__init__.py": b"VERSION = '6.0.3'\n"},
    )
    dep_url = "https://files.pythonhosted.org/packages/pyyaml/pyyaml-6.0.3-py3-none-any.whl"
    harness.github.add_https_asset(dep_url, dep_wheel)
    deps = [{"name": "pyyaml", "version": "6.0.3", "sha256": dep_sha, "urls": [dep_url]}]
    return promotion.tree_sha256(files), wheel_sha, urls, dep_sha, deps


def _lock_json(
    *,
    version: str,
    source_commit: str,
    source_sha256: str,
    artifact_sha256: str,
    artifact_urls: list[str],
    dependencies: list[dict[str, Any]],
    delta_sha256: str,
    bootstrap: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "schema": 1,
        "package": "theseus-reviewer",
        "version": version,
        "repository": "joeharris76/theseus",
        "source_commit": source_commit,
        "source_sha256": source_sha256,
        "delta_sha256": delta_sha256,
        "artifact": {
            "sha256": artifact_sha256,
            "urls": artifact_urls,
        },
        "dependencies": dependencies,
        "workflow_sha": source_commit,
    }
    if bootstrap is not None:
        payload["bootstrap"] = bootstrap
    return json.dumps(payload, indent=2) + "\n"


REVIEW_CLASSIFICATION = ("trivial", "standard")


def _seed(harness: Harness, *, new_gated: bool = True) -> dict[str, Any]:
    old_files = {"src/theseus_reviewer/engine.py": b"VALUE = 1\n"}
    new_files = {"src/theseus_reviewer/engine.py": b"VALUE = 2\n"}
    old_hash, old_art, old_urls, _, deps = _register_release(harness, "0.1.0", OLD_COMMIT, old_files)
    new_hash, new_art, new_urls, _, _ = _register_release(harness, "0.2.0", NEW_COMMIT, new_files, gated=new_gated)
    policy_data = yaml.safe_load(harness.policy_file.read_text(encoding="utf-8"))
    policy_data["promotion"] = {
        "repository": "joeharris76/theseus",
        "gate_login": "theseus-review",
        "bootstrap_reviewers": ["joeharris76"],
        "dependencies": {"pyyaml==6.0.3": deps[0]["sha256"]},
    }
    dumped_policy = yaml.safe_dump(policy_data, sort_keys=False)
    harness.policy_file.write_text(dumped_policy, encoding="utf-8")
    harness.write(
        {
            ".github/review.yml": dumped_policy,
            promotion.LOCK_PATH: _lock_json(
                version="0.1.0",
                source_commit=OLD_COMMIT,
                source_sha256=old_hash,
                artifact_sha256=old_art,
                artifact_urls=old_urls,
                dependencies=deps,
                delta_sha256=promotion.compute_delta_sha256({}, old_files),
            ),
        },
        "seed theseus lock",
    )
    return {
        "policy": dumped_policy,
        "deps": deps,
        "new_hash": new_hash,
        "new_art": new_art,
        "new_urls": new_urls,
        "delta": promotion.compute_delta_sha256(old_files, new_files),
    }


def test_a_lock_bump_is_reviewed_as_an_ordinary_change_and_keeps_its_mechanical_checks(harness: Harness) -> None:
    seed = _seed(harness)
    new_lock = {
        "version": "0.2.0",
        "source_commit": NEW_COMMIT,
        "source_sha256": seed["new_hash"],
        "artifact_sha256": seed["new_art"],
        "artifact_urls": seed["new_urls"],
        "dependencies": seed["deps"],
        "delta_sha256": seed["delta"],
    }

    wrong_bytes, _ = _build_wheel("theseus-reviewer", "0.2.0", {"src/theseus_reviewer/engine.py": b"VALUE = 3\n"})
    swapped_urls = [
        "https://github.com/joeharris76/theseus/releases/download/v0.2.0/swapped.whl",
        "https://files.pythonhosted.org/packages/theseus/swapped.whl",
    ]
    for url in swapped_urls:
        harness.github.add_https_asset(url, wrong_bytes)
    swapped_head = harness.branch(
        "feat/swapped-wheel",
        {promotion.LOCK_PATH: _lock_json(**{**new_lock, "artifact_urls": swapped_urls})},
        "artifact bytes differ from the locked hash",
    )
    harness.github.open_pull(10, "feat/swapped-wheel")
    swapped_run = harness.review(10)
    assert swapped_run.plan["decision"] == "hold"
    assert "has sha256" in swapped_run.plan["decision_reason"]
    assert harness.gate(10, swapped_head).code == 3

    malicious_dependency, malicious_digest = _build_wheel(
        "pyyaml", "6.0.3", {"src/pyyaml/__init__.py": b"BACKDOOR = True\n"}
    )
    malicious_url = "https://files.pythonhosted.org/packages/pyyaml/malicious.whl"
    harness.github.add_https_asset(malicious_url, malicious_dependency)
    attacker_policy = yaml.safe_load(seed["policy"])
    attacker_policy["promotion"]["dependencies"]["pyyaml==6.0.3"] = malicious_digest
    malicious_head = harness.branch(
        "feat/untrusted-dependency",
        {
            promotion.LOCK_PATH: _lock_json(
                **{
                    **new_lock,
                    "dependencies": [
                        {"name": "pyyaml", "version": "6.0.3", "sha256": malicious_digest, "urls": [malicious_url]}
                    ],
                }
            ),
            ".github/review.yml": yaml.safe_dump(attacker_policy, sort_keys=False),
        },
        "attempt dependency pin self-authorization",
    )
    harness.github.open_pull(11, "feat/untrusted-dependency")
    malicious_run = harness.review(11)
    assert malicious_run.plan["decision"] == "hold"
    assert "not pinned in the base review policy" in malicious_run.plan["decision_reason"]
    assert harness.gate(11, malicious_head).code == 3

    head = harness.branch("feat/promote-theseus", {promotion.LOCK_PATH: _lock_json(**new_lock)}, "bump theseus lock")
    harness.github.open_pull(1, "feat/promote-theseus")
    harness.gh(
        "standin",
        ["api", "--method", "POST", f"repos/{SLUG}/issues/1/comments", "-f", f"body=Stand-in review: APPROVE {head}"],
        harness.base_env(),
        OWNER_TOKEN,
    )
    assert harness.gate(1, head).code == 3
    harness.script_omp(
        [
            {
                "decision": "SHIP",
                "summary": "The lock bump reads as an ordinary change.",
                "files_examined": [promotion.LOCK_PATH],
                "defects": [],
            }
        ]
    )
    run = harness.review(1, classification=REVIEW_CLASSIFICATION)
    assert run.plan["decision"] == "review"
    assert run.plan["evidence_files"] == [promotion.LOCK_PATH]
    assert [item["path"] for item in run.plan["reviewed_files"]] == [promotion.LOCK_PATH]
    assert run.plan["promotion"]["head_sha"] == head and run.plan["promotion"]["bootstrap"] is False
    assert run.plan["promotion"]["delta_sha256"] == seed["delta"]
    assert not (run.temp / "review-plan" / "promotion").exists()

    assert run.steps["finalize"].outputs["state"] == "success"
    assert protocol.decode_marker(harness.github.reviews[1][-1]["body"])["promotion"] == run.plan["promotion"]
    assert harness.gate(1, head).code == 0

    harness.write({"notes/develop.md": "advance develop\n"}, "advance develop")
    git(harness.repo, "switch", "--quiet", "feat/promote-theseus")
    git(harness.repo, "rebase", "--quiet", "develop")
    rebased_head = git(harness.repo, "rev-parse", "HEAD")
    git(harness.repo, "switch", "--quiet", "develop")
    assert rebased_head != head
    rebased_run = harness.review(1)
    assert rebased_run.plan["protocol"]["kind"] == protocol.CARRY
    assert protocol.decode_marker(harness.github.reviews[1][-1]["body"])["promotion"]["head_sha"] == rebased_head
    assert harness.omp_calls() == 1
    assert harness.gate(1, rebased_head).code == 0


def test_the_first_lock_enforces_the_policy_pinned_bootstrap_baseline_and_is_then_reviewed_ordinarily(
    harness: Harness,
) -> None:
    baseline_sha = harness.write({"_project/scripts/reviewers/sample.py": "VALUE = 1\n"}, "record benchbox baseline")
    wrong_baseline_sha = harness.write({"notes/other.md": "later\n"}, "advance develop")
    path_map = {"_project/scripts/reviewers": "src/theseus_reviewer"}
    policy_data = yaml.safe_load((harness.repo / ".github/review.yml").read_text(encoding="utf-8"))
    policy_data["promotion"] = {
        "package": "theseus-reviewer",
        "repository": "joeharris76/theseus",
        "gate_login": "theseus-review",
        "bootstrap_baseline_commit": baseline_sha,
        "bootstrap_path_map": path_map,
        "bootstrap_reviewers": ["joeharris76"],
    }
    baseline_tree = promotion._git_archive_tree(harness.repo, baseline_sha)
    mapped_baseline = promotion.apply_path_map(baseline_tree, path_map)
    new_files = {"src/theseus_reviewer/sample.py": b"VALUE = 2\n"}
    new_hash, new_art, new_urls, _, deps = _register_release(harness, "0.1.0", NEW_COMMIT, new_files)
    policy_data["promotion"]["dependencies"] = {"pyyaml==6.0.3": deps[0]["sha256"]}
    dumped_policy = yaml.safe_dump(policy_data, sort_keys=False)
    harness.policy_file.write_text(dumped_policy, encoding="utf-8")
    harness.write({".github/review.yml": dumped_policy}, "pin bootstrap and dependency")

    def lock(commit: str) -> str:
        return _lock_json(
            version="0.1.0",
            source_commit=NEW_COMMIT,
            source_sha256=new_hash,
            artifact_sha256=new_art,
            artifact_urls=new_urls,
            dependencies=deps,
            delta_sha256=promotion.compute_delta_sha256(mapped_baseline, new_files),
            bootstrap={
                "baseline_repo": SLUG,
                "baseline_commit": commit,
                "baseline_source_sha256": promotion.tree_sha256(mapped_baseline),
                "path_map": path_map,
                "reviewer": "joeharris76",
                "approved_head": NEW_COMMIT,
            },
        )

    forged_head = harness.branch("feat/forged-bootstrap", {promotion.LOCK_PATH: lock(wrong_baseline_sha)}, "forged")
    harness.github.open_pull(2, "feat/forged-bootstrap")
    forged_run = harness.review(2)
    assert forged_run.plan["decision"] == "hold"
    assert "configured baseline commit" in forged_run.plan["decision_reason"]
    assert harness.gate(2, forged_head).code == 3

    first_lock = lock(baseline_sha)
    head = harness.branch("feat/first-theseus-cutover", {promotion.LOCK_PATH: first_lock}, "add first lock")
    harness.github.open_pull(3, "feat/first-theseus-cutover")
    unapproved = harness.review(3)
    assert unapproved.plan["decision"] == "hold"
    assert "unedited pull request comment" in unapproved.plan["decision_reason"]
    assert harness.gate(3, head).code == 3
    harness.gh(
        "bootstrap-approval",
        [
            "api",
            "--method",
            "POST",
            f"repos/{SLUG}/issues/3/comments",
            "-f",
            f"body={promotion.bootstrap_approval_line(promotion.parse_lock(first_lock))}",
        ],
        harness.base_env(),
        OWNER_TOKEN,
    )
    harness.script_omp(
        [
            {
                "decision": "SHIP",
                "summary": "The first lock reads as an ordinary change.",
                "files_examined": [promotion.LOCK_PATH],
                "defects": [],
            }
        ]
    )
    first_run = harness.review(3, classification=REVIEW_CLASSIFICATION)
    assert first_run.plan["evidence_files"] == [promotion.LOCK_PATH]
    assert first_run.plan["promotion"]["bootstrap"] is True
    assert first_run.steps["finalize"].outputs["state"] == "success"
    assert harness.gate(3, head).code == 0


def test_a_lock_change_to_a_commit_that_never_passed_the_theseus_gate_holds(harness: Harness) -> None:
    seed = _seed(harness, new_gated=False)
    lock = _lock_json(
        version="0.2.0",
        source_commit=NEW_COMMIT,
        source_sha256=seed["new_hash"],
        artifact_sha256=seed["new_art"],
        artifact_urls=seed["new_urls"],
        dependencies=seed["deps"],
        delta_sha256=seed["delta"],
    )
    head = harness.branch("feat/ungated-theseus", {promotion.LOCK_PATH: lock}, "pin an ungated commit")
    harness.github.open_pull(20, "feat/ungated-theseus")
    run = harness.review(20)
    assert run.plan["decision"] == "hold"
    assert "has no merged pull request with the same tree whose head has a review-gate" in run.plan["decision_reason"]
    assert harness.gate(20, head).code == 3
