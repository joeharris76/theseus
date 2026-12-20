from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import guidance
from .inert_paths import InertMatcher
from .policy import Consumer, PolicyError
from .soundness_paths import Matcher, load_rules


@dataclass(frozen=True)
class Matchers:
    soundness: Matcher
    inert: InertMatcher | None
    guidance: str | None = None
    records: Mapping[str, str] = field(default_factory=dict)

    def is_soundness_path(self, path: str) -> bool:
        return self.soundness.is_soundness_path(path)

    def is_inert_path(self, path: str) -> bool:
        return self.inert is not None and self.inert.is_inert_path(path)

    def declares_data(self, path: str) -> bool:
        return self.inert is not None and self.inert.declares_data(path)

    def is_declared_data(self, path: str) -> bool:
        return self.inert is not None and self.inert.is_declared_data(path)

    def is_machine_read_doc(self, path: str) -> bool:
        return self.inert is not None and self.inert.is_machine_read_doc(path)

    def is_protected(self, path: str) -> bool:
        return self.is_soundness_path(path) or self.is_machine_read_doc(path)


MAX_RECORD_BYTES = 65536


def _records(paths: tuple[str, ...], root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in paths:
        target = root / path
        if target.is_symlink() or not target.is_file():
            raise PolicyError(
                f"decision record {path} must be a regular file in the trusted checkout (see trusted_paths)"
            )
        if target.stat().st_size > MAX_RECORD_BYTES:
            raise PolicyError(f"decision record {path} is over {MAX_RECORD_BYTES} bytes, the limit")
        try:
            found[path] = target.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PolicyError(f"decision record {path} is not valid UTF-8") from exc
    return found


def load_matchers(consumer: Consumer, root: Path) -> Matchers:
    try:
        soundness = Matcher(load_rules(root / consumer.soundness_manifest))
        inert = InertMatcher.from_file(root / consumer.inert_manifest) if consumer.inert_manifest else None
        text = guidance.read(root, consumer.review_guidance) if consumer.review_guidance else None
    except PolicyError:
        raise
    except (OSError, ValueError) as exc:
        raise PolicyError(f"cannot load the consumer path manifests under {root}: {exc}") from exc
    return Matchers(soundness, inert, text, _records(consumer.decision_records, root))
