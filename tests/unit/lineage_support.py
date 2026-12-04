from __future__ import annotations

from collections.abc import Callable, Sequence

from theseus_reviewer import promotion


def lineage_check(lineage: Sequence[str], tags: dict[str, str], *, unreachable: bool = False) -> Callable[..., bool]:
    def resolve(ref: str) -> str:
        if ref == promotion.DEFAULT_BRANCH:
            return lineage[-1]
        return tags.get(ref, ref)

    def check(_repo: str, ancestor: str, descendant: str) -> bool:
        if unreachable:
            raise promotion.ProvenanceUnavailable("the compare API is unreachable")
        first, second = resolve(ancestor), resolve(descendant)
        return first in lineage and second in lineage and lineage.index(first) <= lineage.index(second)

    return check
