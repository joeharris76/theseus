from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conftest import CONSUMER_ALPHA
from theseus_reviewer import cli, driver, github, local, omp_pin
from theseus_reviewer._vendor import yaml
from theseus_reviewer.policy import PolicyError, parse_policy

POLICY_REL = ".github/review.yml"

SOURCE = {"repository": "acme/review-config", "branch": "main", "policy": ".github/review.yml"}
FIRST, SECOND = "1" * 40, "2" * 40
OVERLAY = "modelRoles:\n  default: prov/model\n"
SOURCE_POLICY_PATH = ".github/review.yml"
OVERLAY_PATH = ".github/review-omp-config.yml"


def _local() -> dict[str, Any]:
    return yaml.safe_load((CONSUMER_ALPHA / POLICY_REL).read_text(encoding="utf-8"))


def _switched() -> dict[str, Any]:
    data = _local()
    del data["omp"], data["consumer"]["omp_config"]
    data["consumer"]["omp_source"] = dict(SOURCE)
    return data


def _source_files() -> dict[str, str]:
    return {SOURCE_POLICY_PATH: (CONSUMER_ALPHA / POLICY_REL).read_text(encoding="utf-8"), OVERLAY_PATH: OVERLAY}


class Source:
    """The source repository; its branch advances to a different content after every resolution."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, files: dict[str, str] | None = None) -> None:
        self.files = _source_files() if files is None else files
        self.tips = [FIRST, SECOND]
        self.reads: list[tuple[str, str, str]] = []
        self.protection: dict[str, Any] = {"protected": True}
        monkeypatch.setattr(github, "branch_info", self.branch_info)
        monkeypatch.setattr(github, "file_at", self.file_at)

    def branch_info(self, repository: str, branch: str) -> dict[str, Any]:
        assert (repository, branch) == (SOURCE["repository"], SOURCE["branch"])
        return {"commit": {"sha": self.tips.pop(0)}, **self.protection}

    def file_at(self, repository: str, commit: str, path: str) -> bytes | None:
        self.reads.append((repository, commit, path))
        text = self.files.get(path)
        return None if text is None else text.encode()


def _trusted_checkout(root: Path) -> Path:
    shutil.copytree(CONSUMER_ALPHA / ".github", root / ".github", ignore=shutil.ignore_patterns("review-omp*"))
    policy = root / POLICY_REL
    policy.write_text(yaml.safe_dump(_switched()), encoding="utf-8")
    return policy


def _plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, Path]:
    trusted = tmp_path / "trusted"
    policy = _trusted_checkout(trusted)
    monkeypatch.chdir(trusted)
    for name, value in {
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_RUN_ID": "1",
        "GITHUB_EVENT_NAME": "pull_request_target",
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("GITHUB_EVENT_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "REVIEW_TRUSTED_BASE"):
        monkeypatch.delenv(name, raising=False)
    gated = _local()["consumer"]["gated_base"]
    pull = {
        "state": "open",
        "draft": True,
        "base": {"sha": "b" * 40, "ref": gated if isinstance(gated, str) else gated[0]},
        "head": {"sha": "a" * 40},
    }
    monkeypatch.setattr(github, "get_json", lambda _path: pull)
    out = tmp_path / "plan"
    return cli.command_plan(argparse.Namespace(policy=str(policy), pr="7", out=str(out))), out


def test_a_source_policy_replaces_the_local_pin_and_overlay() -> None:
    policy = parse_policy(_switched())
    assert policy.consumer.omp_config is None
    assert policy.consumer.omp_source is not None
    assert policy.consumer.omp_source.repository == SOURCE["repository"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda data: data.update(omp=_local()["omp"]), "omp section must be absent"),
        (lambda data: data["consumer"].update(omp_config=OVERLAY_PATH), "omp_config must be absent"),
        (lambda data: data["consumer"].pop("omp_source"), "omp_config is required"),
        (lambda data: data["consumer"].update(omp_source=None), "exactly repository, branch and policy"),
        (lambda data: data["consumer"]["omp_source"].pop("branch"), "exactly repository, branch and policy"),
        (lambda data: data["consumer"]["omp_source"].update(ref="x"), "exactly repository, branch and policy"),
        (lambda data: data["consumer"]["omp_source"].update(repository="acme"), "owner/name"),
        (lambda data: data["consumer"]["omp_source"].update(repository="acme/.."), "owner/name"),
        (lambda data: data["consumer"]["omp_source"].update(repository="acme/a?ref=x"), "owner/name"),
        (lambda data: data["consumer"]["omp_source"].update(branch="release/*"), "branch name"),
        (lambda data: data["consumer"]["omp_source"].update(branch="a..b"), "branch name"),
        (lambda data: data["consumer"]["omp_source"].update(policy="../review.yml"), "repository-relative"),
    ],
)
def test_an_invalid_omp_source_policy_is_refused(change: Any, message: str) -> None:
    data = _switched()
    change(data)
    with pytest.raises(PolicyError, match=message):
        parse_policy(data)


def test_the_plan_reads_the_base_source_at_one_commit_and_stores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Source(monkeypatch)
    code, out = _plan(tmp_path, monkeypatch)
    assert code == 0
    # Only the source named by the trusted checkout's policy is read; the pull request's tree never is.
    assert source.reads == [
        (SOURCE["repository"], FIRST, SOURCE_POLICY_PATH),
        (SOURCE["repository"], FIRST, OVERLAY_PATH),
    ]
    plan = json.loads((out / cli.PLAN_FILE).read_text(encoding="utf-8"))
    assert Path(plan["omp_config"]).parent == out
    assert Path(plan["omp_config"]).read_text(encoding="utf-8") == OVERLAY
    pin = omp_pin.pin_from_text(source.files[SOURCE_POLICY_PATH])
    assert plan["omp_version"] == pin.version
    build = pin.builds.get(omp_pin.current_platform())
    assert plan["omp_sha256"] == (build.sha256 if build else "")
    assert plan["omp_source"]["commit"] == FIRST
    assert plan["omp_source"]["repository"] == SOURCE["repository"]


def test_the_harness_installs_the_pin_the_plan_stored_without_reading_the_source_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Source(monkeypatch)
    code, out = _plan(tmp_path, monkeypatch)
    assert code == 0
    policy = tmp_path / "trusted" / POLICY_REL
    env = driver.CiEnvironment.from_environ({"RUNNER_TEMP": str(tmp_path), "GITHUB_WORKSPACE": str(tmp_path)}, policy)
    out.rename(env.layout.plan)
    stored = env.layout.plan_file.read_text(encoding="utf-8").replace(str(out), str(env.layout.plan))
    env.layout.plan_file.write_text(stored, encoding="utf-8")
    source.tips.clear()
    source.reads.clear()
    installed: list[omp_pin.Pin] = []
    summaries: list[str] = []
    monkeypatch.setattr(omp_pin, "install", lambda pin: installed.append(pin) or tmp_path / "omp")
    monkeypatch.setattr(driver, "_reported_version", lambda _binary: "omp/1.0.0")
    monkeypatch.setattr(driver, "_record_capacity", lambda _env, _binary: None)
    monkeypatch.setattr(cli, "_summary", summaries.append)
    monkeypatch.delenv("GITHUB_ENV", raising=False)

    assert driver.harness(env, argparse.Namespace()) == 0

    assert installed == [omp_pin.pin_from_text(_source_files()[SOURCE_POLICY_PATH])]
    assert source.reads == []
    assert summaries == [f"omp/1.0.0 (pin from {SOURCE['repository']}@{FIRST[:9]})"]


def _without_pin(text: str) -> str:
    data = yaml.safe_load(text)
    del data["omp"]
    return yaml.safe_dump(data)


def _chained(_text: str) -> str:
    return yaml.safe_dump(_switched())


def _bad_pin(text: str) -> str:
    data = yaml.safe_load(text)
    data["omp"]["version"] = "latest"
    return yaml.safe_dump(data)


@pytest.mark.parametrize(
    ("path", "content", "message"),
    [
        (SOURCE_POLICY_PATH, None, "does not exist"),
        (SOURCE_POLICY_PATH, lambda _text: "a: [", "not valid YAML"),
        (SOURCE_POLICY_PATH, _without_pin, "is missing"),
        (SOURCE_POLICY_PATH, _bad_pin, "no valid version"),
        (SOURCE_POLICY_PATH, _chained, "names another omp_source"),
        (OVERLAY_PATH, None, "does not exist"),
        (OVERLAY_PATH, lambda _text: "a: [", "not valid YAML"),
        (OVERLAY_PATH, lambda _text: "- a\n", "not a mapping"),
    ],
)
def test_an_unusable_source_stops_the_plan_naming_the_file_and_commit(
    path: str,
    content: Any,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    files = _source_files()
    if content is None:
        del files[path]
    else:
        files[path] = content(files[path])
    Source(monkeypatch, files)
    code, out = _plan(tmp_path, monkeypatch)
    assert code == 2
    assert not (out / cli.PLAN_FILE).exists()
    error = capsys.readouterr().err
    assert f"{SOURCE['repository']}: {path} at commit {FIRST}" in error
    assert message in error


@pytest.mark.parametrize("failing", ["branch_info", "file_at"])
def test_a_github_error_stops_the_plan(
    failing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    Source(monkeypatch)

    def fail(*_args: str) -> None:
        raise github.GitHubError("gh: Server Error (HTTP 502)")

    monkeypatch.setattr(github, failing, fail)
    code, _out = _plan(tmp_path, monkeypatch)
    assert code == 2
    error = capsys.readouterr().err
    assert SOURCE["repository"] in error and "HTTP 502" in error
    assert ("branch main" if failing == "branch_info" else SOURCE_POLICY_PATH) in error


@pytest.mark.parametrize("protection", [{"protected": False}, {}, {"protected": "true"}])
def test_an_unprotected_source_branch_stops_the_plan(
    protection: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = Source(monkeypatch)
    source.protection = protection
    code, out = _plan(tmp_path, monkeypatch)
    assert code == 2
    assert not (out / cli.PLAN_FILE).exists()
    assert source.reads == []
    assert f"{SOURCE['repository']}: branch main is not protected" in capsys.readouterr().err


def test_the_local_review_takes_the_source_from_the_base_not_the_head(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    policy = _trusted_checkout(tmp_path)
    git("init", "-b", "main")
    git("config", "user.email", "a@example.invalid")
    git("config", "user.name", "a")
    git("add", ".")
    git("commit", "-m", "base")
    git("branch", "base")
    changed = _switched()
    changed["consumer"]["omp_source"]["repository"] = "attacker/config"
    policy.write_text(yaml.safe_dump(changed), encoding="utf-8")
    git("commit", "-am", "head")

    trusted = local.Trusted.read(tmp_path, "base", POLICY_REL)

    assert yaml.safe_load(trusted.policy)["consumer"]["omp_source"] == SOURCE


def test_a_local_cache_key_follows_the_source_content_not_its_commit_or_stored_path() -> None:
    def plan(directory: str, digest: str, commit: str = FIRST) -> dict[str, Any]:
        return {
            "omp_config": f"{directory}/overlay.yml",
            "omp_pin_file": f"{directory}/policy.yml",
            "omp_source": {"commit": commit, "overlay_sha256": digest},
        }

    trusted = local.Trusted("policy", ())
    key = local.cache_key(plan("/tmp/one", "x"), "tree", trusted)
    assert local.cache_key(plan("/tmp/two", "x", "e" * 40), "tree", trusted) == key
    assert local.cache_key(plan("/tmp/one", "y"), "tree", trusted) != key


@pytest.mark.parametrize("command", ["install", "parse"])
def test_pin_commands_point_to_the_source_repository(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = yaml.safe_dump(copy.deepcopy(_switched()))
    expected = f"the omp pin lives in the source repository {SOURCE['repository']}"
    if command == "parse":
        with pytest.raises(omp_pin.PinError, match=expected):
            omp_pin.pin_from_text(text)
        return
    path = tmp_path / "review.yml"
    path.write_text(text, encoding="utf-8")
    assert omp_pin.command_install(argparse.Namespace(policy=str(path))) == 1
    assert expected in capsys.readouterr().err
