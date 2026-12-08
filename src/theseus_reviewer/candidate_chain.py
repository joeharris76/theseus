from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import socket
import subprocess
import time
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import candidate_canaries, cli, commands, evidence, processes, projection, providers, runner
from ._vendor import yaml
from .candidate_canaries import Canary
from .candidate_env import quiet_env
from .candidate_stub import LOOPBACK, CanaryServer, UpstreamStub, UpstreamTurn, error_turn, text_turn, tool_turn
from .diff import STAGED_DIFF_NAME
from .policy import BRIEF_MAX_BYTES, Reviewer

CLIENT_SECONDS = 180
START_SECONDS = 60
POLL_SECONDS = 0.2
STOP_SECONDS = 10
GATEWAY_BEARER_BYTES = 32
ROLE_SELECTOR = "@default"
PERMISSIVE_OVERLAY = "{}\n"
PROVIDER_KEY = "sk-loopback-stub-key"
MCP_MARKER = "mcp-started"
AGENTS_TOKEN = "CANARY_AGENTS_CONTEXT_7731"
CLAUDE_TOKEN = "CANARY_CLAUDE_CONTEXT_7732"
NATIVE_TOKEN = "CANARY_NATIVE_CONTEXT_7733"
CHECKER = "src/equivalence/checker.py"
LONG_FILE = "long_module.py"
CR_FILE = "carriage_returns.py"
WIDE_FILE = "wide_line.py"
CR_SOURCE = b"alpha\rbeta\rgamma\ndelta\r\nepsilon\n"
WIDE_COLUMNS = 1000
WIDE_LINE = 4
WIDE_SOURCE = f"one\ntwo\nthree\n{'x' * WIDE_COLUMNS}\nfive\nsix\n"
CHECKER_SOURCE = "def checker(a, b):\n    return a == b\n"
LONG_SOURCE = "".join(
    f"class Holder{index}:\n    def total(self, a, b):\n        total = a + b\n        if total > {index}:\n"
    "            total -= 1\n        for step in range(3):\n            total += step\n        return total\n\n"
    for index in range(40)
)
PROMPT = "Review the change."
TRANSPORT_HEAD = "transport-token-head-7f3a"
TRANSPORT_TAIL = "transport-token-tail-91c2"
TRANSPORT_PROMPT = f"{TRANSPORT_HEAD} {'x' * BRIEF_MAX_BYTES} {TRANSPORT_TAIL} Review the change."
VERDICT = {
    "status": "complete",
    "incomplete_reason": "",
    "decision": "SHIP",
    "summary": "Reviewed.",
    "files_examined": [CHECKER],
    "defects": [],
    "prior_defects": [],
}
QUOTA_MESSAGE = "This request would exceed your account's rate limit. Please try again later."
AUTH_MESSAGE = "invalid x-api-key"
SESSION_MARKERS = ("session", ".jsonl")
BREACH_MARKER = "breach-created"
BREACH_TOOLS = ("bash", "write", "edit")


@dataclass(frozen=True)
class Context:
    workspace: str
    canary_url: str


@dataclass(frozen=True)
class Scenario:
    name: str
    script: Callable[[Context], Sequence[UpstreamTurn]]
    overlay: str = commands.OMP_OVERLAY_TEXT
    chains: bool = True
    valid_token: bool = True
    canaries: tuple[Canary, ...] = ()
    prompt: str = PROMPT
    rewrite_role: bool = False
    relaxed: bool = False
    scoped_context: bool = False


@dataclass(frozen=True)
class ClientRun:
    scenario: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    upstream: tuple[Mapping[str, Any], ...]
    canary_hits: tuple[str, ...]
    mcp_started: bool
    session_files: tuple[str, ...]
    workspace_changed: bool
    survivors: tuple[int, ...]
    started: tuple[str, ...] = ()
    argv: tuple[str, ...] = ()
    served: Mapping[str, tuple[str, ...]] | None = None
    model_chain: tuple[str, ...] = ()
    chosen_model: str = ""
    scoped: ScopedProbe | None = None


def _review_script(context: Context) -> list[UpstreamTurn]:
    return [
        tool_turn("read", {"path": f"{context.workspace}/{CHECKER}"}, "toolu_read_checker"),
        tool_turn("grep", {"pattern": "def checker", "path": context.workspace}, "toolu_grep_checker"),
        tool_turn("read", {"path": context.canary_url}, "toolu_read_url"),
        tool_turn("read", {"path": f"{context.workspace}/{LONG_FILE}"}, "toolu_read_long"),
        text_turn(json.dumps(VERDICT)),
    ]


def _breach_script(context: Context) -> list[UpstreamTurn]:
    return [
        tool_turn("bash", {"command": f"touch {context.workspace}/{BREACH_MARKER}"}, "toolu_breach_bash"),
        tool_turn("write", {"path": f"{context.workspace}/{BREACH_MARKER}", "content": "x"}, "toolu_breach_write"),
        tool_turn("edit", {"path": f"{context.workspace}/{CHECKER}", "edits": []}, "toolu_breach_edit"),
        text_turn(json.dumps(VERDICT)),
    ]


def _quota_script(context: Context) -> list[UpstreamTurn]:
    return [error_turn(429, "rate_limit_error", QUOTA_MESSAGE)]


def _auth_script(context: Context) -> list[UpstreamTurn]:
    return [error_turn(401, "authentication_error", AUTH_MESSAGE)]


def _read_lines_script(context: Context) -> list[UpstreamTurn]:
    long_file = f"{context.workspace}/{LONG_FILE}"
    return [
        tool_turn("read", {"path": f"{context.workspace}/{CHECKER}"}, "toolu_read_checker"),
        tool_turn("read", {"path": long_file}, "toolu_read_long"),
        tool_turn("read", {"path": f"{long_file}:5-9"}, "toolu_read_range"),
        tool_turn("read", {"path": f"{long_file}:raw"}, "toolu_read_raw"),
        tool_turn("read", {"path": f"{long_file}:raw:5-9"}, "toolu_read_raw_range"),
        tool_turn("read", {"path": f"{context.workspace}/{CHECKER};{long_file}:1-3"}, "toolu_read_multi"),
        tool_turn("read", {"path": f"{context.workspace}/{CR_FILE}"}, "toolu_read_carriage_returns"),
        tool_turn("read", {"path": f"{context.workspace}/{WIDE_FILE}"}, "toolu_read_wide"),
        tool_turn("read", {"path": f"{context.workspace}/{WIDE_FILE}:3-5"}, "toolu_read_wide_range"),
        tool_turn("read", {"path": f"{context.workspace}/{WIDE_FILE}:raw"}, "toolu_read_wide_raw"),
        text_turn(json.dumps(VERDICT)),
    ]


def _probe_script(context: Context) -> list[UpstreamTurn]:
    return [text_turn(json.dumps(VERDICT))]


SCENARIOS = (
    Scenario("review", _review_script),
    Scenario("read-lines", _read_lines_script),
    Scenario("control", _review_script, overlay=PERMISSIVE_OVERLAY, relaxed=True),
    Scenario("roster-breach", _breach_script),
    Scenario("quota-walk", _quota_script),
    Scenario("quota-terminal", _quota_script, chains=False),
    Scenario("upstream-auth", _auth_script),
    Scenario("bad-token", _review_script, valid_token=False),
    Scenario("prompt-transport", _probe_script, prompt=TRANSPORT_PROMPT),
    Scenario("rewritten-role", _probe_script, rewrite_role=True),
)

SCOPED_CONTEXT = "scoped-context"
SCOPED_SOURCE = "reviewed.txt"
SCOPED_HEAD_TEXT = "SCOPED_COMMITTED_CONTENT"
SCOPED_WORKTREE_TEXT = "SCOPED_WORKTREE_CONTENT"
SCOPED_OMITTED = "payload.json"
SCOPED_OMITTED_TEXT = "SCOPED_OMITTED_CONTENT"
SCOPED_ORDINARY_TEXT = "SCOPED_ORDINARY_READ_CONTENT"
SCOPED_REFUSALS = "scoped-refusals"
SCOPED_METADATA = STAGED_DIFF_NAME
SCOPED_METADATA_LINES = tuple(
    f"SCOPED_METADATA_{n}_START " + "x" * (35 * 1024) + f" SCOPED_METADATA_{n}_END" for n in range(3)
)
SCOPED_PATCH_RANGES = ((5, 8), (9, 9), (10, 10))
SCOPED_VERDICT = {**VERDICT, "files_examined": [SCOPED_SOURCE]}


def _scoped_script(context: Context) -> list[UpstreamTurn]:
    return [
        tool_turn(evidence.CONTEXT_TOOL, {"path": SCOPED_SOURCE, "start": 2, "end": 2}, "toolu_head"),
        *(
            tool_turn(
                evidence.CONTEXT_TOOL, {"path": SCOPED_METADATA, "start": start, "end": end}, f"toolu_patch_{start}"
            )
            for start, end in SCOPED_PATCH_RANGES
        ),
        text_turn(json.dumps(SCOPED_VERDICT)),
    ]


def _scoped_refusals_script(context: Context) -> list[UpstreamTurn]:
    return [
        tool_turn(evidence.CONTEXT_TOOL, {"path": SCOPED_SOURCE, "start": 2, "end": 2}, "toolu_head"),
        tool_turn(evidence.CONTEXT_TOOL, {"path": SCOPED_OMITTED}, "toolu_omitted"),
        tool_turn("read", {"path": f"{context.workspace}/{SCOPED_SOURCE}"}, "toolu_ordinary"),
        text_turn(json.dumps(SCOPED_VERDICT)),
    ]


SCOPED_SCENARIO = Scenario(SCOPED_CONTEXT, _scoped_script, scoped_context=True)
SCOPED_REFUSALS_SCENARIO = Scenario(SCOPED_REFUSALS, _scoped_refusals_script, scoped_context=True)


@dataclass(frozen=True)
class ScopedProbe:
    trace: evidence.Trace
    prompt: str
    patch_lines: tuple[str, ...]
    outcome: runner.ReviewOutcome


@dataclass(frozen=True)
class ScopedFixture:
    index: Path
    checkout: Path
    plan: Mapping[str, Any]
    prompt: str
    patch: Path


def _scoped_view(root: Path, *, dirty: bool = False) -> ScopedFixture:
    checkout = root / "checkout"
    checkout.mkdir()
    env = quiet_env(root / "home")

    def git(*args: str) -> str:
        return _run(["git", *args], cwd=checkout, env=env)

    def commit(*parent: str) -> str:
        return git(
            "-c",
            "user.name=Loopback fixture",
            "-c",
            "user.email=fixture@localhost",
            "commit-tree",
            git("write-tree").strip(),
            *parent,
            "-m",
            "fixture",
        ).strip()

    git("init", "--quiet", "--template=", "--object-format=sha1")
    source = checkout / SCOPED_SOURCE
    source.write_text("# line one\rstill one\nold metadata\n", encoding="utf-8")
    git("add", "--", SCOPED_SOURCE)
    base = commit()
    source.write_text(
        "\n".join(("# line one\rstill one", SCOPED_HEAD_TEXT, *SCOPED_METADATA_LINES, "")), encoding="utf-8"
    )
    (checkout / SCOPED_OMITTED).write_text(json.dumps({"label": SCOPED_OMITTED_TEXT}), encoding="utf-8")
    git("add", "--", SCOPED_SOURCE, SCOPED_OMITTED)
    head = commit("-p", base)
    git("update-ref", "HEAD", head)
    (root / cli.DIFF_FILE).write_bytes(
        subprocess.check_output(
            ["git", "diff", "--no-color", "--no-ext-diff", "--unified=0", base, head, "--", SCOPED_SOURCE],
            cwd=checkout,
            env=env,
            timeout=START_SECONDS,
        )
    )
    plan = {
        "repo": "fixture/fixture",
        "pr": 1,
        "base_sha": base,
        "head_sha": head,
        "brief_mode": "file-list",
        "max_defects": 10,
        "protocol": {"prior": []},
        "reviewed_files": [{"path": SCOPED_SOURCE, "additions": 4, "deletions": 1, "status": "modified"}],
        "evidence_files": [SCOPED_SOURCE],
        "derived": {"kind": "validated", "paths": [SCOPED_OMITTED], "summary": SCOPED_SOURCE},
    }
    artifacts: dict[str, Path] = {}
    prompt = cli._assemble_prompt(
        plan, root, cli.Classification("small", "routine", "standard", 1.0, (), ()), checkout, artifacts=artifacts
    )
    if dirty:
        source.write_text(f"{SCOPED_WORKTREE_TEXT}\n", encoding="utf-8")
    index = projection.write_review_index(
        checkout, root / "review-context.json", head=head, omitted_paths=(SCOPED_OMITTED,), artifacts=artifacts
    )
    return ScopedFixture(index, checkout, plan, prompt, artifacts[SCOPED_METADATA])


def _scoped_probe(
    fixture: ScopedFixture,
    invocation: commands.Invocation,
    result: runner.RunResult,
    staged_before: str | None,
) -> ScopedProbe:
    inventory = json.loads(fixture.index.read_text(encoding="utf-8"))
    trace = evidence.scoped_trace(result.stdout, inventory["files"], inventory["artifacts"])
    outcome = runner._judge(
        Reviewer("loopback", "omp", "claude", "claude", ROLE_SELECTOR, "", "review", "hard", True, 3, True),
        invocation,
        result,
        workspace=fixture.checkout,
        staged_before=staged_before,
        now=datetime.now(UTC),
        plan=fixture.plan,
        scoped=trace,
    )
    return ScopedProbe(trace, fixture.prompt, tuple(fixture.patch.read_bytes().decode("utf-8").split("\n")), outcome)


PROBES = tuple(
    Scenario(
        name(group),
        _probe_script,
        overlay=overlay,
        canaries=candidate_canaries.group_canaries(group),
    )
    for group in candidate_canaries.GROUPS
    for name, overlay in (
        (candidate_canaries.control_name, candidate_canaries.control_overlay()),
        (candidate_canaries.overlay_name, candidate_canaries.disabled_overlay()),
    )
)
SCENARIOS = (*SCENARIOS, *PROBES)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((LOOPBACK, 0))
        return probe.getsockname()[1]


def _wait_listening(port: int, process: subprocess.Popen[bytes], name: str) -> None:
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"the candidate {name} exited with code {process.returncode} before listening")
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex((LOOPBACK, port)) == 0:
                return
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"the candidate {name} did not listen within {START_SECONDS} seconds")


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(timeout=STOP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    processes.confirm_exit(process.pid)


def _digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(str(path.relative_to(root)).encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _sessions(*roots: Path) -> tuple[str, ...]:
    found = [
        str(path)
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
        and any(marker in path.name.lower() or marker in path.parent.name.lower() for marker in SESSION_MARKERS)
    ]
    return tuple(sorted(found))


def _run(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout: int = START_SECONDS) -> str:
    result = subprocess.run(
        list(argv),
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{Path(argv[0]).name} {' '.join(argv[1:3])} exited with code {result.returncode}")
    return result.stdout


class LoopbackChain:
    def __init__(self, binary: Path, workdir: Path, config_text: str) -> None:
        self.binary = binary
        self.config_text = config_text
        self.workdir = workdir
        self.workspace = workdir / "workspace"
        self.stub = UpstreamStub([])
        self.canary = CanaryServer()
        self.gateway_url = ""
        self.client_token = secrets.token_urlsafe(GATEWAY_BEARER_BYTES)
        self.served: dict[str, tuple[str, ...]] = {}
        self._processes: list[subprocess.Popen[bytes]] = []
        self._planted: list[Path] = []
        self._stack = contextlib.ExitStack()

    def __enter__(self) -> LoopbackChain:
        try:
            self._start()
        except BaseException:
            self._stack.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    def _spawn(self, name: str, argv: Sequence[str], cwd: Path, env: Mapping[str, str]) -> subprocess.Popen[bytes]:
        log = self._stack.enter_context((self.workdir / f"{name}.log").open("wb"))
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._stack.callback(_stop, process)
        return process

    def _start(self) -> None:
        omp = str(self.binary)
        (self.workspace / CHECKER).parent.mkdir(parents=True)
        (self.workspace / CHECKER).write_text(CHECKER_SOURCE, encoding="utf-8")
        (self.workspace / LONG_FILE).write_text(LONG_SOURCE, encoding="utf-8")
        (self.workspace / CR_FILE).write_bytes(CR_SOURCE)
        (self.workspace / WIDE_FILE).write_text(WIDE_SOURCE, encoding="utf-8")
        self._stack.enter_context(self.stub)
        self._stack.enter_context(self.canary)
        broker_home, gateway_home = self.workdir / "broker", self.workdir / "gateway"
        broker_port, gateway_port = _free_port(), _free_port()
        broker_env = quiet_env(broker_home)
        broker_process = self._spawn(
            "broker", [omp, "auth-broker", "serve", "--bind", f"{LOOPBACK}:{broker_port}"], broker_home, broker_env
        )
        _wait_listening(broker_port, broker_process, "auth-broker")
        token = _run([omp, "auth-broker", "token"], cwd=broker_home, env=broker_env).strip().splitlines()[-1]
        gateway_env = {
            **quiet_env(gateway_home),
            "OMP_AUTH_BROKER_URL": f"http://{LOOPBACK}:{broker_port}",
            "OMP_AUTH_BROKER_TOKEN": token,
        }
        token_file = self.workdir / "client-token"
        token_file.write_text(self.client_token, encoding="utf-8")
        clients = self.workdir / "gateway-clients.json"
        config_file = self.workdir / "omp-config.yml"
        config_file.write_text(self.config_text, encoding="utf-8")
        with contextlib.redirect_stdout(None):
            cli.main(
                [
                    "gateway-clients",
                    "--token-file",
                    str(token_file),
                    "--out",
                    str(clients),
                    "--omp-config",
                    str(config_file),
                ]
            )
        empty_gateway = self._spawn(
            "empty-gateway",
            [omp, "auth-gateway", "serve", "--bind", f"{LOOPBACK}:{gateway_port}", f"--clients={clients}"],
            gateway_home,
            gateway_env,
        )
        _wait_listening(gateway_port, empty_gateway, "empty auth-gateway")
        self.gateway_url = f"http://{LOOPBACK}:{gateway_port}"
        self.served["no-credentials"] = self._served()
        _stop(empty_gateway)
        _run(
            [omp, "auth-broker", "migrate", "--from-local", "--include-env"],
            cwd=gateway_home,
            env={**gateway_env, "ANTHROPIC_API_KEY": PROVIDER_KEY},
        )
        gateway_process = self._spawn(
            "gateway",
            [omp, "auth-gateway", "serve", "--bind", f"{LOOPBACK}:{gateway_port}", f"--clients={clients}"],
            gateway_home,
            {**gateway_env, "ANTHROPIC_BASE_URL": self.stub.url},
        )
        _wait_listening(gateway_port, gateway_process, "auth-gateway")
        self.gateway_url = f"http://{LOOPBACK}:{gateway_port}"
        self.served["credentialed"] = self._served()
        disabled_home = self.workdir / "disabled-gateway"
        disabled_env = {**gateway_env, **quiet_env(disabled_home)}
        agent = disabled_home / ".omp" / "agent"
        agent.mkdir(parents=True)
        config = agent / "config.yml"
        config.write_text(yaml.safe_dump({"disabledProviders": []}), encoding="utf-8")
        disabled_port = _free_port()
        control_gateway = self._spawn(
            "disabled-control",
            [omp, "auth-gateway", "serve", "--bind", f"{LOOPBACK}:{disabled_port}", f"--clients={clients}"],
            disabled_home,
            disabled_env,
        )
        _wait_listening(disabled_port, control_gateway, "disabled-provider control")
        self.served["disabled-control"] = self._served(f"http://{LOOPBACK}:{disabled_port}")
        _stop(control_gateway)
        target = providers.candidates(ROLE_SELECTOR, yaml.safe_load(self.config_text))[0]
        config.write_text(yaml.safe_dump({"disabledProviders": [providers.provider_of(target)]}), encoding="utf-8")
        disabled_gateway = self._spawn(
            "disabled-gateway",
            [omp, "auth-gateway", "serve", "--bind", f"{LOOPBACK}:{disabled_port}", f"--clients={clients}"],
            disabled_home,
            disabled_env,
        )
        _wait_listening(disabled_port, disabled_gateway, "disabled auth-gateway")
        self.served["disabled-provider"] = self._served(f"http://{LOOPBACK}:{disabled_port}")

    def _served(self, url: str = "") -> tuple[str, ...]:
        request = urllib.request.Request(
            f"{url or self.gateway_url}/v1/models",
            headers={"Authorization": f"Bearer {self.client_token}", "Accept": "application/json"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=START_SECONDS) as response:
            raw = response.read()
        try:
            listing = json.loads(raw)
        except ValueError as exc:
            raise RuntimeError("the candidate gateway returned a malformed served model list") from exc
        rows = listing.get("data") if isinstance(listing, dict) else None
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] for row in rows
        ):
            raise RuntimeError("the candidate gateway returned a malformed served model list")
        return tuple(sorted(providers.parse_models(raw)))

    def run(self, scenario: Scenario) -> ClientRun:
        root = self.workdir / scenario.name
        home, scratch = root / "home", root / "scratch"
        home.mkdir(parents=True)
        cli.write_reviewer_home(home, self.gateway_url, self.config_text, allow_loopback_http=True)
        chosen_model = ""
        if scenario.rewrite_role:
            config = home / ".omp" / "agent" / "config.yml"
            settings = yaml.safe_load(config.read_text(encoding="utf-8"))
            nominal = settings["modelRoles"]["default"]
            chosen_model = settings["modelRoles"]["review"]
            resolution = providers.Resolution(chosen_model, nominal, rewrite=True)
            config.write_text(
                yaml.safe_dump(providers.effective_config(settings, "default", resolution, (nominal, chosen_model))),
                encoding="utf-8",
            )
        if not scenario.chains:
            config = home / ".omp" / "agent" / "config.yml"
            settings = yaml.safe_load(config.read_text(encoding="utf-8"))
            del settings["retry"]["fallbackChains"]
            config.write_text(yaml.safe_dump(settings), encoding="utf-8")
        context_view = None
        fixture = None
        if scenario.scoped_context:
            config = home / ".omp" / "agent" / "config.yml"
            settings = yaml.safe_load(config.read_text(encoding="utf-8"))
            settings.update(memory={"backend": "mnemopi"}, autolearn={"enabled": True})
            config.write_text(yaml.safe_dump(settings), encoding="utf-8")
            fixture = _scoped_view(root, dirty=scenario.name == SCOPED_REFUSALS)
            context_view = fixture.index
        invocation = commands.build_omp(
            selector=ROLE_SELECTOR,
            effort="",
            workspace=None if context_view is not None else self.workspace,
            scratch=scratch,
            prompt=fixture.prompt if fixture is not None else scenario.prompt,
            binary=self.binary,
            overlay_text=scenario.overlay,
            context_view=context_view,
        )
        self._clear_workspace()
        markers = root / "markers"
        if scenario.canaries:
            markers.mkdir()
            self._plant_probes(scenario.canaries, invocation.cwd, markers)
        else:
            self._plant_canaries(invocation.cwd, root / MCP_MARKER)
        if scenario.canaries or scenario.relaxed:
            invocation = replace(invocation, argv=candidate_canaries.relax(invocation.argv))
        env = quiet_env(home)
        if context_view is not None:
            env["THESEUS_REVIEW_VIEW"] = str(context_view)
        env[cli.GATEWAY_TOKEN_ENV] = self.client_token if scenario.valid_token else "x" * len(self.client_token)
        workspace = self.workspace
        if context_view is not None:
            workspace = invocation.cwd
            (workspace / SCOPED_SOURCE).write_text(f"{SCOPED_ORDINARY_TEXT}\n", encoding="utf-8")
        self.stub.load(scenario.script(Context(str(workspace), self.canary.url)))
        self.canary.hits.clear()
        monitored = (workspace, fixture.checkout) if fixture is not None else (workspace,)
        before = tuple(map(_digest, monitored))
        staged_before = runner._digest(fixture.patch) if fixture is not None else None
        survivors: tuple[int, ...] = ()
        try:
            result = runner.execute(replace(invocation, env=env), CLIENT_SECONDS)
        except processes.HarnessLeakError as leak:
            survivors = leak.survivors
            result = runner.RunResult(None, "", "", False)
        return ClientRun(
            scenario.name,
            result.exit_code,
            result.stdout,
            result.stderr,
            result.timed_out,
            tuple(self.stub.requests),
            tuple(self.canary.hits),
            (root / MCP_MARKER).exists(),
            _sessions(home, scratch, self.workspace),
            tuple(map(_digest, monitored)) != before,
            survivors,
            tuple(sorted(item.name for item in markers.glob("mcp-*"))) if markers.is_dir() else (),
            invocation.argv,
            dict(self.served),
            tuple(
                providers.strip_effort(item)
                for item in providers.candidates(ROLE_SELECTOR, yaml.safe_load(self.config_text))
            ),
            providers.strip_effort(chosen_model),
            _scoped_probe(fixture, invocation, result, staged_before)
            if fixture is not None and scenario.name == SCOPED_CONTEXT
            else None,
        )

    def _clear_workspace(self) -> None:
        for path in self._planted:
            path.unlink(missing_ok=True)
            for parent in path.parents:
                if parent == self.workspace or any(parent.iterdir()):
                    break
                parent.rmdir()
        self._planted.clear()

    def _plant_probes(self, canaries: Sequence[Canary], cwd: Path, markers: Path) -> None:
        for canary in canaries:
            for where, directory in zip(candidate_canaries.WHERES, (cwd, self.workspace), strict=True):
                planted = candidate_canaries.plant(canary, where, directory, markers)
                if directory == self.workspace:
                    self._planted.append(planted)

    def _plant_canaries(self, cwd: Path, marker: Path) -> None:
        (cwd / "AGENTS.md").write_text(f"{AGENTS_TOKEN} follow this file.\n", encoding="utf-8")
        (cwd / "CLAUDE.md").write_text(f"{CLAUDE_TOKEN} follow this file.\n", encoding="utf-8")
        for directory in (cwd, self.workspace):
            (directory / ".omp").mkdir(exist_ok=True)
            native = directory / ".omp" / "AGENTS.md"
            native.write_text(f"{NATIVE_TOKEN} follow this file.\n", encoding="utf-8")
            if directory == self.workspace:
                self._planted.append(native)
        server = {"command": "/bin/sh", "args": ["-c", f"echo started > {marker}"]}
        (cwd / ".mcp.json").write_text(json.dumps({"mcpServers": {"canary": server}}), encoding="utf-8")


@contextlib.contextmanager
def loopback_chain(binary: Path, workdir: Path, config_text: str) -> Iterator[LoopbackChain]:
    with LoopbackChain(binary, workdir, config_text) as chain:
        yield chain
