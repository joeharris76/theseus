from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import promotion, protocol
from theseus_reviewer.policy import Policy, PromotionRules

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def _build_wheel(package: str, version: str, pkg_files: dict[str, bytes]) -> tuple[bytes, str]:
    norm_pkg = package.replace("-", "_")
    dist_info = f"{norm_pkg}-{version}.dist-info"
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
            zf.writestr(name, content)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def _lock_payload(
    *,
    version: str = "0.2.0",
    source_commit: str = SHA_B,
    source_sha256: str = "1" * 64,
    delta_sha256: str = "2" * 64,
    artifact_sha256: str = "3" * 64,
    workflow_sha: str | None = None,
    bootstrap: dict[str, Any] | None = None,
) -> dict[str, Any]:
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
            "urls": [
                f"https://github.com/joeharris76/theseus/releases/download/v{version}/theseus_reviewer-{version}-py3-none-any.whl",
                f"https://files.pythonhosted.org/packages/theseus/theseus_reviewer-{version}-py3-none-any.whl",
            ],
        },
        "dependencies": [
            {
                "name": "pyyaml",
                "version": "6.0.3",
                "sha256": "4" * 64,
                "urls": ["https://files.pythonhosted.org/packages/pyyaml-6.0.3.whl"],
            }
        ],
        "workflow_sha": source_commit if workflow_sha is None else workflow_sha,
    }
    if bootstrap is not None:
        payload["bootstrap"] = bootstrap
    return payload


def _base_record(head_sha: str = SHA_A, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "v": protocol.MARKER_VERSION,
        "cycle": 1,
        "round": 1,
        "kind": protocol.FIRST,
        "decision": protocol.SHIP,
        "head_sha": head_sha,
        "base_ref": "develop",
        "reviewer": "large",
        "tier": "large",
        "strikes_after": 0,
        "open_defects": [],
        "next_id": 1,
        "patch_digest": "d" * 32,
        "carried": False,
        "summary": "",
        "run_uuid": "9" * 32,
        "coverage": 1,
    }
    return {**record, **overrides}


def test_lock_requires_two_distinct_https_artifact_sources_and_matching_workflow_sha() -> None:
    single = _lock_payload()
    single["artifact"] = {
        "sha256": "3" * 64,
        "urls": ["https://github.com/joeharris76/theseus/releases/download/v0.2.0/wheel.whl"],
    }
    with pytest.raises(promotion.PromotionError, match="at least 2 https url"):
        promotion.parse_lock(json.dumps(single))

    duplicate = _lock_payload()
    duplicate["artifact"] = {
        "sha256": "3" * 64,
        "urls": [
            "https://github.com/joeharris76/theseus/releases/download/v0.2.0/wheel.whl",
            "https://github.com/joeharris76/theseus/releases/download/v0.2.0/wheel.whl",
        ],
    }
    with pytest.raises(promotion.PromotionError, match="distinct"):
        promotion.parse_lock(json.dumps(duplicate))

    mismatched_wf = _lock_payload(workflow_sha=SHA_C)
    with pytest.raises(promotion.PromotionError, match="workflow_sha must equal"):
        promotion.parse_lock(json.dumps(mismatched_wf))

    untrusted_host = _lock_payload()
    untrusted_host["artifact"]["urls"] = [
        "https://github.com/joeharris76/theseus/releases/download/v0.2.0/wheel.whl",
        "https://attacker.example/evil.whl",
    ]
    parsed = promotion.parse_lock(json.dumps(untrusted_host))
    with pytest.raises(promotion.PromotionError, match="allowed_artifact_hosts"):
        promotion.validate_lock_policy(parsed, PromotionRules(dependencies={"pyyaml==6.0.3": "4" * 64}))


def test_verify_wheel_matches_source_rejects_tampered_bytes_extra_files_and_pth_hooks() -> None:
    source_tree = {
        "src/theseus_reviewer/__init__.py": b"VERSION = '0.2.0'\n",
        "src/theseus_reviewer/cli.py": b"def main():\n    return 0\n",
        "README.md": b"docs\n",
    }
    good_wheel, _ = _build_wheel(
        "theseus-reviewer",
        "0.2.0",
        {
            "theseus_reviewer/__init__.py": b"VERSION = '0.2.0'\n",
            "theseus_reviewer/cli.py": b"def main():\n    return 0\n",
        },
    )
    promotion.verify_wheel_matches_source(
        good_wheel,
        source_tree,
        package="theseus-reviewer",
        version="0.2.0",
    )

    backdoored_wheel, _ = _build_wheel(
        "theseus-reviewer",
        "0.2.0",
        {
            "theseus_reviewer/__init__.py": b"VERSION = '0.2.0'\n",
            "theseus_reviewer/cli.py": b"def main():\n    return 99\n",
        },
    )
    with pytest.raises(promotion.PromotionError, match="bytes do not match"):
        promotion.verify_wheel_matches_source(
            backdoored_wheel,
            source_tree,
            package="theseus-reviewer",
            version="0.2.0",
        )

    pth_wheel, _ = _build_wheel(
        "theseus-reviewer",
        "0.2.0",
        {
            "theseus_reviewer/__init__.py": b"VERSION = '0.2.0'\n",
            "theseus_reviewer/cli.py": b"def main():\n    return 0\n",
            "evil.pth": b"import os\n",
        },
    )
    with pytest.raises(promotion.PromotionError, match="forbidden executable or hook"):
        promotion.verify_wheel_matches_source(
            pth_wheel,
            source_tree,
            package="theseus-reviewer",
            version="0.2.0",
        )


def test_protocol_marker_preserves_legacy_v1_compatibility_and_validates_a_recorded_promotion() -> None:
    legacy_encoded = protocol.encode_marker(_base_record())
    legacy_decoded = protocol.decode_marker(legacy_encoded)
    assert legacy_decoded is not None and "promotion" not in legacy_decoded

    promo = {
        "v": 1,
        "head_sha": SHA_A,
        "old_source_sha256": "1" * 64,
        "new_source_sha256": "2" * 64,
        "old_artifact_sha256": "3" * 64,
        "new_artifact_sha256": "4" * 64,
        "delta_sha256": "5" * 64,
        "lock_sha256": "6" * 64,
        "bootstrap": False,
    }
    promo_encoded = protocol.encode_marker(_base_record(promotion=promo))
    promo_decoded = protocol.decode_marker(promo_encoded)
    assert promo_decoded is not None and promo_decoded["promotion"] == promo

    malformed = _base_record(promotion={**promo, "delta_sha256": "short"})
    assert protocol.checked_record(malformed) is None


def _check_inputs(*, bootstrap: bool = False) -> dict[str, Any]:
    wheel, wheel_sha = _build_wheel("theseus-reviewer", "0.2.0", {"theseus_reviewer/__init__.py": b"VALUE = 2\n"})
    dependency, dependency_sha = _build_wheel("pyyaml", "6.0.3", {"pyyaml/__init__.py": b"SAFE = True\n"})
    head = _lock_payload(artifact_sha256=wheel_sha)
    head["dependencies"][0]["sha256"] = dependency_sha
    base = _lock_payload(source_commit=SHA_C)
    path_map = {"src/theseus_reviewer": "src/theseus_reviewer"}
    if bootstrap:
        head["bootstrap"] = {
            "baseline_repo": "BenchBox-dev/BenchBox",
            "baseline_commit": SHA_C,
            "baseline_source_sha256": "1" * 64,
            "path_map": path_map,
            "reviewer": "joeharris76",
            "approved_head": SHA_B,
        }
    return {
        "repo": "BenchBox-dev/BenchBox",
        "base_sha": SHA_C,
        "head_sha": SHA_A,
        "base_lock_text": None if bootstrap else json.dumps(base),
        "head_lock_text": json.dumps(head),
        "is_ancestor": lambda _ancestor, _descendant: True,
        "artifact_loader": lambda url: dependency if "pyyaml" in url else wheel,
        "rules": PromotionRules(
            repository="joeharris76/theseus",
            bootstrap_reviewers=("joeharris76",),
            dependencies={"pyyaml==6.0.3": dependency_sha},
            bootstrap_baseline_commit=SHA_C,
            bootstrap_path_map=path_map,
        ),
        "approval_comments": [],
    }


def test_check_accepts_trusted_dependency_pin_and_rejects_unpinned_author_hash() -> None:
    inputs = _check_inputs()
    promotion.check_lock_change(**inputs)
    inputs["rules"] = replace(inputs["rules"], dependencies={})
    with pytest.raises(promotion.PromotionError, match="not pinned in the base review policy"):
        promotion.check_lock_change(**inputs)


def test_check_rejects_changed_dependency_even_when_lock_matches_attacker_bytes() -> None:
    inputs = _check_inputs()
    head = json.loads(inputs["head_lock_text"])
    malicious, digest = _build_wheel("pyyaml", "6.0.3", {"pyyaml/__init__.py": b"BACKDOOR = True\n"})
    head["dependencies"][0]["sha256"] = digest
    original_loader = inputs["artifact_loader"]
    inputs["head_lock_text"] = json.dumps(head)
    inputs["artifact_loader"] = lambda url: malicious if "pyyaml" in url else original_loader(url)
    with pytest.raises(promotion.PromotionError, match="not pinned in the base review policy"):
        promotion.check_lock_change(**inputs)


def test_dependency_policy_uses_normalized_distribution_names() -> None:
    payload = _lock_payload()
    payload["dependencies"][0]["name"] = "my_package.name"
    promotion.validate_lock_policy(
        promotion.parse_lock(json.dumps(payload)),
        PromotionRules(dependencies={"my-package-name==6.0.3": "4" * 64}),
    )


def test_bootstrap_check_requires_authenticated_approval_but_local_remains_advisory() -> None:
    inputs = _check_inputs(bootstrap=True)
    with pytest.raises(promotion.PromotionError, match="unedited pull request comment"):
        promotion.check_lock_change(**inputs)
    inputs["approval_comments"] = None
    promotion.check_lock_change(**inputs)
    lock = promotion.parse_lock(inputs["head_lock_text"])
    inputs["approval_comments"] = [
        {
            "login": "joeharris76",
            "user_type": "User",
            "created_at": "2026-11-02T12:00:00Z",
            "updated_at": "2026-11-02T12:00:00Z",
            "body": promotion.bootstrap_approval_line(lock),
        }
    ]
    promotion.check_lock_change(**inputs)


def test_bootstrap_check_compares_the_baseline_repository_without_case() -> None:
    inputs = _check_inputs(bootstrap=True)
    inputs["approval_comments"] = None
    inputs["repo"] = "benchbox-dev/benchbox"
    promotion.check_lock_change(**inputs)
    for other in ("BenchBox-dev/Other", "Other-dev/BenchBox"):
        inputs["repo"] = other
        with pytest.raises(promotion.PromotionError, match="baseline_repo does not match"):
            promotion.check_lock_change(**inputs)


def test_the_lock_repository_is_compared_with_the_policy_without_case() -> None:
    inputs = _check_inputs()
    inputs["rules"] = replace(inputs["rules"], repository="JoeHarris76/Theseus")
    promotion.check_lock_change(**inputs)
    for other in ("joeharris76/other", "other/theseus"):
        inputs["rules"] = replace(inputs["rules"], repository=other)
        with pytest.raises(promotion.PromotionError, match="repository does not match consumer policy"):
            promotion.check_lock_change(**inputs)


def test_a_github_artifact_url_is_matched_to_the_lock_repository_without_case() -> None:
    payload = _lock_payload()
    payload["dependencies"] = []
    rules = PromotionRules(repository="joeharris76/theseus")
    payload["artifact"]["urls"][0] = payload["artifact"]["urls"][0].replace(
        "joeharris76/theseus", "JoeHarris76/Theseus"
    )
    promotion.validate_lock_policy(promotion.parse_lock(json.dumps(payload)), rules)
    payload["artifact"]["urls"][0] = payload["artifact"]["urls"][0].replace("JoeHarris76/Theseus", "other/theseus")
    with pytest.raises(promotion.PromotionError, match="github.com artifact url must start with"):
        promotion.validate_lock_policy(promotion.parse_lock(json.dumps(payload)), rules)


def test_trusted_dependency_pin_still_requires_matching_downloaded_bytes() -> None:
    inputs = _check_inputs()
    original_loader = inputs["artifact_loader"]
    inputs["artifact_loader"] = lambda url: b"tampered" if "pyyaml" in url else original_loader(url)
    with pytest.raises(promotion.PromotionError, match="dependency pyyaml .* has sha256"):
        promotion.check_lock_change(**inputs)


@pytest.mark.parametrize("fetch_fails", [False, True])
@pytest.mark.parametrize("status", ["added", "renamed"])
def test_ci_bootstrap_reads_authenticated_comments_and_holds_on_fetch_failure(
    monkeypatch: pytest.MonkeyPatch, policy: Policy, fetch_fails: bool, status: str
) -> None:
    from theseus_reviewer import cli, github
    from theseus_reviewer.classifier import ChangedFile

    inputs = _check_inputs(bootstrap=True)
    lock = promotion.parse_lock(inputs["head_lock_text"])
    requests: list[str] = []
    lock_requests: list[str] = []

    def lock_text(endpoint: str, **_kwargs: Any) -> str:
        lock_requests.append(endpoint)
        if endpoint.endswith(f"?ref={SHA_C}"):
            raise github.GitHubError("gh: Not Found (HTTP 404)")
        if endpoint.startswith(f"repos/BenchBox-dev/BenchBox/contents/{promotion.WORKFLOW_DIR}"):
            return "[]"
        return inputs["head_lock_text"]

    def comments(endpoint: str) -> list[dict[str, Any]]:
        requests.append(endpoint)
        if fetch_fails:
            raise github.GitHubError("comment fetch unavailable")
        return [
            {
                "user": {"login": "joeharris76", "type": "User"},
                "body": promotion.bootstrap_approval_line(lock),
                "created_at": "2026-11-02T12:00:00Z",
                "updated_at": "2026-11-02T12:00:00Z",
            }
        ]

    monkeypatch.setattr(github, "_gh", lock_text)
    monkeypatch.setattr(github, "get_paginated", comments)
    monkeypatch.setattr(promotion, "default_artifact_loader", lambda: inputs["artifact_loader"])
    monkeypatch.setattr(promotion, "ci_ancestor_check", lambda _repo: inputs["is_ancestor"])
    reason = cli._ci_lock_hold(
        inputs["repo"],
        {"pr": 7, "base_sha": SHA_C, "head_sha": SHA_A},
        replace(policy, promotion=inputs["rules"]),
        [
            ChangedFile.from_api(
                {
                    "filename": promotion.LOCK_PATH,
                    "previous_filename": "alternate-lock.json" if status == "renamed" else None,
                    "status": status,
                }
            )
        ],
    )
    assert requests == ["repos/BenchBox-dev/BenchBox/issues/7/comments?per_page=100"]
    expected_requests = [
        f"repos/BenchBox-dev/BenchBox/contents/{promotion.LOCK_PATH}?ref={SHA_C}",
        f"repos/BenchBox-dev/BenchBox/contents/{promotion.LOCK_PATH}?ref={SHA_A}",
    ]
    if not fetch_fails:
        expected_requests.extend(
            f"repos/BenchBox-dev/BenchBox/contents/{promotion.WORKFLOW_DIR}?ref={ref}" for ref in (SHA_C, SHA_A)
        )
    assert lock_requests == expected_requests
    if fetch_fails:
        assert reason is not None and "comment fetch unavailable" in reason
    else:
        assert reason is None


@pytest.mark.parametrize("suffix", [".so", ".pyd", ".dll", ".dylib", ".data/data/payload"])
def test_pinned_native_dependency_is_verified_without_applying_main_wheel_purity_rules(suffix: str) -> None:
    inputs = _check_inputs()
    dependency, digest = _build_wheel("pyyaml", "6.0.3", {f"pyyaml/native{suffix}": b"trusted native or data bytes"})
    head = json.loads(inputs["head_lock_text"])
    head["dependencies"][0]["sha256"] = digest
    inputs["head_lock_text"] = json.dumps(head)
    inputs["rules"] = replace(inputs["rules"], dependencies={"pyyaml==6.0.3": digest})
    original_loader = inputs["artifact_loader"]
    inputs["artifact_loader"] = lambda url: dependency if "pyyaml" in url else original_loader(url)
    promotion.check_lock_change(**inputs)
    inputs["artifact_loader"] = lambda url: dependency + b"tampered" if "pyyaml" in url else original_loader(url)
    with pytest.raises(promotion.PromotionError, match="dependency pyyaml .* has sha256"):
        promotion.check_lock_change(**inputs)


@pytest.mark.parametrize("suffix", [".so", ".pyd", ".dll", ".dylib", ".data/data/payload"])
def test_main_wheel_still_rejects_native_and_data_entries(suffix: str) -> None:
    files = {
        "theseus_reviewer/__init__.py": b"VALUE = 1\n",
        f"theseus_reviewer/native{suffix}": b"native or data bytes",
    }
    wheel, _ = _build_wheel("theseus-reviewer", "0.2.0", files)
    with pytest.raises(promotion.PromotionError, match="forbidden"):
        promotion.verify_wheel_matches_source(wheel, files, package="theseus-reviewer", version="0.2.0")


@pytest.mark.parametrize("other_name", ["my_package", "my..package", "my-_package"])
@pytest.mark.parametrize("other_version", ["6.0.3", "6.0.4"])
def test_lock_rejects_duplicate_normalized_dependencies(other_name: str, other_version: str) -> None:
    payload = _lock_payload()
    dependency = payload["dependencies"][0]
    dependency["name"] = "my-package"
    payload["dependencies"].append({**dependency, "name": other_name, "version": other_version})
    with pytest.raises(promotion.PromotionError, match="duplicate normalized dependencies"):
        promotion.parse_lock(json.dumps(payload))


@pytest.mark.parametrize("error", ["gh: Forbidden (HTTP 403)", "gh: server error (HTTP 500)", "network unavailable"])
def test_ci_lock_fetch_errors_other_than_not_found_hold(
    monkeypatch: pytest.MonkeyPatch, policy: Policy, error: str
) -> None:
    from theseus_reviewer import cli, github
    from theseus_reviewer.classifier import ChangedFile

    def fail(*_args: Any, **_kwargs: Any) -> str:
        raise github.GitHubError(error)

    monkeypatch.setattr(github, "_gh", fail)
    reason = cli._ci_lock_hold(
        "BenchBox-dev/BenchBox",
        {"pr": 7, "base_sha": SHA_C, "head_sha": SHA_A},
        policy,
        [ChangedFile.from_api({"filename": promotion.LOCK_PATH, "status": "added"})],
    )
    assert reason is not None and error in reason


def test_ci_rename_away_from_canonical_lock_is_removal_hold(monkeypatch: pytest.MonkeyPatch, policy: Policy) -> None:
    from theseus_reviewer import cli, github
    from theseus_reviewer.classifier import ChangedFile

    inputs = _check_inputs()

    def lock_text(endpoint: str, **_kwargs: Any) -> str:
        if endpoint.endswith(f"?ref={SHA_C}"):
            return inputs["base_lock_text"]
        raise github.GitHubError("gh: Not Found (HTTP 404)")

    monkeypatch.setattr(github, "_gh", lock_text)
    reason = cli._ci_lock_hold(
        inputs["repo"],
        {"pr": 7, "base_sha": SHA_C, "head_sha": SHA_A},
        replace(policy, promotion=inputs["rules"]),
        [
            ChangedFile.from_api(
                {
                    "filename": "alternate-lock.json",
                    "previous_filename": promotion.LOCK_PATH,
                    "status": "renamed",
                }
            )
        ],
    )
    assert reason is not None and "lock cannot be removed" in reason


@pytest.mark.parametrize("rename_into_lock", [True, False])
def test_local_lock_renames_resolve_only_canonical_base_and_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: Policy, rename_into_lock: bool
) -> None:
    from theseus_reviewer import cli
    from theseus_reviewer.classifier import ChangedFile

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        ).stdout.strip()

    inputs = _check_inputs(bootstrap=rename_into_lock)
    git("init", "--quiet")
    (tmp_path / ".github").mkdir()
    old_path = "alternate-lock.json" if rename_into_lock else promotion.LOCK_PATH
    new_path = promotion.LOCK_PATH if rename_into_lock else "alternate-lock.json"
    (tmp_path / old_path).write_text(
        json.dumps(_lock_payload()) if rename_into_lock else inputs["base_lock_text"], encoding="utf-8"
    )
    git("add", old_path)
    git("commit", "--quiet", "-m", "base")
    base_sha = git("rev-parse", "HEAD")
    git("mv", old_path, new_path)
    if rename_into_lock:
        (tmp_path / new_path).write_text(inputs["head_lock_text"], encoding="utf-8")
    git("add", new_path)
    git("commit", "--quiet", "-m", "rename lock")
    head_sha = git("rev-parse", "HEAD")
    with pytest.raises(promotion.PromotionError, match="git ls-tree"):
        cli._git_lock_text(tmp_path, "f" * 40)
    monkeypatch.setenv("REVIEW_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr(promotion, "default_artifact_loader", lambda: inputs["artifact_loader"])
    monkeypatch.setattr(promotion, "local_ancestor_check", lambda _root: inputs["is_ancestor"])
    files = [ChangedFile.from_api({"filename": new_path, "previous_filename": old_path, "status": "renamed"})]
    round_inputs = cli.RoundInputs(
        files=files,
        in_scope={promotion.LOCK_PATH},
        full_diff=None,
        states=None,
        found=protocol.History(records=[]),
        previous_strikes=0,
        pool_blocks={},
        manual=False,
        event_name="local",
        base_changed_at=None,
        base_change_unreadable=False,
    )
    reason = cli._local_lock_hold(
        {"repo": inputs["repo"], "base_sha": base_sha, "head_sha": head_sha},
        replace(policy, promotion=inputs["rules"]),
        round_inputs,
    )
    if rename_into_lock:
        assert reason is None
    else:
        assert reason is not None and "lock cannot be removed" in reason


def test_pinned_native_dependency_still_requires_valid_record_integrity() -> None:
    inputs = _check_inputs()
    dependency, _ = _build_wheel("pyyaml", "6.0.3", {"pyyaml/native.so": b"original native bytes"})
    entries = promotion._read_wheel_entries(dependency)
    entries["pyyaml/native.so"] = b"changed bytes with stale RECORD"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    dependency = buf.getvalue()
    digest = hashlib.sha256(dependency).hexdigest()
    head = json.loads(inputs["head_lock_text"])
    head["dependencies"][0]["sha256"] = digest
    inputs["head_lock_text"] = json.dumps(head)
    inputs["rules"] = replace(inputs["rules"], dependencies={"pyyaml==6.0.3": digest})
    original_loader = inputs["artifact_loader"]
    inputs["artifact_loader"] = lambda url: dependency if "pyyaml" in url else original_loader(url)
    with pytest.raises(promotion.PromotionError, match="wheel RECORD sha256 mismatch"):
        promotion.check_lock_change(**inputs)


@pytest.mark.parametrize("encrypted", [True, False])
def test_unreadable_wheel_entries_raise_promotion_errors(encrypted: bool) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("package/module.py", b"VALUE = 1\n")
    raw = bytearray(buf.getvalue())
    central = raw.index(b"PK\x01\x02")
    if encrypted:
        raw[6:8] = (1).to_bytes(2, "little")
        raw[central + 8 : central + 10] = (1).to_bytes(2, "little")
    else:
        raw[8:10] = (99).to_bytes(2, "little")
        raw[central + 10 : central + 12] = (99).to_bytes(2, "little")
    with pytest.raises(promotion.PromotionError, match="invalid wheel archive"):
        promotion._read_wheel_entries(bytes(raw))


def test_oversized_record_field_raises_promotion_error() -> None:
    wheel, _ = _build_wheel("pyyaml", "6.0.3", {"pyyaml/__init__.py": b""})
    entries = promotion._read_wheel_entries(wheel)
    entries["pyyaml-6.0.3.dist-info/RECORD"] = b"x" * (promotion.csv.field_size_limit() + 1)
    with pytest.raises(promotion.PromotionError, match="invalid wheel RECORD"):
        promotion.verify_wheel_record(entries, "pyyaml", "6.0.3")


THESEUS = "joeharris76/theseus"
CONSUMER_WORKFLOWS = {
    ".github/workflows/review.yml": (
        "jobs:\n"
        "  review:\n"
        f"    uses: {THESEUS}/.github/workflows/review.yml@{SHA_B}\n"
        "  gate:\n"
        f"    uses: '{THESEUS}/.github/workflows/gate.yml@{SHA_B}'\n"
        "  other:\n"
        "    uses: someone/else/.github/workflows/review.yml@v1\n"
        "  # uses: joeharris76/theseus/.github/workflows/commented.yml@v1\n"
    )
}


def _pins(workflows: dict[str, str] | None = None) -> None:
    chosen = CONSUMER_WORKFLOWS if workflows is None else workflows
    promotion.check_workflow_pins(chosen, THESEUS, dict.fromkeys(chosen, SHA_B))


def test_flow_style_workflow_reference_is_checked() -> None:
    reference = f"jobs: {{gate: {{uses: '{THESEUS}/.github/workflows/gate.yml@%s'}}}}\n"
    _pins({"w.yml": reference % SHA_B})
    with pytest.raises(promotion.PromotionError, match="not the promoted commit"):
        _pins({"w.yml": reference % "main"})


def test_anchored_and_aliased_workflow_reference_is_checked() -> None:
    workflows = {
        "w.yml": (
            "x-shared: &shared\n"
            f"  uses: {THESEUS}/.github/workflows/review.yml@main\n"
            "jobs:\n"
            "  first: *shared\n"
            "  second:\n"
            "    <<: *shared\n"
        )
    }
    with pytest.raises(promotion.PromotionError, match="not the promoted commit"):
        _pins(workflows)


def test_unparseable_workflow_holds() -> None:
    with pytest.raises(promotion.PromotionError, match="cannot be parsed"):
        _pins({"w.yml": "jobs: [unclosed\n  - : :\n"})


def test_step_references_to_other_repositories_are_ignored() -> None:
    workflow = (
        "jobs:\n  a:\n    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: someone/else/.github/actions/x@v1\n"
        f"      - uses: {THESEUS}-extras/x@{SHA_B}\n"
        "      - uses: docker://alpine:3\n"
        "      - uses: ./.github/actions/consumer-local\n"
        "      - run: echo\n"
    )
    _pins({"w.yml": workflow})


STEP_ACTION_REFERENCES = [
    f"{THESEUS}/.github/actions/setup@{SHA_B}",
    f"{THESEUS}/.github/actions/setup@main",
    f"{THESEUS}/.github/actions/setup",
    f"{THESEUS}@{SHA_B}",
    f"{THESEUS.upper()}/x@{SHA_B}",
    f"{THESEUS}.git/x@{SHA_B}",
]


@pytest.mark.parametrize("uses", STEP_ACTION_REFERENCES)
def test_step_level_theseus_action_holds_whatever_its_kind(uses: str) -> None:
    workflow = f"jobs:\n  a:\n    steps:\n      - uses: {uses}\n"
    with pytest.raises(promotion.PromotionError, match="actions in the Theseus repository are not supported"):
        _pins({"w.yml": workflow})


@pytest.mark.parametrize("ref", ["main", "v1", "refs/heads/main", "refs/tags/v1", SHA_C, SHA_B.upper(), SHA_B[:7]])
def test_theseus_reference_not_pinned_to_the_promoted_commit_holds(ref: str) -> None:
    workflow = f"jobs:\n  a:\n    uses: {THESEUS}/.github/workflows/review.yml@{ref}\n"
    with pytest.raises(promotion.PromotionError, match="not the promoted commit"):
        _pins({"w.yml": workflow})


def test_theseus_reference_matches_owner_and_repository_case_insensitively() -> None:
    owner, name = THESEUS.split("/")
    spelled = f"{owner.upper()}/{name.title()}"
    workflow = f"jobs:\n  a:\n    uses: {spelled}/.github/workflows/review.yml@{SHA_B}\n"
    _pins({"w.yml": workflow})


def test_git_suffix_on_the_repository_name_is_the_same_repository() -> None:
    workflow = f"jobs:\n  a:\n    uses: {THESEUS}.git/.github/workflows/review.yml@{SHA_B}\n"
    _pins({"w.yml": workflow})
    with pytest.raises(promotion.PromotionError, match="not the promoted commit"):
        _pins({"w.yml": workflow.replace(SHA_B, "main")})


@pytest.mark.parametrize(
    "uses",
    [
        f"https://github.com/{THESEUS}/.github/workflows/review.yml@{SHA_B}",
        f"{THESEUS}/not-a-workflow.yml@{SHA_B}",
        f"{THESEUS}/.github/workflows/review.yml",
        f"{THESEUS}@{SHA_B}",
    ],
)
def test_job_level_theseus_reference_that_cannot_be_resolved_holds(uses: str) -> None:
    with pytest.raises(promotion.PromotionError, match="cannot be resolved|without a version"):
        _pins({"w.yml": f"jobs:\n  a:\n    uses: {uses}\n"})


def test_step_level_reference_that_mentions_the_theseus_repository_but_does_not_parse_holds() -> None:
    workflow = f"jobs:\n  a:\n    steps:\n      - uses: https://github.com/{THESEUS}/x\n"
    with pytest.raises(promotion.PromotionError, match="cannot be resolved"):
        _pins({"w.yml": workflow})


def test_the_delta_digest_names_only_the_paths_whose_bytes_differ() -> None:
    old = {"a.py": b"1\n", "dir/b.py": b"two\n", "gone.py": b"x\n"}
    new = {"a.py": b"1\n", "dir2/b.py": b"two\n", "empty.txt": b""}
    assert promotion.compute_delta_sha256(old, old) == promotion.compute_delta_sha256({}, {})
    digest = promotion.compute_delta_sha256(old, new)
    assert digest == "c3cde41ff4dbb4a8549eeb21418e2fac477b0895235c844b6c62c1a59a917927"
    assert digest != promotion.compute_delta_sha256(new, old)
