"""The omp pin and reviewer overlay read from the repository named by `consumer.omp_source`."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import github, omp_pin
from ._vendor import yaml
from .policy import OmpSource, PolicyError, relative_path

POLICY_FILE = "omp-source-policy.yml"
OVERLAY_FILE = "omp-source-overlay.yml"
PIN_KEY = "omp_pin_file"

BranchInfo = Callable[[str, str], Any]
FileAt = Callable[[str, str, str], bytes | None]


@dataclass(frozen=True)
class Resolved:
    commit: str
    policy_text: str
    overlay: str
    pin: omp_pin.Pin


def _mapping(text: str, where: str) -> Mapping[str, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyError(f"{where} is not valid YAML: {exc}") from exc
    if not isinstance(data, Mapping):
        raise PolicyError(f"{where} is not a mapping")
    return data


def resolve(source: OmpSource, branch_info: BranchInfo | None = None, file_at: FileAt | None = None) -> Resolved:
    """Read the source policy and its overlay at the one commit the protected branch points at now."""
    repository = f"omp source {source.repository}"
    try:
        info = (branch_info or github.branch_info)(source.repository, source.branch)
        commit = github.tip_of(info, source.branch)
    except (github.GitHubError, ValueError) as exc:
        raise PolicyError(f"{repository}: branch {source.branch} cannot be resolved: {exc}") from exc
    if info.get("protected") is not True:
        raise PolicyError(f"{repository}: branch {source.branch} is not protected; a source branch must be protected")

    def read(path: str) -> tuple[str, str]:
        where = f"{repository}: {path} at commit {commit}"
        try:
            data = (file_at or github.file_at)(source.repository, commit, path)
            if data is None:
                raise PolicyError(f"{where} does not exist")
            return data.decode("utf-8"), where
        except (github.GitHubError, UnicodeDecodeError) as exc:
            raise PolicyError(f"{where} cannot be read: {exc}") from exc

    policy_text, where = read(source.policy)
    data = _mapping(policy_text, where)
    consumer = data.get("consumer")
    if not isinstance(consumer, Mapping):
        raise PolicyError(f"{where} has no consumer section")
    if "omp_source" in consumer:
        raise PolicyError(f"{where} names another omp_source; a source must hold its own pin and overlay")
    try:
        pin = omp_pin.parse_pin(data)
    except omp_pin.PinError as exc:
        raise PolicyError(f"{where}: {exc}") from exc
    overlay, overlay_where = read(relative_path(consumer.get("omp_config"), f"{where}: consumer omp_config"))
    _mapping(overlay, overlay_where)
    return Resolved(commit, policy_text, overlay, pin)


def apply(plan: dict[str, Any], source: OmpSource, out_dir: Path) -> None:
    """Store the resolved pin and overlay beside the plan, so no later step reads the branch again."""
    resolved = resolve(source)
    out_dir.mkdir(parents=True, exist_ok=True)
    policy_file, overlay_file = out_dir.absolute() / POLICY_FILE, out_dir.absolute() / OVERLAY_FILE
    policy_file.write_bytes(resolved.policy_text.encode("utf-8"))
    overlay_file.write_bytes(resolved.overlay.encode("utf-8"))
    build = resolved.pin.builds.get(omp_pin.current_platform())
    plan.update(
        {
            "omp_config": str(overlay_file),
            PIN_KEY: str(policy_file),
            "omp_version": resolved.pin.version,
            "omp_sha256": "" if build is None else build.sha256,
            "omp_source": {
                "repository": source.repository,
                "branch": source.branch,
                "commit": resolved.commit,
                "overlay_sha256": hashlib.sha256(resolved.overlay.encode("utf-8")).hexdigest(),
            },
        }
    )
