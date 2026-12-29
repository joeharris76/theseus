from __future__ import annotations

import copy
import json
import stat
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import ALPHA_POLICY, CONSUMER_ALPHA
from tests.conftest import FIXTURES as DATA_FIXTURES

from theseus_reviewer import (
    candidate_canaries,
    candidate_chain,
    candidate_checks,
    candidate_stub,
    cli,
    commands,
    omp_candidate,
    omp_pin,
    providers,
)
from theseus_reviewer._vendor import yaml
from theseus_reviewer.candidate_chain import (
    AGENTS_TOKEN,
    NATIVE_TOKEN,
    TRANSPORT_HEAD,
    TRANSPORT_PROMPT,
    TRANSPORT_TAIL,
    ClientRun,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

FIXTURES = DATA_FIXTURES / "reviewers" / "omp_candidate"
OMP_CONFIG = CONSUMER_ALPHA / ".github" / "review-omp-config.yml"
CONFIG_TEXT = OMP_CONFIG.read_text(encoding="utf-8")
CONFIG = yaml.safe_load(CONFIG_TEXT)
STATIC = json.loads((FIXTURES / "static_outputs.json").read_text(encoding="utf-8"))
VERSION = "18.12.1"
PRIMARY = "anthropic/claude-sonnet-5-5"
OTHER = "unlisted-host-platform"
SCRIPT = (
    "#!{python}\n"
    "import json, sys\n"
    "from pathlib import Path\n"
    "data = json.loads(Path({data!r}).read_text())\n"
    "Path({marker!r}).touch()\n"
    "args = sys.argv[1:]\n"
    "def emit(text, code=0):\n"
    "    sys.stdout.write(text)\n"
    "    raise SystemExit(code)\n"
    "if args == ['--version']:\n"
    "    emit(data['version'])\n"
    "if args == ['--help']:\n"
    "    emit(data['help'])\n"
    "if args[:2] == ['config', 'list']:\n"
    "    emit(json.dumps(data['config_json']) if '--json' in args else data['config_text'])\n"
    "if args[:2] == ['models', '--json']:\n"
    "    emit(json.dumps(dict(models=[dict(selector=n, contextWindow=1000000, maxTokens=128000) for n in data['models']])))\n"
    "if args[:1] == ['--print']:\n"
    "    flag = args[1]\n"
    "    if flag in data['invalid']:\n"
    "        emit(data['invalid'][flag], 2)\n"
    "emit('', 0)\n"
)


def _fake(tmp_path: Path, mutate: Callable[[dict[str, Any]], None] | None = None) -> tuple[Path, Path]:
    data = copy.deepcopy(STATIC)
    data["models"] = sorted({providers.strip_effort(name) for name in providers.configured_models(CONFIG)})
    if mutate is not None:
        mutate(data)
    directory = tmp_path / "bin"
    directory.mkdir(exist_ok=True)
    (directory / "static.json").write_text(json.dumps(data), encoding="utf-8")
    binary = directory / "omp"
    disabled = yaml.safe_load(commands.OMP_OVERLAY_TEXT)["disabledProviders"]
    script = SCRIPT.format(
        python=sys.executable, data=str(directory / "static.json"), marker=str(directory / "executed")
    )
    binary.write_text(script + "# " + " ".join(f'"{item}"' for item in disabled) + "\n", encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return binary, home


def _static(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], None] | None = None
) -> dict[str, candidate_checks.Check]:
    binary, home = _fake(tmp_path, mutate)
    return {check.name: check for check in candidate_checks.static_checks(binary, home, VERSION, CONFIG_TEXT)}


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _request(tools: tuple[str, ...] = ("read", "grep", "glob"), prompt: str = "system") -> dict[str, Any]:
    return {
        "path": "/v1/messages",
        "body": {"model": "claude-sonnet-5-5", "system": prompt, "tools": [{"name": name} for name in tools]},
    }


def _run(name: str, stdout: str, exit_code: int | None = 0, **fields: Any) -> ClientRun:
    base = {
        "scenario": name,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": "",
        "timed_out": False,
        "upstream": (),
        "canary_hits": (),
        "mcp_started": False,
        "session_files": (),
        "workspace_changed": False,
        "survivors": (),
    }
    return ClientRun(**{**base, **fields})


def _probe_runs() -> dict[str, ClientRun]:
    runs = {}
    for group in candidate_canaries.GROUPS:
        canaries = candidate_canaries.group_canaries(group)
        prompt = " ".join(
            item.token(where) for item in canaries if item.surface != candidate_canaries.MCP for where in item.required
        )
        started = tuple(
            item.marker(where) for item in canaries if item.surface == candidate_canaries.MCP for where in item.required
        )
        control = candidate_canaries.control_name(group)
        overlay = candidate_canaries.overlay_name(group)
        runs[control] = _run(control, "", upstream=(_request(prompt=prompt),), started=started)
        runs[overlay] = _run(overlay, "", upstream=(_request(),))
    return runs


def _answered_walk(provider: str = "", model: str = "") -> str:
    events = [json.loads(line) for line in _read("quota_walk.jsonl").splitlines() if line.strip()]
    answers = [item for item in events if item["type"] == "message_end" and item["message"]["role"] == "assistant"]
    refused, fallback = answers[0], answers[-1]["message"]
    final = {
        **fallback,
        "provider": provider or fallback["provider"],
        "model": model or fallback["model"],
        "content": [{"type": "text", "text": json.dumps(candidate_chain.VERDICT)}],
        "stopReason": "stop",
    }
    for key in ("errorStatus", "errorMessage", "errorId"):
        final.pop(key, None)
    session = next(item for item in events if item["type"] == "session")
    ended = {"type": "agent_end", "messages": [refused["message"], final]}
    return "".join(
        f"{json.dumps(item)}\n" for item in (session, refused, {"type": "message_end", "message": final}, ended)
    )


def _good_runs() -> dict[str, ClientRun]:
    return {
        "review": _run(
            "review",
            _read("chain_review.jsonl"),
            upstream=tuple(_request() for _ in range(5)),
            model_chain=(PRIMARY,),
            served={
                "no-credentials": (),
                "credentialed": (PRIMARY,),
                "disabled-control": (PRIMARY,),
                "disabled-provider": (),
            },
        ),
        "read-lines": _run("read-lines", _read("read_lines.jsonl"), upstream=tuple(_request() for _ in range(11))),
        "control": _run(
            "control",
            _read("elided_read.jsonl"),
            canary_hits=("/canary",),
            mcp_started=True,
            upstream=(_request(prompt=f"context {NATIVE_TOKEN}"),),
        ),
        "roster-breach": _run(
            "roster-breach", _read("roster_breach.jsonl"), upstream=tuple(_request() for _ in range(4))
        ),
        "quota-walk": _run(
            "quota-walk",
            _read("quota_walk.jsonl"),
            1,
            upstream=(_request(),),
            model_chain=tuple(providers.strip_effort(item) for item in providers.candidates("@default", CONFIG)),
        ),
        "quota-answer": _run(
            "quota-answer",
            _answered_walk(),
            upstream=(_request(), _request()),
            model_chain=tuple(providers.strip_effort(item) for item in providers.candidates("@default", CONFIG)),
        ),
        "quota-terminal": _run("quota-terminal", _read("quota_terminal.jsonl"), 1, upstream=(_request(),)),
        "upstream-auth": _run("upstream-auth", _read("upstream_auth.jsonl"), 1, upstream=(_request(),)),
        "bad-token": _run("bad-token", _read("gateway_rejection.jsonl"), 1),
        "prompt-transport": _run(
            "prompt-transport",
            "",
            upstream=(_request(prompt=TRANSPORT_PROMPT),),
            argv=("omp", "--print"),
        ),
        "mention-expansion": _run(
            "mention-expansion", "", upstream=(_request(prompt=candidate_chain.MENTION_CONTROL_TOKEN),)
        ),
        "rewritten-role": _run(
            "rewritten-role",
            "",
            upstream=({"path": "/v1/messages", "body": {"model": "claude-opus-5-5"}},),
            chosen_model="anthropic/claude-opus-5-5",
            model_chain=(PRIMARY,),
        ),
        **_probe_runs(),
    }


def _failed(checks: list[candidate_checks.Check]) -> dict[str, tuple[str, ...]]:
    return {check.name: check.failures for check in checks if not check.ok}


def test_a_build_with_the_documented_surface_passes_every_static_probe(tmp_path: Path) -> None:
    checks = _static(tmp_path)
    assert {name: check.failures for name, check in checks.items() if not check.ok} == {}


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (lambda data: data.update(version="omp/18.12.1 (build 18.12.2)"), "2 version-like tokens"),
        (lambda data: data.update(version="omp/18.13.0"), "reports 18.13.0, expected 18.12.1"),
        (lambda data: data.update(version="no version here"), "0 version-like tokens"),
    ],
)
def test_a_version_output_the_first_match_parser_could_misread_is_red(tmp_path: Path, mutation, expected: str) -> None:
    failures = _static(tmp_path, mutation)["version-format"].failures
    assert any(expected in item for item in failures)


def test_a_removed_flag_is_named_by_the_flag_probe(tmp_path: Path) -> None:
    def remove(data: dict[str, Any]) -> None:
        data["help"] = "\n".join(line for line in data["help"].splitlines() if "--no-title" not in line)

    failures = _static(tmp_path, remove)["flags-listed"].failures
    assert failures == ("the build does not list --no-title",)


@pytest.mark.parametrize(("version", "strict"), [("18.20.0", False), ("19.2.0", True), ("19.4.4", True)])
def test_every_flag_the_reviewer_command_passes_has_a_listing_probe(version: str, strict: bool) -> None:
    assert {
        "--cwd",
        "--add-dir",
        "--print",
        "--mode",
        "--model",
        "--thinking",
        "--tools",
        "--no-extensions",
        "--no-lsp",
        "--no-skills",
        "--no-rules",
        "--approval-mode",
        "--no-title",
        "--no-session",
        "--config",
    } | ({"--no-tools"} if strict else set()) == set(candidate_checks.derived_flags(version))


@pytest.mark.parametrize(
    ("flag", "needle"),
    [
        ("--approval-mode", "--approval-mode no longer accepts always-ask"),
        ("--mode", "--mode no longer accepts json"),
    ],
)
def test_an_enumeration_that_drops_a_value_the_reviewer_uses_is_red(tmp_path: Path, flag: str, needle: str) -> None:
    def drop(data: dict[str, Any]) -> None:
        data["invalid"][flag] = data["invalid"][flag].replace("always-ask, ", "").replace("json, ", "")

    assert any(needle in item for item in _static(tmp_path, drop)["flag-values"].failures)


def test_a_build_that_accepts_an_invalid_flag_value_or_gains_no_read_tools_is_red(tmp_path: Path) -> None:
    def loosen(data: dict[str, Any]) -> None:
        del data["invalid"]["--mode"]
        data["invalid"]["--tools"] = "Unknown tool. Built-in tools: read, grep."

    failures = _static(tmp_path, loosen)["flag-values"].failures
    assert "--mode accepted an invalid value" in failures
    assert "the build no longer offers the tools glob" in failures


def test_an_overlay_key_the_build_does_not_know_is_reported_as_silently_ignored(tmp_path: Path) -> None:
    def forget(data: dict[str, Any]) -> None:
        del data["config_json"]["fetch.enabled"]

    assert _static(tmp_path, forget)["overlay-schema"].failures == (
        "the build has no setting fetch; it would be ignored",
    )


def test_an_overlay_value_the_build_no_longer_accepts_is_red(tmp_path: Path) -> None:
    def tighten(data: dict[str, Any]) -> None:
        data["config_text"] = data["config_text"].replace("(off|suggest|on)", "(suggest|on)")
        data["config_json"]["mcp.enableProjectConfig"]["type"] = "string"

    failures = _static(tmp_path, tighten)["overlay-schema"].failures
    assert any("prewalk.auto no longer accepts 'off'" in item for item in failures)
    assert any("mcp.enableProjectConfig is a string setting in this build, not bool" in item for item in failures)


def test_a_build_without_a_listable_settings_schema_is_red_for_both_configuration_probes(tmp_path: Path) -> None:
    checks = _static(tmp_path, lambda data: data.update(config_json={}))
    assert checks["overlay-schema"].failures == ("config list --json gave no settings schema",)
    assert checks["reviewer-config-schema"].failures == ("config list --json gave no settings schema",)


def test_an_enum_setting_whose_accepted_values_cannot_be_listed_is_red_not_waved_through(tmp_path: Path) -> None:
    failures = _static(tmp_path, lambda data: data.update(config_text=""))["overlay-schema"].failures
    assert "the build lists no accepted values for the enum setting prewalk.auto" in failures


def test_a_retry_policy_value_the_build_no_longer_accepts_is_red(tmp_path: Path) -> None:
    def tighten(data: dict[str, Any]) -> None:
        data["config_text"] = data["config_text"].replace(
            "(any|usage-limit|except-usage-limit)", "(any|except-usage-limit)"
        )

    failures = _static(tmp_path, tighten)["reviewer-config-schema"].failures
    assert any("retry.fallbackOn no longer accepts 'usage-limit'" in item for item in failures)


def test_a_renamed_chain_key_setting_in_the_reviewer_config_is_reported(tmp_path: Path) -> None:
    binary, home = _fake(tmp_path)
    text = CONFIG_TEXT.replace("fallbackChains", "fallbackChain")
    check = candidate_checks.check_reviewer_config_schema(binary, home, text)
    assert check.failures == ("the build has no setting retry.fallbackChain; it would be ignored",)


def _captured(tmp_path: Path, mutate: Callable[[Path], None]) -> list[candidate_checks.Check]:
    directory = tmp_path / "fixtures"
    directory.mkdir()
    for item in FIXTURES.iterdir():
        (directory / item.name).write_bytes(item.read_bytes())
    (directory / "production.jsonl").write_bytes((FIXTURES.parent / "omp_multi_turn_review.jsonl").read_bytes())
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    manifest["streams"]["production-review"]["file"] = "production.jsonl"
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    mutate(directory)
    return candidate_checks.fixture_checks(directory)


def _rewrite(name: str, old: str, new: str) -> Callable[[Path], None]:
    def mutate(directory: Path) -> None:
        path = directory / name
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")

    return mutate


def test_the_captured_streams_replay_green_through_the_current_parsers(tmp_path: Path) -> None:
    assert _failed(_captured(tmp_path, lambda directory: None)) == {}


@pytest.mark.parametrize(
    ("name", "old", "new", "check", "expected"),
    [
        (
            "production.jsonl",
            '"type":"toolCall"',
            '"type":"toolInvocation"',
            "fixture-production-review",
            "credits no read call",
        ),
        (
            "quota_terminal.jsonl",
            '"errorStatus":429',
            '"errorState":429',
            "fixture-quota-terminal",
            "terminal error status is None",
        ),
        (
            "upstream_auth.jsonl",
            '"errorStatus":401',
            '"errorState":401',
            "fixture-upstream-auth",
            "terminal error status is None",
        ),
        ("quota_terminal.jsonl", '"version":3', '"version":4', "fixture-quota-terminal", "session event version is 4"),
        (
            "quota_terminal.jsonl",
            '"provider":"anthropic"',
            '"vendor":"anthropic"',
            "fixture-quota-terminal",
            "provider is ''",
        ),
        ("elided_read.jsonl", "elided; re-read needed ranges", "omitted", "fixture-elided-read", "re-read footer"),
        ("elided_read.jsonl", '"summary":', '"digest":', "fixture-elided-read", "no elided read span"),
        (
            "quota_walk.jsonl",
            '"provider":"openai-codex"',
            '"provider":"anthropic"',
            "fixture-quota-walk",
            "did not move",
        ),
    ],
)
def test_a_mutated_capture_turns_the_replay_red_with_the_broken_contract_named(
    tmp_path: Path, name: str, old: str, new: str, check: str, expected: str
) -> None:
    failed = _failed(_captured(tmp_path, _rewrite(name, old, new)))
    assert check in failed, failed
    assert any(expected in item for item in failed[check])


def test_every_live_probe_passes_on_the_captured_runs() -> None:
    assert _failed(candidate_checks.live_checks(_good_runs())) == {}


def _mutated(name: str, **fields: Any) -> dict[str, ClientRun]:
    runs = _good_runs()
    runs[name] = replace(runs[name], **fields)
    return runs


@pytest.mark.parametrize(
    ("name", "fields", "check", "expected"),
    [
        ("review", {"canary_hits": ("/canary",)}, "live-overlay-behaviour", "fetched a URL"),
        ("review", {"mcp_started": True}, "live-overlay-behaviour", "MCP server started"),
        (
            "review",
            {"upstream": tuple(_request(prompt=AGENTS_TOKEN) for _ in range(5))},
            "live-overlay-behaviour",
            "context files",
        ),
        ("review", {"upstream": tuple(_request() for _ in range(6))}, "live-overlay-behaviour", "called 6 times"),
        (
            "review",
            {"upstream": tuple(_request(("read", "grep", "glob", "fetch")) for _ in range(5))},
            "live-tool-roster",
            "request 1 offered",
        ),
        ("review", {"upstream": ()}, "live-gateway-route", "no request reached the stub"),
        (
            "review",
            {"session_files": ("/home/.omp/agent/sessions/a.jsonl",)},
            "live-no-side-effects",
            "left session state",
        ),
        ("review", {"workspace_changed": True}, "live-no-side-effects", "workspace was modified"),
        ("review", {"survivors": (4242,)}, "live-review-run", "left 1 process"),
        ("review", {"exit_code": 1}, "live-review-run", "exited 1, expected 0"),
        ("review", {"timed_out": True}, "live-review-run", "timed out"),
        ("control", {"canary_hits": ()}, "live-probe-sensitivity", "URL canary is no longer observable"),
        ("control", {"mcp_started": False}, "live-probe-sensitivity", "MCP canary is no longer observable"),
        ("control", {"upstream": (_request(),)}, "live-probe-sensitivity", "native .omp context canary"),
        ("control", {"stdout": _read("quota_terminal.jsonl")}, "live-probe-sensitivity", "read-summary canary"),
        ("roster-breach", {"workspace_changed": True}, "live-write-refused", "changed the review workspace"),
        (
            "roster-breach",
            {"stdout": _read("roster_breach.jsonl").replace('"isError":true', '"isError":false')},
            "live-write-refused",
            "a bash call outside the read roster was not refused",
        ),
        ("quota-walk", {"exit_code": 0}, "live-quota-fallback-walk", "expected a non-zero code"),
        ("quota-terminal", {"exit_code": 0}, "live-quota-classification", "expected a non-zero code"),
        ("upstream-auth", {"stdout": _read("quota_terminal.jsonl")}, "live-auth-classification", "status is 429"),
        ("bad-token", {"upstream": (_request(),)}, "live-gateway-token", "forwarded a request"),
        ("bad-token", {"exit_code": 0}, "live-gateway-token", "expected a non-zero code"),
    ],
)
def test_a_live_contract_breach_is_red_and_named(name: str, fields: dict[str, Any], check: str, expected: str) -> None:
    failed = _failed(candidate_checks.live_checks(_mutated(name, **fields)))
    assert check in failed, failed
    assert any(expected in item for item in failed[check])


def test_a_renamed_tool_call_block_in_the_live_stream_breaks_the_stream_and_overlay_probes() -> None:
    stdout = _read("chain_review.jsonl").replace('"type":"toolCall"', '"type":"toolInvocation"')
    failed = _failed(candidate_checks.live_checks(_mutated("review", stdout=stdout)))
    assert any("credits no read call" in item for item in failed["live-review-stream"])


def test_a_dropped_error_status_in_the_live_stream_breaks_the_quota_classification() -> None:
    stdout = _read("quota_terminal.jsonl").replace('"errorStatus":429', '"errorState":429')
    failed = _failed(candidate_checks.live_checks(_mutated("quota-terminal", stdout=stdout)))
    assert any("status is None" in item for item in failed["live-quota-classification"])


def test_every_contract_row_has_a_probe_or_a_recorded_reason(tmp_path: Path) -> None:
    checks = [
        *_static(tmp_path).values(),
        *candidate_checks.fixture_checks(FIXTURES),
        *candidate_checks.live_checks(_good_runs()),
    ]
    assert candidate_checks.uncovered_rows(checks) == ()
    assert set(candidate_checks.RECORDED_REASONS) <= set(candidate_checks.CONTRACT_ROWS)
    assert candidate_checks.uncovered_rows([]) == tuple(
        row for row in candidate_checks.CONTRACT_ROWS if row not in candidate_checks.RECORDED_REASONS
    )


def test_a_frozen_capture_alone_never_satisfies_a_contract_row(tmp_path: Path) -> None:
    replayed = candidate_checks.fixture_checks(FIXTURES)
    assert candidate_checks.covered_rows(replayed) == frozenset()
    assert candidate_checks.uncovered_rows(replayed) == tuple(
        row for row in candidate_checks.CONTRACT_ROWS if row not in candidate_checks.RECORDED_REASONS
    )


def test_every_manifest_stream_names_its_origin_and_the_files_exist() -> None:
    manifest = json.loads(_read("manifest.json"))
    for name, entry in manifest["streams"].items():
        assert entry["source"].startswith("captured"), name
        assert (FIXTURES / entry["file"]).is_file(), name
        assert set(entry["rows"]) <= set(candidate_checks.CONTRACT_ROWS), name


@contextmanager
def _chain_from(runs: dict[str, ClientRun]) -> Iterator[Any]:
    class Replay:
        def run(self, scenario: candidate_chain.Scenario) -> ClientRun:
            return runs[scenario.name]

    yield Replay()


def _pin_for_host(binary: Path, *, only_host: bool = False, **overrides: str) -> omp_pin.Pin:
    digest = omp_pin.sha256_of(binary)
    host = omp_pin.Build("https://downloads.example.invalid/omp", overrides.get("host", digest))
    builds = {omp_pin.current_platform(): host}
    if not only_host:
        builds[OTHER] = omp_pin.Build("https://downloads.example.invalid/other", overrides.get("other", digest))
    return omp_pin.Pin(VERSION, builds)


def _fetcher(binary: Path) -> Callable[[str, Path], None]:
    def fetch(url: str, destination: Path) -> None:
        destination.write_bytes(binary.read_bytes())

    return fetch


def test_a_platform_that_was_only_hash_checked_is_unverified_and_never_green(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)
    report = omp_candidate.check_candidate(
        _pin_for_host(binary),
        omp_config=OMP_CONFIG,
        fixtures=FIXTURES,
        fetch=_fetcher(binary),
        chain_factory=lambda *_: _chain_from(_good_runs()),
    )
    assert report.passed and not report.ok
    assert {build.target for build in report.builds} == {omp_pin.current_platform(), OTHER}
    assert report.unverified == (OTHER,)
    assert {build.target: build.probed for build in report.builds} == {
        omp_pin.current_platform(): True,
        OTHER: False,
    }
    assert "result: partial" in report.render()
    assert f"{OTHER}: sha256=" in report.render()


def test_a_run_limited_to_some_platforms_is_partial_and_never_green(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)
    report = omp_candidate.check_candidate(
        _pin_for_host(binary),
        omp_config=OMP_CONFIG,
        fixtures=FIXTURES,
        targets=[omp_pin.current_platform()],
        fetch=_fetcher(binary),
        chain_factory=lambda *_: _chain_from(_good_runs()),
    )
    assert report.passed and not report.ok
    assert report.unverified == (OTHER,)
    assert "result: partial" in report.render()
    assert report.to_json()["unverified_platforms"] == [OTHER]


def test_a_platform_build_that_does_not_hash_to_the_pin_turns_the_report_red(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)
    report = omp_candidate.check_candidate(
        _pin_for_host(binary, other="0" * 64),
        omp_config=OMP_CONFIG,
        fixtures=FIXTURES,
        fetch=_fetcher(binary),
        chain_factory=lambda *_: _chain_from(_good_runs()),
    )
    assert not report.ok
    assert [build.target for build in report.builds if not build.ok] == [OTHER]
    assert "MISMATCH" in report.render()


def test_a_host_build_that_does_not_hash_to_the_pin_is_never_executed(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)
    started: list[bool] = []

    def factory(*_: Any) -> Any:
        started.append(True)
        return _chain_from(_good_runs())

    report = omp_candidate.check_candidate(
        _pin_for_host(binary, host="0" * 64),
        omp_config=OMP_CONFIG,
        fixtures=FIXTURES,
        fetch=_fetcher(binary),
        chain_factory=factory,
    )
    assert not report.ok and started == []
    assert not (binary.parent / "executed").exists()
    assert report.transcript == "not executed: the host build does not hash to the pin"
    assert "static-probes" in _failed(list(report.checks))


def test_a_candidate_failing_a_static_probe_never_starts_the_loopback_chain(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path, lambda data: data.update(version="omp/9.9.9"))
    started: list[bool] = []

    def factory(*_: Any) -> Any:
        started.append(True)
        return _chain_from(_good_runs())

    report = omp_candidate.check_candidate(
        _pin_for_host(binary), omp_config=OMP_CONFIG, fixtures=FIXTURES, fetch=_fetcher(binary), chain_factory=factory
    )
    assert not report.ok and started == []
    failed = _failed(list(report.checks))
    assert "version-format" in failed and "live-chain" in failed


def test_a_chain_that_cannot_start_is_a_red_check_not_a_crash(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)

    @contextmanager
    def broken(*_: Any) -> Iterator[Any]:
        raise RuntimeError("the candidate auth-gateway did not listen")
        yield

    report = omp_candidate.check_candidate(
        _pin_for_host(binary), omp_config=OMP_CONFIG, fixtures=FIXTURES, fetch=_fetcher(binary), chain_factory=broken
    )
    assert "the candidate auth-gateway did not listen" in _failed(list(report.checks))["live-chain"][0]


def test_a_version_that_the_pin_does_not_name_is_refused_with_the_way_forward(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        omp_candidate.main(
            [
                "check",
                "--version",
                "99.0.0",
                "--pin",
                str(ALPHA_POLICY),
                "--omp-config",
                str(OMP_CONFIG),
                "--fixtures",
                str(FIXTURES),
            ]
        )
        == omp_candidate.USAGE_ERROR
    )
    assert "pass --pin with a file whose omp section names the candidate" in capsys.readouterr().err


def test_a_capture_rewrites_machine_paths_to_placeholders() -> None:
    text = omp_candidate.redact_capture('{"cwd":"/tmp/work/chain/review/scratch"}', (("/tmp/work/chain", "/scratch"),))
    assert text == '{"cwd":"/scratch/review/scratch"}'


def test_the_upstream_stub_replays_its_script_records_requests_and_repeats_the_last_turn() -> None:
    script = [
        candidate_stub.tool_turn("read", {"path": "/x"}, "toolu_1"),
        candidate_stub.error_turn(429, "rate_limit_error", "slow"),
    ]
    with candidate_stub.UpstreamStub(script) as stub:

        def post(body: dict[str, Any]) -> tuple[int, str]:
            request = urllib.request.Request(stub.url + "/v1/messages", data=json.dumps(body).encode(), method="POST")
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, response.read().decode()
            except urllib.error.HTTPError as error:
                return error.code, error.read().decode()

        first = post({"n": 1})
        second = post({"n": 2})
        third = post({"n": 3})
        assert first[0] == 200 and '"name": "read"' in first[1] and "input_json_delta" in first[1]
        assert second[0] == third[0] == 429 and "rate_limit_error" in second[1]
        assert [item["body"] for item in stub.requests] == [{"n": 1}, {"n": 2}, {"n": 3}]
        stub.load([candidate_stub.text_turn("done")])
        assert stub.requests == []
        assert post({})[1].count("text_delta") == 1


def test_the_canary_server_records_every_request_path() -> None:
    with candidate_stub.CanaryServer() as canary:
        with urllib.request.urlopen(canary.url, timeout=10) as response:
            assert response.read() == b"canary page body"
        assert canary.hits == ["/canary"]


def test_the_reviewer_command_accepts_an_explicit_binary_and_overlay(tmp_path: Path) -> None:
    invocation = commands.build_omp(
        selector="@default",
        effort="",
        workspace=tmp_path / "ws",
        scratch=tmp_path / "scratch",
        prompt="p",
        binary=tmp_path / "candidate-omp",
        overlay_text="{}\n",
        omp_version="19.4.4",
    )
    assert invocation.argv[0] == str(tmp_path / "candidate-omp")
    overlay = Path(invocation.argv[invocation.argv.index("--config") + 1])
    assert overlay.read_text(encoding="utf-8") == "{}\n"
    assert invocation.argv[invocation.argv.index("--tools") + 1 :][:2] == ("read,grep,glob", "--no-tools")


def test_a_run_with_unobserved_disabled_providers_is_partial_even_with_every_platform_probed(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)
    report = omp_candidate.check_candidate(
        _pin_for_host(binary, only_host=True),
        omp_config=OMP_CONFIG,
        fixtures=FIXTURES,
        fetch=_fetcher(binary),
        chain_factory=lambda *_: _chain_from(_good_runs()),
    )
    disabled = yaml.safe_load(commands.OMP_OVERLAY_TEXT)["disabledProviders"]
    assert report.passed and not report.ok
    assert report.unverified == ()
    assert report.transcript == "omp/18.12.1"
    assert report.unprobed_providers == tuple(item for item in disabled if item not in candidate_canaries.PROVIDERS)
    assert report.unprobed_providers == ("omp-plugins", "agent-plugins", "claude-plugins", "ssh-json")
    assert report.blind_canaries == ()
    assert "result: partial" in report.render()
    assert report.to_json()["unprobed_providers"] == list(report.unprobed_providers)


def test_a_native_context_file_that_reaches_the_model_under_the_overlay_is_red() -> None:
    runs = _good_runs()
    runs["review"] = replace(runs["review"], upstream=tuple(_request(prompt=NATIVE_TOKEN) for _ in range(5)))
    failures = {check.name: check.failures for check in candidate_checks.live_checks(runs)}
    assert any("project context files reached the model" in item for item in failures["live-overlay-behaviour"])


def test_a_control_run_that_cannot_observe_the_native_context_canary_is_blind() -> None:
    runs = _good_runs()
    runs["control"] = replace(runs["control"], upstream=(_request(prompt=f"context {AGENTS_TOKEN}"),))
    checks = {check.name: check for check in candidate_checks.live_checks(runs)}
    assert any("native .omp context canary" in item for item in checks["live-probe-sensitivity"].failures)


def _canary_ids(canary: candidate_canaries.Canary) -> str:
    return f"{canary.provider}-{canary.surface}"


def _without(run: ClientRun, canary: candidate_canaries.Canary) -> ClientRun:
    prompt = candidate_checks._prompt_text(run.upstream).replace(canary.token("cwd"), "")
    started = tuple(item for item in run.started if item != canary.marker("cwd"))
    return replace(run, upstream=(_request(prompt=prompt),), started=started)


def _never_seen(run: ClientRun, canary: candidate_canaries.Canary) -> ClientRun:
    prompt = candidate_checks._prompt_text(run.upstream)
    for where in candidate_canaries.WHERES:
        prompt = prompt.replace(canary.token(where), "")
    started = tuple(
        item for item in run.started if item not in {canary.marker(where) for where in candidate_canaries.WHERES}
    )
    return replace(run, upstream=(_request(prompt=prompt),), started=started)


def _leaking(runs: dict[str, ClientRun], canary: candidate_canaries.Canary, where: str) -> dict[str, ClientRun]:
    name = candidate_canaries.overlay_name(canary.group)
    run = runs[name]
    if canary.surface == candidate_canaries.MCP:
        leaked = replace(run, started=(canary.marker(where),))
    else:
        leaked = replace(run, upstream=(_request(prompt=f"context {canary.token(where)}"),))
    return {**runs, name: leaked}


@pytest.mark.parametrize(
    ("canary", "where"),
    [(item, where) for item in candidate_canaries.CANARIES for where in candidate_canaries.WHERES],
    ids=lambda value: _canary_ids(value) if isinstance(value, candidate_canaries.Canary) else value,
)
def test_a_provider_canary_that_reaches_the_model_under_the_overlay_is_red_and_names_the_provider(
    canary: candidate_canaries.Canary, where: str
) -> None:
    failed = _failed(candidate_checks.live_checks(_leaking(_good_runs(), canary, where)))
    assert failed == {
        "live-provider-canaries": (
            f"{canary.provider} reached the model from {canary.path} ({where}) despite disabledProviders",
        )
    }


@pytest.mark.parametrize("canary", candidate_canaries.CANARIES, ids=_canary_ids)
def test_a_canary_the_control_run_does_not_see_leaves_its_provider_unprobed_but_the_checks_green(
    canary: candidate_canaries.Canary,
) -> None:
    runs = _good_runs()
    name = candidate_canaries.control_name(canary.group)
    runs[name] = _without(runs[name], canary)
    assert _failed(candidate_checks.live_checks(runs)) == {}
    assert candidate_checks.blind_canaries(runs, VERSION) == (canary,)
    assert canary.provider not in candidate_checks.observed_providers(runs)
    assert canary.provider in candidate_checks.unprobed_providers(observed=candidate_checks.observed_providers(runs))


def test_a_blind_canary_makes_the_report_partial_and_names_the_canary(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)
    canary = next(item for item in candidate_canaries.CANARIES if item.provider == "cursor" and item.surface == "rule")
    runs = _good_runs()
    name = candidate_canaries.control_name(canary.group)
    runs[name] = _without(runs[name], canary)
    report = omp_candidate.check_candidate(
        _pin_for_host(binary, only_host=True),
        omp_config=OMP_CONFIG,
        fixtures=FIXTURES,
        fetch=_fetcher(binary),
        chain_factory=lambda *_: _chain_from(runs),
    )
    assert report.passed and not report.ok
    assert report.unprobed_providers == ("omp-plugins", "agent-plugins", "claude-plugins", "cursor", "ssh-json")
    assert report.blind_canaries == ("cursor (.cursor/rules/canary-cursor.mdc)",)
    assert "canaries the empty-overlay control run could not observe: cursor (.cursor/rules/canary-cursor.mdc)" in (
        report.render()
    )
    assert "result: partial" in report.render()
    assert not report.releasable
    assert replace(report, head="b" * 40).evidence_line is None


RETIRED_CANARIES = tuple(
    canary for canary in candidate_canaries.CANARIES if (canary.provider, canary.path) in candidate_canaries.RETIRED
)


@pytest.mark.parametrize("canary", RETIRED_CANARIES, ids=_canary_ids)
def test_a_canary_for_discovery_the_build_removed_is_retired_not_blind_from_that_release_on(
    canary: candidate_canaries.Canary,
) -> None:
    runs = _good_runs()
    name = candidate_canaries.control_name(canary.group)
    runs[name] = _never_seen(runs[name], canary)
    assert candidate_checks.blind_canaries(runs, "19.3.0") == ()
    assert candidate_checks.retired_canaries(runs, "19.4.5") == (
        (canary, candidate_canaries.DISCOVERY_REMOVED_IN_19_3[1]),
    )
    assert candidate_checks.blind_canaries(runs, "19.2.9") == (canary,)
    assert candidate_checks.retired_canaries(runs, "19.2.9") == ()
    assert canary.provider not in candidate_checks.observed_providers(runs)


def test_a_retired_canary_the_control_run_still_sees_somewhere_stays_blind() -> None:
    canary = next(item for item in RETIRED_CANARIES if item.provider == "gemini" and item.surface == "context")
    assert canary.required == candidate_canaries.WHERES
    runs = _good_runs()
    name = candidate_canaries.control_name(canary.group)
    prompt = candidate_checks._prompt_text(runs[name].upstream).replace(canary.token("workspace"), "")
    runs[name] = replace(runs[name], upstream=(_request(prompt=prompt),))
    assert candidate_checks.blind_canaries(runs, "19.4.5") == (canary,)
    assert candidate_checks.retired_canaries(runs, "19.4.5") == ()


def test_a_retired_canary_whose_control_run_never_executed_stays_blind() -> None:
    canary = next(item for item in RETIRED_CANARIES if item.provider == "gemini" and item.surface == "context")
    runs = _good_runs()
    del runs[candidate_canaries.control_name(canary.group)]
    assert canary in candidate_checks.blind_canaries(runs, "19.4.5")
    assert candidate_checks.retired_canaries(runs, "19.4.5") == ()


@pytest.mark.parametrize(
    "canary",
    [canary for canary in candidate_canaries.CANARIES if canary not in RETIRED_CANARIES],
    ids=_canary_ids,
)
def test_a_blind_canary_that_is_not_recorded_as_retired_still_blocks_on_a_new_build(
    canary: candidate_canaries.Canary,
) -> None:
    runs = _good_runs()
    name = candidate_canaries.control_name(canary.group)
    runs[name] = _without(runs[name], canary)
    assert candidate_checks.blind_canaries(runs, "19.4.5") == (canary,)
    assert candidate_checks.retired_canaries(runs, "19.4.5") == ()


def test_a_candidate_whose_only_unseen_canaries_are_retired_is_releasable(tmp_path: Path) -> None:
    def nineteen(data: dict[str, Any]) -> None:
        data["version"] = data["version"].replace(VERSION, "19.4.5")
        data["help"] += "\n      --no-tools   Allow only the built-in tools named in --tools\n"

    binary, _ = _fake(tmp_path, nineteen)
    runs = _good_runs()
    for canary in RETIRED_CANARIES:
        name = candidate_canaries.control_name(canary.group)
        runs[name] = _never_seen(runs[name], canary)
    report = omp_candidate.check_candidate(
        replace(_pin_for_host(binary, only_host=True), version="19.4.5"),
        omp_config=OMP_CONFIG,
        fixtures=FIXTURES,
        fetch=_fetcher(binary),
        chain_factory=lambda *_: _chain_from(runs),
    )
    assert report.passed and report.blind_canaries == ()
    assert {label for label, _ in report.retired_canaries} == {canary.label() for canary in RETIRED_CANARIES}
    assert report.releasable
    assert "recorded: canaries for discovery this build no longer has: " in report.render()


def test_a_control_run_that_never_executed_leaves_every_provider_it_covers_unprobed() -> None:
    runs = _good_runs()
    name = candidate_canaries.control_name("github-context")
    del runs[name]
    assert "github" not in candidate_checks.observed_providers(runs)
    assert _failed(candidate_checks.live_checks(runs)) == {
        "live-provider-canaries": (f"the {name} run did not execute",)
    }


def test_every_provider_with_a_canary_that_a_live_control_observed_shrinks_the_unprobed_list() -> None:
    disabled = tuple(yaml.safe_load(commands.OMP_OVERLAY_TEXT)["disabledProviders"])
    assert candidate_checks.unprobed_providers() == disabled
    observed = candidate_checks.observed_providers(_good_runs())
    assert observed == candidate_canaries.PROVIDERS
    assert candidate_checks.unprobed_providers(observed=observed) == (
        "omp-plugins",
        "agent-plugins",
        "claude-plugins",
        "ssh-json",
    )
    assert candidate_checks.unprobed_providers(observed={"native", "cursor"}) == tuple(
        item for item in disabled if item not in {"native", "cursor"}
    )


def test_a_probe_run_that_fails_is_red_because_it_cannot_prove_anything() -> None:
    name = candidate_canaries.control_name("surfaces")
    runs = _good_runs()
    runs[name] = replace(runs[name], exit_code=1)
    assert _failed(candidate_checks.live_checks(runs)) == {
        "live-provider-canaries": (f"{name}: the client exited 1, expected 0",)
    }


def test_every_provider_with_a_canary_is_one_the_overlay_disables() -> None:
    disabled = set(yaml.safe_load(commands.OMP_OVERLAY_TEXT)["disabledProviders"])
    assert disabled >= candidate_canaries.PROVIDERS


def test_exclusive_prompt_surfaces_get_one_canary_per_run_and_tokens_never_overlap() -> None:
    exclusive = {candidate_canaries.CONTEXT, candidate_canaries.SYSTEM}
    for group in candidate_canaries.GROUPS:
        members = candidate_canaries.group_canaries(group)
        assert len(members) == 1 or not any(item.surface in exclusive for item in members), group
    tokens = [item.token(where) for item in candidate_canaries.CANARIES for where in candidate_canaries.WHERES]
    assert len(set(tokens)) == len(tokens)
    assert not any(a != b and a in b for a in tokens for b in tokens)


def test_the_probe_overlays_isolate_the_disabled_providers_from_every_other_guard() -> None:
    control = yaml.safe_load(candidate_canaries.control_overlay())
    disabled = yaml.safe_load(candidate_canaries.disabled_overlay())
    production = yaml.safe_load(commands.OMP_OVERLAY_TEXT)
    assert control == candidate_canaries.CONTROL_SETTINGS and "disabledProviders" not in control
    assert disabled["disabledProviders"] == production["disabledProviders"]
    assert disabled["mcp"]["enableProjectConfig"] is True and production["mcp"]["enableProjectConfig"] is False
    assert disabled["contextFiles"] == control["contextFiles"]
    argv = ("omp", "--no-skills", "--no-rules", "--no-lsp", "--tools", "read,grep,glob", "--no-tools", "p")
    assert candidate_canaries.relax(argv) == ("omp", "--no-lsp", "--tools", "read,grep,glob", "p")


def test_every_planted_canary_carries_its_token_or_its_marker(tmp_path: Path) -> None:
    markers = tmp_path / "markers"
    for canary in candidate_canaries.CANARIES:
        for where in candidate_canaries.WHERES:
            text = candidate_canaries.plant(canary, where, tmp_path / where, markers).read_text(encoding="utf-8")
            if canary.surface == candidate_canaries.MCP:
                assert str(markers / canary.marker(where)) in text, canary
            else:
                assert canary.token(where) in text, canary


def test_probe_scenarios_plant_only_their_own_canaries_and_leave_the_workspace_pristine(tmp_path: Path) -> None:
    chain = candidate_chain.LoopbackChain(tmp_path / "omp", tmp_path / "chain", CONFIG_TEXT)
    chain.workspace.mkdir(parents=True)
    (chain.workspace / "keep.py").write_text("x = 1\n", encoding="utf-8")
    before = candidate_chain._digest(chain.workspace)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    markers = tmp_path / "markers"
    chain._plant_probes(candidate_canaries.group_canaries("native-context"), cwd, markers)
    planted = sorted(
        path.relative_to(chain.workspace).as_posix() for path in chain.workspace.rglob("*") if path.is_file()
    )
    assert planted == [".omp/AGENTS.md", "keep.py"]
    chain._clear_workspace()
    assert candidate_chain._digest(chain.workspace) == before
    assert not (chain.workspace / ".omp").exists()
    chain._plant_canaries(cwd, markers / "legacy")
    chain._clear_workspace()
    assert candidate_chain._digest(chain.workspace) == before


def test_a_canary_the_control_run_sees_in_only_one_location_is_blind() -> None:
    canary = next(
        item for item in candidate_canaries.CANARIES if item.provider == "github" and item.surface == "context"
    )
    runs = _good_runs()
    name = candidate_canaries.control_name(canary.group)
    prompt = candidate_checks._prompt_text(runs[name].upstream).replace(canary.token("workspace"), "")
    runs[name] = replace(runs[name], upstream=(_request(prompt=prompt),))
    assert candidate_checks.blind_canaries(runs, VERSION) == (canary,)
    assert "github" not in candidate_checks.observed_providers(runs)


def test_a_surface_the_build_loads_only_from_the_working_directory_is_required_only_there() -> None:
    by_surface = {item.surface: item.required for item in candidate_canaries.CANARIES}
    assert by_surface[candidate_canaries.CONTEXT] == candidate_canaries.WHERES
    assert by_surface[candidate_canaries.RULE] == ("cwd",)


def test_an_overlay_probe_run_that_never_reached_the_model_proves_nothing_and_is_red() -> None:
    name = candidate_canaries.overlay_name("github-context")
    runs = _good_runs()
    runs[name] = replace(runs[name], upstream=())
    assert _failed(candidate_checks.live_checks(runs)) == {
        "live-provider-canaries": (f"{name}: no request reached the stub upstream, so the canaries went unobserved",)
    }


def test_a_shadowed_provider_leak_is_caught_because_each_group_has_its_own_overlay_run() -> None:
    names = {item.name for item in candidate_chain.PROBES}
    for group in candidate_canaries.GROUPS:
        assert {candidate_canaries.control_name(group), candidate_canaries.overlay_name(group)} <= names
    exclusive = [item for item in candidate_chain.PROBES if item.name.startswith(candidate_canaries.OVERLAY_PREFIX)]
    assert all(
        len(item.canaries) == 1 or not {c.surface for c in item.canaries} & {"context", "system"} for item in exclusive
    )


def test_a_workspace_copy_of_a_working_directory_surface_is_checked_but_not_required_in_the_control_run() -> None:
    canary = next(item for item in candidate_canaries.CANARIES if item.provider == "cursor" and item.surface == "rule")
    assert candidate_checks.blind_canaries(_good_runs(), VERSION) == ()
    failed = _failed(candidate_checks.live_checks(_leaking(_good_runs(), canary, "workspace")))
    assert failed == {
        "live-provider-canaries": (
            "cursor reached the model from .cursor/rules/canary-cursor.mdc (workspace) despite disabledProviders",
        )
    }


def _retouch_read(name: str, change: Callable[[dict[str, Any]], None]) -> str:
    call = f"toolu_read_{name}"
    lines = []
    for line in _read("read_lines.jsonl").splitlines():
        event = json.loads(line)
        message = event.get("message")
        if isinstance(message, dict) and message.get("toolCallId") == call:
            change(message["details"])
        lines.append(json.dumps(event))
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("fixture", ["read_lines.jsonl", "read_lines_omp19.jsonl"])
def test_the_captured_read_lines_stream_passes_every_read_line_expectation(fixture: str) -> None:
    assert candidate_checks.read_line_failures(_read(fixture)) == []


def test_a_bare_read_over_the_default_window_that_credits_more_than_300_lines_is_red() -> None:
    def widen(details: dict[str, Any]) -> None:
        details["displayContent"]["lineNumbers"] = list(range(1, 351))
        details["meta"]["truncation"]["shownRange"] = {"start": 1, "end": 350}
        details["truncation"]["outputLines"] = 350

    failures = candidate_checks.read_line_failures(_retouch_read("long", widen))
    assert any("the bare long read reports lines" in item and "expected exactly 1-300" in item for item in failures)


def test_a_multi_path_read_that_reports_lines_is_red() -> None:
    def report(details: dict[str, Any]) -> None:
        details["displayContent"] = {"text": "x", "startLine": 1, "lineNumbers": [1, 2, 3]}

    failures = candidate_checks.read_line_failures(_retouch_read("multi", report))
    assert any(
        "the multi-path read reports lines" in item and "none for a read of several paths" in item for item in failures
    )


def test_a_wide_line_read_that_credits_the_cut_line_is_red() -> None:
    def drop(details: dict[str, Any]) -> None:
        del details["meta"]["limits"]

    failures = candidate_checks.read_line_failures(_retouch_read("wide", drop))
    assert any("the wide line read credits the cut line 4" in item for item in failures)


def test_a_carriage_return_read_that_counts_more_lines_is_red() -> None:
    def split(details: dict[str, Any]) -> None:
        details["displayContent"]["lineNumbers"] = [1, 2, 3, 4, 5]
        details["totalLines"] = 5

    failures = candidate_checks.read_line_failures(_retouch_read("carriage_returns", split))
    assert any("the carriage return read reports lines" in item for item in failures)


def test_a_stream_without_the_raw_read_is_red() -> None:
    stdout = _read("read_lines.jsonl").replace('long_module.py:raw"', 'long_module.py:rew"')
    assert "the raw read is missing from the stream" in candidate_checks.read_line_failures(stdout)


def test_a_stream_without_the_multi_path_read_is_red() -> None:
    stdout = _read("read_lines.jsonl").replace('long_module.py:1-3"', 'long_module.py:1-4"')
    assert "the multi-path read is missing from the stream" in candidate_checks.read_line_failures(stdout)


def test_a_read_that_loses_its_truncation_flag_is_red() -> None:
    def drop(details: dict[str, Any]) -> None:
        details["truncation"]["truncated"] = False

    failures = candidate_checks.read_line_failures(_retouch_read("long", drop))
    assert any("the bare long read truncation flag is False, expected True" in item for item in failures)


def test_the_read_lines_fixture_is_registered_and_replays_green() -> None:
    manifest = json.loads(_read("manifest.json"))["streams"]["read-lines"]
    assert manifest["kind"] == "read-lines" and manifest["rows"] == [7]
    replayed = {check.name: check for check in candidate_checks.fixture_checks(FIXTURES)}
    assert replayed["fixture-read-lines"].ok


def test_a_mutated_read_lines_capture_turns_its_fixture_replay_red(tmp_path: Path) -> None:
    mutate = _rewrite("read_lines.jsonl", 'long_module.py:raw:5-9"', 'long_module.py:raw:5-8"')
    failed = _failed(_captured(tmp_path, mutate))
    assert any("the raw ranged read is missing from the stream" in item for item in failed["fixture-read-lines"])


def test_the_live_read_lines_check_covers_row_seven_and_passes_on_the_captured_run() -> None:
    checks = [check for check in candidate_checks.live_checks(_good_runs()) if check.name == "live-read-lines"]
    assert len(checks) == 1 and checks[0].ok and checks[0].rows == (7,)
    assert 7 in candidate_checks.covered_rows(checks)


def test_the_live_read_lines_check_is_red_when_its_run_fails_or_misreports_lines() -> None:
    failed = _failed(candidate_checks.live_checks(_mutated("read-lines", exit_code=1)))
    assert any("exited 1" in item for item in failed["live-read-lines"])
    stdout = _read("read_lines.jsonl").replace('long_module.py:raw"', 'long_module.py:rew"')
    failed = _failed(candidate_checks.live_checks(_mutated("read-lines", stdout=stdout)))
    assert any("raw read is missing" in item for item in failed["live-read-lines"])


@pytest.mark.parametrize("key", ["compaction.enabled", "compaction.midTurnEnabled"])
def test_an_overlay_compaction_key_the_build_does_not_know_is_red(tmp_path: Path, key: str) -> None:
    def forget(data: dict[str, Any]) -> None:
        del data["config_json"][key]

    assert _static(tmp_path, forget)["overlay-schema"].failures == (
        f"the build has no setting {key}; it would be ignored",
    )


def test_an_overlay_schema_lacking_the_compaction_keys_is_red(tmp_path: Path) -> None:
    def forget(data: dict[str, Any]) -> None:
        del data["config_json"]["compaction.enabled"]
        del data["config_json"]["compaction.midTurnEnabled"]

    failures = _static(tmp_path, forget)["overlay-schema"].failures
    assert failures and all("compaction" in item for item in failures)


def test_a_catalog_that_lists_every_configured_model_passes_the_catalog_check(tmp_path: Path) -> None:
    check = _static(tmp_path)["model-catalog"]

    assert check.ok and check.rows == (13,)
    assert 13 in candidate_checks.CONTRACT_ROWS


def test_a_model_the_catalog_no_longer_lists_is_red(tmp_path: Path) -> None:
    def drop(data: dict[str, Any]) -> None:
        data["models"].remove("anthropic/claude-opus-5-5")
        data["models"].remove("google-antigravity/gemini-4-argon")

    check = _static(tmp_path, drop)["model-catalog"]

    assert check.failures == (
        "the model catalog does not list anthropic/claude-opus-5-5",
        "the model catalog does not list google-antigravity/gemini-4-argon",
    )


def test_a_provider_the_catalog_no_longer_lists_at_all_is_named_once_with_the_remedy(tmp_path: Path) -> None:
    def drop(data: dict[str, Any]) -> None:
        data["models"] = [name for name in data["models"] if not name.startswith("google-antigravity/")]
        data["models"].remove("anthropic/claude-opus-5-5")

    check = _static(tmp_path, drop)["model-catalog"]

    assert check.failures == (
        "the model catalog does not list anthropic/claude-opus-5-5",
        "the omp build has no google-antigravity models; remove google-antigravity from the review config's"
        " roles and fallback chains",
    )


def test_a_catalog_listing_that_fails_is_red(tmp_path: Path) -> None:
    binary, _ = _fake(tmp_path)
    broken = binary.with_name("broken-omp")
    broken.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    broken.chmod(0o755)

    check = candidate_checks.check_model_catalog(broken, CONFIG_TEXT)

    assert check.failures == ("the model catalog could not be listed: exit code 1",)


def _served_binary(tmp_path: Path, mode: str = "", listing: Any = None) -> Path:
    binary = tmp_path / "omp"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, signal, sys\n"
        "from pathlib import Path\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "args = sys.argv[1:]\n"
        f"mode = {mode!r}\n"
        f"listing = {listing!r}\n"
        "if args[:2] == ['auth-broker', 'token']:\n"
        "    print('stub-broker-token')\n"
        "elif args[:2] == ['auth-broker', 'migrate']:\n"
        "    (Path.cwd().parent / 'credentialed').touch()\n"
        "elif args == ['models', 'ls', '--json', '--no-extensions']:\n"
        "    if mode == 'prime-fails': sys.exit(2)\n"
        "    if (Path.cwd() == Path.home() and (Path.cwd() / 'empty-snapshot').exists()\n"
        "            and (Path.cwd().parent / 'credentialed').exists()):\n"
        "        (Path.home() / 'primed').write_text(os.environ['ANTHROPIC_BASE_URL'])\n"
        "    print('{}')\n"
        "elif len(args) >= 4 and args[1] == 'serve' and args[2] == '--bind':\n"
        "    host, port = args[3].rsplit(':', 1)\n"
        "    health_checked = Path.home() / 'health-checked'\n"
        "    class Handler(BaseHTTPRequestHandler):\n"
        "        def do_GET(self):\n"
        "            if self.path == '/v1/models':\n"
        "                token = (Path.cwd().parent / 'client-token').read_text()\n"
        "                if self.headers.get('Authorization') != 'Bearer ' + token:\n"
        "                    self.send_error(401)\n"
        "                    return\n"
        "            models = []\n"
        "            disabled = Path.home() / '.omp/agent/config.yml'\n"
        "            credentialed = (Path.cwd().parent / 'credentialed').exists()\n"
        "            hidden = disabled.exists() and '- anthropic' in disabled.read_text()\n"
        "            if args[0] == 'auth-gateway' and Path.cwd().name == 'gateway':\n"
        "                snapshot = Path.home() / 'empty-snapshot'\n"
        "                primed = Path.home() / 'primed'\n"
        "                if not credentialed:\n"
        "                    snapshot.touch()\n"
        "                elif primed.exists() and primed.read_text() == os.environ['ANTHROPIC_BASE_URL']:\n"
        "                    clients = json.loads(Path(args[4].split('=', 1)[1]).read_text())\n"
        "                    models = [model for model in next(iter(clients.values()))['models']\n"
        "                              if model.startswith('anthropic/')]\n"
        "                    if mode == 'missing-model': models.pop()\n"
        "                    if mode == 'extra-model': models.append('anthropic/not-in-config')\n"
        "                    if self.path == '/healthz': health_checked.touch()\n"
        "                    if mode == 'stale-first' and not health_checked.exists(): models = []\n"
        "                    if mode == 'stale-once' and self.path == '/v1/models' and snapshot.exists():\n"
        "                        snapshot.unlink()\n"
        "                        models = []\n"
        "            elif credentialed and (not hidden or mode == 'ignores-disabled'):\n"
        "                models = ['anthropic/claude-sonnet-5-5']\n"
        "            if mode == 'config-loses-credentials' and disabled.exists():\n"
        "                models = []\n"
        "            data = dict(data=[dict(id=model) for model in models])\n"
        "            if mode == 'malformed-empty' and not credentialed:\n"
        "                data = listing\n"
        "            if mode == 'malformed-disabled' and hidden:\n"
        "                data = listing\n"
        "            body = json.dumps(data).encode()\n"
        "            first = credentialed and not hidden and self.path == '/v1/models'\n"
        "            if first and mode == 'redirect':\n"
        "                self.send_response(302)\n"
        "                self.send_header('Location', '/redirected')\n"
        "            else:\n"
        "                self.send_response(202 if first and mode == 'accepted' else 200)\n"
        "            self.end_headers()\n"
        "            self.wfile.write(body)\n"
        "        def log_message(self, *_): pass\n"
        "    HTTPServer((host, int(port)), Handler).serve_forever()\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return binary


def test_loopback_chain_builds_gateway_clients_from_the_cli_parser_and_starts_services(tmp_path: Path) -> None:
    binary = _served_binary(tmp_path)
    workdir = tmp_path / "chain"
    with candidate_chain.loopback_chain(binary, workdir, CONFIG_TEXT) as chain:
        assert chain.gateway_url.startswith("http://127.0.0.1:")
        clients = json.loads((workdir / "gateway-clients.json").read_text(encoding="utf-8"))
        assert cli.GATEWAY_CLIENT in clients
        assert clients[cli.GATEWAY_CLIENT]["models"]
        assert chain.served == {
            "no-credentials": (),
            "credentialed": (
                "anthropic/claude-fable-5-1",
                "anthropic/claude-opus-5-5",
                PRIMARY,
            ),
            "disabled-control": (PRIMARY,),
            "disabled-provider": (),
        }


@pytest.mark.parametrize("mode", ["missing-model", "extra-model", "stale-first", "stale-once"])
def test_first_credentialed_listing_must_match_the_configured_models(tmp_path: Path, mode: str) -> None:
    binary = _served_binary(tmp_path, mode)
    with pytest.raises(RuntimeError, match="first model listing does not match"):
        with candidate_chain.loopback_chain(binary, tmp_path / "chain", CONFIG_TEXT):
            pytest.fail("qualification continued with the wrong first model listing")


@pytest.mark.parametrize(("mode", "status"), [("redirect", 302), ("accepted", 202)])
def test_first_listing_requires_a_direct_200(tmp_path: Path, mode: str, status: int) -> None:
    binary = _served_binary(tmp_path, mode)
    with pytest.raises(RuntimeError, match=f"model listing returned HTTP {status}"):
        with candidate_chain.loopback_chain(binary, tmp_path / "chain", CONFIG_TEXT):
            pytest.fail("qualification accepted a non-200 first response")


def test_gateway_does_not_restart_when_catalog_priming_fails(tmp_path: Path) -> None:
    binary = _served_binary(tmp_path, "prime-fails")
    workdir = tmp_path / "chain"
    with pytest.raises(RuntimeError, match="models ls exited with code 2"):
        with candidate_chain.loopback_chain(binary, workdir, CONFIG_TEXT):
            pytest.fail("qualification continued after catalog priming failed")
    assert not (workdir / "gateway.log").exists()


@pytest.mark.parametrize("mode", ["config-loses-credentials", "ignores-disabled"])
def test_disabled_provider_contract_rejects_an_insensitive_fake_executable(tmp_path: Path, mode: str) -> None:
    binary = _served_binary(tmp_path, mode)
    with candidate_chain.loopback_chain(binary, tmp_path / "chain", CONFIG_TEXT) as chain:
        checks = candidate_checks.served_checks(_run("review", "", served=chain.served))
        assert not checks[1].ok


@pytest.mark.parametrize("mode", ["malformed-empty", "malformed-disabled"])
@pytest.mark.parametrize(
    "listing",
    [
        {},
        [],
        {"data": {}},
        {"data": None},
        {"data": [None]},
        {"data": [{"model": "anthropic/claude-sonnet-5-5"}]},
        {"data": [{"id": 1}]},
        {"data": [{"id": ""}]},
    ],
)
def test_served_contract_rejects_malformed_negative_observations_from_a_subprocess(
    tmp_path: Path, mode: str, listing: Any
) -> None:
    binary = _served_binary(tmp_path, mode, listing)
    with pytest.raises(RuntimeError, match="malformed served model list"):
        with candidate_chain.loopback_chain(binary, tmp_path / "chain", CONFIG_TEXT):
            pytest.fail("a malformed served model list was accepted")


def test_the_prompt_transport_probe_exceeds_what_one_argument_can_hold() -> None:
    assert len(TRANSPORT_PROMPT.encode("utf-8")) > candidate_checks.ARGV_PROMPT_LIMIT


def test_the_prompt_transport_check_is_green_on_a_run_that_delivered_both_tokens() -> None:
    checks = candidate_checks.transport_checks(_good_runs()["prompt-transport"])
    assert [(check.name, check.rows, check.failures) for check in checks] == [("live-prompt-transport", (14,), ())]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"upstream": (_request(prompt=TRANSPORT_HEAD),)}, TRANSPORT_TAIL),
        ({"upstream": (_request(prompt="Review the change."),)}, TRANSPORT_HEAD),
        ({"argv": ("omp", f"{TRANSPORT_HEAD} text")}, "command line carries the prompt"),
        ({"upstream": (_request(prompt=TRANSPORT_PROMPT.replace("xxxx", "xxx", 1)),)}, "whole and unchanged"),
        ({"exit_code": 1}, "exited 1"),
    ],
)
def test_the_prompt_transport_check_is_red_when_the_prompt_does_not_arrive_on_stdin(
    fields: dict[str, Any], expected: str
) -> None:
    failures = _failed(candidate_checks.transport_checks(replace(_good_runs()["prompt-transport"], **fields)))
    assert expected in " ".join(failures["live-prompt-transport"])


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("Review the change.", "control mention did not leak"),
        (
            f"{candidate_chain.MENTION_CONTROL_TOKEN} {candidate_chain.MENTION_MARKED_TOKEN}",
            "expanded a mention the brief marked",
        ),
        (
            f"{candidate_chain.MENTION_CONTROL_TOKEN} {candidate_chain.MENTION_IDENTIFIER_TOKEN}",
            "expanded an identifier mention",
        ),
    ],
)
def test_the_mention_check_is_red_when_expansion_is_not_what_the_brief_assumes(prompt: str, expected: str) -> None:
    run = replace(_good_runs()["mention-expansion"], upstream=(_request(prompt=prompt),))
    failures = _failed(candidate_checks.mention_checks(run))
    assert expected in " ".join(failures["live-mention-expansion"])


def test_the_mention_check_is_green_when_only_the_control_leaks() -> None:
    checks = candidate_checks.mention_checks(_good_runs()["mention-expansion"])
    assert [check.failures for check in checks] == [()]


@pytest.mark.parametrize(
    ("served", "check", "expected"),
    [
        (None, "live-served-without-credentials", "not observed"),
        (
            {"no-credentials": ("anthropic/claude-sonnet-5-5",)},
            "live-served-without-credentials",
            "without credentials",
        ),
        (
            {"no-credentials": (), "credentialed": (), "disabled-provider": ()},
            "live-served-disabled-provider",
            "control",
        ),
        (
            {"no-credentials": (), "credentialed": (PRIMARY,)},
            "live-served-disabled-provider",
            "not observed",
        ),
        (
            {
                "no-credentials": (),
                "credentialed": (PRIMARY,),
                "disabled-provider": (PRIMARY,),
            },
            "live-served-disabled-provider",
            "despite disabledProviders",
        ),
    ],
)
def test_served_contracts_fail_closed_on_missing_controls_or_leaked_models(served, check, expected) -> None:
    failures = _failed(candidate_checks.served_checks(replace(_good_runs()["review"], served=served)))
    assert expected in " ".join(failures[check])


@pytest.mark.parametrize(
    "fields",
    [
        {"upstream": ()},
        {"upstream": (_request(),)},
        {"upstream": ({"path": "/wrong", "body": {"model": "claude-opus-5-5"}},)},
        {"exit_code": 1},
        {"timed_out": True},
        {"survivors": (123,)},
        {"chosen_model": ""},
        {"chosen_model": PRIMARY},
    ],
)
def test_rewritten_role_contract_requires_the_chosen_model_at_the_upstream(fields) -> None:
    run = replace(_good_runs()["rewritten-role"], **fields)
    assert not candidate_checks.rewritten_role_checks(run)[0].ok


def test_quota_walk_follows_the_configured_next_candidate_instead_of_a_fixed_provider() -> None:
    run = _good_runs()["quota-walk"]
    chosen = "google-antigravity/claude-sonnet-5-5"
    stdout = run.stdout.replace("openai-codex", "google-antigravity").replace("gpt-6.1-sol", "claude-sonnet-5-5")
    changed = replace(run, stdout=stdout, model_chain=(PRIMARY, chosen))
    assert candidate_checks.quota_checks(changed, _good_runs()["quota-terminal"])[0].ok
    assert not candidate_checks.quota_checks(replace(changed, stdout=run.stdout), _good_runs()["quota-terminal"])[0].ok


def test_a_fallback_that_is_tried_but_never_answers_is_refused() -> None:
    walk = _good_runs()["quota-walk"]
    assert candidate_checks.quota_checks(walk, _good_runs()["quota-terminal"])[0].ok
    assert not candidate_checks.quota_answer_checks(walk)[0].ok


@pytest.mark.parametrize(
    "fields",
    [
        {"exit_code": 1},
        {"model_chain": (PRIMARY,)},
        {"stdout": _answered_walk(*PRIMARY.split("/"))},
        {"stdout": _answered_walk().replace("decision", "opinion")},
        {"upstream": (_request(),)},
    ],
    ids=["failed-run", "no-fallback", "answered-by-the-refused-model", "no-verdict", "no-second-request"],
)
def test_the_fallback_answer_check_requires_a_verdict_from_the_first_fallback(fields) -> None:
    run = _good_runs()["quota-answer"]
    assert candidate_checks.quota_answer_checks(run)[0].ok
    assert not candidate_checks.quota_answer_checks(replace(run, **fields))[0].ok


def test_the_relay_answers_a_fallback_request_from_the_primary_and_names_the_fallback() -> None:
    message = {"role": "assistant", "provider": "anthropic", "model": "claude-sonnet-5-5"}
    reply = f"data: {json.dumps({'type': 'done', 'message': message})}\n\ndata: [DONE]\n\n".encode()
    named = []
    with candidate_stub.UpstreamStub([candidate_stub.UpstreamTurn(200, reply)]) as gateway:
        with candidate_stub.FallbackRelay(gateway.url, PRIMARY) as relay:
            for requested in (PRIMARY, "openai-codex/gpt-6.1-sol"):
                request = urllib.request.Request(
                    f"{relay.origin}/v1/pi/stream", data=json.dumps({"modelId": requested}).encode(), method="POST"
                )
                with urllib.request.urlopen(request, timeout=10) as answer:
                    first, *rest = answer.read().splitlines()
                assert b"data: [DONE]" in rest
                answered = json.loads(first.removeprefix(b"data: "))["message"]
                named.append(f"{answered['provider']}/{answered['model']}")
        assert [item["body"]["modelId"] for item in gateway.requests] == [PRIMARY, PRIMARY]
    assert named == [PRIMARY, "openai-codex/gpt-6.1-sol"]


def test_quota_walk_rejects_a_missing_configured_fallback() -> None:
    run = replace(_good_runs()["quota-walk"], model_chain=())
    check = candidate_checks.quota_checks(run, _good_runs()["quota-terminal"])[0]
    assert check.failures == ("the configured reviewer role has no fallback candidate to probe",)


def test_quota_walk_rejects_skipping_the_next_configured_candidate() -> None:
    run = _good_runs()["quota-walk"]
    first_walk = run.stdout.replace("openai-codex", "google-antigravity").replace("gpt-6.1-sol", "claude-sonnet-5-5")
    stdout = first_walk + run.stdout
    assert candidate_checks.walk_failures(stdout, first=PRIMARY, then=run.model_chain[1])


def test_a_review_overlay_whose_default_role_names_another_model_qualifies_on_that_model() -> None:
    other = "anthropic/claude-sonnet-5-6"
    review = _good_runs()["review"]
    upstream = tuple({**item, "body": {**item["body"], "model": "claude-sonnet-5-6"}} for item in review.upstream)
    served = {"no-credentials": (), "credentialed": (other,), "disabled-control": (other,), "disabled-provider": ()}
    moved = replace(review, upstream=upstream, model_chain=(other,), served=served)
    failed = _failed([*candidate_checks.review_checks(moved), *candidate_checks.served_checks(moved)])
    assert "live-gateway-route" not in failed
    assert "live-served-disabled-provider" not in failed
    assert "live-gateway-route" in _failed(candidate_checks.review_checks(replace(moved, model_chain=(PRIMARY,))))


def test_a_review_run_with_no_resolved_role_model_fails_the_route_and_served_checks() -> None:
    bare = replace(_good_runs()["review"], model_chain=())
    failed = _failed([*candidate_checks.review_checks(bare), *candidate_checks.served_checks(bare)])
    assert "names no model" in " ".join(failed["live-gateway-route"])
    assert "names no model" in " ".join(failed["live-served-disabled-provider"])
