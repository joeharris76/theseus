# Releasing

## Rules

- A release is cut when a consumer needs a change, not after every merge to `main`.
- The version bump may ride in the last reviewed feature pull request before the release; a separate release pull request is not required.
- Theseus's own lock (`.github/theseus-lock.json`) is updated when Theseus needs the new behaviour for its own reviews, not after every release.
- A release commit must reach `main` through a pull request whose head has a `review-gate` success from the Theseus review App; a consumer's lock update refuses a commit without that evidence (direct pushes, or a pull request merged without a gate success), and a consumer's policy must name that App in `promotion.gate_login`.
- A consumer's lock update is an ordinary small pull request reviewed under that consumer's gate; its review reads the lock diff only and never shows Theseus source to the reviewer, and the mechanical lock checks (source, delta and wheel hashes, hosts, dependency pins, workflow pins, bootstrap approval, matcher hash) run without a model.
- A release tag points at a head of `main` that has been merged under the rule in [CONTRIBUTING.md](CONTRIBUTING.md); never at an unreviewed or PR-only commit.
- Release assets are the wheel and sdist built from that exact commit. Their SHA-256 hashes are published with the release and recorded in the consumer lock; hashing a release label alone is not verification.
- The consumer lock needs two distinct https URLs for the identical wheel bytes (the installer refuses a lock with fewer): the primary release asset and a retained copy published under a second asset name. A wrong hash from either refuses; a blocked primary falls back only to the retained copy.
- Release builds run without App, tailnet or gateway credentials. Any publisher credential is available only to a publish step on the tagged `main` commit, never to fork PRs or candidate builds.
- The first live Theseus gate depends on an owner-reviewed bootstrap source and committed lock, not on the release whose publication it protects.

## Rollout check before a repository adopts a release

Before each repository takes a release that stops reading Theseus source in lock-change reviews, the person adopting it:

1. Lists that repository's open pull requests, including any that changed or reverted `.github/theseus-lock.json`, and reads each one's review records.
2. For every open lock-change pull request whose record history has a finding on a `.review-promotion/` path, either merges it under the current pin, closes it, or has the owner WITHDRAW the finding. Only an owner adjudication WITHDRAW settles such a finding after adoption: a finding the pinned reviewer marked fixed, or one the owner ruled MAINTAIN and the author then fixed, still holds the pull request and the owner cannot clear it. No new adjudication code or override exists for this.
3. Only then updates the lock. From then on, every review round of a pull request holds (no first review, follow-up, forced, restart or local review runs) while any record of that pull request, in any cycle, lists an open finding on a `.review-promotion/` path that no owner adjudication WITHDRAW has settled (a record's `adjudicated` entry with the same cycle and id). A DO NOT SHIP round, a base change or a new cycle does not drop it. The hold names the finding ids. Only an owner adjudication WITHDRAW settles one, and it settles any finding that is open on the latest review record, whose decision is SHIP WITH FIXES, on that record's head, escalated or not (the hold posts no record). If the finding is not open there, or after a new push, the way out is closing the pull request and opening a new one (restoring that head also works for a finding that is open on it). A finding that an earlier blind round marked fixed and dropped still counts, so close such pull requests before adopting.

## Before upgrading a consumer that has used validated additions

The consumer owner must prevent merges on old metadata-only approvals **before** changing the pin. Installing a release does not revoke a green `review-gate` already posted to GitHub. A scheduled sweep, a rerun, and a requirement to be up to date all leave a window.

1. Establish a protected drain or an enforceable owner freeze. Block affected PRs from merging, including by auto-merge, automation, queue and bypass actors. Keep the block in force during the inventory and pin update. If the owner cannot isolate affected PRs, freeze all merges except the normally reviewed pin PR. An announcement or a snapshot of today's open PRs is not a freeze.
2. Inspect all open PRs on every gated base, including queued PRs and other PRs sharing their heads. Identify legacy validated-additions clearances from the App's review records; treat missing or ambiguous history as affected. Cancel pending merges and close affected PRs under the drain, preventing reopen or reuse of those heads; alternatively keep them individually merge-blocked. Verify from the hosting service that an already-green affected head cannot merge **without waiting for a recheck**. If that cannot be shown, do not upgrade.
3. Merge the pin under normal protection, keeping merges blocked. Drain the **writers**, not just the approvals: inventory queued, waiting and running jobs that can still post a verdict or gate under the old pin, including downstream bridges, dispatches and reruns. Cancel or finish them and verify terminal status. Prevent old revisions from starting or being rerun with status-writing credentials after the drain. If the hosting service cannot enforce that cutoff, keep merges blocked; a quiet run list is not proof.
4. After the last old writer has lost the ability to post, inventory every open or queued head again, including those without a green during the first inventory. Leave closed heads drained; use a new head for replacement work. For any retained affected head require a fresh full review of the current comparison under the new pin and its matching App gate, or keep it blocked. Never release the freeze on the strength of the old green.

The drain must also cover **future reuse of historical heads**. A green belongs to a commit, not to a PR: it survives closure, branch deletion, reopening, and a different PR using that SHA. Before thaw, enforce a persistent block on every head that could carry a legacy green, including heads of PRs closed or merged before the inventory and superseded heads of open PRs. Verify that reopening a closed PR or opening a new one at such a SHA cannot merge before rechecking. If historical coverage cannot be proven complete, require a fresh, independently enforced status context from a writer the old pin could never use. It must start missing even on old green heads and require a full review of the current comparison before clearing. Otherwise do not adopt this release. Neither this release nor a one-time close/reopen sweep installs that protection.

For an owner withdrawal of a retired-source finding, a recorded immutable merge base can identify the reviewed comparison even when its fingerprint was unreadable. A legacy record without that proof can record the withdrawal on its original head and target, **not a clearance**: a subsequent full review must judge the current comparison. Other open findings remain blocking.

This is an adoption prerequisite, not a claim that any consumer is frozen or upgraded. The release does not activate scoped approval.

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
