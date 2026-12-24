from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import bases, derived, omp_pin
from .globs import glob_match
from .limits import MAX_PATH

SIZE_BUCKETS = ("trivial", "small", "medium", "large", "huge", "max")
SEVERITIES = ("Critical", "High", "Medium", "Low")
HARNESSES = ("omp",)
OMP_THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
READ_ONLY_KINDS = ("hard", "soft")
DELIVERIES = ("comment", "review")
BRIEF_MAX_BYTES = 400_000
INLINE_BRIEF_MAX_BYTES = 100_000
CLASSIFIER_FALLBACKS = ("decisions",)
EVIDENCE_KEYS = frozenset({"exempt_paths", "derived_paths", "validated_additions"})
CLASSIFIER_KEYS = frozenset(
    {
        "gate_paths",
        "logic_paths",
        "data_paths",
        "exempt_paths",
        "unavailable_bucket",
        "fallback",
        "fallback_min_bucket",
        "size_floor",
    }
)
# "infra" is accepted and otherwise ignored here; only `theseus infra` reads it.
POLICY_KEYS = frozenset(
    {
        "version",
        "mode",
        "status_context",
        "findings_delivery",
        "minimize_superseded",
        "check_run_mirror",
        "classifier_issue",
        "dashboard_comment",
        "bot_login",
        "max_attempts",
        "protocol",
        "retry",
        "omp",
        "pools",
        "reviewers",
        "buckets",
        "classifier",
        "evidence",
        "consumer",
        "promotion",
        "brief",
        "infra",
    }
)


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Reviewer:
    name: str
    harness: str
    family: str
    pool: str
    model: str
    effort: str
    role: str
    read_only: str
    reads_files: bool
    timeout_minutes: int
    enabled: bool
    disabled_reason: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "harness": self.harness,
            "family": self.family,
            "pool": self.pool,
            "model": self.model,
            "role": self.role,
            "effort": self.effort,
            "read_only": self.read_only,
            "reads_files": self.reads_files,
            "timeout_minutes": self.timeout_minutes,
            "enabled": self.enabled,
            "disabled_reason": self.disabled_reason,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Reviewer:
        return cls(
            name=data["name"],
            harness=data["harness"],
            family=data["family"],
            pool=data["pool"],
            model=data["model"],
            effort=data.get("effort", ""),
            role=data["role"],
            read_only=data["read_only"],
            reads_files=bool(data["reads_files"]),
            timeout_minutes=int(data["timeout_minutes"]),
            enabled=bool(data["enabled"]),
            disabled_reason=data.get("disabled_reason", ""),
        )


@dataclass(frozen=True)
class ClassifierRules:
    gate_paths: tuple[str, ...]
    logic_paths: tuple[str, ...]
    data_paths: tuple[str, ...]
    exempt_paths: tuple[str, ...]
    unavailable_bucket: str | None = None
    fallback: str | None = None
    fallback_min_bucket: str | None = None
    size_floor_min_lines: int | None = None
    size_floor_exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProtocolRules:
    max_defects: int
    max_do_not_ship: int
    max_finding_rounds: int | None = None
    pre_existing: str = "block"


@dataclass(frozen=True)
class BriefRules:
    include_intent: bool = False
    structured_findings: bool = False
    suggestions: bool = False


BRIEF_KEYS = ("include_intent", "structured_findings", "suggestions")


@dataclass(frozen=True)
class RetryRules:
    daily_budget: int
    backoff_start_minutes: int
    sweep_max_dispatches: int


MAX_DECISION_RECORDS = 20


@dataclass(frozen=True)
class OmpSource:
    repository: str
    branch: str
    policy: str


@dataclass(frozen=True)
class Consumer:
    gated_bases: tuple[str, ...]
    attesters: tuple[str, ...]
    soundness_manifest: str
    omp_config: str | None
    inert_manifest: str | None = None
    omp_fixture_prefix: str | None = None
    review_guidance: str | None = None
    decision_records: tuple[str, ...] = ()
    verify_invisible_claims: bool = False
    omp_source: OmpSource | None = None

    @property
    def primary_base(self) -> str:
        return self.gated_bases[0]

    def is_gated(self, branch: str) -> bool:
        return bases.matches(self.gated_bases, branch)


@dataclass(frozen=True)
class EvidenceRules:
    exempt_paths: tuple[str, ...] = ()
    derived_paths: tuple[derived.DerivedEntry, ...] = ()
    validated_additions: tuple[derived.ValidatedEntry, ...] = ()


DEFAULT_ALLOWED_ARTIFACT_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "files.pythonhosted.org",
)


@dataclass(frozen=True)
class PromotionRules:
    package: str = "theseus-reviewer"
    repository: str = ""
    bootstrap_baseline_commit: str | None = None
    bootstrap_path_map: Mapping[str, str] = field(default_factory=dict)
    bootstrap_reviewers: tuple[str, ...] = ()
    allowed_artifact_hosts: tuple[str, ...] = DEFAULT_ALLOWED_ARTIFACT_HOSTS
    dependencies: Mapping[str, str] = field(default_factory=dict)
    gate_login: str = ""
    verify_first_parent_range: bool = False


@dataclass(frozen=True)
class Binding:
    bot_login: str
    attesters: frozenset[str]


@dataclass(frozen=True)
class Policy:
    mode: str
    status_context: str
    findings_delivery: str
    bot_login: str
    max_attempts: int
    retry: RetryRules
    protocol: ProtocolRules
    pools: tuple[str, ...]
    reviewers: Mapping[str, Reviewer]
    buckets: Mapping[str, str]
    classifier: ClassifierRules
    consumer: Consumer
    omp_sha256: Mapping[str, str] = field(default_factory=dict)
    omp_version: str = ""
    evidence: EvidenceRules = EvidenceRules()
    promotion: PromotionRules = PromotionRules()
    brief: BriefRules = BriefRules()
    minimize_superseded: bool = False
    check_run_mirror: bool = False
    classifier_issue: bool = False
    dashboard_comment: bool = False

    def binding(self) -> Binding:
        return Binding(self.bot_login, frozenset(self.consumer.attesters))

    def chain(self, bucket: str) -> list[Reviewer]:
        return [self.reviewers[self.buckets[bucket]]]

    def longest_enabled_chain(self) -> int:
        return max(1 if reviewer.enabled else 0 for reviewer in self.reviewers.values())


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PolicyError(message)


def _str_tuple(value: Any, label: str) -> tuple[str, ...]:
    _require(isinstance(value, list) and all(isinstance(item, str) for item in value), f"{label} must be a string list")
    return tuple(value)


def _classifier(data: Any) -> ClassifierRules:
    _require(isinstance(data, Mapping), "classifier must be a mapping")
    unknown = set(data) - CLASSIFIER_KEYS
    _require(not unknown, f"classifier has unknown keys {sorted(map(str, unknown))}")
    unavailable = data.get("unavailable_bucket")
    _require(
        unavailable is None or unavailable in SIZE_BUCKETS,
        f"classifier unavailable_bucket must be one of {SIZE_BUCKETS}",
    )
    fallback = data.get("fallback")
    _require(
        fallback is None or fallback in CLASSIFIER_FALLBACKS,
        f"classifier fallback must be one of {CLASSIFIER_FALLBACKS}",
    )
    _require(
        fallback is None or unavailable is not None,
        "classifier fallback needs classifier unavailable_bucket for when the fallback fails too",
    )
    min_bucket = data.get("fallback_min_bucket")
    _require(
        min_bucket is None or min_bucket in SIZE_BUCKETS,
        f"classifier fallback_min_bucket must be one of {SIZE_BUCKETS}",
    )
    _require(min_bucket is None or fallback is not None, "classifier fallback_min_bucket needs classifier fallback")
    size_floor = data.get("size_floor")
    min_lines: int | None = None
    exclude: tuple[str, ...] = ()
    if size_floor is not None:
        _require(isinstance(size_floor, Mapping), "classifier size_floor must be a mapping")
        unknown_floor = set(size_floor) - {"min_lines", "exclude"}
        _require(not unknown_floor, f"classifier size_floor has unknown keys {sorted(map(str, unknown_floor))}")
        min_lines = size_floor.get("min_lines")
        _require(
            isinstance(min_lines, int) and not isinstance(min_lines, bool) and min_lines >= 1,
            "classifier size_floor min_lines must be an integer of at least 1",
        )
        exclude = _str_tuple(size_floor.get("exclude") or [], "classifier size_floor exclude")
    return ClassifierRules(
        gate_paths=_str_tuple(data.get("gate_paths"), "classifier gate_paths"),
        logic_paths=_str_tuple(data.get("logic_paths"), "classifier logic_paths"),
        data_paths=_str_tuple(data.get("data_paths"), "classifier data_paths"),
        exempt_paths=_str_tuple(data.get("exempt_paths") or [], "classifier exempt_paths"),
        unavailable_bucket=unavailable,
        fallback=fallback,
        fallback_min_bucket=min_bucket,
        size_floor_min_lines=min_lines,
        size_floor_exclude=exclude,
    )


def _reviewer(name: str, data: Mapping[str, Any], pools: tuple[str, ...]) -> Reviewer:
    _require(isinstance(data, Mapping), f"reviewer {name} must be a mapping")
    reviewer = Reviewer(
        name=name,
        harness=data.get("harness", ""),
        family=data.get("family", ""),
        pool=data.get("pool", ""),
        model=data.get("model", ""),
        effort=data.get("effort", ""),
        role=data.get("role", ""),
        read_only=data.get("read_only", ""),
        reads_files=data.get("reads_files"),
        timeout_minutes=data.get("timeout_minutes", 0),
        enabled=data.get("enabled"),
        disabled_reason=data.get("disabled_reason", ""),
    )
    _require(reviewer.harness in HARNESSES, f"reviewer {name} has unknown harness {reviewer.harness!r}")
    _require(reviewer.role == "review", f"reviewer {name} has unknown role {reviewer.role!r}")
    _require(reviewer.pool in pools, f"reviewer {name} has unknown pool {reviewer.pool!r}")
    _require(bool(reviewer.family), f"reviewer {name} needs a family label")
    _require(bool(reviewer.model), f"reviewer {name} needs a model")
    _require(
        not reviewer.effort or reviewer.effort in OMP_THINKING_LEVELS,
        f"reviewer {name} has unknown effort {reviewer.effort!r}",
    )
    _require(reviewer.read_only in READ_ONLY_KINDS, f"reviewer {name} has unknown read_only {reviewer.read_only!r}")
    _require(isinstance(reviewer.reads_files, bool), f"reviewer {name} reads_files must be a boolean")
    _require(
        isinstance(reviewer.timeout_minutes, int) and 0 < reviewer.timeout_minutes <= 60,
        f"reviewer {name} timeout_minutes must be between 1 and 60",
    )
    _require(isinstance(reviewer.enabled, bool), f"reviewer {name} enabled must be a boolean")
    _require(reviewer.enabled or bool(reviewer.disabled_reason), f"disabled reviewer {name} needs a disabled_reason")
    return reviewer


def relative_path(value: Any, label: str) -> str:
    _require(isinstance(value, str) and bool(value.strip()), f"{label} is required")
    parts = value.split("/")
    _require(
        not value.startswith("/") and "\\" not in value and ".." not in parts and "" not in parts and "." not in parts,
        f"{label} must be a repository-relative path",
    )
    return value


def parse_omp_source(data: Any) -> OmpSource:
    _require(
        isinstance(data, Mapping) and set(data) == {"repository", "branch", "policy"},
        "consumer omp_source must be a mapping with exactly repository, branch and policy",
    )
    repository, branch = data["repository"], data["branch"]
    _require(
        isinstance(repository, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.\.?$)[A-Za-z0-9._-]+", repository) is not None,
        "consumer omp_source repository must be owner/name",
    )
    _require(
        isinstance(branch, str)
        and bases.LITERAL.fullmatch(branch) is not None
        and ".." not in branch
        and "//" not in branch
        and not branch.endswith(("/", ".", ".lock")),
        "consumer omp_source branch must be a branch name",
    )
    return OmpSource(repository, branch, relative_path(data["policy"], "consumer omp_source policy"))


def _consumer(data: Any) -> Consumer:
    _require(
        isinstance(data, Mapping),
        "policy needs a consumer section naming gated_base, attesters, soundness_manifest and omp_config; "
        "the package has no consumer defaults",
    )
    unknown = set(data) - {
        "gated_base",
        "attesters",
        "soundness_manifest",
        "omp_config",
        "omp_source",
        "inert_manifest",
        "omp_fixture_prefix",
        "review_guidance",
        "decision_records",
        "verify_invisible_claims",
    }
    _require(not unknown, f"consumer has unknown keys {sorted(unknown)}")
    raw_bases = data.get("gated_base")
    gated_bases = (raw_bases,) if isinstance(raw_bases, str) else raw_bases
    _require(
        isinstance(gated_bases, (tuple, list)) and all(isinstance(item, str) for item in gated_bases),
        "consumer gated_base must be a branch name or a list of branch names",
    )
    try:
        gated_bases = bases.parse_bases(gated_bases)
    except bases.BasePatternError as exc:
        raise PolicyError(f"consumer gated_base must be a branch name or a list of branch names: {exc}") from exc
    attesters = _str_tuple(data.get("attesters"), "consumer attesters")
    _require(
        bool(attesters) and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", item) for item in attesters),
        "consumer attesters must be a non-empty list of GitHub logins",
    )
    inert = data.get("inert_manifest")
    fixtures = data.get("omp_fixture_prefix")
    guidance = data.get("review_guidance")
    records = data.get("decision_records", ())
    _require(
        isinstance(records, (list, tuple))
        and all(isinstance(item, str) and len(item) <= MAX_PATH for item in records)
        and len(set(records)) == len(records) <= MAX_DECISION_RECORDS,
        f"consumer decision_records must be a list of at most {MAX_DECISION_RECORDS} distinct repository-relative paths",
    )
    verify = data.get("verify_invisible_claims", False)
    _require(isinstance(verify, bool), "consumer verify_invisible_claims must be true or false")
    source = parse_omp_source(data["omp_source"]) if "omp_source" in data else None
    _require(
        source is None or "omp_config" not in data,
        "consumer omp_config must be absent when consumer omp_source is set: the source repository holds the overlay",
    )
    return Consumer(
        gated_bases=gated_bases,
        attesters=attesters,
        soundness_manifest=relative_path(data.get("soundness_manifest"), "consumer soundness_manifest"),
        omp_config=None if source else relative_path(data.get("omp_config"), "consumer omp_config"),
        omp_source=source,
        inert_manifest=None if inert is None else relative_path(inert, "consumer inert_manifest"),
        omp_fixture_prefix=None
        if fixtures is None
        else relative_path(fixtures.rstrip("/"), "consumer omp_fixture_prefix") + "/",
        review_guidance=None if guidance is None else relative_path(guidance, "consumer review_guidance"),
        decision_records=tuple(relative_path(item, "consumer decision_records") for item in records),
        verify_invisible_claims=verify,
    )


def parse_policy(data: Mapping[str, Any]) -> Policy:
    _require(isinstance(data, Mapping) and data.get("version") == 2, "policy version must be 2")
    unknown_keys = sorted(str(key) for key in set(data) - POLICY_KEYS)
    if unknown_keys:
        raise PolicyError(
            f"policy has unknown top-level key {unknown_keys[0]!r}; allowed keys are {sorted(POLICY_KEYS)}"
        )
    pools = _str_tuple(data.get("pools"), "pools")
    reviewers_data = data.get("reviewers")
    _require(isinstance(reviewers_data, Mapping) and bool(reviewers_data), "reviewers must be a mapping")
    reviewers = {name: _reviewer(name, value, pools) for name, value in reviewers_data.items()}
    buckets_data = data.get("buckets")
    _require(
        isinstance(buckets_data, Mapping) and set(buckets_data) == set(SIZE_BUCKETS),
        f"buckets must be exactly {SIZE_BUCKETS}",
    )
    for bucket in SIZE_BUCKETS:
        _require(buckets_data[bucket] in reviewers, f"bucket {bucket} names unknown reviewer {buckets_data[bucket]}")
    classifier = _classifier(data.get("classifier") or {})
    consumer = _consumer(data.get("consumer"))
    retry = data.get("retry") or {}
    protocol = data.get("protocol") or {}
    omp_sha256: dict[str, str] = {}
    omp_version = ""
    _require(
        consumer.omp_source is None or "omp" not in data,
        "the omp section must be absent when consumer omp_source is set: the source repository holds the pin",
    )
    if "omp" in data:
        try:
            pin = omp_pin.parse_pin(data)
        except omp_pin.PinError as exc:
            raise PolicyError(str(exc)) from exc
        omp_sha256 = {name: build.sha256 for name, build in pin.builds.items()}
        omp_version = pin.version
    evidence = data.get("evidence") or {}
    _require(isinstance(evidence, Mapping), "evidence must be a mapping")
    unknown_evidence = sorted(str(key) for key in set(evidence) - EVIDENCE_KEYS)
    _require(not unknown_evidence, f"evidence has unknown key {unknown_evidence[0] if unknown_evidence else ''!r}")
    _require(
        all(any(glob_match(item, gate) for gate in classifier.gate_paths) for item in consumer.decision_records),
        "consumer decision_records must each match a classifier gate_paths pattern, so editing one is gate-reviewed",
    )
    try:
        derived_paths = derived.parse_entries(evidence.get("derived_paths", []), classifier.gate_paths)
        validated_additions = derived.parse_validated(
            evidence.get("validated_additions", []), classifier.gate_paths, (entry.name for entry in derived_paths)
        )
    except derived.DerivedError as exc:
        raise PolicyError(str(exc)) from exc
    promotion_raw = data.get("promotion") or {}
    _require(isinstance(promotion_raw, Mapping), "promotion must be a mapping")
    promo_package = promotion_raw.get("package", "theseus-reviewer")
    promo_repository = promotion_raw.get("repository", "")
    gate_login = promotion_raw.get("gate_login", "")
    verify_range = promotion_raw.get("verify_first_parent_range", False)
    _require(isinstance(verify_range, bool), "promotion verify_first_parent_range must be a boolean")
    _require(
        isinstance(gate_login, str) and (not gate_login or gate_login == gate_login.strip()),
        "promotion gate_login must be a login",
    )
    _require(
        not promotion_raw or bool(promo_repository),
        "promotion repository is required when the policy has a promotion section",
    )
    _require(
        isinstance(promo_package, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", promo_package) is not None,
        "promotion package must be a valid package name",
    )
    _require(
        isinstance(promo_repository, str)
        and (not promo_repository or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", promo_repository) is not None),
        "promotion repository must be owner/name",
    )
    baseline_commit = promotion_raw.get("bootstrap_baseline_commit")
    _require(
        baseline_commit is None
        or (isinstance(baseline_commit, str) and re.fullmatch(r"[0-9a-f]{40}", baseline_commit) is not None),
        "promotion bootstrap_baseline_commit must be a 40-char lowercase hex sha",
    )
    raw_path_map = promotion_raw.get("bootstrap_path_map") or {}
    _require(isinstance(raw_path_map, Mapping), "promotion bootstrap_path_map must be a mapping")
    parsed_path_map: dict[str, str] = {}
    for src_key, dst_val in raw_path_map.items():
        _require(
            isinstance(src_key, str)
            and isinstance(dst_val, str)
            and bool(src_key.strip("/"))
            and bool(dst_val.strip("/")),
            "promotion bootstrap_path_map entries must be non-empty relative paths",
        )
        clean_src = src_key.strip("/")
        _require(clean_src not in parsed_path_map, "promotion bootstrap_path_map has duplicate source paths")
        parsed_path_map[clean_src] = dst_val.strip("/")
    raw_reviewers = promotion_raw.get("bootstrap_reviewers")
    promo_reviewers: tuple[str, ...] = ()
    if "bootstrap_reviewers" in promotion_raw:
        promo_reviewers = _str_tuple(raw_reviewers, "promotion bootstrap_reviewers")
        _require(
            bool(promo_reviewers) and all(item.strip() for item in promo_reviewers),
            "promotion bootstrap_reviewers must be a non-empty list of logins",
        )
    allowed_hosts = _str_tuple(
        promotion_raw.get("allowed_artifact_hosts", list(DEFAULT_ALLOWED_ARTIFACT_HOSTS)),
        "promotion allowed_artifact_hosts",
    )
    _require(
        bool(allowed_hosts) and all(re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host) is not None for host in allowed_hosts),
        "promotion allowed_artifact_hosts must be lowercase hostnames",
    )
    raw_dependencies = promotion_raw.get("dependencies", {})
    _require(isinstance(raw_dependencies, Mapping), "promotion dependencies must be a mapping")
    dependencies: dict[str, str] = {}
    for requirement, digest in raw_dependencies.items():
        _require(
            isinstance(requirement, str)
            and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*==[A-Za-z0-9][A-Za-z0-9.!+_-]*", requirement) is not None,
            "promotion dependencies keys must be normalized-name==version",
        )
        _require(
            isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
            "promotion dependencies values must be lowercase sha256 digests",
        )
        dependencies[requirement] = digest
    policy = Policy(
        mode=data.get("mode", ""),
        status_context=data.get("status_context", ""),
        findings_delivery=data.get("findings_delivery", ""),
        bot_login=data.get("bot_login", ""),
        max_attempts=int(data.get("max_attempts", 0)),
        retry=RetryRules(
            daily_budget=int(retry.get("daily_budget", 0)),
            backoff_start_minutes=int(retry.get("backoff_start_minutes", 0)),
            sweep_max_dispatches=int(retry.get("sweep_max_dispatches", 0)),
        ),
        protocol=ProtocolRules(
            max_defects=int(protocol.get("max_defects", 0)),
            max_do_not_ship=int(protocol.get("max_do_not_ship", 0)),
            max_finding_rounds=_finding_rounds(protocol),
            pre_existing=_pre_existing(protocol),
        ),
        pools=pools,
        reviewers=reviewers,
        buckets=dict(buckets_data),
        consumer=consumer,
        classifier=classifier,
        omp_sha256=omp_sha256,
        omp_version=omp_version,
        evidence=EvidenceRules(
            exempt_paths=_str_tuple(evidence.get("exempt_paths") or [], "evidence exempt_paths"),
            derived_paths=derived_paths,
            validated_additions=validated_additions,
        ),
        promotion=PromotionRules(
            package=promo_package,
            repository=promo_repository,
            bootstrap_baseline_commit=baseline_commit,
            bootstrap_path_map=parsed_path_map,
            bootstrap_reviewers=promo_reviewers,
            allowed_artifact_hosts=allowed_hosts,
            dependencies=dependencies,
            gate_login=gate_login.removesuffix("[bot]"),
            verify_first_parent_range=verify_range,
        ),
        brief=_brief_rules(data.get("brief")),
        minimize_superseded=data.get("minimize_superseded", False),
        check_run_mirror=data.get("check_run_mirror", False),
        classifier_issue=data.get("classifier_issue", False),
        dashboard_comment=data.get("dashboard_comment", False),
    )
    _require(policy.mode in ("shadow", "enforce"), "mode must be shadow or enforce")
    _require(bool(policy.status_context), "status_context is required")
    _require(isinstance(policy.minimize_superseded, bool), "minimize_superseded must be a boolean")
    _require(isinstance(policy.check_run_mirror, bool), "check_run_mirror must be a boolean")
    _require(isinstance(policy.classifier_issue, bool), "classifier_issue must be a boolean")
    _require(isinstance(policy.dashboard_comment, bool), "dashboard_comment must be a boolean")
    _require(policy.findings_delivery in DELIVERIES, f"findings_delivery must be one of {DELIVERIES}")
    _require(re.fullmatch(r"[a-z0-9][a-z0-9-]*", policy.bot_login) is not None, "bot_login must be an App slug")
    _require(
        policy.max_attempts >= policy.longest_enabled_chain(),
        f"max_attempts must cover the longest enabled chain ({policy.longest_enabled_chain()})",
    )
    _require(
        policy.protocol.max_defects > 0 and policy.protocol.max_do_not_ship > 0, "protocol limits must be positive"
    )
    _require(policy.retry.daily_budget > 0 and policy.retry.backoff_start_minutes > 0, "retry rules must be positive")
    return policy


def load_policy(path: Path) -> Policy:
    from ._vendor import yaml

    return parse_policy(yaml.safe_load(path.read_text(encoding="utf-8")))


PRE_EXISTING_MODES = ("block", "advisory")


def _finding_rounds(protocol: Mapping[str, Any]) -> int | None:
    value = protocol.get("max_finding_rounds")
    if value is None:
        return None
    _require(
        isinstance(value, int) and not isinstance(value, bool) and value >= 1,
        "protocol max_finding_rounds must be an integer of at least 1",
    )
    return value


def _pre_existing(protocol: Mapping[str, Any]) -> str:
    value = protocol.get("pre_existing", "block")
    _require(value in PRE_EXISTING_MODES, f"protocol pre_existing must be one of {PRE_EXISTING_MODES}")
    return value


def _brief_rules(raw: Any) -> BriefRules:
    if raw is None:
        return BriefRules()
    _require(isinstance(raw, Mapping), "brief must be a mapping")
    unknown = sorted(str(key) for key in set(raw) - set(BRIEF_KEYS))
    _require(
        not unknown,
        f"brief has unknown key {unknown[0] if unknown else ''!r}; allowed keys are {sorted(BRIEF_KEYS)}",
    )
    values = {key: raw.get(key, False) for key in BRIEF_KEYS}
    for key, value in values.items():
        _require(isinstance(value, bool), f"brief {key} must be a boolean")
    return BriefRules(**values)
