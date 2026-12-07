from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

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


def _path_key(part: str) -> str:
    return unicodedata.normalize("NFD", part.casefold())


def _parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if any(c in name for c in "\\:\0") or any(_path_key(part) in {"", ".", "..", ".git"} for part in parts):
        raise ProjectionError("the review view has an unsafe relative path")
    return parts


def _blobs(
    checkout: Path, env: Mapping[str, str], head: str, omitted: Collection[str]
) -> Iterator[tuple[tuple[str, ...], bytes]]:
    for record in _git(checkout, env, "ls-tree", "-rz", "--full-tree", head).split(b"\0")[:-1]:
        metadata, name = record.split(b"\t", 1)
        mode, _, oid = metadata.split()
        if mode in (b"100644", b"100755"):
            path = os.fsdecode(name)
            if path not in omitted:
                yield _parts(path), oid


def _copy_blobs(
    checkout: Path, env: Mapping[str, str], view: Path, blobs: Iterator[tuple[tuple[str, ...], bytes]]
) -> None:
    with subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=checkout,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        try:
            for parts, oid in blobs:
                process.stdin.write(oid + b"\n")
                process.stdin.flush()
                header = process.stdout.readline().split()
                if len(header) != 3 or header[:2] != [oid, b"blob"]:
                    raise ProjectionError("a tracked file is unavailable at the reviewed head")
                destination = view.joinpath(*parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                remaining = int(header[2])
                with destination.open("xb") as target:
                    while remaining:
                        chunk = process.stdout.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ProjectionError("a tracked file ended unexpectedly")
                        target.write(chunk)
                        remaining -= len(chunk)
                if process.stdout.read(1) != b"\n":
                    raise ProjectionError("invalid Git blob stream")
        except BaseException:
            process.kill()
            raise
        finally:
            process.stdin.close()
        if process.wait():
            raise ProjectionError("could not read tracked files from the reviewed head")


def _copy_artifacts(view: Path, artifacts: Mapping[str, Path], omitted: Collection[str]) -> None:
    excluded = {tuple(map(_path_key, _parts(name))) for name in omitted}
    for name, source in artifacts.items():
        parts = _parts(name)
        key = tuple(map(_path_key, parts))
        if any(key[:size] in excluded for size in range(1, len(key) + 1)):
            raise ProjectionError("a review artifact overlaps an omitted path")
        if not source.is_absolute() or not stat.S_ISREG(source.lstat().st_mode):
            raise ProjectionError("a review artifact is not an absolute regular file")
        destination = view.joinpath(*parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as original, destination.open("xb") as target:
            shutil.copyfileobj(original, target)


@contextmanager
def review_view(
    checkout: Path,
    *,
    head: str,
    omitted_paths: Collection[str],
    artifacts: Mapping[str, Path] | None = None,
) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="theseus-view-") as scratch:
        try:
            root = Path(scratch).resolve(strict=True)
            checkout = checkout.resolve(strict=True)
            env = _git_environment()
            if run_process(["git", "rev-parse", "--git-dir"], cwd=root, env=env).returncode == 0:
                raise ProjectionError("the temporary review directory is inside a Git repository")
            top = _git_path(_git(checkout, env, "rev-parse", "--show-toplevel").removesuffix(b"\n"))
            if top.resolve(strict=True) != checkout:
                raise ProjectionError("the reviewed checkout must be a worktree root")
            if _git(checkout, env, "rev-parse", "--verify", "HEAD") != os.fsencode(head) + b"\n":
                raise ProjectionError("the checkout is not at the reviewed head")
            if root.is_relative_to(checkout):
                raise ProjectionError("the review view overlaps the raw checkout")
            omitted = frozenset(omitted_paths)
            for name in omitted:
                _parts(name)
            _copy_blobs(checkout, env, root, _blobs(checkout, env, head, omitted))
            _copy_artifacts(root, artifacts or {}, omitted)
            if any((root / name).exists() for name in omitted):
                raise ProjectionError("an omitted path aliases projected content")
        except ProjectionError:
            raise
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            raise ProjectionError("could not safely construct the Git-free review view") from exc
        yield root
