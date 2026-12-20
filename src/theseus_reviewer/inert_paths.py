from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .soundness_paths import Rule, glob_matches, load_rules, normalize_path, parse_rules, rules_match

DATA_KIND = "data"
INERT_KINDS = frozenset({"file", "glob", "prefix", "regex", "except", DATA_KIND})
INERT_LABEL = "inert path"


@dataclass(frozen=True)
class InertMatcher:
    rules: tuple[Rule, ...]

    @classmethod
    def from_text(cls, text: str, source: str = "manifest") -> InertMatcher:
        return cls(_exact_data(parse_rules(text, source, INERT_KINDS, INERT_LABEL), source))

    @classmethod
    def from_file(cls, path: Path) -> InertMatcher:
        return cls(_exact_data(load_rules(path, INERT_KINDS, INERT_LABEL), str(path)))

    def matches_exemption(self, path: str) -> bool:
        return rules_match(path, [rule for rule in self.rules if rule.kind not in ("except", DATA_KIND)])

    def declares_data(self, path: str) -> bool:
        """A data rule names this exact file, whatever an except rule says: the file is always reviewed."""
        normalized = normalize_path(path)
        return any(rule.kind == DATA_KIND and rule.pattern == normalized for rule in self.rules)

    def is_declared_data(self, path: str) -> bool:
        return self.declares_data(path) and not self.matches_exception(path)

    def matches_exception(self, path: str) -> bool:
        normalized = normalize_path(path)
        return any(glob_matches(normalized, rule.pattern) for rule in self.rules if rule.kind == "except")

    def is_machine_read_doc(self, path: str) -> bool:
        return self.matches_exception(path)

    def is_inert_path(self, path: str) -> bool:
        return self.matches_exemption(path) and not self.matches_exception(path) and not self.declares_data(path)

    def any_inert(self, paths: Sequence[str]) -> bool:
        return any(self.is_inert_path(path) for path in paths)


def _exact_data(rules: tuple[Rule, ...], source: str) -> tuple[Rule, ...]:
    for rule in rules:
        if rule.kind == DATA_KIND and (any(char in rule.pattern for char in "*?[") or rule.pattern.endswith("/")):
            raise ValueError(f"{source}: a data rule must name one exact file: {rule.pattern!r}")
    return rules
