from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from theseus_reviewer.projection import ProjectionError, review_view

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
    with review_view(
        raw,
        head=head,
        omitted_paths={"src/bulk.bin"},
        artifacts={"review/current.diff": artifact, "review/retry.diff": retry},
    ) as view:
        assert {p.relative_to(view).as_posix() for p in view.rglob("*") if not p.is_dir()} == {
            "review/current.diff",
            "review/retry.diff",
            "src/policy reader.py",
            "src/bulk.bin.policy",
        }
        assert (view / "src" / "policy reader.py").read_bytes() == b"trusted context\n"
        assert (view / "src" / "bulk.bin.policy").read_bytes() == b"inspect adjacent metadata\n"
        assert (view / "review" / "current.diff").read_bytes() == artifact.read_bytes()
        assert (view / "review" / "retry.diff").read_bytes() == retry.read_bytes()
    assert not view.exists()


@pytest.mark.parametrize(
    "name", ["../escape", ".git/config", "src/bulk.bin", "src/bulk.bin/diff", "src/bulk.bin.policy"]
)
def test_refuses_unsafe_or_colliding_artifact_names(checkout: tuple[Path, Path, str], name: str) -> None:
    _, raw, head = checkout
    artifact = raw / "filtered.diff"
    artifact.write_bytes(b"filtered")
    with pytest.raises(ProjectionError):
        with review_view(raw, head=head, omitted_paths={"src/bulk.bin"}, artifacts={name: artifact}):
            pytest.fail("a partial or unsafe view was exposed")


def test_refuses_mismatched_head(checkout: tuple[Path, Path, str]) -> None:
    _, raw, _ = checkout
    with pytest.raises(ProjectionError, match="not at the reviewed head"):
        with review_view(raw, head=_git(raw, "rev-parse", "HEAD^"), omitted_paths=()):
            pytest.fail("a view for the wrong head was exposed")


def test_does_not_read_omitted_blob_and_refuses_missing_allowed_blob(checkout: tuple[Path, Path, str]) -> None:
    original, raw, head = checkout
    oid = _git(original, "rev-parse", "HEAD:src/bulk.bin")
    (original / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    with review_view(raw, head=head, omitted_paths={"src/bulk.bin"}) as view:
        assert (view / "src" / "bulk.bin.policy").read_bytes() == b"inspect adjacent metadata\n"
    with pytest.raises(ProjectionError, match="tracked file is unavailable"):
        with review_view(raw, head=head, omitted_paths=()):
            pytest.fail("a view with missing tracked content was exposed")
