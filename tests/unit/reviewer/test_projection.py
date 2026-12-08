from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from theseus_reviewer.projection import ProjectionError, write_review_index

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return subprocess.check_output(["git", *args], cwd=root, env=env, text=True).rstrip("\n")


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, Path, str]:
    original = tmp_path / "original checkout"
    original.mkdir()
    _git(original, "init", "-q")
    (original / "src").mkdir()
    (original / "src" / "policy reader.py").write_bytes(b"trusted context\n")
    (original / "src" / "bulk.bin").write_bytes(b"excluded payload\x00\xff")
    (original / "src" / "bulk.bin.policy").write_bytes(b"inspect adjacent metadata\n")
    _git(original, "add", ".")
    _git(original, "commit", "-qm", "reviewed files")
    commit = _git(original, "rev-parse", "HEAD")
    oid = _git(original, "rev-parse", "HEAD:src/bulk.bin.policy")
    _git(original, "update-index", "--add", "--cacheinfo", f"120000,{oid},link")
    _git(original, "update-index", "--add", "--cacheinfo", f"160000,{commit},submodule")
    _git(original, "commit", "-qm", "non-regular entries")
    raw = tmp_path / "staged"
    _git(tmp_path, "clone", "-q", "--shared", str(original), str(raw))
    return original, raw, _git(raw, "rev-parse", "HEAD")


def test_projects_only_reviewed_regular_blobs_and_named_artifacts(
    checkout: tuple[Path, Path, str], tmp_path: Path
) -> None:
    _, raw, head = checkout
    artifact = raw / "filtered.diff"
    artifact.write_bytes(b"filtered current diff\r\n")
    retry = tmp_path / "retry.diff"
    retry.write_bytes(b"filtered retry text without newline")
    (raw / "staged-only").write_bytes(b"not at reviewed HEAD")
    _git(raw, "add", "staged-only")
    (raw / "src" / "policy reader.py").write_bytes(b"not the reviewed bytes")
    index = write_review_index(
        raw,
        tmp_path / "index.json",
        head=head,
        omitted_paths={"src/bulk.bin"},
        artifacts={"review/current.diff": artifact, "review/retry.diff": retry},
    )
    contents = json.loads(index.read_bytes())
    assert contents["files"] == {
        name: _git(raw, "rev-parse", f"HEAD:{name}") for name in ("src/policy reader.py", "src/bulk.bin.policy")
    }
    assert contents["artifacts"] == {
        "review/current.diff": str(artifact.resolve()),
        "review/retry.diff": str(retry.resolve()),
    }


@pytest.mark.parametrize(
    "name", ["../escape", ".git/config", "src/bulk.bin", "src/bulk.bin/diff", "src/bulk.bin.policy"]
)
def test_refuses_unsafe_or_colliding_artifact_names(checkout: tuple[Path, Path, str], name: str) -> None:
    _, raw, head = checkout
    artifact = raw / "filtered.diff"
    artifact.write_bytes(b"filtered")
    with pytest.raises(ProjectionError):
        write_review_index(
            raw, raw / "index.json", head=head, omitted_paths={"src/bulk.bin"}, artifacts={name: artifact}
        )


@pytest.mark.skipif(os.name == "nt", reason="these literal Git paths are not valid Windows filenames")
def test_indexes_literal_tracked_names(checkout: tuple[Path, Path, str]) -> None:
    _, raw, _ = checkout
    names = ("metadata:42", "notes\\literal")
    for name in names:
        (raw / name).write_text(name, encoding="utf-8")
    _git(raw, "add", "--", *names)
    _git(raw, "commit", "-qm", "literal names")
    head = _git(raw, "rev-parse", "HEAD")
    manifest = write_review_index(raw, raw / "index.json", head=head, omitted_paths=())
    indexed = json.loads(manifest.read_bytes())["files"]
    assert {name: indexed[name] for name in names} == {name: _git(raw, "rev-parse", f"HEAD:{name}") for name in names}


def test_refuses_mismatched_head(checkout: tuple[Path, Path, str]) -> None:
    _, raw, _ = checkout
    with pytest.raises(ProjectionError, match="not at the reviewed head"):
        write_review_index(raw, raw / "index.json", head=_git(raw, "rev-parse", "HEAD^"), omitted_paths=())


def test_indexing_large_payloads_does_not_pull_blob_bytes(checkout: tuple[Path, Path, str], tmp_path: Path) -> None:
    original, raw, head = checkout
    oid = _git(original, "rev-parse", "HEAD:src/bulk.bin")
    (original / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    index = write_review_index(raw, tmp_path / "index.json", head=head, omitted_paths={"src/bulk.bin"})
    assert "src/bulk.bin" not in json.loads(index.read_bytes())["files"]
