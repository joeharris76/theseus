from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from theseus_reviewer import promotion, protocol, status_text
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


def test_extract_tar_tree_rejects_symlinks_and_parent_traversal() -> None:
    symlink_buf = io.BytesIO()
    with tarfile.open(fileobj=symlink_buf, mode="w") as archive:
        info = tarfile.TarInfo("repo-root/link.py")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    with pytest.raises(promotion.PromotionError, match="non-regular"):
        promotion.extract_tar_tree(symlink_buf.getvalue(), strip_single_root=True)

    traversal_buf = io.BytesIO()
    with tarfile.open(fileobj=traversal_buf, mode="w") as archive:
        info = tarfile.TarInfo("repo-root/../escape.py")
        payload = b"x = 1\n"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(promotion.PromotionError, match="invalid path"):
        promotion.extract_tar_tree(traversal_buf.getvalue(), strip_single_root=True)


def test_baseline_archive_is_bounded_only_by_the_mapped_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "MAX_TREE_FILES", 4)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in [*(f"repo-root/benchmarks/data{index}.csv" for index in range(10)), "repo-root/tool/a.py"]:
            payload = name.encode()
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
        link = tarfile.TarInfo("repo-root/tool/link.py")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
    with pytest.raises(promotion.PromotionError, match="maximum file count"):
        promotion.extract_tar_tree(buffer.getvalue(), strip_single_root=True)
    with pytest.raises(promotion.PromotionError, match="non-regular"):
        promotion.extract_tar_tree(buffer.getvalue(), strip_single_root=True, prefixes=("tool",))
    assert promotion.extract_tar_tree(buffer.getvalue(), strip_single_root=True, prefixes=("tool/a.py",)) == {
        "tool/a.py": b"repo-root/tool/a.py"
    }


def test_unrooted_archive_keeps_leading_dot_paths() -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in [".github/review.yml", "./.gitignore", "src/a.py"]:
            info = tarfile.TarInfo(name)
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
    assert set(promotion.extract_tar_tree(buffer.getvalue())) == {
        ".github/review.yml",
        ".gitignore",
        "src/a.py",
    }


def test_protocol_marker_preserves_legacy_v1_compatibility_and_validates_promotion() -> None:
    legacy_encoded = protocol.encode_marker(_base_record())
    legacy_decoded = protocol.decode_marker(legacy_encoded)
    assert legacy_decoded is not None and "promotion" not in legacy_decoded

    promo = promotion.PromotionRecord(
        head_sha=SHA_A,
        old_source_sha256="1" * 64,
        new_source_sha256="2" * 64,
        old_artifact_sha256="3" * 64,
        new_artifact_sha256="4" * 64,
        delta_sha256="5" * 64,
        lock_sha256="6" * 64,
        bootstrap=False,
    ).to_json()
    promo_encoded = protocol.encode_marker(_base_record(promotion=promo))
    promo_decoded = protocol.decode_marker(promo_encoded)
    assert promo_decoded is not None and promo_decoded["promotion"] == promo

    malformed = _base_record(promotion={**promo, "delta_sha256": "short"})
    assert protocol.checked_record(malformed) is None


def _preparation_inputs(
    *, bootstrap: bool = False, old_extra: dict[str, bytes] | None = None, new_extra: dict[str, bytes] | None = None
) -> dict[str, Any]:
    old_tree = {"src/theseus_reviewer/__init__.py": b"VALUE = 1\n", **(old_extra or {})}
    new_tree = {"src/theseus_reviewer/__init__.py": b"VALUE = 2\n", **(new_extra or {})}
    wheel, wheel_sha = _build_wheel("theseus-reviewer", "0.2.0", {"theseus_reviewer/__init__.py": b"VALUE = 2\n"})
    dependency, dependency_sha = _build_wheel("pyyaml", "6.0.3", {"pyyaml/__init__.py": b"SAFE = True\n"})
    head = _lock_payload(
        source_sha256=promotion.tree_sha256(new_tree),
        delta_sha256=promotion.compute_delta_sha256(old_tree, new_tree),
        artifact_sha256=wheel_sha,
    )
    head["dependencies"][0]["sha256"] = dependency_sha
    base = _lock_payload(source_commit=SHA_C, source_sha256=promotion.tree_sha256(old_tree))
    path_map = {"src/theseus_reviewer": "src/theseus_reviewer"}
    if bootstrap:
        head["bootstrap"] = {
            "baseline_repo": "BenchBox-dev/BenchBox",
            "baseline_commit": SHA_C,
            "baseline_source_sha256": promotion.tree_sha256(old_tree),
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
        "source_loader": lambda _repo, commit, _prefixes: new_tree if commit == SHA_B else old_tree,
        "is_ancestor": lambda _repo, _ancestor, _descendant: True,
        "gate_proof": lambda _repo, _commit, _login: True,
        "artifact_loader": lambda url: dependency if "pyyaml" in url else wheel,
        "rules": PromotionRules(
            repository="joeharris76/theseus",
            bootstrap_reviewers=("joeharris76",),
            gate_login="theseus-review",
            dependencies={"pyyaml==6.0.3": dependency_sha},
            bootstrap_baseline_commit=SHA_C,
            bootstrap_path_map=path_map,
        ),
        "approval_comments": [],
    }


def test_preparation_accepts_trusted_dependency_pin_and_rejects_unpinned_author_hash() -> None:
    inputs = _preparation_inputs()
    assert promotion.verify_lock_change(**inputs) is not None
    inputs["rules"] = replace(inputs["rules"], dependencies={})
    with pytest.raises(promotion.PromotionError, match="not pinned in the base review policy"):
        promotion.verify_lock_change(**inputs)


def test_preparation_rejects_changed_dependency_even_when_lock_matches_attacker_bytes() -> None:
    inputs = _preparation_inputs()
    head = json.loads(inputs["head_lock_text"])
    malicious, digest = _build_wheel("pyyaml", "6.0.3", {"pyyaml/__init__.py": b"BACKDOOR = True\n"})
    head["dependencies"][0]["sha256"] = digest
    original_loader = inputs["artifact_loader"]
    inputs["head_lock_text"] = json.dumps(head)
    inputs["artifact_loader"] = lambda url: malicious if "pyyaml" in url else original_loader(url)
    with pytest.raises(promotion.PromotionError, match="not pinned in the base review policy"):
        promotion.verify_lock_change(**inputs)


def test_dependency_policy_uses_normalized_distribution_names() -> None:
    payload = _lock_payload()
    payload["dependencies"][0]["name"] = "my_package.name"
    promotion.validate_lock_policy(
        promotion.parse_lock(json.dumps(payload)),
        PromotionRules(dependencies={"my-package-name==6.0.3": "4" * 64}),
    )


def test_bootstrap_preparation_requires_authenticated_approval_but_local_remains_advisory() -> None:
    inputs = _preparation_inputs(bootstrap=True)
    with pytest.raises(promotion.PromotionError, match="unedited pull request comment"):
        promotion.verify_lock_change(**inputs)
    inputs["approval_comments"] = None
    assert promotion.verify_lock_change(**inputs) is not None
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
    assert promotion.verify_lock_change(**inputs) is not None


def test_bootstrap_preparation_compares_the_baseline_repository_without_case() -> None:
    inputs = _preparation_inputs(bootstrap=True)
    inputs["approval_comments"] = None
    inputs["repo"] = "benchbox-dev/benchbox"
    assert promotion.verify_lock_change(**inputs) is not None
    for other in ("BenchBox-dev/Other", "Other-dev/BenchBox"):
        inputs["repo"] = other
        with pytest.raises(promotion.PromotionError, match="baseline_repo does not match"):
            promotion.verify_lock_change(**inputs)


def test_the_lock_repository_is_compared_with_the_policy_without_case() -> None:
    inputs = _preparation_inputs()
    inputs["rules"] = replace(inputs["rules"], repository="JoeHarris76/Theseus")
    assert promotion.verify_lock_change(**inputs) is not None
    for other in ("joeharris76/other", "other/theseus"):
        inputs["rules"] = replace(inputs["rules"], repository=other)
        with pytest.raises(promotion.PromotionError, match="repository does not match consumer policy"):
            promotion.verify_lock_change(**inputs)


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


def test_the_local_checkout_serves_its_own_repository_without_case(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(promotion.SOURCES_ENV, raising=False)
    served: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        promotion, "_git_archive_tree", lambda root, commit, prefixes=None: served.append((root, commit)) or {}
    )
    loader = promotion.default_source_loader(local_git_root=tmp_path, local_consumer_repo="Joeharris76/Theseus")
    assert loader("joeharris76/theseus", SHA_A, None) == {}
    assert served == [(tmp_path, SHA_A)]


def test_trusted_dependency_pin_still_requires_matching_downloaded_bytes() -> None:
    inputs = _preparation_inputs()
    original_loader = inputs["artifact_loader"]
    inputs["artifact_loader"] = lambda url: b"tampered" if "pyyaml" in url else original_loader(url)
    with pytest.raises(promotion.PromotionError, match="dependency pyyaml .* has sha256"):
        promotion.verify_lock_change(**inputs)


@pytest.mark.parametrize("fetch_fails", [False, True])
@pytest.mark.parametrize("status", ["added", "renamed"])
def test_ci_bootstrap_reads_authenticated_comments_and_holds_on_fetch_failure(
    monkeypatch: pytest.MonkeyPatch, policy: Policy, fetch_fails: bool, status: str
) -> None:
    from theseus_reviewer import cli, github
    from theseus_reviewer.classifier import ChangedFile

    inputs = _preparation_inputs(bootstrap=True)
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
    monkeypatch.setattr(promotion, "default_source_loader", lambda: inputs["source_loader"])
    monkeypatch.setattr(promotion, "default_artifact_loader", lambda: inputs["artifact_loader"])
    monkeypatch.setattr(promotion, "ci_ancestor_check", lambda: inputs["is_ancestor"])
    monkeypatch.setattr(promotion, "ci_gate_proof", lambda: inputs["gate_proof"])
    record, reason = cli._ci_lock_verification(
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
        assert record is None
        assert reason is not None and "comment fetch unavailable" in reason
    else:
        assert record is not None
        assert reason is None


@pytest.mark.parametrize("suffix", [".so", ".pyd", ".dll", ".dylib", ".data/data/payload"])
def test_pinned_native_dependency_is_verified_without_applying_main_wheel_purity_rules(suffix: str) -> None:
    inputs = _preparation_inputs()
    dependency, digest = _build_wheel("pyyaml", "6.0.3", {f"pyyaml/native{suffix}": b"trusted native or data bytes"})
    head = json.loads(inputs["head_lock_text"])
    head["dependencies"][0]["sha256"] = digest
    inputs["head_lock_text"] = json.dumps(head)
    inputs["rules"] = replace(inputs["rules"], dependencies={"pyyaml==6.0.3": digest})
    original_loader = inputs["artifact_loader"]
    inputs["artifact_loader"] = lambda url: dependency if "pyyaml" in url else original_loader(url)
    assert promotion.verify_lock_change(**inputs) is not None
    inputs["artifact_loader"] = lambda url: dependency + b"tampered" if "pyyaml" in url else original_loader(url)
    with pytest.raises(promotion.PromotionError, match="dependency pyyaml .* has sha256"):
        promotion.verify_lock_change(**inputs)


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
    record, reason = cli._ci_lock_verification(
        "BenchBox-dev/BenchBox",
        {"pr": 7, "base_sha": SHA_C, "head_sha": SHA_A},
        policy,
        [ChangedFile.from_api({"filename": promotion.LOCK_PATH, "status": "added"})],
    )
    assert record is None
    assert reason is not None and error in reason


def test_ci_rename_away_from_canonical_lock_is_removal_hold(monkeypatch: pytest.MonkeyPatch, policy: Policy) -> None:
    from theseus_reviewer import cli, github
    from theseus_reviewer.classifier import ChangedFile

    inputs = _preparation_inputs()

    def lock_text(endpoint: str, **_kwargs: Any) -> str:
        if endpoint.endswith(f"?ref={SHA_C}"):
            return inputs["base_lock_text"]
        raise github.GitHubError("gh: Not Found (HTTP 404)")

    monkeypatch.setattr(github, "_gh", lock_text)
    record, reason = cli._ci_lock_verification(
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
    assert record is None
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

    inputs = _preparation_inputs(bootstrap=rename_into_lock)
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
    monkeypatch.setattr(promotion, "default_source_loader", lambda **_kwargs: inputs["source_loader"])
    monkeypatch.setattr(promotion, "default_artifact_loader", lambda: inputs["artifact_loader"])
    monkeypatch.setattr(promotion, "local_ancestor_check", lambda _root, _repo: inputs["is_ancestor"])
    monkeypatch.setattr(promotion, "ci_gate_proof", lambda: inputs["gate_proof"])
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
    record, reason = cli._local_lock_verification(
        {"repo": inputs["repo"], "base_sha": base_sha, "head_sha": head_sha},
        replace(policy, promotion=inputs["rules"]),
        round_inputs,
    )
    if rename_into_lock:
        assert record is not None and record["bootstrap"]
        assert reason is None
    else:
        assert record is None
        assert reason is not None and "lock cannot be removed" in reason


def test_pinned_native_dependency_still_requires_valid_record_integrity() -> None:
    inputs = _preparation_inputs()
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
        promotion.verify_lock_change(**inputs)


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


STAGED_NEW = f"{promotion.STAGED_PROMOTION_DIR}/new/"
STAGED_OLD = f"{promotion.STAGED_PROMOTION_DIR}/old/"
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
SIMILAR_BODY = b"".join(f"line {number}\n".encode() for number in range(1, 21))
SURFACE_OLD = {
    "src/theseus_reviewer/__init__.py": b"VALUE = 1\n",
    "src/theseus_reviewer/cli.py": b"def run():\n    return 1\n",
    "src/theseus_reviewer/moved_from.py": b"identical\ncontent\nmoved\n",
    "src/theseus_reviewer/edited_from.py": SIMILAR_BODY,
    "pyproject.toml": b'[project]\nname = "theseus-reviewer"\nversion = "1"\n',
    ".github/workflows/review.yml": b"name: review\n",
    ".github/workflows/gate.yml": b"name: gate\n",
    ".github/workflows/ci.yml": b"name: ci\n",
    "docs/guide.md": b"guide\n",
    "tests/test_cli.py": b"def test():\n    pass\n",
    "tests/test_old_name.py": b"alpha\nbeta\ngamma\n",
}
SURFACE_NEW = {
    "src/theseus_reviewer/__init__.py": b"VALUE = 1\n",
    "src/theseus_reviewer/cli.py": b"def run():\n    return 2\n",
    "src/theseus_reviewer/moved_to.py": b"identical\ncontent\nmoved\n",
    "src/theseus_reviewer/edited_to.py": SIMILAR_BODY.replace(b"line 20", b"line twenty"),
    "pyproject.toml": b'[project]\nname = "theseus-reviewer"\nversion = "2"\n',
    ".github/workflows/review.yml": b"name: review changed\n",
    ".github/workflows/gate.yml": b"name: gate\n",
    ".github/workflows/ci.yml": b"name: ci changed\n",
    "docs/guide.md": b"guide changed\n",
    "tests/test_cli.py": b"def test():\n    assert True\n",
    "tests/test_new_name.py": b"alpha\nbeta\ngamma\n",
}


def _surface(tree: dict[str, bytes], workflows: dict[str, str] | None = None, *, strict: bool = True) -> frozenset[str]:
    return promotion.executed_surface(
        tree,
        package="theseus-reviewer",
        repository=THESEUS,
        consumer_workflows=(chosen := CONSUMER_WORKFLOWS if workflows is None else workflows),
        pins=dict.fromkeys(chosen, SHA_B),
        strict=strict,
    )


def test_flat_layout_package_files_are_executed() -> None:
    tree = {"theseus_reviewer/__init__.py": b"x\n", "theseus_reviewer/data.json": b"{}\n", "other/mod.py": b"y\n"}
    assert _surface(tree, {}) == {"theseus_reviewer/__init__.py", "theseus_reviewer/data.json"}


def test_nested_workflow_references_inside_the_theseus_tree_are_followed() -> None:
    tree = {
        **SURFACE_NEW,
        ".github/workflows/review.yml": b"jobs:\n  a:\n    uses: ./.github/workflows/ci.yml\n",
    }
    assert ".github/workflows/ci.yml" in _surface(tree)
    tree[".github/workflows/review.yml"] = (
        f"jobs:\n  a:\n    uses: {THESEUS}/.github/workflows/missing.yml@{SHA_B}\n".encode()
    )
    with pytest.raises(promotion.PromotionError, match="missing.yml"):
        _surface(tree)


def test_missing_referenced_workflow_holds() -> None:
    tree = {path: content for path, content in SURFACE_NEW.items() if path != ".github/workflows/gate.yml"}
    with pytest.raises(promotion.PromotionError, match="gate.yml.*missing"):
        _surface(tree)
    inputs = _preparation_inputs()
    inputs["workflow_loader"] = lambda ref: {
        name: text.replace(SHA_B, SHA_C) if ref == SHA_C else text for name, text in CONSUMER_WORKFLOWS.items()
    }
    with pytest.raises(promotion.PromotionError, match="missing from the promoted source"):
        promotion.verify_lock_change(**inputs)


def test_flow_style_workflow_reference_is_found() -> None:
    workflows = {"w.yml": f"jobs: {{gate: {{uses: '{THESEUS}/.github/workflows/gate.yml@{SHA_B}'}}}}\n"}
    assert ".github/workflows/gate.yml" in _surface(SURFACE_NEW, workflows)
    assert ".github/workflows/review.yml" not in _surface(SURFACE_NEW, workflows)


def test_anchored_and_aliased_workflow_reference_is_found() -> None:
    workflows = {
        "w.yml": (
            "x-shared: &shared\n"
            f"  uses: {THESEUS}/.github/workflows/review.yml@{SHA_B}\n"
            "jobs:\n"
            "  first: *shared\n"
            "  second:\n"
            "    <<: *shared\n"
        )
    }
    assert ".github/workflows/review.yml" in _surface(SURFACE_NEW, workflows)


def test_unparseable_workflow_holds() -> None:
    with pytest.raises(promotion.PromotionError, match="cannot be parsed"):
        _surface(SURFACE_NEW, {"w.yml": "jobs: [unclosed\n  - : :\n"})


def test_workflow_references_from_the_base_widen_the_surface() -> None:
    inputs = _preparation_inputs()
    inputs["workflow_loader"] = lambda ref: (
        {"w.yml": f"jobs:\n  a:\n    uses: {THESEUS}/.github/workflows/gate.yml@{SHA_C}\n"} if ref == SHA_C else {}
    )
    with pytest.raises(promotion.PromotionError, match="gate.yml"):
        promotion.verify_lock_change(**inputs)


REPO_ROOT = Path(__file__).resolve().parents[3]
CALLEE = b"""\
on:
  workflow_call:
    inputs:
      environment: {required: true, type: string}
      theseus_ref: {required: true, type: string, default: x}
      gated_base: {type: string}
    secrets:
      REVIEW_CLIENT_ID: {required: true}
      REVIEW_APP_PRIVATE_KEY: {required: true}
      OPENAI_API_KEY: {required: false}
jobs: {}
"""
GOOD_WITH = {"environment": "review", "theseus_ref": SHA_B}
GOOD_SECRETS = {
    "REVIEW_CLIENT_ID": "${{ secrets.REVIEW_CLIENT_ID }}",
    "REVIEW_APP_PRIVATE_KEY": "${{ secrets.PRIVATE }}",
}


def _caller(with_: Any, secrets: Any, *, pin: str = SHA_B) -> str:
    job = {"uses": f"{THESEUS}/.github/workflows/review.yml@{pin}", "with": with_, "secrets": secrets}
    return json.dumps({"jobs": {"call": job}})


def _verify_callers(head: dict[str, str], base: dict[str, str] | None = None, callee: bytes = CALLEE) -> None:
    inputs = _preparation_inputs(new_extra={".github/workflows/review.yml": callee})
    inputs["workflow_loader"] = lambda ref: head if ref == SHA_A else (base or {})
    assert promotion.verify_lock_change(**inputs) is not None


@pytest.mark.parametrize(
    ("with_", "secrets", "message"),
    [
        (GOOD_WITH, {**GOOD_SECRETS, "REVIEW_APP_ID": "v"}, "passes the secret REVIEW_APP_ID"),
        (GOOD_WITH, {"REVIEW_APP_PRIVATE_KEY": "v"}, "does not pass the secret REVIEW_CLIENT_ID"),
        (GOOD_WITH, None, "does not pass the secret REVIEW_CLIENT_ID"),
        ({**GOOD_WITH, "extra": 1}, GOOD_SECRETS, "passes the input extra"),
        ({"environment": "review"}, GOOD_SECRETS, "does not pass the input theseus_ref"),
        (GOOD_WITH, "inherit", "uses secrets: inherit"),
    ],
)
def test_head_caller_that_github_would_not_start_holds(with_: Any, secrets: Any, message: str) -> None:
    with pytest.raises(promotion.PromotionError, match=rf"w\.yml job call {message}"):
        _verify_callers({"w.yml": _caller(with_, secrets)})


def test_caller_names_match_in_any_letter_case() -> None:
    _verify_callers(
        {
            "w.yml": _caller(
                {name.upper(): value for name, value in GOOD_WITH.items()},
                {name.lower(): value for name, value in GOOD_SECRETS.items()},
            )
        }
    )


@pytest.mark.parametrize(
    "name",
    ["x\n::set-output name=decision::review", "\ud800", "n" * 500, "", "a b"],
    ids=["newline", "surrogate", "long", "empty", "space"],
)
def test_malformed_caller_names_hold_without_being_repeated(name: str) -> None:
    for workflow in (
        _caller({**GOOD_WITH, name: 1}, GOOD_SECRETS),
        _caller(GOOD_WITH, {**GOOD_SECRETS, name: "v"}),
        _caller(GOOD_WITH, GOOD_SECRETS).replace('"call"', json.dumps(name)),
    ):
        with pytest.raises(promotion.PromotionError, match="that is not a plain name") as refused:
            _verify_callers({"w.yml": workflow})
        assert len(str(refused.value)) < 200 and "\n" not in str(refused.value)


def test_caller_names_that_are_not_text_hold() -> None:
    call = f"{THESEUS}/.github/workflows/review.yml@{SHA_B}"
    for key in ("0x" + "f" * 5000, "true", "1.5"):
        for workflow in (
            f"jobs:\n  ? {key}\n  : uses: {call}\n",
            f"jobs:\n  call:\n    uses: {call}\n    with:\n      ? {key}\n      : 1\n",
        ):
            with pytest.raises(promotion.PromotionError, match="that is not a plain name"):
                _verify_callers({"w.yml": workflow})


@pytest.mark.parametrize("key", ["with", "secrets"])
def test_caller_block_that_is_not_a_mapping_holds(key: str) -> None:
    blocks: dict[str, Any] = {"with": GOOD_WITH, "secrets": GOOD_SECRETS, key: ["v"]}
    with pytest.raises(promotion.PromotionError, match=f"has a {key} block that is not a mapping"):
        _verify_callers({"w.yml": _caller(blocks["with"], blocks["secrets"])})


def test_declared_secret_without_a_body_is_optional() -> None:
    callee = CALLEE.replace(b"OPENAI_API_KEY: {required: false}", b"OPENAI_API_KEY:")
    assert callee != CALLEE
    _verify_callers({"w.yml": _caller(GOOD_WITH, GOOD_SECRETS)}, callee=callee)
    _verify_callers({"w.yml": _caller(GOOD_WITH, {**GOOD_SECRETS, "OPENAI_API_KEY": "v"})}, callee=callee)


def test_many_calling_jobs_read_the_called_workflow_once_and_keep_the_message_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    original = promotion._declared_call_names
    monkeypatch.setattr(
        promotion, "_declared_call_names", lambda text, label: (reads.append(label), original(text, label))[1]
    )
    job = json.loads(_caller(GOOD_WITH, {}))["jobs"]["call"]
    with pytest.raises(promotion.PromotionError, match="and 390 more") as refused:
        _verify_callers({"w.yml": json.dumps({"jobs": {f"j{index}": job for index in range(200)}})})
    assert reads == [".github/workflows/review.yml"]
    assert len(str(refused.value)) < 2000


def test_called_workflow_that_declares_a_name_that_is_not_text_holds() -> None:
    callee = CALLEE.replace(b"OPENAI_API_KEY: {required: false}", b"on: {required: false}")
    with pytest.raises(promotion.PromotionError, match="declares a name in its secrets that is not a plain name"):
        _verify_callers({"w.yml": _caller(GOOD_WITH, GOOD_SECRETS)}, callee=callee)


@pytest.mark.parametrize("text", ['a: !!timestamp "zz"', 'a: !!bool "zz"', 'a: !!int ""'])
def test_workflow_with_an_invalid_typed_value_holds(text: str) -> None:
    with pytest.raises(promotion.PromotionError, match="cannot be parsed"):
        _verify_callers({"w.yml": text})


def test_caller_refusal_does_not_repeat_the_secret_value() -> None:
    with pytest.raises(promotion.PromotionError) as refused:
        _verify_callers({"w.yml": _caller(GOOD_WITH, {**GOOD_SECRETS, "REVIEW_APP_ID": "ghp_literal"})})
    assert "ghp_literal" not in str(refused.value)


def test_correct_head_caller_passes_whatever_the_base_caller_passes() -> None:
    base = _caller({}, {"REVIEW_APP_ID": "v"}, pin=SHA_C)
    inputs = _preparation_inputs(
        old_extra={".github/workflows/review.yml": b"jobs: {}\n"},
        new_extra={".github/workflows/review.yml": CALLEE},
    )
    inputs["workflow_loader"] = lambda ref: {"w.yml": _caller(GOOD_WITH, GOOD_SECRETS) if ref == SHA_A else base}
    assert promotion.verify_lock_change(**inputs) is not None


def test_job_that_does_not_call_theseus_has_no_caller_contract() -> None:
    other = "jobs:\n  a:\n    uses: someone/else/.github/workflows/x.yml@v1\n    secrets: inherit\n"
    _verify_callers({"w.yml": other + "  b:\n    uses: ./.github/workflows/local.yml\n    secrets: inherit\n"})


def test_shipped_consumer_callers_match_the_shipped_reusable_workflows() -> None:
    shipped = {
        f".github/workflows/{path.name}": path.read_bytes() for path in (REPO_ROOT / ".github/workflows").glob("*.yml")
    }
    callers = {
        f".github/workflows/{path.name}": path.read_text(encoding="utf-8").replace("THESEUS_COMMIT_SHA", SHA_B)
        for path in (REPO_ROOT / "examples/consumer/.github/workflows").glob("*.yml")
    }
    called = "".join(callers.values())
    assert "/gate.yml@" in called and "/review.yml@" in called
    inputs = _preparation_inputs(new_extra=shipped)
    inputs["workflow_loader"] = lambda ref: callers if ref == SHA_A else {}
    assert promotion.verify_lock_change(**inputs) is not None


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
    assert _surface(SURFACE_NEW, {"w.yml": workflow}) == _surface(SURFACE_NEW, {})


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
    for tree in (
        SURFACE_NEW,
        {**SURFACE_NEW, "x/action.yml": b"runs:\n  using: composite\n  steps: []\n"},
        {**SURFACE_NEW, "x/action.yml": b"runs:\n  using: node20\n  main: i.js\n"},
    ):
        with pytest.raises(promotion.PromotionError, match="actions in the Theseus repository are not supported"):
            _surface(tree, {"w.yml": workflow})


def test_step_level_theseus_action_inside_a_theseus_workflow_holds() -> None:
    tree = {
        **SURFACE_NEW,
        ".github/workflows/review.yml": f"jobs:\n  a:\n    steps:\n      - uses: {THESEUS}/x@{SHA_B}\n".encode(),
    }
    with pytest.raises(promotion.PromotionError, match="use job-level reusable workflows"):
        _surface(tree)


@pytest.mark.parametrize("uses", ["./.github/actions/x", "./", "."])
def test_step_level_local_reference_inside_a_theseus_workflow_holds(uses: str) -> None:
    tree = {
        **SURFACE_NEW,
        ".github/workflows/review.yml": f"jobs:\n  a:\n    steps:\n      - uses: {uses}\n".encode(),
    }
    with pytest.raises(promotion.PromotionError, match=r"resolves against \$GITHUB_WORKSPACE"):
        _surface(tree)


def test_job_level_local_workflow_reference_inside_a_theseus_workflow_is_supported() -> None:
    tree = {
        **SURFACE_NEW,
        ".github/workflows/review.yml": b"jobs:\n  a:\n    uses: ./.github/workflows/ci.yml\n",
    }
    assert ".github/workflows/ci.yml" in _surface(tree)


@pytest.mark.parametrize("ref", ["main", "v1", "refs/heads/main", "refs/tags/v1", SHA_C, SHA_B.upper(), SHA_B[:7]])
def test_theseus_reference_not_pinned_to_the_promoted_commit_holds(ref: str) -> None:
    workflow = f"jobs:\n  a:\n    uses: {THESEUS}/.github/workflows/review.yml@{ref}\n"
    with pytest.raises(promotion.PromotionError, match="not the promoted commit"):
        _surface(SURFACE_NEW, {"w.yml": workflow})


def test_theseus_reference_matches_owner_and_repository_case_insensitively() -> None:
    owner, name = THESEUS.split("/")
    spelled = f"{owner.upper()}/{name.title()}"
    workflow = f"jobs:\n  a:\n    uses: {spelled}/.github/workflows/review.yml@{SHA_B}\n"
    assert ".github/workflows/review.yml" in _surface(SURFACE_NEW, {"w.yml": workflow})


def test_git_suffix_on_the_repository_name_is_the_same_repository() -> None:
    workflow = f"jobs:\n  a:\n    uses: {THESEUS}.git/.github/workflows/review.yml@{SHA_B}\n"
    assert ".github/workflows/review.yml" in _surface(SURFACE_NEW, {"w.yml": workflow})
    with pytest.raises(promotion.PromotionError, match="not the promoted commit"):
        _surface(SURFACE_NEW, {"w.yml": workflow.replace(SHA_B, "main")})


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
        _surface(SURFACE_NEW, {"w.yml": f"jobs:\n  a:\n    uses: {uses}\n"})


def test_step_level_reference_that_mentions_the_theseus_repository_but_does_not_parse_holds() -> None:
    workflow = f"jobs:\n  a:\n    steps:\n      - uses: https://github.com/{THESEUS}/x\n"
    with pytest.raises(promotion.PromotionError, match="cannot be resolved"):
        _surface(SURFACE_NEW, {"w.yml": workflow})


def test_nested_local_job_reference_that_is_not_a_workflow_holds() -> None:
    tree = {**SURFACE_NEW, ".github/workflows/review.yml": b"jobs:\n  a:\n    uses: ./scripts/run.yml\n"}
    with pytest.raises(promotion.PromotionError, match="cannot be resolved"):
        _surface(tree)


def _with_head(inputs: dict[str, Any], **changes: Any) -> dict[str, Any]:
    head = json.loads(inputs["head_lock_text"])
    head.update(changes)
    return {**inputs, "head_lock_text": json.dumps(head)}


def test_a_valid_lock_change_yields_the_evidence_record_of_the_exact_head_and_lock() -> None:
    inputs = _preparation_inputs()
    record = promotion.verify_lock_change(**inputs)
    lock = promotion.parse_lock(inputs["head_lock_text"])
    assert record is not None and promotion.valid_promotion_record(record.to_json())
    assert record.head_sha == SHA_A and record.lock_sha256 == promotion.lock_digest(lock)
    assert record.new_source_sha256 == lock.source_sha256 and record.delta_sha256 == lock.delta_sha256


@pytest.mark.parametrize(
    ("field", "match"),
    [
        ("source_sha256", "does not match head lock source_sha256"),
        ("delta_sha256", "does not match the materialized upstream delta"),
    ],
)
def test_a_lock_with_a_wrong_source_or_delta_hash_is_refused(field: str, match: str) -> None:
    inputs = _with_head(_preparation_inputs(), **{field: "0" * 64})
    with pytest.raises(promotion.PromotionError, match=match):
        promotion.verify_lock_change(**inputs)


def test_a_base_lock_whose_source_hash_does_not_match_its_tree_is_refused() -> None:
    inputs = _preparation_inputs()
    base = json.loads(inputs["base_lock_text"])
    base["source_sha256"] = "0" * 64
    with pytest.raises(promotion.PromotionError, match="prior locked theseus source tree"):
        promotion.verify_lock_change(**{**inputs, "base_lock_text": json.dumps(base)})


def test_a_wheel_that_differs_from_the_locked_source_is_refused() -> None:
    inputs = _preparation_inputs()
    other, digest = _build_wheel("theseus-reviewer", "0.2.0", {"theseus_reviewer/__init__.py": b"VALUE = 99\n"})
    inputs = _with_head(inputs, artifact={**json.loads(inputs["head_lock_text"])["artifact"], "sha256": digest})
    original = inputs["artifact_loader"]
    inputs["artifact_loader"] = lambda url: other if "theseus" in url and "pyyaml" not in url else original(url)
    with pytest.raises(promotion.PromotionError, match="do not match the reviewed upstream source tree"):
        promotion.verify_lock_change(**inputs)


def test_a_wheel_with_extra_package_files_is_refused() -> None:
    inputs = _preparation_inputs()
    other, digest = _build_wheel(
        "theseus-reviewer",
        "0.2.0",
        {"theseus_reviewer/__init__.py": b"VALUE = 2\n", "theseus_reviewer/extra.py": b"BACKDOOR = 1\n"},
    )
    inputs = _with_head(inputs, artifact={**json.loads(inputs["head_lock_text"])["artifact"], "sha256": digest})
    original = inputs["artifact_loader"]
    inputs["artifact_loader"] = lambda url: other if "theseus" in url and "pyyaml" not in url else original(url)
    with pytest.raises(promotion.PromotionError, match="file list does not match"):
        promotion.verify_lock_change(**inputs)


def _facts(**broken: bool) -> Any:
    def check(_repo: str, ancestor: str, descendant: str) -> bool:
        if descendant == promotion.DEFAULT_BRANCH:
            return not broken.get("unmerged")
        if "v0.2.0" in (ancestor, descendant):
            return not broken.get("wrong_tag")
        if ancestor == SHA_C:
            return not broken.get("downgrade")
        return True

    return check


def test_a_lock_change_at_the_tagged_default_branch_commit_descending_from_the_base_is_verified() -> None:
    inputs = {**_preparation_inputs(), "is_ancestor": _facts()}
    assert promotion.verify_lock_change(**inputs) is not None


@pytest.mark.parametrize(
    ("broken", "match"),
    [
        ("unmerged", "is not on the default branch"),
        ("wrong_tag", "is not the commit tag v0.2.0 points to"),
        ("downgrade", "is not a descendant of the locked"),
    ],
)
def test_a_lock_change_with_unproven_provenance_is_refused(broken: str, match: str) -> None:
    inputs = {**_preparation_inputs(), "is_ancestor": _facts(**{broken: True})}
    with pytest.raises(promotion.PromotionError, match=match):
        promotion.verify_lock_change(**inputs)


def test_a_failing_compare_api_refuses_the_lock_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from theseus_reviewer import github

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise github.GitHubError("gh: Not Found (HTTP 404)")

    monkeypatch.setattr(github, "get_json", fail)
    inputs = {**_preparation_inputs(), "is_ancestor": promotion.ci_ancestor_check()}
    with pytest.raises(promotion.PromotionError, match="provenance could not be verified"):
        promotion.verify_lock_change(**inputs)


def test_a_lock_pinning_a_later_default_branch_commit_than_its_tag_is_refused() -> None:
    from lineage_support import lineage_check

    later = "e" * 40
    inputs = _preparation_inputs()
    head = json.loads(inputs["head_lock_text"])
    head.update(source_commit=later, workflow_sha=later)
    original = inputs["source_loader"]
    inputs.update(
        head_lock_text=json.dumps(head),
        source_loader=lambda repo, commit, prefixes: original(repo, SHA_B if commit == later else commit, prefixes),
    )
    lineage = [SHA_C, SHA_B, later]
    inputs["is_ancestor"] = lineage_check(lineage, {"v0.2.0": SHA_B})
    with pytest.raises(promotion.PromotionError, match="is not the commit tag v0.2.0 points to"):
        promotion.verify_lock_change(**inputs)
    inputs["is_ancestor"] = lineage_check(lineage, {"v0.2.0": later})
    assert promotion.verify_lock_change(**inputs) is not None
    inputs = _preparation_inputs()
    inputs["is_ancestor"] = lineage_check(lineage, {"v0.2.0": later})
    with pytest.raises(promotion.PromotionError, match="is not the commit tag v0.2.0 points to"):
        promotion.verify_lock_change(**inputs)


def test_the_compare_seam_resolves_the_default_branch_and_trusts_only_ahead_or_identical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from theseus_reviewer import github

    seen: list[str] = []
    status = {"value": "ahead"}

    def fetch(endpoint: str) -> dict[str, Any]:
        seen.append(endpoint)
        return {"default_branch": "trunk"} if endpoint.endswith("/theseus") else {"status": status["value"]}

    monkeypatch.setattr(github, "get_json", fetch)
    check = promotion.ci_ancestor_check()
    assert check("joeharris76/theseus", SHA_A, promotion.DEFAULT_BRANCH)
    assert seen[-1] == f"repos/joeharris76/theseus/compare/{SHA_A}...trunk"
    for value in ("behind", "diverged"):
        status["value"] = value
        assert not check("joeharris76/theseus", SHA_A, SHA_B)
    assert check("joeharris76/theseus", SHA_A, SHA_A)


def test_the_path_map_keeps_the_longest_prefix_and_drops_unrelated_files() -> None:
    files = {
        "pkg/a.py": b"a",
        "pkg/sub/b.py": b"b",
        "pkg/sub": b"file named like the nested directory",
        "other/c.py": b"c",
        "pkgx/d.py": b"d",
    }
    mapped = promotion.apply_path_map(files, {"pkg": "dst", "pkg/sub": "deep"})
    assert mapped == {"dst/a.py": b"a", "deep/b.py": b"b", "deep": b"file named like the nested directory"}


def test_a_path_map_that_collides_after_mapping_is_refused() -> None:
    with pytest.raises(promotion.PromotionError, match="collides"):
        promotion.apply_path_map({"a/x.py": b"1", "b/x.py": b"2"}, {"a": "dst", "b": "dst"})


def test_a_bootstrap_with_two_spellings_of_one_path_map_source_is_rejected() -> None:
    colliding = _lock_payload(
        bootstrap={
            "baseline_repo": "BenchBox-dev/BenchBox",
            "baseline_commit": SHA_A,
            "baseline_source_sha256": "1" * 64,
            "path_map": {"pkg/a": "dst/one", "pkg/a/": "dst/two"},
            "reviewer": "joeharris76",
            "approved_head": SHA_B,
        }
    )
    with pytest.raises(promotion.PromotionError, match="duplicate bootstrap path_map"):
        promotion.parse_lock(json.dumps(colliding))


MERGED_AT = "2026-12-03T10:00:00Z"
APP = "theseus-review"
SQUASH = "5" * 40
PR_HEAD = "6" * 40


def _app_status(state: str = "success", login: str = APP, user_type: str = "Bot", **over: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "context": promotion.SOURCE_GATE_CONTEXT,
        "state": state,
        "creator": {"login": f"{login}[bot]" if user_type == "Bot" else login, "type": user_type},
        "created_at": "2026-12-03T09:00:00Z",
        "description": status_text.GATE_PASS_VERDICT if state == "success" else "Blocked",
        **over,
    }


def _merged_pull(**over: Any) -> dict[str, Any]:
    return {
        "merged_at": MERGED_AT,
        "merge_commit_sha": SQUASH,
        "head": {"sha": PR_HEAD},
        "base": {"ref": "main", "repo": {"default_branch": "main"}},
        **over,
    }


def _reads(pulls: Any, statuses: dict[str, Any], trees: dict[str, Any] | None = None) -> Any:
    def read(path: str) -> Any:
        if "/git/commits/" in path:
            outcome = (trees or {}).get(path.rsplit("/", 1)[1], "a" * 40)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome if isinstance(outcome, dict) else {"tree": {"sha": outcome}}
        if "/pulls" in path:
            if isinstance(pulls, Exception):
                raise pulls
            return pulls
        sha = path.split("/commits/")[1].split("/")[0]
        outcome = statuses.get(sha, [])
        if isinstance(outcome, Exception):
            raise outcome
        if not isinstance(outcome, list):
            return outcome
        page = int(path.rsplit("page=", 1)[1])
        return outcome[(page - 1) * 100 : page * 100]

    return read


REPO = "joeharris76/theseus"


@pytest.mark.parametrize("failure", ["", "absent", "duplicate", "tree", "bot", "red", "side", "unavailable"])
def test_range_requires_every_first_parent_to_have_a_gated_merge(failure: str) -> None:
    inputs = _preparation_inputs()
    middle = _merged_pull(merge_commit_sha=SHA_A, head={"sha": SQUASH})
    pulls = [_merged_pull(merge_commit_sha=SHA_B)]
    if failure != "absent":
        pulls.append(middle)
    if failure == "duplicate":
        pulls.append(middle)
    status = _app_status(description="Pass · only exempt paths changed")
    if failure == "bot":
        status = _app_status(login="unrelated")
    if failure == "red":
        status = _app_status(state="failure")
    trees = {SHA_A: "9" * 40} if failure == "tree" else {}
    api = _reads(pulls, {PR_HEAD: [_app_status()], SQUASH: [status]}, trees)

    def read(path: str) -> Any:
        result = api(path)
        if path.endswith("/git/commits/" + SHA_B):
            if failure == "unavailable":
                raise ValueError("history unavailable")
            result["parents"] = [{"sha": SHA_A}, {"sha": SHA_C}]
        if path.endswith("/git/commits/" + SHA_A):
            result["parents"] = [] if failure == "side" else [{"sha": SHA_C}]
        return result

    inputs["gate_proof"] = promotion.gate_proof_from(read)
    inputs["rules"] = replace(inputs["rules"], verify_first_parent_range=True)
    if failure:
        with pytest.raises(promotion.PromotionError, match="source"):
            promotion.verify_lock_change(**inputs)
    else:
        assert promotion.verify_lock_change(**inputs) is not None


def test_a_squash_merge_is_proven_by_the_gate_success_of_the_pull_request_head() -> None:
    proven = promotion.gate_proof_from(_reads([_merged_pull()], {PR_HEAD: [_app_status()]}))
    assert proven(REPO, SQUASH, APP) is True


@pytest.mark.parametrize(
    "description",
    [
        status_text.gate_pass_standin("joeharris76"),
        status_text.GATE_PASS_EXEMPT,
        "",
    ],
    ids=["stand-in", "exempt", "no-description"],
)
def test_a_gate_pass_without_a_reviewer_verdict_proves_no_review_of_the_source(description: str) -> None:
    proven = promotion.gate_proof_from(_reads([_merged_pull()], {PR_HEAD: [_app_status(description=description)]}))
    assert proven(REPO, SQUASH, APP) is False


@pytest.mark.parametrize(
    "statuses",
    [
        [_app_status(created_at=MERGED_AT)],
        [_app_status(created_at="2026-12-03T05:00:00+05:00")],
        [_app_status(state="failure", id=1), _app_status(id=2, created_at="2026-12-03T09:30:00Z")],
        [_app_status(), _app_status(state="failure", id=2, created_at="2026-12-03T10:30:00Z")],
        [_app_status(), _app_status(id=2, created_at="2026-12-03T10:30:00Z", login="someone-else", state="failure")],
    ],
    ids=["at-the-merge", "offset-spelling", "later-success-supersedes", "post-merge-failure-ignored", "other-actor"],
)
def test_only_the_gate_statuses_posted_by_the_merge_count(statuses: list[dict[str, Any]]) -> None:
    proven = promotion.gate_proof_from(_reads([_merged_pull()], {PR_HEAD: statuses}))
    assert proven(REPO, SQUASH, APP) is True


def test_the_pre_merge_success_is_found_behind_a_hundred_later_statuses() -> None:
    later = [_app_status(state="failure", id=1000 - number, created_at="2026-12-03T11:00:00Z") for number in range(100)]
    reads = _reads([_merged_pull()], {PR_HEAD: [*later, _app_status()]})
    assert promotion.gate_proof_from(reads)(REPO, SQUASH, APP) is True
    reads = _reads([_merged_pull()], {PR_HEAD: [*later, _app_status(state="failure")]})
    assert promotion.gate_proof_from(reads)(REPO, SQUASH, APP) is False


def test_a_status_search_beyond_the_page_cap_is_unavailable_never_a_pass() -> None:
    later = [
        _app_status(state="failure", id=100_000 - number, created_at="2026-12-03T11:00:00Z")
        for number in range(promotion.MAX_STATUS_PAGES * 100)
    ]
    reads = _reads([_merged_pull()], {PR_HEAD: [*later, _app_status()]})
    with pytest.raises(promotion.ProvenanceUnavailable, match="pages of statuses"):
        promotion.gate_proof_from(reads)(REPO, SQUASH, APP)


def test_a_squash_whose_tree_differs_from_the_gated_head_is_not_proven() -> None:
    reads = _reads([_merged_pull()], {PR_HEAD: [_app_status()]}, {SQUASH: "b" * 40, PR_HEAD: "a" * 40})
    assert promotion.gate_proof_from(reads)(REPO, SQUASH, APP) is False
    reads = _reads([_merged_pull()], {PR_HEAD: [_app_status()]}, {SQUASH: "b" * 40, PR_HEAD: "b" * 40})
    assert promotion.gate_proof_from(reads)(REPO, SQUASH, APP) is True


@pytest.mark.parametrize(
    "trees",
    [
        {SQUASH: promotion.github.GitHubError("gh: server error (HTTP 500)")},
        {PR_HEAD: promotion.github.GitHubError("gh: Not Found (HTTP 404)")},
        {SQUASH: {"sha": "a" * 40}},
        {PR_HEAD: {"tree": {}}},
        {SQUASH: ""},
    ],
    ids=["locked-tree-failure", "head-tree-failure", "no-tree-field", "no-tree-sha", "empty-tree-sha"],
)
def test_an_unreadable_tree_is_unavailable_never_a_pass(trees: dict[str, Any]) -> None:
    reads = _reads([_merged_pull()], {PR_HEAD: [_app_status()]}, trees)
    with pytest.raises(promotion.ProvenanceUnavailable):
        promotion.gate_proof_from(reads)(REPO, SQUASH, APP)


@pytest.mark.parametrize(
    ("pulls", "statuses"),
    [
        ([], {}),
        ([_merged_pull(merged_at=None)], {PR_HEAD: [_app_status()]}),
        ([_merged_pull(merge_commit_sha="7" * 40)], {PR_HEAD: [_app_status()]}),
        ([_merged_pull(base={"ref": "side", "repo": {"default_branch": "main"}})], {PR_HEAD: [_app_status()]}),
        ([_merged_pull()], {}),
        ([_merged_pull()], {"8" * 40: [_app_status()]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(login="someone-else")]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(login=APP, user_type="User")]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(context="review-verdict")]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(state="failure")]}),
        (
            [_merged_pull()],
            {PR_HEAD: [_app_status(), _app_status(state="failure", id=2, created_at="2026-12-03T09:30:00Z")]},
        ),
        ([_merged_pull()], {PR_HEAD: [_app_status(state="pending")]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(created_at="2026-12-03T10:00:01Z")]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(created_at="2026-12-03T10:00:01+00:00")]}),
    ],
    ids=[
        "direct-push",
        "unmerged-pull",
        "merge-commit-of-another-pull",
        "merged-into-another-base",
        "no-status",
        "status-on-another-sha",
        "status-by-another-actor",
        "status-by-a-user-of-the-same-name",
        "another-context",
        "failed-gate",
        "later-failure-supersedes-success",
        "pending-gate",
        "success-posted-after-the-merge",
        "success-posted-after-the-merge-offset-spelling",
    ],
)
def test_a_commit_without_gate_evidence_from_the_review_app_is_not_proven(
    pulls: list[dict[str, Any]], statuses: dict[str, Any]
) -> None:
    assert promotion.gate_proof_from(_reads(pulls, statuses))(REPO, SQUASH, APP) is False


@pytest.mark.parametrize(
    ("pulls", "statuses"),
    [
        (promotion.github.GitHubError("gh: Forbidden (HTTP 403)"), {}),
        ([_merged_pull()], {PR_HEAD: promotion.github.GitHubError("gh: server error (HTTP 500)")}),
        ([{"merged_at": MERGED_AT, "merge_commit_sha": SQUASH}], {}),
        ([_merged_pull()], {PR_HEAD: [_app_status(created_at="yesterday")]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(created_at=None)]}),
        ([_merged_pull()], {PR_HEAD: [_app_status(created_at="2026-12-03T09:00:00")]}),
        ([_merged_pull(merged_at="soon")], {PR_HEAD: [_app_status()]}),
        ({"message": "not a list"}, {}),
    ],
    ids=[
        "pulls-api-failure",
        "status-api-failure",
        "unreadable-pull",
        "bad-status-time",
        "missing-status-time",
        "status-time-without-zone",
        "bad-merge-time",
        "unreadable-answer",
    ],
)
def test_an_unreadable_or_failing_gate_lookup_is_unavailable_never_a_pass(pulls: Any, statuses: dict[str, Any]) -> None:
    with pytest.raises(promotion.ProvenanceUnavailable):
        promotion.gate_proof_from(_reads(pulls, statuses))(REPO, SQUASH, APP)


def test_a_lock_change_is_refused_without_gate_evidence_or_a_named_gate_app() -> None:
    inputs = _preparation_inputs()
    with pytest.raises(promotion.PromotionError, match="no merged pull request with the same tree whose head"):
        promotion.verify_lock_change(**{**inputs, "gate_proof": lambda _repo, _commit, _login: False})
    with pytest.raises(promotion.PromotionError, match="provenance cannot be verified"):
        promotion.verify_lock_change(**{**inputs, "gate_proof": None})
    with pytest.raises(promotion.PromotionError, match="names no gate_login"):
        promotion.verify_lock_change(**{**inputs, "rules": replace(inputs["rules"], gate_login="")})
    seen: list[tuple[str, str, str]] = []
    promotion.verify_lock_change(**{**inputs, "gate_proof": lambda *args: seen.append(args) or True})
    assert seen == [("joeharris76/theseus", SHA_B, "theseus-review")]


def test_a_failing_gate_lookup_refuses_the_lock_change_as_unverifiable() -> None:
    def broken(*_args: str) -> bool:
        raise promotion.ProvenanceUnavailable("the API is unreachable")

    with pytest.raises(promotion.PromotionError, match="provenance could not be verified"):
        promotion.verify_lock_change(**{**_preparation_inputs(), "gate_proof": broken})


def test_the_policy_names_the_review_app_whose_gate_success_counts() -> None:
    from conftest import ALPHA_POLICY
    from theseus_reviewer._vendor import yaml
    from theseus_reviewer.policy import PolicyError, parse_policy

    raw = yaml.safe_load(ALPHA_POLICY.read_text(encoding="utf-8"))
    raw["promotion"] = {"repository": REPO, "gate_login": "theseus-review[bot]"}
    assert parse_policy(raw).promotion.gate_login == "theseus-review"
    raw["promotion"] = {"repository": REPO}
    assert parse_policy(raw).promotion.gate_login == ""
    raw["promotion"] = {"repository": REPO, "gate_login": 7}
    with pytest.raises(PolicyError, match="gate_login"):
        parse_policy(raw)
