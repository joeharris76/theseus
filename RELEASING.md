# Releasing

## Rules

- A release is cut when a consumer needs a change, not after every merge to `main`.
- The version bump may ride in the last reviewed feature pull request before the release; a separate release pull request is not required.
- Theseus's own lock (`.github/theseus-lock.json`) is updated when Theseus needs the new behaviour for its own reviews, not after every release.
- A consumer's lock update is an ordinary small pull request reviewed under that consumer's gate; its review reads the lock diff only and never shows Theseus source to the reviewer, and the mechanical lock checks (source, delta and wheel hashes, hosts, dependency pins, workflow pins, bootstrap approval, matcher hash) run without a model.
- A release tag points at a head of `main` that has been merged under the rule in [CONTRIBUTING.md](CONTRIBUTING.md); never at an unreviewed or PR-only commit.
- Release assets are the wheel and sdist built from that exact commit. Their SHA-256 hashes are published with the release and recorded in the consumer lock; hashing a release label alone is not verification.
- The consumer lock needs two distinct https URLs for the identical wheel bytes (the installer refuses a lock with fewer): the primary release asset and a retained copy published under a second asset name. A wrong hash from either refuses; a blocked primary falls back only to the retained copy.
- Release builds run without App, tailnet or gateway credentials. Any publisher credential is available only to a publish step on the tagged `main` commit, never to fork PRs or candidate builds.
- The first live Theseus gate depends on an owner-reviewed bootstrap source and committed lock, not on the release whose publication it protects.

## Rollout check before a repository adopts a release

Before each repository takes a release that stops reading Theseus source in lock-change reviews, the person adopting it:

1. Lists that repository's open pull requests, including any that changed or reverted `.github/theseus-lock.json`, and reads each one's review records.
2. Resolves every open finding on those pull requests that points at Theseus source (a `.review-promotion/` path) with the reviewer version currently pinned in that repository's lock, using the existing owner commands. No new adjudication code or override exists for this.
3. Only then updates the lock. A finding on a `.review-promotion/` path that is still open is carried as a prior defect on every follow-up round, and the judge counts a `fixed` or `withdrawn` status the reviewer gives it as `not_fixed`, because the reviewer can no longer read that file; the dispute disposition posted and recorded says `maintained`, with that reason. A dispute alone cannot close it. A round that restarts the cycle (for example after a base change) would drop it, so the plan holds instead while the latest record has such a finding open. Only an owner adjudication closes it.

## Procedure

1. Confirm `main` CI is green at the intended head and every diff since the previous tag merged under the rule in [CONTRIBUTING.md](CONTRIBUTING.md).
2. Confirm `version` in `pyproject.toml` equals the tag (`0.1.0` for `v0.1.0`); change it only through a reviewed PR, which may be the last feature pull request. Record the frozen source hash of the release in [PROVENANCE.md](PROVENANCE.md): the sha256 over the sorted lines `<path>\t<sha256 of file bytes>\n` for every tracked file under `src/theseus_reviewer/` at the tag.
3. From a clean checkout of the merge commit: `uv sync --locked && uv run -- pytest && uv build`.
4. Compute hashes: `cd dist && shasum -a 256 *`. The wheel is deterministic, so rebuilding the same source reproduces its hash.
5. Create an annotated tag `v<version>` on the merge commit (signed when a key is configured) and publish a GitHub Release attaching the wheel, the sdist and the hash list. Attach the wheel a second time under a different asset name (for example `theseus_reviewer-<version>-py3-none-any.retained.whl`) as the retained copy; the file bytes must be identical.
6. Verify by downloading both wheel URLs and re-checking that each hashes to the recorded value before updating any consumer lock.
7. Record in the consumer lock (`.github/theseus-lock.json`) the wheel sha256 and both URLs, `source_commit` and `workflow_sha` (both the tagged merge commit), and the source and delta hashes, through that consumer's ordinary lock-update pull request.

## Owner actions on GitHub

These settings are recorded intent. They are applied only by the owner; nothing in this repository applies or proves them. See [docs/repository-settings.md](docs/repository-settings.md).
