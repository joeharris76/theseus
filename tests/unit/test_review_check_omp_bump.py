from __future__ import annotations

import hashlib
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conftest import CONSUMER_ALPHA, CONSUMER_BETA
from theseus_reviewer import gate, omp_candidate, omp_pin, status_text
from theseus_reviewer import review_check as check
from theseus_reviewer._vendor import yaml

ALPHA = gate.load_gate_config(".github/review.yml", CONSUMER_ALPHA)
BETA = gate.load_gate_config(".github/review.yml", CONSUMER_BETA)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

HEAD = "a" * 40
POLICY_PATH = ".github/review.yml"
POLICY = (
    "retry: 1\nconsumer:\n  omp_config: .github/review-omp-config.yml\nomp:\n  version: {version}\n  builds:\n    darwin-arm64:\n      url: https://b.example/mac\n"
    "      sha256: {mac}\n    linux-x64:\n      url: https://b.example/linux\n      sha256: {linux}\n"
)
OLD = POLICY.format(version="18.12.1", mac="a1" * 32, linux="b2" * 32)
NEW = POLICY.format(version="18.13.2", mac="c3" * 32, linux="d4" * 32)
NEW_DIGEST = omp_pin.pin_digest(omp_pin.pin_from_text(NEW))
OVERLAY = "models: {}\n"
OVERLAY_DIGEST = hashlib.sha256(OVERLAY.encode()).hexdigest()


def _evidence(
    version: str = "18.13.2", sha: str = "c3" * 32, pin: str = NEW_DIGEST, head: str = HEAD, **fields: Any
) -> dict[str, Any]:
    line = (
        f"Omp candidate check: contract=4 version={version} platform=darwin-arm64 sha256={sha} pin={pin} "
        f"overlay={OVERLAY_DIGEST} head={head} "
        "result=releasable"
    )
    return {
        "login": "joeharris76",
        "user_type": "User",
        "body": f"{line}\n",
        "node_id": "IC_1",
        "created_at": "2026-10-27T20:00:00Z",
        "updated_at": "2026-10-27T20:00:00Z",
        **fields,
    }


def _pull(changed: int = 1) -> dict[str, Any]:
    return {"changed_files": changed, "base": {"ref": "develop"}, "head": {"sha": HEAD, "repo": {"full_name": "o/r"}}}


def _base_is(monkeypatch: pytest.MonkeyPatch, ref: str) -> None:
    monkeypatch.setattr(check, "fetch_branch_tip", lambda _token, _repo, _branch: ref)
    monkeypatch.setattr(check, "fetch_merge_base", lambda _token, _repo, _base, _head: ref)


@pytest.fixture
def texts(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    served = {"develop": OLD, HEAD: NEW}
    _base_is(monkeypatch, "develop")
    monkeypatch.setattr(check, "fetch_review_edit", lambda _token, _node: (None, False))

    def fetch(_token, _repo, path, ref):
        if path == POLICY_PATH:
            return served[ref]
        assert path == ".github/review-omp-config.yml"
        assert ref in served
        return served.get(f"overlay:{ref}", OVERLAY)

    monkeypatch.setattr(check, "fetch_text", fetch)
    return served


def _refusals(
    comments: list[dict[str, Any]],
    files: list[str],
    pull: dict[str, Any] | None = None,
    listed: int | None = None,
    config: gate.GateConfig = ALPHA,
) -> list[str]:
    return check.fetch_bump_refusals(
        "t",
        "o/r",
        _pull(len(files)) if pull is None else pull,
        files,
        len(files) if listed is None else listed,
        comments,
        policy_path=POLICY_PATH,
        fixture_prefix=config.consumer.omp_fixture_prefix,
        attesters=config.binding.attesters,
    )


def _gate(
    comments: list[dict[str, Any]], files: list[str] | None = None, config: gate.GateConfig = ALPHA
) -> tuple[int, str]:
    files = [POLICY_PATH] if files is None else files
    refusals = _refusals(comments, files, config=config)
    return check.decide(HEAD, files, [], lambda _f: True, None, [], binding=config.binding, bump_refusals=refusals)


def test_a_pin_bump_with_no_owner_evidence_is_held(texts: dict[str, str]) -> None:
    status, message = _gate([])
    assert status == check.WAITING
    assert "omp pin bump refused" in message and "has no owner evidence" in message


@pytest.mark.parametrize(
    "comment",
    [
        _evidence(pin="9" * 64),
        _evidence(body=_evidence()["body"].replace(OVERLAY_DIGEST, "0" * 64)),
        _evidence(updated_at=None),
        _evidence(created_at=None, updated_at=None),
        _evidence(created_at="invalid", updated_at="invalid"),
        _evidence(body=_evidence()["body"].replace("contract=4 ", "")),
        _evidence(body=_evidence()["body"].replace("contract=4", "contract=1")),
        _evidence(body=_evidence()["body"].replace("contract=4", "contract=2")),
        _evidence(body=_evidence()["body"].replace("contract=4", "contract=3")),
        _evidence(version="18.13.1"),
        _evidence(head="b" * 40),
        _evidence(sha="e9" * 32),
        _evidence(updated_at="2026-10-27T21:00:00Z"),
        _evidence(login="someone-else"),
        _evidence(user_type="Bot"),
        _evidence(body="> " + _evidence()["body"]),
        _evidence(body="```\n" + _evidence()["body"] + "```\n"),
        _evidence(body="Not approved.\n" + _evidence()["body"]),
        _evidence(body=_evidence()["body"] + "and some prose"),
        _evidence(node_id=None),
    ],
)
def test_evidence_that_is_wrong_edited_or_not_the_owners_does_not_release_the_bump(
    texts: dict[str, str], comment: dict[str, Any]
) -> None:
    status, message = _gate([comment])
    assert status == check.WAITING and "has no owner evidence" in message


def test_evidence_with_surrounding_whitespace_or_crlf_still_counts(texts: dict[str, str]) -> None:
    status, _ = _gate([_evidence(body="\r\n  " + _evidence()["body"].strip() + "  \r\n")])
    assert status == check.OUTSTANDING


def test_a_comment_edited_within_its_creation_second_does_not_release_the_bump(
    texts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for state in (("2026-10-27T20:00:00Z", False), (None, True)):
        monkeypatch.setattr(check, "fetch_review_edit", lambda _token, _node, state=state: state)
        status, message = _gate([_evidence()])
        assert status == check.WAITING and "has no owner evidence" in message


def test_a_failed_edit_lookup_fails_closed_and_only_matching_comments_are_looked_up(
    texts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_up: list[str] = []

    def broken(_token: str, node_id: str) -> tuple[str | None, bool]:
        looked_up.append(node_id)
        raise check.CheckError("HTTP 502")

    monkeypatch.setattr(check, "fetch_review_edit", broken)
    other = _evidence(version="18.13.1", node_id="IC_other")
    status, message = _gate([other, _evidence(login="someone-else", node_id="IC_x"), _evidence()])
    assert status == check.WAITING and "has no owner evidence" in message
    assert looked_up == ["IC_1"]


def test_the_overlay_path_comes_from_the_base_policy_not_the_head_or_the_checkout(
    texts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = "other/overlay.yml"
    texts[HEAD] = NEW.replace(".github/review-omp-config.yml", moved)
    read: list[str] = []
    original = check.fetch_text

    def fetch(token, repo, path, ref):
        if path != POLICY_PATH:
            read.append(path)
            if path == moved:
                raise AssertionError("the head's path must not be read")
        return original(token, repo, path, ref)

    monkeypatch.setattr(check, "fetch_text", fetch)
    assert "changes other" in " ".join(_refusals([_evidence()], [POLICY_PATH]))
    assert set(read) <= {".github/review-omp-config.yml"}


def test_a_base_policy_without_a_valid_overlay_path_refuses_the_bump(texts: dict[str, str]) -> None:
    for bad in ("consumer:\n  omp_config: ../x.yml\n", "consumer: {}\n", ""):
        texts["develop"] = OLD.replace("consumer:\n  omp_config: .github/review-omp-config.yml\n", bad)
        assert "names no valid consumer omp_config" in " ".join(_refusals([_evidence()], [POLICY_PATH]))


def test_matching_unedited_owner_evidence_releases_the_bump(texts: dict[str, str]) -> None:
    status, message = _gate([_evidence()])
    assert status == check.OUTSTANDING
    assert message == status_text.gate_waiting(HEAD)


def test_a_bump_that_changes_other_files_is_held_even_with_evidence(texts: dict[str, str]) -> None:
    files = [POLICY_PATH, "benchbox/core/x.py"]
    status, message = _gate([_evidence()], files)
    assert status == check.WAITING and message.startswith("Blocked · omp pin bump refused")
    assert "also changes benchbox/core/x.py" in message


def test_a_pull_request_that_leaves_the_pin_alone_is_not_held(texts: dict[str, str]) -> None:
    texts[HEAD] = OLD.replace("retry: 1", "retry: 2")
    assert _refusals([], [POLICY_PATH], _pull()) == []


def test_a_pull_request_without_the_policy_file_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object) -> str:
        raise AssertionError("no read expected")

    monkeypatch.setattr(check, "fetch_text", boom)
    assert _refusals([], ["README.md"], _pull()) == []


def test_a_truncated_file_list_still_checks_the_pin(texts: dict[str, str]) -> None:
    reasons = " ".join(_refusals([], ["README.md"], _pull(5000), 3000))
    assert "has no owner evidence" in reasons and "file list is incomplete" in reasons


def test_a_truncated_file_list_holds_the_bump_even_with_matching_owner_evidence(texts: dict[str, str]) -> None:
    reasons = _refusals([_evidence()], [POLICY_PATH], _pull(5000), 3000)
    assert len(reasons) == 1 and "file list is incomplete" in reasons[0]


def test_evidence_for_an_earlier_head_does_not_survive_a_later_push(texts: dict[str, str]) -> None:
    later = "f" * 40
    pull = {**_pull(), "head": {"sha": later, "repo": {"full_name": "o/r"}}}
    texts[later] = NEW
    reasons = _refusals([_evidence()], [POLICY_PATH], pull)
    assert len(reasons) == 1 and "has no owner evidence" in reasons[0] and later[:9] in reasons[0]


def test_a_base_overlay_change_invalidates_old_head_evidence(texts: dict[str, str]) -> None:
    texts["overlay:develop"] = "models: {new: true}"
    reasons = _refusals([_evidence()], [POLICY_PATH])
    assert "rebase and requalify" in " ".join(reasons)


def test_an_unreadable_policy_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(*_args: object) -> str:
        raise check.CheckError("HTTP 500")

    _base_is(monkeypatch, "develop")
    monkeypatch.setattr(check, "fetch_text", unreadable)
    with pytest.raises(check.CheckError):
        _refusals([], [POLICY_PATH], _pull())


def test_the_owner_evidence_attesters_come_from_the_binding(texts: dict[str, str]) -> None:
    owner = _evidence()
    beta_owner = _evidence(login="beta-owner")
    assert "has no owner evidence" not in " ".join(_refusals([owner], [POLICY_PATH]))
    assert "has no owner evidence" in " ".join(_refusals([beta_owner], [POLICY_PATH]))
    assert "has no owner evidence" in " ".join(_refusals([owner], [POLICY_PATH], config=BETA))
    for attester in ("beta-owner", "beta-deputy"):
        evidence = _evidence(login=attester)
        assert "has no owner evidence" not in " ".join(_refusals([evidence], [POLICY_PATH], config=BETA))
    status, message = _gate([_evidence(login="beta-deputy")], config=BETA)
    assert status == check.OUTSTANDING and "omp pin bump refused" not in message


def test_captured_fixtures_under_the_consumer_prefix_ride_along_with_a_bump(texts: dict[str, str]) -> None:
    prefix = ALPHA.consumer.omp_fixture_prefix
    assert prefix
    fixture = f"{prefix}capture.jsonl"
    assert _refusals([_evidence()], [POLICY_PATH, fixture]) == []
    assert "also changes" in " ".join(_refusals([_evidence()], [POLICY_PATH, f"{prefix}capture.txt"]))
    assert "also changes" in " ".join(_refusals([_evidence()], [POLICY_PATH, fixture], config=BETA))
    beta_fixture = f"{BETA.consumer.omp_fixture_prefix}capture.jsonl"
    assert _refusals([_evidence(login="beta-owner")], [POLICY_PATH, beta_fixture], config=BETA) == []


SOURCE_REPO = "acme/review-config"


def _sourced(repository: str = SOURCE_REPO) -> str:
    return f"retry: 1\nconsumer:\n  omp_source:\n    repository: {repository}\n    branch: main\n    policy: .github/review.yml\n"


STALE, FORK, TIP = "d" * 40, "e" * 40, "f" * 40
BEHIND = "the base branch changed the omp pin or omp_source since this branch left it; update the branch"
OVERLAY_PATH = ".github/review-omp-config.yml"


@pytest.fixture
def moved(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """A base branch at TIP, ahead of both the merge base FORK and the pull request's recorded base STALE."""
    files = {(ref, POLICY_PATH): OLD for ref in (STALE, FORK, TIP)} | {(HEAD, POLICY_PATH): NEW}
    files |= {(ref, OVERLAY_PATH): OVERLAY for ref in (STALE, FORK, TIP, HEAD)}

    def fetch(_token, _repo, path, ref):
        if (ref, path) not in files:
            raise check.CheckError(f"GitHub returned HTTP 404 for {path}@{ref}")
        return files[(ref, path)]

    def request(_token, url):
        return {"merge_base_commit": {"sha": FORK}} if "/compare/" in url else {"commit": {"sha": TIP}}

    monkeypatch.setattr(check, "fetch_text", fetch)
    monkeypatch.setattr(check, "_request", request)
    monkeypatch.setattr(check, "fetch_review_edit", lambda _token, _node: (None, False))
    return files


def _stale_refusals(comments: list[dict[str, Any]] | None = None) -> list[str]:
    pull = _pull()
    pull["base"]["sha"] = STALE
    return _refusals([_evidence()] if comments is None else comments, [POLICY_PATH], pull)


def test_an_overlay_the_base_moved_past_the_recorded_base_refuses_the_bump(moved: dict[tuple[str, str], str]) -> None:
    moved[(TIP, OVERLAY_PATH)] = "models: {later: {}}\n"
    refused = _stale_refusals()
    assert len(refused) == 1 and "overlay differs from base" in refused[0]


def test_unrelated_base_changes_do_not_refuse_the_bump(moved: dict[tuple[str, str], str]) -> None:
    moved[(TIP, POLICY_PATH)] = OLD.replace("retry: 1", "retry: 9")
    moved[(STALE, POLICY_PATH)] = OLD.replace("retry: 1", "retry: 0")
    assert _stale_refusals() == []


def test_a_change_only_the_base_made_is_not_the_pull_requests(moved: dict[tuple[str, str], str]) -> None:
    moved[(TIP, POLICY_PATH)] = OLD.replace("retry: 1", "retry: 9")
    moved[(HEAD, POLICY_PATH)] = OLD.replace(OVERLAY_PATH, "other/overlay.yml")
    assert _stale_refusals([]) == []


def test_a_pin_the_base_moved_since_the_branch_point_refuses_the_bump(moved: dict[tuple[str, str], str]) -> None:
    moved[(TIP, POLICY_PATH)] = OLD.replace("b2" * 32, "e5" * 32)
    assert _stale_refusals() == [BEHIND]


@pytest.mark.parametrize("head", [OLD, NEW], ids=["older-merge-base", "squash-merged-parent"])
def test_a_branch_behind_a_pin_change_must_be_updated_whatever_its_head_holds(
    moved: dict[tuple[str, str], str], head: str
) -> None:
    moved[(TIP, POLICY_PATH)] = NEW
    moved[(HEAD, POLICY_PATH)] = head
    assert _stale_refusals() == [BEHIND]


def _merged(directory: Path, base: str, ancestor: str, head: str) -> str:
    paths = [directory / name for name in ("base", "ancestor", "head")]
    for path, text in zip(paths, (base, ancestor, head), strict=True):
        path.write_text(text, encoding="utf-8")
    merge = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True, encoding="utf-8", check=True)
    return merge.stdout


TAIL = "evidence:\n  required: true\n  note: a\n  other: b\n"


@pytest.mark.parametrize(
    ("ancestor", "base", "repeated", "key"),
    [
        (OLD, NEW, OLD[OLD.index("omp:\n") :], "omp"),
        (_sourced(), _sourced("acme/other"), _sourced()[_sourced().index("consumer:\n") :], "consumer"),
    ],
    ids=["pin", "omp_source"],
)
def test_a_repeated_block_that_would_merge_back_a_replaced_setting_is_refused(
    moved: dict[tuple[str, str], str], tmp_path: Path, ancestor: str, base: str, repeated: str, key: str
) -> None:
    ancestor, base = ancestor + TAIL, base + TAIL
    head = ancestor + repeated
    assert yaml.safe_load(_merged(tmp_path, base, ancestor, head))[key] == yaml.safe_load(ancestor)[key]
    moved[(FORK, POLICY_PATH)], moved[(TIP, POLICY_PATH)], moved[(HEAD, POLICY_PATH)] = ancestor, base, head
    assert _stale_refusals([]) == [BEHIND]


@pytest.mark.parametrize("unreadable", [(TIP, POLICY_PATH), (TIP, OVERLAY_PATH), (FORK, POLICY_PATH)])
def test_unreadable_base_settings_refuse_the_bump(
    moved: dict[tuple[str, str], str], unreadable: tuple[str, str]
) -> None:
    del moved[unreadable]
    with pytest.raises(check.CheckError, match="HTTP 404"):
        _stale_refusals()


@pytest.mark.parametrize(("endpoint", "message"), [("/compare/", "no merge base"), ("/branches/", "no readable tip")])
def test_a_missing_merge_base_or_base_tip_refuses_the_bump(
    moved: dict[tuple[str, str], str], monkeypatch: pytest.MonkeyPatch, endpoint: str, message: str
) -> None:
    answer = check._request
    monkeypatch.setattr(check, "_request", lambda token, url: {} if endpoint in url else answer(token, url))
    with pytest.raises(check.CheckError, match=message):
        _stale_refusals()


def test_the_refusal_names_a_command_the_checker_accepts(moved: dict[tuple[str, str], str]) -> None:
    command = shlex.split(_stale_refusals([])[0].split("`")[1])
    assert command[:2] == ["theseus", "omp-candidate-check"]
    args = omp_candidate._parser().parse_args(command[2:])
    assert (args.version, args.pin, args.omp_config, args.fixtures) == (
        "18.13.2",
        POLICY_PATH,
        OVERLAY_PATH,
        ALPHA.consumer.omp_fixture_prefix,
    )


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str, str], str]:
    """Files by (repository, ref, path); every source branch points at one commit."""
    tip = "c" * 40
    files = {
        ("o/r", "develop", POLICY_PATH): OLD,
        ("o/r", "develop", ".github/review-omp-config.yml"): OVERLAY,
        ("o/r", HEAD, POLICY_PATH): _sourced(),
        (SOURCE_REPO, tip, ".github/review.yml"): OLD,
        (SOURCE_REPO, tip, ".github/review-omp-config.yml"): OVERLAY,
        ("acme/other", tip, ".github/review.yml"): OLD,
        ("acme/other", tip, ".github/review-omp-config.yml"): OVERLAY,
    }

    def fetch(_token, repo, path, ref):
        if (repo, ref, path) not in files:
            raise check.CheckError(f"GitHub returned HTTP 404 for {repo}/{path}")
        return files[(repo, ref, path)]

    _base_is(monkeypatch, "develop")
    monkeypatch.setattr(check, "fetch_text", fetch)
    monkeypatch.setattr(check, "_request", lambda _token, _url: {"commit": {"sha": tip}, "protected": True})
    monkeypatch.setattr(check, "fetch_review_edit", lambda _token, _node: (None, False))
    return files


def _line(
    repository: str = SOURCE_REPO, branch: str = "main", path: str = ".github/review.yml", head: str = HEAD
) -> str:
    return f"Omp candidate check: source={repository} branch={branch} policy={path} head={head} result=approved"


def _approval(body: str | None = None, **fields: Any) -> dict[str, Any]:
    return _evidence(body=f"{_line()}\n" if body is None else body, **fields)


def test_a_source_is_compared_with_the_live_base_branch_not_the_recorded_base(
    sources: dict[tuple[str, str, str], str],
) -> None:
    recorded = "e" * 40
    overlay = ".github/review-omp-config.yml"
    sources[("o/r", recorded, POLICY_PATH)] = OLD
    sources[("o/r", recorded, overlay)] = OVERLAY
    pull = _pull()
    pull["base"]["sha"] = recorded
    assert _refusals([_approval()], [POLICY_PATH], pull) == []
    sources[("o/r", "develop", overlay)] = "models: {later: {}}\n"
    refused = _refusals([_approval()], [POLICY_PATH], pull)
    assert len(refused) == 1 and "the reviewer overlay in effect differ" in refused[0]


def test_a_branch_behind_an_adopted_source_must_be_updated(
    sources: dict[tuple[str, str, str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = "e" * 40
    sources[("o/r", recorded, POLICY_PATH)] = OLD
    sources[("o/r", "develop", POLICY_PATH)] = _sourced()
    pull = _pull()
    pull["base"]["sha"] = recorded
    monkeypatch.setattr(check, "fetch_merge_base", lambda _token, _repo, _base, _head: recorded)
    assert _refusals([], [POLICY_PATH], pull) == [BEHIND]


def test_adopting_an_identical_source_needs_the_owners_approval(sources: dict[tuple[str, str, str], str]) -> None:
    files = [POLICY_PATH, ".github/review-omp-config.yml"]
    assert _refusals([_approval()], files) == []
    refused = _refusals([], files)
    assert len(refused) == 1 and refused[0].endswith(_line())


@pytest.mark.parametrize(
    "comment",
    [
        _approval(updated_at="2026-10-27T21:00:00Z"),
        _approval(login="someone-else"),
        _approval(user_type="Bot"),
        _approval(_line(head="b" * 40)),
        _approval(_line(repository="acme/other")),
        _approval(_line(branch="next")),
        _approval(_line(path=".github/other.yml")),
        _approval(f"Approved.\n{_line()}"),
        _evidence(),
    ],
)
def test_only_the_exact_unedited_approval_of_an_owner_adopts_a_source(
    sources: dict[tuple[str, str, str], str], comment: dict[str, Any]
) -> None:
    refused = _refusals([comment], [POLICY_PATH])
    assert len(refused) == 1 and "without the owner's approval" in refused[0]


def test_an_approval_edited_in_place_is_refused(
    sources: dict[tuple[str, str, str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check, "fetch_review_edit", lambda _token, _node: ("2026-10-27T21:00:00Z", False))
    assert "without the owner's approval" in " ".join(_refusals([_approval()], [POLICY_PATH]))


def test_a_source_approval_is_no_pin_bump_evidence(texts: dict[str, str]) -> None:
    assert "no owner evidence" in " ".join(_refusals([_approval()], [POLICY_PATH]))


def test_leaving_an_identical_source_needs_no_owner_evidence(sources: dict[tuple[str, str, str], str]) -> None:
    sources[("o/r", "develop", POLICY_PATH)] = _sourced()
    sources[("o/r", HEAD, POLICY_PATH)] = OLD
    sources[("o/r", HEAD, ".github/review-omp-config.yml")] = OVERLAY
    assert _refusals([], [POLICY_PATH]) == []


def test_moving_to_an_identical_source_needs_approval_of_the_new_one(
    sources: dict[tuple[str, str, str], str],
) -> None:
    sources[("o/r", "develop", POLICY_PATH)] = _sourced()
    sources[("o/r", HEAD, POLICY_PATH)] = _sourced("acme/other")
    assert "without the owner's approval" in " ".join(_refusals([_approval()], [POLICY_PATH]))
    assert _refusals([_approval(_line("acme/other"))], [POLICY_PATH]) == []


@pytest.mark.parametrize("direction", ["adopt", "leave", "move"])
@pytest.mark.parametrize("differs", ["pin", "overlay"])
def test_a_source_change_that_changes_what_is_in_effect_is_refused_even_with_approval(
    sources: dict[tuple[str, str, str], str], direction: str, differs: str
) -> None:
    tip = "c" * 40
    changed_repo = "acme/other" if direction == "move" else SOURCE_REPO
    if direction != "adopt":
        sources[("o/r", "develop", POLICY_PATH)] = _sourced()
    if direction == "leave":
        sources[("o/r", HEAD, POLICY_PATH)] = NEW if differs == "pin" else OLD
        sources[("o/r", HEAD, ".github/review-omp-config.yml")] = OVERLAY if differs == "pin" else "models: {a: 1}\n"
    else:
        sources[("o/r", HEAD, POLICY_PATH)] = _sourced(changed_repo)
        if differs == "pin":
            sources[(changed_repo, tip, ".github/review.yml")] = NEW
        else:
            sources[(changed_repo, tip, ".github/review-omp-config.yml")] = "models: {a: 1}\n"
    refusals = _refusals([_evidence(), _approval(_line(changed_repo))], [POLICY_PATH])
    assert len(refusals) == 1
    name = "omp pin" if differs == "pin" else "reviewer overlay"
    assert f"the {name} in effect differ" in refusals[0]


@pytest.mark.parametrize(
    ("head", "missing", "message"),
    [
        (_sourced(), (SOURCE_REPO, "c" * 40, ".github/review.yml"), "cannot be read"),
        (_sourced() + OLD[OLD.index("omp:\n") :], None, "together with a local omp section"),
        (_sourced("not-a-repository"), None, "owner/name"),
    ],
)
def test_a_source_that_cannot_be_compared_is_refused(
    sources: dict[tuple[str, str, str], str], head: str, missing: tuple[str, str, str] | None, message: str
) -> None:
    sources[("o/r", HEAD, POLICY_PATH)] = head
    if missing:
        del sources[missing]
    refusals = _refusals([_evidence()], [POLICY_PATH])
    assert len(refusals) == 1 and message in refusals[0]


@pytest.mark.parametrize("protection", [{"protected": False}, {}])
def test_an_unprotected_source_branch_is_refused(
    sources: dict[tuple[str, str, str], str], monkeypatch: pytest.MonkeyPatch, protection: dict[str, Any]
) -> None:
    monkeypatch.setattr(check, "_request", lambda _token, _url: {"commit": {"sha": "c" * 40}, **protection})
    refused = _refusals([_approval()], [POLICY_PATH])
    assert len(refused) == 1 and f"{SOURCE_REPO}: branch main is not protected" in refused[0]


def test_a_change_that_leaves_the_source_alone_is_not_compared(sources: dict[tuple[str, str, str], str]) -> None:
    sources[("o/r", "develop", POLICY_PATH)] = _sourced()
    sources[("o/r", HEAD, POLICY_PATH)] = _sourced().replace("retry: 1", "retry: 2")
    del sources[(SOURCE_REPO, "c" * 40, ".github/review.yml")]
    assert _refusals([], [POLICY_PATH]) == []
