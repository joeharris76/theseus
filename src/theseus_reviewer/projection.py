from __future__ import annotations

import json
import os
import stat
from collections.abc import Collection, Mapping
from pathlib import Path

from .brief import create_exclusive
from .diff import SINCE_STAGED_NAME, STAGED_DIFF_NAME
from .gitdiff import run_process


class ProjectionError(RuntimeError):
    pass


def _git_environment() -> dict[str, str]:
    object_settings = {"GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in object_settings}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    return env


def _git(root: Path, env: Mapping[str, str], *args: str) -> bytes:
    result = run_process(["git", *args], cwd=root, env=env)
    if result.returncode or result.stderr:
        raise ProjectionError(f"could not inspect the reviewed checkout with git {args[0]}")
    return result.stdout


def _git_path(value: bytes) -> Path:
    path = Path(os.fsdecode(value))
    if not path.is_absolute():
        raise ProjectionError("git reported a non-absolute storage path")
    return path


def _parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if any(c in name for c in "\\:\0") or any(p.casefold() in {"", ".", "..", ".git"} for p in parts):
        raise ProjectionError("the review index has an unsafe relative path")
    return parts


def _blobs(checkout: Path, env: Mapping[str, str], head: str, omitted: Collection[str]) -> dict[str, str]:
    files = {}
    for record in _git(checkout, env, "ls-tree", "-rz", "--full-tree", head).split(b"\0")[:-1]:
        metadata, name = record.split(b"\t", 1)
        mode, _, oid = metadata.split()
        if mode in (b"100644", b"100755"):
            path = os.fsdecode(name)
            if path not in omitted:
                _parts(path)
                files[path] = oid.decode("ascii")
    return files


def write_review_index(
    checkout: Path,
    target: Path,
    *,
    head: str,
    omitted_paths: Collection[str],
    artifacts: Mapping[str, Path] | None = None,
) -> Path:
    try:
        checkout = checkout.resolve(strict=True)
        env = _git_environment()
        top = _git_path(_git(checkout, env, "rev-parse", "--show-toplevel").removesuffix(b"\n"))
        if top.resolve(strict=True) != checkout:
            raise ProjectionError("the reviewed checkout must be a worktree root")
        if _git(checkout, env, "rev-parse", "--verify", "HEAD") != os.fsencode(head) + b"\n":
            raise ProjectionError("the checkout is not at the reviewed head")
        omitted = frozenset(omitted_paths)
        files = _blobs(checkout, env, head, omitted | {STAGED_DIFF_NAME, SINCE_STAGED_NAME})
        staged = {}
        for name, path in (artifacts or {}).items():
            parts = _parts(name)
            if name in files or any("/".join(parts[:n]) in omitted for n in range(1, len(parts) + 1)):
                raise ProjectionError("the staged review patch overlaps a tracked path")
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ProjectionError("the staged review patch is not a regular file")
            staged[name] = str(path.resolve(strict=True))
        index = {"checkout": str(checkout), "files": files, "artifacts": staged}
        create_exclusive(target, json.dumps(index, separators=(",", ":")).encode("utf-8"))
        return target.resolve(strict=True)
    except ProjectionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise ProjectionError("could not construct the scoped review index") from exc
