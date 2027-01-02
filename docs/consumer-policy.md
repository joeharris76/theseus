# Consumer policy

The `theseus-reviewer` wheel carries no consumer identity. Everything that names an account, branch or path comes from a policy file the consumer controls and Theseus reads from a trusted checkout (the gated base, never the pull request). Missing configuration fails with a message naming the missing key; nothing falls back to a default.

When omp switches models, `resolved.target` records the selected route and `resolved.answered_by` records the provider and model from the final assistant response. The report does not infer reasoning effort from the initial route. An omp verdict counts only if the final response identifies a configured candidate, even when the gateway did not select a route. An unexpected model is recorded in `resolved.answered_by_unplanned`. A missing identity discards the verdict rather than crediting the selected route.

## Policy file

The policy is the existing reviewer policy (`version: 2`, reviewers, buckets, classifier, retry, omp pin, evidence) plus these keys.

```yaml
bot_login: acme-review        # GitHub App slug that posts verdicts; required, top level
consumer:
  gated_base: main            # branch, or list of branches and prefix patterns, the gate and review apply to
  attesters:                  # logins allowed to stand in, adjudicate, reset a backoff, attest an omp bump
    - acme-owner
  soundness_manifest: .github/soundness-paths.txt
  omp_config: .github/review-omp-config.yml
  inert_manifest: .github/inert-paths.txt            # optional
  omp_fixture_prefix: tests/fixtures/omp_candidate   # optional
  review_guidance: .github/review-guidance.md        # optional; see Reviewer guidance
  decision_records:                                  # optional; see Owner decision records
    - docs/agent/acceptance-bar.md
  verify_invisible_claims: true                      # optional; see Owner decision records
classifier:
  unavailable_bucket: large   # optional; size bucket used when the classifier cannot answer
  fallback: decisions         # optional; needs unavailable_bucket; OpenAI Decisions answers when TypeSafe cannot
  fallback_min_bucket: medium # optional; needs fallback; floor for Decisions answers only
  size_floor:                 # optional; applies to every classifier backend
    min_lines: 1500           # changed lines outside data_paths and exclude that force at least `large`
    exclude: []               # extra globs not counted, beyond data_paths (lockfiles, generated files)
promotion:                    # optional; when present, repository is required
  repository: acme/theseus
  gate_login: acme-theseus-review     # the review App of the Theseus repository; without it every lock change holds
  verify_first_parent_range: false   # require a gated merge for every new first-parent commit
  bootstrap_reviewers: [acme-owner]   # optional; omit every bootstrap_* key when no first-promotion bootstrap is configured
  bootstrap_baseline_commit: <40-hex> # optional
  bootstrap_path_map: {}              # optional
  dependencies: {}
```

Enable `promotion.verify_first_parent_range` on the base branch after its locked reviewer supports the setting. Keep any previous range check until that policy has landed. Each first-parent commit back to (but excluding) the old lock must match exactly one default-branch PR merge with the same tree as its reviewed head. The named App's last gate status at merge must be successful. Only the release tip additionally requires a reviewer verdict. Missing history, ambiguous merges or unavailable evidence hold the promotion. The initial bootstrap has no prior range.

## Shared omp source

Several repositories can read the reviewer overlay and the omp pin from one public repository, so that a model or omp change takes one pull request there:

```yaml
consumer:
  omp_source:
    repository: acme/review-config   # owner/name
    branch: main
    policy: .github/review.yml       # the source repository's review policy
```

With `omp_source`, both `consumer.omp_config` and the top-level `omp` section must be absent. The source policy supplies its `omp` section and its `consumer.omp_config` overlay; nothing else is shared. It must hold both itself and cannot name another `omp_source`.

Each run resolves `branch` to one commit while building the plan, reads the source policy and overlay at that commit, and uses those copies for the rest of the run. The plan records the repository, branch and commit, and the omp install step's summary shows the short commit. The gateway health check, which has no plan, reads the branch itself. The job's read token is enough. An unresolvable branch, a missing or invalid file, or a GitHub error stops the plan; nothing falls back to another copy. The setting comes from the trusted base-branch policy, so a pull request cannot change the source used for its own review.

Theseus follows the branch by design: it reads whatever the branch holds. **One bad change to the source branch affects every repository that reads it, from its next run, without a pull request in any of them.** Nothing in a consumer asks for owner evidence when the source changes, so the source repository's own review gate and pin evidence rule are what protect every repository reading it.

The source branch must be protected, by a branch protection rule or a ruleset. Planning, the gateway health check and the review gate refuse a branch that GitHub does not report as protected. That report does not say which rules apply, so require review and pin evidence on the branch yourself.

Pin commands (`omp-bump`, `omp-watch`, `omp-candidate-check`, `install-omp`) run in the source repository.

To adopt it:

1. Move the repository's lock to a Theseus version that supports `omp_source`, and merge that.
2. In a second pull request, add `omp_source` and delete the `omp` section, `consumer.omp_config` and the overlay file.
3. An owner (a login in `consumer.attesters`) posts this line on that pull request as the entire body of a comment, and does not edit it, with the values from the head's `omp_source` and the pull request's current head:

   ```text
   Omp candidate check: source=<repository> branch=<branch> policy=<policy path> head=<40-hex head> result=approved
   ```

   A new push needs a new comment. The gate's run log prints the exact line; the status on the pull request is shortened.

The review gate accepts a pull request that adds, removes or changes `omp_source` only when the parsed omp pin and the overlay text in effect at its head are identical to those in effect on its base branch when the gate runs; no owner comment overrides this. Adding or changing a source also needs the approval line; removing one does not. The source can still move between the gate's last run and the merge, so merge a removal soon after a fresh gate run. The approval never stands in for pin bump evidence, nor the reverse. Make the source match the local pin and overlay before switching, and change either one in its own pull request.

To undo it, remove `omp_source` and restore the `omp` section, `consumer.omp_config` and the overlay file with exactly what the source branch holds now. If the source is broken, fix or revert it there first: the gate cannot compare against a source it cannot read.

## Lock changes

A consumer's review never reads Theseus source. A pull request that changes the lock is planned and reviewed as an ordinary pull request: the lock file is a changed file, the verdict carries across heads by the ordinary rules, and the brief and the reviewed paths hold nothing from the Theseus repository. Theseus code is reviewed in the Theseus repository under its own gate.

The `promotion` section of the policy configures the deterministic checks that run on a lock change. They use no model. The plan step fetches the locked Theseus source only to verify the lock; the source is never put in the brief, staged in the working directory, or added to the reviewed paths.

- The plan holds (`theseus promotion hold: ...`) unless the head lock parses (schema 1, exact keys, `workflow_sha` equal to `source_commit`), names the `package` and `repository` of the policy, keeps them unchanged from the base lock, and was not removed. The pull request cannot touch `.review-promotion`. A fork pull request that changes the lock is refused at the gate.
- The source tree at the base lock's `source_commit` hashes to its `source_sha256`; the tree at the head lock's `source_commit` hashes to the head `source_sha256`; `delta_sha256` equals the digest of the difference between the two trees. The first lock compares against the mapped bootstrap baseline instead.
- The head lock's `source_commit` is an ancestor of, or equal to, the head of the Theseus repository's default branch and is the commit tag `v{version}` points to; the base lock's `source_commit` is an ancestor of the head's, so a downgrade or sideways move holds (there is no override). The commit must also be proven to have passed Theseus's own gate: the GitHub API must report a pull request merged into the repository's default branch whose `merge_commit_sha` is that commit (so a direct push has no proof, and a squash merge is bound through its pull request), and the pull request's head commit must carry a `review-gate` commit status whose newest value from the App named by `promotion.gate_login` (a bot of that login; statuses from any other actor are ignored) as of the merge (created at or before the pull request's `merged_at`; a status posted later, success or failure, is ignored) is `success` with the description `Pass · review-verdict: SHIP`. A pass that a stand-in gave, or an exempt pass, proves no review of that code and is no proof. A timestamp that is missing, unparseable or without a time zone is unavailable, never a pass. The statuses are read newest first, page by page, until the App's newest status as of the merge is found; more than 10 pages of 100 is unavailable. A lock change holds when `gate_login` is not set. These are GitHub API checks on the locked repository, independent of the artifact URLs, and any failure to make them holds the plan with a "provenance could not be verified" reason; the gate repeats them. The commit's git tree must equal the tree of that pull request's head commit, so the content that landed is exactly the content the gate approved (a squash merge onto a moved base, whose merged tree the gate never judged, is refused); a tree that cannot be read is unavailable. The tag, the default branch and the pull request list are trusted as GitHub reports them, so write access to the Theseus repository that can merge a gated pull request unchanged, move the tag, or compromise the review App is not stopped by this check. The consumer checks only the locked commit; the commits between the base and head locks are covered by Theseus's `main-review-gate` ruleset, which requires a `review-gate` success from the review App before any pull request merges into `main` and has no bypass actors (see [repository-settings.md](repository-settings.md)). The ruleset applies from 2026-11-08, so it covers every commit in between only when the base lock is Theseus 0.2.6 or later; an older base lock spans commits merged under branch protection alone. The consumer trusts that ruleset and does not verify it.
- Every artifact URL is https on `allowed_artifact_hosts` (a `github.com` URL must be a release of the locked repository); every dependency's name, version and sha256 must equal a `dependencies` pin in the base policy.
- Every artifact and dependency URL is downloaded and must hash to the lock's sha256. The Theseus wheel must be a pure-Python wheel with a matching `RECORD` whose package files are byte-identical to the locked source tree; each dependency wheel's `RECORD` must match.
- Consumer workflows at the base and the head that reference the Theseus repository must reference a reusable workflow pinned to the lock's `source_commit` (the base's own pin for the base's workflows), the referenced workflows must exist in the locked source, and step-level references to the Theseus repository are refused.
- Every job in a consumer workflow at the head that calls a reusable workflow of the Theseus repository must pass what that workflow declares under `on.workflow_call` in the head lock's source: every required input and secret, and no undeclared one. `secrets: inherit` is refused. Only names are compared, ignoring letter case as GitHub does. Callers at the base are not checked, and nor are workflow calls nested inside Theseus.
- The first lock needs a `bootstrap` record that matches `bootstrap_baseline_commit`, `bootstrap_path_map` and `bootstrap_reviewers`, whose baseline commit is an ancestor of the base, and an unedited comment from the named reviewer containing the approval line; a later lock must not carry one.
- The `matcher` entry's sha256 must equal the vendored matcher file at the head.

When verification succeeds the plan records the hashes in `plan["promotion"]` and every SHIP the app posts for that head, a carried one included, carries them as the `promotion` evidence record. The review gate clears a lock change only with an unedited app record for the exact head whose evidence matches the head lock and the base lock (source, artifact, delta and lock hashes, bootstrap flag), whose run is the one bound to the verdict status. A missing, stale or mismatched record, or a stand-in approval, never clears it. Because the evidence is computed for the head each run, a verdict still carries across heads by the ordinary rules; a base change that moves the base lock makes the old evidence stale until a run records new evidence.

Before adopting this behaviour in a repository, check its open pull requests, including any that changed or reverted the lock, and for each one with a finding on Theseus source (`.review-promotion/` paths) in its history, merge it under the current pin, close it, or have the owner WITHDRAW the finding. Every review round of a pull request holds while any of its records, in any cycle, lists an open finding on a `.review-promotion/` path that no owner adjudication WITHDRAW has settled (same cycle and id in an `adjudicated` entry); a DO NOT SHIP round, a base change or a new cycle cannot drop it. Only an owner adjudication WITHDRAW settles such a finding: one the reviewer marked fixed, or one the owner ruled MAINTAIN and the author then fixed, still holds the pull request. Adjudication runs before the hold but clears any finding that is open on the latest review record, whose decision is SHIP WITH FIXES, on that record's head, escalated or not, since the hold posts no record. If the finding is not open there, or after a new push, the way out is closing the pull request and opening a new one (restoring that head also works for a finding that is open on it). Records that carry such findings or a `promotion` key still parse and plan; see [RELEASING.md](../RELEASING.md#rollout-check-before-a-repository-adopts-a-release).

`theseus promotion-check` runs the same artifact and source verification offline against a source tree you supply.

`classifier.unavailable_bucket` is one of the size buckets (`trivial`, `small`, `medium`, `large`, `huge`, `max`). Without it a TypeSafe failure leaves the change pending, as before. With it, any TypeSafe failure (unreachable, any HTTP error status including 401, 402 and 403, answering a 200 whose answers are unusable, a classification that outlives its 300-second total, or a missing `TYPESAFE_API_KEY`) classifies the change from that bucket instead, or from the size bucket the service had already answered when that is larger (only when the change-level answers were usable and the failure came later, while scoring files; an unusable change-level answer carries no bucket): the capability is `deep`, the template is `deep`, and when the change touches `classifier.gate_paths` the bucket is raised to at least `large` and the template is `gate`. The classification is recorded with `backend: unavailable`, and the review body says `Classification unavailable (<cause>): reviewed from the <bucket> bucket with the <template> template.` Only a malformed plan still leaves the change unclassified. A hosted review and a local review behave the same way.

The cause is the status code or a fixed phrase only, such as `TypeSafe answered 402` or `TypeSafe unkeyed; Decisions answered 429`; the error text a provider returns is never stored, posted or printed. Every degraded classification (any backend but TypeSafe, or TypeSafe with per-file rows from elsewhere) is a workflow warning and a `classification degraded: <note>` line in the step summary, and a local review prints that line.

`classifier.fallback: decisions` adds a second backend between TypeSafe and `unavailable_bucket`. When TypeSafe fails for any of the reasons above, the same questions go to the OpenAI Decisions API (`POST /v1/decisions`, model `gpt-6-luna`; at most two requests, 30 seconds each and 60 seconds in total, no retries) with `OPENAI_API_KEY`. Decisions answers go through the same rules as TypeSafe's: a size answer below 0.60 probability steps down one bucket (never below `small`), and gate paths force the `gate` template and at least `large`. `fallback_min_bucket` then raises a Decisions size to at least that bucket. A refusal, a malformed answer, an HTTP error, a timeout or a missing `OPENAI_API_KEY` ends at `unavailable_bucket`; a missing key also adds a warning to the step summary on every run, never a refusal. When TypeSafe answered the change but failed while scoring files, its change-level answer is kept and Decisions supplies the per-file rows (none if it fails too). Invalid-attempt recovery never uses Decisions. The classification records `backend` (`jev`, `decisions` or `unavailable`), `model`, the validated `answers`, the applied `floors`, `degraded_from` and Decisions `usage`, and the review body names the backend and model.

`classifier.size_floor` raises any backend's size to at least `large` when the changed lines in files outside `classifier.data_paths` and `size_floor.exclude` reach `min_lines`. `size_floor.exclude` globs use fnmatch, where `*` crosses `/`, so keep them suffix-anchored (for example `uv.lock`, `*baseline*.json`). The `classifier` section refuses unknown keys. The rendered per-file score is the service's 0-based level plus one (1 to 5).

The `protocol` section's `max_defects` and `max_do_not_ship` are required. Further keys are optional and strictly validated; leaving them out keeps today's behaviour:

```yaml
protocol:
  max_finding_rounds: 4     # integer >= 1; see Round discipline
  pre_existing: advisory    # block (default) or advisory; see Pre-existing findings
brief:
  include_intent: true      # boolean, default false; see Author statement
  structured_findings: true # boolean, default false; see Structured findings
  suggestions: true         # boolean, default false; see Suggestion blocks
```

The optional top-level `infra:` section describes the consumer's review infrastructure for `theseus infra` ([infra.md](infra.md)). The policy parser accepts it and nothing else reads it: the gate, verdict, plan and policy trust behave identically with or without it.

Other top-level keys outside the reviewer policy schema are refused, naming the key. `brief_max_bytes` is no longer a policy key: the brief size bound is fixed at 400000 bytes inside the package (an inline brief is further limited to 100000 bytes), and a policy that still sets it is refused. The brief reaches omp on standard input, so no operating-system argument limit applies; the review capacity below, not the bound, decides which reviewers can hold it.

All `consumer` paths are repository-relative and are read relative to the trusted checkout root (`--root` for the gate, the working directory for `plan`, the trusted root for local review). Absolute paths, `..`, empty or backslash segments are refused.

Protocol identities are not consumer settings and do not change: the `review-verdict` status context, the `review-gate` required context, marker grammars, artifact prefixes, finding identifiers and the persisted member-review schema string.

## Identity in practice

- Verdict statuses and reviews count only when created by `<bot_login>[bot]` with account type `Bot`.
- Stand-in attestations, owner instructions, adjudications, backoff resets and omp-bump evidence count only from `consumer.attesters` and only when unedited.
- The gate and the review apply only to pull requests whose base matches `consumer.gated_base`, and only when the policy was read from that same base: `plan`, `sweep` and dispatch use the same value, and a pull request into any other base is refused (`UngatedBase`, exit 0 with nothing posted).
- A policy whose `consumer` section is absent, or whose manifests cannot be read under the trusted root, makes the gate fail (exit 2) rather than guess.

## Commands

| Command | Purpose |
|---|---|
| `theseus gate --repo OWNER/NAME --pr N --policy PATH [--root DIR] [--head-sha SHA] [--no-post] [--pending-first]` | Evaluate and post `review-gate`. Needs `GITHUB_TOKEN`. |
| `theseus plan/select/review/finalize/guard/sweep/...` | The reviewer engine commands used by the hosted review job; `--policy` is required wherever a policy is read. |
| `theseus local-review --policy PATH [--repo OWNER/NAME] [--base-ref REF] [--head REF]` | Local pre-submission review. An empty `--base-ref` means `origin/<gated_base>`; the repository comes from `--repo`, `REVIEW_LOCAL_REPOSITORY` or the origin remote. |
| `theseus preflight --policy PATH [--base-ref REF] [--head REF] [--json]` | Plan a local change without reviewers and report whether it can be reviewed; exit 0, 3 or 2. See [Review capacity](#review-capacity). |
| `theseus audit-coverage --capture FILE --policy PATH [--repo-root DIR] [--base-ref REF] [--head REF] [--json]` | Apply the hunk-coverage rule to a recorded review capture. See [Review depth](#review-depth). |
| `theseus promotion-check --policy PATH --lock FILE --source DIR` | Verify a lock's artifact bytes and dependency closure against a Theseus source tree you supply, for example the checkout a release was built from. |
| `theseus bootstrap install|verify` | Install Theseus from a lock at a trusted consumer commit and print the executable; see [bootstrap.md](bootstrap.md). |
| `theseus matcher check|verify|digest` | Soundness-path predicate and vendored-copy drift check; see [matcher.md](matcher.md). |
| `theseus install-omp --policy PATH` | Install the OMP build pinned in the policy. |
| `theseus omp-bump`, `omp-watch`, `omp-candidate-check` | OMP maintenance; every policy, config and fixture path is a required flag. |

`omp-candidate-check` exercises the candidate executable against isolated loopback broker, gateway and scripted upstream processes, never paid model completions. The contract inventory is `candidate_checks.CONTRACT_ROWS`: row 14 preserves stdin prompt transport, and checks that omp reads no file named by a marked mention or by an unmarked plain identifier; rows 15–17 check the served set without credentials (C1), a credentialed provider hidden by `disabledProviders` with a credentialed control (C2), and the upstream request model after rewriting a reviewer role (C3). Missing observations or a control that cannot serve the provider fail closed. It prints the evidence line only when the `--pin` file, the `--omp-config` file, `manifest.json` and every file the manifest names are committed unchanged at `HEAD`, so an ignored, untracked or modified one prints none. Only a policy without `consumer.omp_fixture_prefix` may take its fixtures from outside the checkout, and those are not checked against any commit. After a quota failure of the first model, the check also requires a usable verdict from the first fallback: the loopback gateway holds one provider, so a relay in front of it sends the fallback's request to that provider's stub and labels the reply with the fallback's name. This tests that omp asks for the fallback and accepts its answer, not the fallback provider's own protocol.

After migrating the test credential, qualification runs `omp models ls --json --no-extensions` in the same isolated directory and environment that the gateway uses. The first authenticated `/v1/models` request after restart, before any HTTP health probe, must return HTTP 200 and exactly the configured models for the credentialed reviewer provider. No retry or redirect can satisfy this check.

Before changing an omp pin, install the gateway launcher described in [Gateway host](gateway-host.md#catalog-before-serving), then update the consumer's Theseus lock and its qualification launcher together. The new gate accepts only a comment from an owner in `consumer.attesters` whose entire body is one `Omp candidate check: contract=4` line for the exact head, pin and reviewer overlay, and that GitHub reports as never edited. A quoted line, a line in a code block or a line with other text around it does not count. Evidence from an earlier checker (`contract=3` or lower) is refused, because it does not prove that a backup model can answer after a quota failure.

Disarm pending pin PRs before switching gates. Rebase each onto the updated base to invalidate any green status for the old head. Run the new checker against the configured overlay, post fresh evidence and require a new passing gate on that head before rearming. Do not edit or reuse old evidence.

For a pin bump the gate reads two base commits. The merge base of the pull request and its base branch decides what the pull request changed, so later changes on the base branch are never counted as its own. The base branch tip, resolved once per evaluation, supplies the settings the candidate is checked against: the gate refuses the bump when the head's reviewer overlay differs from the tip's, or when the merge base or the tip's settings cannot be read. Other changes on the base branch do not refuse it. The pull request's recorded base commit is not used.

Before anything else, for any pull request that changes the reviewer policy file, the gate compares the parsed `omp` section and `consumer.omp_source` at the tip with those at the merge base. If either differs it refuses, whatever the head contains, because a merge could put the replaced setting back. The cost: a branch behind a pin or source change must be updated before it can pass, including one that leaves both alone and one whose own change is already on the base branch.

The gate sweep re-evaluates open pull requests when a gated base branch is pushed and on the caller's schedule, so it needs both triggers in the consumer's `review-gate` caller. Neither closes the window between a base push and the new status: a status belongs to a head, not to a head and base together, and an earlier success stays until a later run replaces it, including when that run fails to post. A repository that does not require up-to-date branches can therefore still merge a pin against an overlay it was not qualified with. Hold reviewer overlay changes while a pin PR is open, or disarm the pin PR first.

Tool-owned defaults are neutral: cache roots `~/.cache/theseus/omp` and `~/.cache/theseus/local-review`, with `THESEUS_OMP_CACHE`, `THESEUS_OMP_DOWNLOAD_MIRROR`, `THESEUS_LOCAL_STATE` and `THESEUS_INSTALL_CACHE` overrides. A consumer that already holds an OMP cache or local findings and dispute state keeps them by pointing the variable at the existing directory (for example `THESEUS_LOCAL_STATE=~/.cache/<consumer>/local-review`); nothing is copied or deleted, and the persisted formats (`CACHE_SCHEMA`, the member-review schema string, finding identifiers, attempt and state files) are unchanged, so existing records keep working. A directory the consumer stops pointing at is simply no longer read.

The gate hands off to `theseus gate` in a subprocess (`THESEUS_GATE_COMMAND`, shlex-split; required, there is no fallback to the running interpreter) and surfaces a failed subprocess as `GitHubError`, so the hosted workflow can run the gate from a separately verified install.

## Provider loss

Losing one model provider never stops reviews. Four words describe what the review flow knows about providers, and none of them is a hard-coded list:

- **Routed providers** are the providers named by the trusted omp config, in `modelRoles` and `retry.fallbackChains`. They are derived from the config. The reviewer's omp is told to reach exactly these providers, only through the gateway. Routing is an allow-list, not a requirement.
- **Granted providers** are the routed providers that have at least one broker account, minus any the host owner excludes. `theseus gateway-clients` writes `clients.json` with the models and accounts of exactly these.
- **Served providers** are the providers of the models the running gateway lists on `/v1/models` for the client token.
- **No provider is required.** The floor is at least one served model that can review the change.

The candidates of a reviewer are its role's model followed by the `retry.fallbackChains` entries of that model, in order. The chain is the owner-curated list of qualified substitutes, and the config is read from the trusted base only: a pull request's own omp config never selects or excludes a reviewer.

At the start of the attempt phase (hosted and local) the review probes `GET /healthz` and `GET /v1/models` with the client token and records the served models in the plan, or `served_error` when the gateway is unreachable, answers an error, rejects the token or lists malformed data. The probe is repeated until the first attempt has run and then fixed for the run. Then, per reviewer:

0. First, whether or not any provider is served, the slot's own capacity (its primary's, as computed for the healthy case) is checked: a load above it is skipped as oversize (and the next tier is tried) and an unknown capacity fails closed. A substitute never widens what a slot accepts.
1. When its first candidate is served and has not failed in this run, it runs as today.
2. Otherwise the first later candidate that is served, not excluded and whose own window (`contextWindow - maxTokens` from the pinned omp's catalog, recorded for every routed model) holds the load runs instead. The attempt is written with a rewritten reviewer config: the role points at the chosen model, and the chain keeps only the remaining served candidates.
3. Otherwise the reviewer is skipped with `unavailable: <each candidate and why>`, or with `capacity-degraded: ...` when served candidates exist but none holds a load that the primary would hold. Escalation stays upward only; a reviewer is never replaced by a smaller tier, and no model outside the trusted candidate lists runs.

A provider that is listed but fails when called is excluded for the rest of the run. The structured terminal error of the omp stream (`provider` and `errorStatus` of the final assistant message, never model text) attributes a 401, 404 or 5xx (including 529) to a provider. The same reviewer then tries its next candidate, and an attempt that failed on the provider the reviewer was running does not count against the two attempts per reviewer. A quota error from the provider the reviewer was running spends that provider's models in its candidate chain, and the same reviewer then tries its next candidate in the same way. A quota error from any other provider spends the whole chain, because omp had already moved past the first model. Spent models are skipped for the rest of the run, and for up to an hour on later runs through the recorded pool block (`models` in `pool_blocked_until`); other reviewers of the same pool run their own untried ones. A pool holds one block, and a fallback provider's quota never replaces or extends the block of the provider the pool leads with. A reviewer whose every candidate is spent is skipped with the quota named. A pool block without `models` (written by v0.2.18) and a quota with no candidate data still skip the whole pool. Which provider a pool leads with is derived from the config (`pool_providers` in the plan).

When no reviewer can run because of availability alone (the served set is empty or unknown, or no served candidate holds the load) and no attempt ran, the result is pending with cause `unavailable`: no attempt and no retry from the budget is spent, the status reads `pending: no reviewer available (...)`, the gate stays pending, and the sweep re-dispatches it after `retry.backoff_start_minutes` with no doubling. Nothing is merged on an unavailable review; only an owner stand-in does.

Every review-verdict status and body reports degradation: the status description ends with `· degraded: <providers>` (the routed providers that are not served or were excluded), and the body names unserved and excluded providers and each substitution (`large: anthropic/claude-opus-5-5:medium → openai-codex/gpt-6.1-sol:high`) in the collapsed `What happened` block of a pending (not-reviewed) body and in the collapsed `Run details` block of a verdict body. The one pending body that carries a verdict, the marker-limit `NOT REVIEWED` body (the review ran but its record did not fit the marker), shows the `Run details` block like a verdict body, not `What happened`. The reviewer identity stays the tier; the body shows the model that ran.

The reusable `review.yml` has a `health` job that runs only on the caller's `schedule` event or a sweep dispatch (`workflow_dispatch` with `sweep` true), with `contents: read`. It joins the tailnet and runs `theseus drive health`, which exits 1 when the gateway is unreachable, rejects the client token, or does not serve every provider the trusted config names, so the run goes red and its summary names the providers.

## Brief mode

The brief mode is chosen at plan time from the rendered brief, not from byte counts of its parts. The plan renders the inline candidate and the file-list candidate with every template (the largest result counts), the worst-case retry note that marks every required file, the prior defects and the disputes, and adds the largest the per-file priority slot can be. The mode is `inline` when the diff is complete and has no opaque file and that rendering fits 100000 bytes, else `file-list` when that fits the 400000-byte bound, else `oversize` (pending with a split instruction, no attempt spent). Because the classification is not known at plan time, the measured size is an upper bound on the brief the review job renders. The recorded load counts the brief of the chosen mode without the retry marks.

omp receives the brief on standard input from a private file in the scratch directory that is removed when the run ends; the command line carries no prompt. The omp candidate check (contract row 14) proves, against the candidate build, that a token placed only on standard input reaches the model request, that the command line does not carry it, and that a prompt as large as the brief bound (400000 bytes), which no single argument could hold, arrives as one unchanged request body.

## Review capacity

A review is planned with an estimated load: a fixed overhead that depends on the brief mode, plus the tokens of the staged diff blocks of the required files, plus the tokens of the brief; bytes convert at 2.27 per token. In inline mode the diff is part of the brief, so it is counted once and there are no separate required bytes. The overhead is 80000 tokens for an inline brief, and 165000 for a file-list brief (`capacity.OVERHEAD_TOKENS`). The load is recorded in the plan as `review_load_tokens`.

A reviewer's capacity is `contextWindow - maxTokens` of its primary model, read from the pinned omp's catalog (`omp models --json`, run in the harness phase for a hosted and a local review alike) and written to the plan as `capacity`. When the reviewer config's `retry.fallbackOn` is anything other than `usage-limit`, the capacity is the smallest such value over the primary and the models its fallback chain can move to. With `fallbackOn: usage-limit` the fallbacks are left out: a fallback only takes over when the primary reports a usage limit, which is rare, and if a fallback's window is smaller than the context already built up the attempt ends as a context overflow, which is a non-retried absence that moves the chain on and never clears a change. Counting every fallback would instead cap every reviewer at the smallest fallback window and make a change between that and the primary's window unreviewable. The listing runs in an isolated temporary home that holds only the trusted reviewer config and a provider sheet naming the gateway's providers with a placeholder credential, so the catalog lists those providers' models whatever the caller's `~/.omp` holds, and no real gateway token reaches the listing. Theseus keeps no model table, and no policy key sets a capacity.

Capacity is never assumed. A reviewer whose primary model the catalog does not list has an unknown capacity, and so does every reviewer when the catalog cannot be read; the plan records the reason as `capacity_error` and, for a sized change, such a reviewer is skipped with `skipped: this reviewer's capacity cannot be determined: <reason>`. When no enabled reviewer can be selected for that reason the result is a plain pending with those reasons (hosted and local alike): no attempt is spent, and unlike a too-large change it is retried by the sweep once the retry backoff has elapsed (the pending cause is `all-absent`), because a later catalog read can succeed. The omp candidate check asserts, against the candidate build, that the same listing names every model the reviewer config and its fallback chains use (contract row 13), so a build that stops listing a configured model fails the check before it is pinned.

### Overhead calibration

The overhead is calibrated from the archived review captures (881 attempts with usage data, from the hosted runs still inside the artifact retention window and the local reviews). For each attempt the peak context is the largest `input + cacheRead + cacheWrite + output` over its assistant turns. The brief is the first user message; its mode is inline when it carries the `Unified diff of these files from base to head` block, and file-list otherwise. The observed overhead of an attempt is the peak minus the brief's tokens minus the required reading. For inline briefs the required reading is zero, because the load does not count it either, so everything the reviewer reads or writes beyond the brief is overhead. For file-list briefs it is estimated from the changed-line counts in the brief's file listing at 38.5 bytes per changed line plus 1074 bytes per file (a least-squares fit of the inline attempts' diff sizes against their listings). The returned read spans that newer captures record are not used for file-list briefs: they total every read of the staged diff, re-reads included, while the load counts the required diff blocks once, so subtracting them would understate the overhead (the file-list p95 would fall to about 130000). Tool output and the brief are converted at the same 2.27 bytes per token the load uses, so the figures are consistent with the plan.

| mode | n | p50 | p90 | p95 | margin | overhead |
| --- | --- | --- | --- | --- | --- | --- |
| inline | 641 | 29152 | 57871 | 71358 | 10% of p95, rounded up to 5000 | 80000 |
| file-list | 234 | 69128 | 131529 | 146228 | same | 165000 |

The overhead is the p95 plus the margin. A negative p50 means the reads were over-counted by the byte-to-token ratio, which only makes the load more cautious.

With the pinned omp's catalog (`@smol` 144000, `@default`, `@review`, `@plan` and `@slow` 872000) BenchBox's policy can select these reviewers. A typical inline pull request (median brief 9605 tokens) loads about 90000 tokens, and a typical file-list pull request (median brief 5648 and about 43000 tokens of required diff) about 214000.

| reviewer | model | capacity | typical inline (about 90000) | typical file-list (about 214000) | largest inline brief | largest file-list required reading plus brief |
| --- | --- | --- | --- | --- | --- | --- |
| trivial | `@smol` | 144000 | selectable | not selectable | 64000 | none |
| small | `@smol` | 144000 | selectable | not selectable | 64000 | none |
| medium | `@default` | 872000 | selectable | selectable | 792000 | 707000 |
| large | `@review` | 872000 | selectable | selectable | 792000 | 707000 |
| huge | `@plan` | 872000 | selectable | selectable | 792000 | 707000 |
| max | `@slow` | 872000 | selectable | selectable | 792000 | 707000 |

A reviewer whose capacity is below the load is skipped (`skipped: the change needs about N tokens of reading; this reviewer's capacity is M`). When no enabled reviewer fits, the result is pending with a split instruction, no attempt is spent, and the head is not retried until a new push. A reviewer that fails with a context overflow is not retried; the chain moves on.

`theseus preflight --policy PATH [--repo OWNER/NAME] [--base-ref REF] [--trusted-ref REF] [--head REF] [--json]` plans the local change without running a reviewer and prints `{"schema": 1, "reviewable": bool, "reasons": [...], "advisories": [...]}`. Exit `0` means reviewable, `3` not reviewable (a load above every reviewer's capacity), `2` the answer could not be determined (the diff cannot be built, the omp pin cannot be installed, the model catalog cannot be read, or no reviewer can be selected because the capacity of every reviewer that is not too large is unknown). Advisories name reviewers that cannot hold the change, or whose capacity is unknown, when others can.

## Derived paths: reviewing generated data by its summary

Some pull requests change only generated data, and the generator's output is too large to read. A consumer can declare such files in `evidence.derived_paths` in the trusted-base policy. Theseus then plans a review of the change's summary instead of the data, and says plainly that it relied on the consumer's own attestation.

```yaml
# Example only: the names and paths are illustrative.
evidence:
  derived_paths:
    - name: nightly-timings              # [a-z0-9]+(-[a-z0-9]+)*, unique
      files:                             # per-segment globs: * never crosses /, ** is refused
        - data/timings/manifest.json
        - data/timings/part-[0-9][0-9].json
      summary: data/timings/SUMMARY.md   # one exact .md path, not matched by files
      attested_by: "Reproduce the nightly timings"   # one line, shown to the reviewer and in the verdict
```

`attested_by` is free text for a `derived_paths` entry: Theseus never looks it up or checks that it passed. A consumer that does not want that reliance omits the key.

Policy validation refuses the whole policy, and so every review, when: an entry has an unknown or missing key; `files` is empty or repeats a pattern; a pattern is absolute, uses `..`, `**` or a negated character class (`[!…]`), may match a `.github/` path, a classifier gate path, or a name with a code suffix (`.py .pyi .sh .js .ts .toml .cfg .ini .yml .yaml`) or `conftest`; the summary is not an exact `.md` path or is matched by `files`; two entries share a name. Entries may overlap: for a given change the first entry, in policy order, that fits wins. The `evidence` mapping itself refuses unknown keys.

A pull request is planned as derived only when every one of these holds for one entry; otherwise it is planned exactly as without the key, which is full review:

- every changed file, by both its path and its previous path, matches the entry's `files` or is its `summary`;
- data files are `modified` and are not `.github/`, `conftest*` or code-suffix paths (checked again here, whatever the patterns match); the summary is `modified` or `added`; nothing is renamed, copied, deleted or added as data;
- there are at most 200 data files, each path within the marker's path limit; more is full review;
- the old and new git modes of every file are `100644` (the summary may be absent before it is added);
- no changed file is binary or a classifier gate path, and the file modes could be read. A data directory may be a soundness path: that is allowed, and the summary stays the only required read;
- the summary is among the changed files, and at least one data file changed.

When the change is derived:

- the summary is the only required read; it is always required and protected, even if an exempt or inert rule would otherwise drop it;
- no reviewer-facing diff holds a data hunk: not `diff.patch`, not the inline brief, not the since-last-review patch. The data files are still listed as changed files, under a heading that says they were not read and must not be opened; a finding anchored on a data file keeps that file, counts, and is posted in the review body because its lines are not in the diff; a finding on any file outside the entry is counted and posted on the summary, with the original location in its title;
- capacity and classifier inputs leave the data files out;
- the brief tells the reviewer that the data is attested by `attested_by`, a consumer check Theseus does not verify, that the summary is untrusted pull request data, and to block only on a concrete inconsistency in the summary or between the summary and the changed-file list; the size or direction of a change in generated data is not a defect;
- the verdict body says `summary only · data attested by <attested_by>, not read`, with the whole name. The status description always says `summary only` and `not read`; when the whole wording does not fit in 140 characters (84 for SHIP, which leaves room for the run suffix) it is shortened in this order: (1) drop `no open findings`, keeping the whole name if it then fits; (2) keep every remaining segment and clip the name to no less than 20 characters; (3) keep every remaining segment and use the bare note `summary only · data attested, not read`; (4) drop trailing segments one at a time, trying the clipped name and then the bare note after each drop, so the name can return once a segment is gone. The escalated finding segment, `owner ruling needed`, `summary only` and `not read` are never dropped;
- the review marker records `derived: {entry, digest, paths}`, where `digest` is the sha256 of the canonical entry (its name, sorted files, summary and `attested_by`) and `paths` are the data files. Local reviews, including batch member reviews, never use derived eligibility: they keep no memory across patches, so they always read the data in full.

A clearance that relied on derived data never becomes a full read by accident. A later round that is not derived-eligible, or whose entry digest differs from the recorded one (such a round is planned as a full review, not as derived), treats the recorded derived paths as changed required reads and does not carry the earlier decision, even when the patch is byte-identical. A rebase onto a base whose entry changed gets a new review. A round after any DO NOT SHIP or REFUSED decision is always a full review, not a derived one: a DO NOT SHIP records no open defects, so a derived one loses which findings were about data, and a REFUSED record hides the decisions before it. A round is also planned as a full review, not as derived, while the latest record came from a full review and still has any open defect (such a finding may rest on data only a full review read), and while the latest record holds an open defect anchored on one of the data files, and in a derived round a `fixed` or `withdrawn` status on such a prior counts as not fixed. A prior counts as anchored on a data file when its file equals a data path ignoring case, when its file is a marker-clipped tail (`…`) of one, or, for records written by 0.2.22, when it sits on the summary and its title ends in a ` [path:line]` location that names a data path or a clipped tail of one, or the title itself was clipped. An owner ruling after the entry changed does not clear such a decision either: the head is held until a full review (`/review`).

Rolling the pinned Theseus version back to one without this key puts such pull requests on HOLD (older readers reject the new marker key). The reader and the writer ship together.

## Validated additions: reviewing added data by its metadata

Some pull requests add many new JSON data files and update a few metadata files that summarise them (an inventory, a classification table, a ledger). The added files are too large to read, a trusted consumer workflow has already validated them for this exact head, and the metadata files are where a protected change can hide. `evidence.validated_additions` in the trusted-base policy declares that shape. It is separate from `derived_paths`: it needs no committed summary, and the metadata diffs are reviewed, not replaced by a summary.

```yaml
# Example only: the names and paths are illustrative.
evidence:
  validated_additions:
    - name: seed-corpus                  # [a-z0-9]+(-[a-z0-9]+)*, unique across derived_paths and validated_additions
      added:                             # per-segment globs for added data; each must end in .json
        - results-data/bundles/*.json
      reviewed:                          # 1 to 8 exact paths, all of which must change; read in full
        - results-data/compliance-classes.json
        - results-data/corpus-inventory.json
        - publication/ledger-seed.json
      verifier:                          # the trusted consumer check that must have validated this head
        workflow: .github/workflows/verify-seed-intake.yml
        artifact: verified-seed-{head}   # receipt artifact name; {head} exactly once
        receipt: seed-receipt.json       # JSON file inside the artifact
```

Instead of `verifier`, an entry may declare `attested_by: "<one line naming a consumer check>"`. Exactly one of the two is required. Theseus then asks for no receipt or artifact, but it looks up the GitHub Actions job named `attested_by` in the workflow runs for the exact head commit (the same name as its check run; it reads the Actions API with the `actions` permission the review already has, so no `checks` permission is needed): a change that fits the entry is planned as below only when every job of that name on the head is completed and successful; with the check missing, pending, failed or unreadable the change gets an ordinary full review, which reads the data. When it is planned, the status and verdict say that the added data was attested by the named check and not read (`metadata reviewed · data attested by <attested_by>, not read`, shortened like a derived path's). Theseus does not run the check. `attested_by` follows the same rules as for `derived_paths`. The brief names the check, the digest covers it in place of the verifier, and the marker and every rule on a recorded validated entry are unchanged. The proof section below applies only to entries with a `verifier`.

An `attested_by` entry may also declare `derived`: exact `.json` paths that the attesting check regenerates, such as an inventory. They are not read, and are not required to change. Theseus does not confirm that the named check rebuilds or validates them, so list only files the check really covers.

```yaml
  validated_additions:
    - name: seed-corpus
      added:
        - results-data/bundles/*/*/*/*.json
      reviewed:                          # read in full, all of which must change
        - results-data/compliance-classes.json
      derived:                           # optional, attested_by entries only: 0 to 8 exact .json paths; may change, never read
        - results-data/corpus-inventory.json
      attested_by: "results-data"
```

Policy validation refuses the whole policy when: an entry has an unknown or missing key; `added` is empty, repeats a pattern, does not end in `.json`, or is absolute, uses `..`, `**` or a negated class, may match `.github/`, a classifier gate path or a code suffix; `reviewed` is empty, longer than 8, repeats a path, holds a pattern, a `.github/` path or a code-suffix path, or a path matched by `added`; `derived` (optional, and only with `attested_by`) breaks the same rules as `reviewed`, except that every path must end in `.json`, it may be empty, must not repeat a `reviewed` path and must not match a classifier gate path; an entry has both or neither of `verifier` and `attested_by`; `attested_by` is not one line of non-blank text without surrounding space, up to 200 characters; the `verifier` does not have exactly `workflow` (a `.github/workflows/*.yml` path), `artifact` and `receipt`; or a name repeats one of `derived_paths`. A `reviewed` path may be a classifier gate path: it is then read in full and protected, never unread payload.

A pull request is planned as validated additions only when every one of these holds for one entry and, for a `verifier` entry, the verifier's proof (below) is complete; otherwise it is planned exactly as without the key, which is a full review:

- every changed file is either an `added` file, one of the `reviewed` paths or one of the `derived` paths, by both its path and its previous path; nothing else changes, so a code file, a policy or workflow, a rename, a copy or a deletion is a full review;
- added files are `added`, regular (`100644`), end in `.json`, are not code or `.github/` paths, and match no classifier `gate_paths`, `logic_paths` or `data_paths` and no soundness or machine-read matcher (such a file is protected and is read in full); a modified existing payload file is a full review, because the validation covers additions only;
- every `reviewed` path is changed (`modified`, regular mode, with a real hunk): a seed that leaves one out is a full review;
- there is at least one added file, and at most 200 added and changed `derived` files together, each path within the marker's path limit; the file modes could be read and nothing is binary;
- `derived_paths` is tried first; a change that fits one of its entries keeps its existing behavior.

When the change is validated:

- the `derived` files are the exact paths a regenerating check rebuilds. Each may change or stay unchanged; when it changes it must be `modified` with regular modes, and its hunks are removed from every reviewer-facing diff exactly like added data (they are listed with the added files, counted in the marker's `paths`, never required reads). Policy validation refuses a `derived` path that matches a classifier gate path, and a round is a full review when a changed `derived` file matches a gate, logic or data path or a soundness or machine-read path, exactly as for added files;
- the `reviewed` files are the required reads, protected, with their real diffs from the trusted `git diff -M` of this head, in `diff.patch` and the inline brief. Only the added data hunks are removed from every reviewer-facing diff; the data files stay listed as changed files, under a heading that says they are validated, not reproduced and not to be opened (for an `attested_by` entry: attested by a project check and not read by this review). A finding on a `reviewed` file stays on that file; a finding on an added file keeps that file, counts, and is posted in the review body; any other finding is counted and posted on the first `reviewed` file;
- capacity and classifier inputs leave the added files out, and the since-last-review patch drops their hunks;
- the brief says the added files were validated by a trusted consumer check for this head (for an `attested_by` entry: attested by the named check, which succeeded for this head and which Theseus does not run) and were not reproduced or read, and asks the reviewer to block on a concrete defect in a metadata diff or an inconsistency between the metadata and the changed-file list;
- for a `verifier` entry the verdict body says `validated, not reproduced · added data not read`, and for an `attested_by` entry `metadata reviewed · data attested by <attested_by>, not read` (the data includes the changed `derived` files, which are not read either); the status description always ends in that wording, and when it does not fit, trailing segments are dropped in the same order as for derived paths, never the wording, except that an attested check name is shortened or dropped first (the `metadata reviewed` lead and `not read` always stay);
- the marker records `derived: {entry, digest, paths}` as for derived paths: `digest` is the sha256 of the canonical entry (kind, name, sorted `added` and `reviewed`, sorted `derived` when the entry has any, the verifier or `attested_by`), and `paths` are the added files and the changed `derived` files. Every rule that follows a derived record applies: a later round that is not validated, or whose digest differs, reads the recorded paths; a round after DO NOT SHIP or REFUSED is a full review; an owner ruling cannot clear a validated record, which holds for a full review; and local reviews never use validated eligibility.

### The proof

"Validated" is never taken from the pull request, a comment, a status name or a check name. Theseus asks the trusted workflow for a receipt, with the GitHub read access the review job already has (`actions: write` includes `actions: read`; no new token, secret or permission), and plans as validated only when all of this holds:

- a completed, successful run of exactly `verifier.workflow`, with `path` equal to it, event `pull_request_target` (so GitHub ran the workflow file from the pull request's base, not the head), in this repository, with a same-repository head and the pull request's head branch. The run's `head_sha` is the pull request's head under review, never its base. The run's `pull_requests` must be non-empty and name exactly one entry for this pull request (an integer `number`) whose `head.ref` and `head.sha` equal the planned head branch and head, and whose `base.ref` and `base.sha` equal the pull request's current base branch and base commit; every attached entry must target that base branch, and the attached `head.repo`, `base.repo` and the run's `repository` and `head_repository` must share one repository id and be this repository's API URL. An empty link list, a missing field or any other mismatch is not a proof (a run whose pull request has since closed reads as an empty list). Runs are found by workflow, event, status and branch, newest 30 only, and a run that fails any rule is skipped, not trusted;
- the current base commit must be on the base branch. GitHub can refresh the attached pull request after the run, so this check does not date the validator code. The verifier must record the commit it actually checked out as `validator_sha`; the receipt's `base` and `validator_sha` must both equal the current base. If the base advances, a new verification is needed;
- the pull request was open when the run started, targeted the same base branch then and since, and has no `base_ref_changed` event after the run started (the same timeline rule as for trusted `pull_request_target` runs);
- exactly one unexpired artifact named `verifier.artifact` with `{head}` replaced by the head, produced by that same run;
- the receipt is a JSON object of at most 200000 bytes with `repository` (this repository), `pr_number` (this number, an integer), `head` (the head under review), `base` and `validator_sha` (both the pull request's current base commit, which the verifier checked out), `producer_sha` (the merge base of the head and the base), and `added_sha256`: the sha256 of the added file paths, sorted by bytes (`LC_ALL=C` order), each followed by a newline, which must equal the digest of the files this plan treats as added data. Extra keys are ignored;
- the pull request's live head still equals the planned head when the receipt is read.

Anything else, including an API error, an expired artifact or a malformed receipt, is not a proof: the change is planned as a full review and the reason is logged as `validated additions '<name>' not used: <reason>`. A SHIP is never given on an unverified head. A pull request run `pull_request_target` check on the base commit, or a job anyone can name the same, proves nothing here; only the exact workflow path, the exact event, the receipt contents and the head they name do.

Consumer glue: the verifier workflow must run on `pull_request_target` from the base branch, validate the head's added files and metadata with code from the base checkout, fail unless they validate, and upload the receipt artifact with the fields above for the head it checked. Whether to require the verifier before merge is the consumer's own ruleset; Theseus does not rely on it, and adds no required status of its own. The reviewer reads the receipt only to bound what it does not read: it says `validated, not reproduced` because it never reruns the validation.

Rolling the pinned Theseus version back to one without this key leaves `evidence` with an unknown key, which refuses the policy.

## Review depth

A verdict that clears a change, SHIP or SHIP WITH FIXES, is accepted only when the attempt saw every changed hunk of every required file.

- A `data<TAB>exact/path` entry requires a review, even for a data-only change or an overlapping exemption. No wildcards or directory prefixes are allowed. For eligible `.json` and `.txt` files the brief keeps names and change counts but omits payloads from inline, staged and since-review diffs, required reads and the size floor. The verdict reports the omission. This saves review time; the workspace still contains the files. Declare only files independently verified by project checks. Theseus does not verify those checks.
  Code, `.github/` files, classifier gate, logic or data matches, `except` matches and files with open findings remain subject to normal evidence requirements. So do executable, symlink, binary, renamed and deleted files, uncertain modes and changes whose hunks cannot be separated safely.
- A hunk is seen when its whole block was returned by a read of the staged diff (`.review-pull-request.diff`), or, for a hunk that only adds lines, when the lines it adds were returned by a read of the file itself. Only the lines a read actually returned count: omp returns only the first 300 lines to a read with no line range (and about 300 to an open-ended one), so a longer file or diff takes ranges. Greps, reads of several paths in one call, URL and archive reads, and summarized reads count for nothing.
- Lines are the units git and omp both count: a line ends at `\n` only. A lone `\r` does not start a new line in omp's numbering (a read of a file with lone `\r` and `\r\n` separators reports the `\n`-delimited lines), so staged diffs are read as bytes and split on `\n` alone, and a `\r` planted in a diff cannot shift a later hunk's span. The `read-lines` canary pins this against the omp pin.
- omp cuts a line longer than 768 columns in a read and reports the cut lines in `details.meta.limits.columnTruncated.lines` (`first` and `last`, absolute line numbers); those lines, and the span between them, are not counted as returned, and a read whose cut lines are not reported as numbers counts for nothing. A `:raw` read is not cut and counts in full, so a hunk with a very long line is seen by reading the diff block with `:raw`. omp counts columns in UTF-16 code units (an astral character is two), and a diff line is counted with its `+`, `-` or space prefix. Because a plain read drops every line from the first cut line to the last, the retry hint marks a hunk `:raw` when its block holds a line over 768 columns or lies between two such lines of the same diff, and gives the span to paste, for example `(read with :raw as .review-pull-request.diff:raw:120-180)`; hunks outside that stretch keep their plain `lines a-b` spans. The `read-lines` canary pins the raw read's line numbers.
- A text file that git reports only as `Binary files differ` needs its whole file read; a binary file needs one successful read; a byte-identical rename or a mode change has no hunk and needs none. Because such a file has no hunks, the file-list brief marks every required file that the staged diff shows only as a binary notice, unless an unprotected font or an exempt path, with `[binary: read this exact path once]` from the first attempt on. It explains that one successful read of that path alone is needed: a result that shows only metadata is enough, and a result that shows text must show every line. A retry marks a binary the earlier attempt did not read with `[binary not read in your previous attempt]`, and its feedback counts those binaries apart from files with unseen hunks.
- Inline briefs hold every changed hunk already; the plan asserts that each required file appears in the diff it inlines and falls back to a file-list brief otherwise.
- A retry names the diff line spans of the hunks the earlier attempt left unseen, not of every hunk of the files it missed: the attempt artifact records the unseen spans (`absence.unseen`, up to 200 `[path, source, start, end]` entries), and the retry brief marks each unread required file with `(unseen: <diff> lines a-b, c)`, with `:raw` ranges where a line over 768 columns needs them, `read the whole file` for a whole-file read, and `and N more` past six spans. This is a reading aid only: the rule above still counts every changed hunk.
- An attempt whose omp stream shows a compaction (`auto_compaction_start`) is refused as incomplete, and the review overlay turns `compaction.enabled` and `compaction.midTurnEnabled` off.
- Records of an accepted clearing round carry `coverage: 1`. A SHIP or SHIP WITH FIXES recorded without it (made before this rule) is never carried to another head or the same patch; the next round is a full first round, and a follow-up after it takes full scope.
- Withdrawals and disputed fixes must cite a line inside the lines a read returned.
- The pull request diff is always built from git in the trusted prepare step (`git fetch --filter=blob:none` of the merge base and head, then `git diff -M`), and its path set must equal the pull request's file list; a diff that cannot be built holds the plan. The GitHub diff API is not used.
- A pull request that changes `.github/theseus-lock.json` is reviewed like any other: its diff is the only thing the reviewer reads. Theseus source is fetched only to verify the lock and is never staged or shown to the reviewer. See [Lock changes](#lock-changes).

Captures are schema 2: they add a `reads` ledger (path, returned line spans, truncated, elided) with no content. `theseus audit-coverage --capture FILE --policy PATH [--repo-root DIR] [--repo OWNER/NAME] [--base-ref REF] [--trusted-ref REF] [--head REF] [--json]` plans the change locally, stages its diffs, and applies the rule to a capture's reads (exact for schema 2; reconstructed favorably from the requested selectors for schema 1, whose results are withheld). A lock change's source verification resolves its sources through `REVIEW_PROMOTION_SOURCES`, as for a local review. Exit `0` means every hunk was seen and nothing compacted, `3` not covered, `2` undetermined.

Attempt artifacts are kept 30 days, like captures.

## Round discipline

Without `protocol.max_finding_rounds` a pull request can take any number of follow-up rounds. With it, the round count is derived from the app's own unedited review records: a round with findings is a `first` or `follow-up` record of the current cycle with open defects, forced dispute re-reviews included, counted back from the latest record. A record with no open defects (or a new cycle) resets the count.

- **Step-back.** When the count reaches the cap and the patch changes again, the next round is one full-scope re-review. It keeps every finding id, carries, disputes and the coverage rule exactly as any follow-up does, so no open defect can be dropped. The brief says the pull request has had N rounds with findings, lists the earlier defects (data), and asks the reviewer to look for every remaining instance of each class and report each location as its own defect. The verdict body carries one visible `Step back: ...` and the record carries `step_back: 1`. The step-back happens once per run of finding rounds; later rounds are ordinary again.
- **Scope in the brief.** A follow-up that reviews only the files changed since the previous review tells the reviewer that defects in other files are not counted. A follow-up that reviews every file (a step-back, a forced dispute re-review, or a fallback to every file) tells the reviewer that a new defect anywhere in the change counts, including one an earlier review missed, which is how such a round counts them.
- **Delta first.** An ordinary follow-up stages `.review-since-last-review.diff`, the diff from the previously reviewed head to this head (built in the trusted plan step by `git diff -M`, never from pull request content; skipped when it cannot be built, is empty or over the brief bound). The brief tells the reviewer to read it first. It is a reading instruction only: required reads, hunk coverage and defect scoping count exactly what they counted before.
- **Class-level findings.** The templates (v3) ask for one defect entry per location of a recurring class (each title is unique, naming the class and the specific symbol or location; details may cross-reference the others), and never the same location again under a new title. Every location is therefore a separate finding in the record, the earlier-defects listing and the defect limit.
- **Dispute dispositions.** A reviewer that answers a dispute re-review of an unchanged patch with a verified `fixed` makes the attempt invalid, regardless of its decision or how many attempts remain. It must withdraw the finding while conceding the rebuttal or consistently maintain it. Exhaustion does not rewrite its evidence into a maintained disposition or count the invalid answer toward escalation.

## Minimising superseded reviews

```yaml
minimize_superseded: true   # boolean, default false; any other value is refused
```

With the key off (the default) nothing changes. With it on, after Theseus posts a verdict review that carries a protocol record, it collapses the App's earlier record-bearing reviews on that pull request as outdated (GraphQL `minimizeComment`, classifier `OUTDATED`), so a long pull request shows one open verdict and one-line stubs. A reader can expand any of them, and GitHub can reverse the collapse.

- Only the App's own reviews are touched, and only those that carry a protocol record and were followed by a newer record-bearing review on the current head. "Current" is checked twice: the newest record-bearing review must be on the head this run reviewed and on the pull request's live head, which is read just before minimising. A stale run (a newer push has landed) and a failed head read minimise nothing. These stay expanded: the newest verdict; "not reviewed" posts (they carry no record); human reviews; attester comments; every inline thread, so open findings and disputes stay visible; and any earlier review that lists a defect still open in the newest record that has no review thread, because that review body is the only place with its detail and the dispute instruction.
- It is presentation only. A minimised review is not an edit: GitHub sets neither `lastEditedAt` nor `includesCreatedEdit`, the review keeps its body and protocol record, and history, finding deduplication, the receipt check and the edit detectors read it exactly as before. It never causes a "review was edited" hold.
- It fails open. In the publish step it runs first of the three optional presentation steps (this one, then the check-run mirror, then the dashboard comment), after the verdict, the status, the gate and the retry-state output are done, and is bounded in time (20 seconds per request, 90 seconds for the whole step; a stalled request is abandoned). A refused or failed request (including a permission error for the App installation token) is logged as a workflow warning and changes nothing else: the verdict, statuses, gate result, record and exit code are identical to a run with the key off.
- It needs no new App permission in the code path: the request uses the same App installation token that posts the review. That GitHub accepts a review `minimizeComment` under that token is not stated in GitHub's documentation (the REST permission tables do not cover GraphQL mutations), so enable the key for a consumer only after the first real run there has been checked: the call succeeds, the minimised review still shows `lastEditedAt: null` and `includesCreatedEdit: false`, and no unwanted workflow run follows. GitHub's webhook documentation lists no event for minimising (`pull_request_review` has `submitted`, `edited` and `dismissed`; `issue_comment` has `created`, `edited` and `deleted`), so the gate and request workflows' triggers should not fire. If the token lacks permission, the request fails open and the key does nothing until the consumer's owner decides whether to grant it.

## Mirroring threadless findings as check-run annotations

```yaml
check_run_mirror: true   # boolean, default false; any other value is refused
```

With the key off (the default) nothing changes: no token is minted and no request is made. With it on, after Theseus has posted the verdict, the status and the gate, it publishes the findings that have no review thread (their line is outside the diff) as annotations on a check run named `review-findings` for the reviewed head, so they also show in Files changed and the Checks tab. Each annotation carries the finding's path, line range, a level mapped from its severity (Critical and High `failure`, Medium `warning`, Low `notice`), its neutralised title and detail, and the sentence that replies and disputes belong in the review. Annotations are sent 50 per request: the first request creates the run, later ones append.

- The check run always concludes `neutral`, so it never fails a pull request even if a repository requires the context by mistake. It is not a required context, it is never read by the gate, the readers or the BenchBox digest, and the review's record, markers, threads and statuses are unchanged.
- It fails open. In the publish step it runs after the minimise step and before the dashboard comment. Any failure, including a refusal because the App lacks `checks: write`, is logged once as a workflow warning and changes nothing else: the verdict, statuses, gate result and exit code are identical to a run with the key off. A missing or failed token mint is handled the same way.
- Token: the request uses a separate App installation token, minted by the reusable `review.yml` with only `permission-checks: write`, and only when the key is on and there is something to mirror. It is separate on purpose: asking `actions/create-github-app-token` for a permission the installation has not been granted makes the mint fail, and putting that on the token that posts the verdict would stop every review. The mint step is `continue-on-error`.
- Consumer-side change: none to the caller workflow. The `permissions:` block of the reusable workflow and of the caller scopes only `GITHUB_TOKEN`, which this feature does not use; the App's installation permissions are what matter. The change is on the App: the owner must add the repository permission `Checks: Read and write` to the review App and each installation must accept it before the key is enabled. A caller that is pinned to an earlier Theseus release does not mint the token, so the key has no effect there until the pin moves to a release that contains it.

## Classifier issue

```yaml
classifier_issue: true   # boolean, default false; any other value is refused
```

With the key off (the default) nothing changes: no token is minted and no request is made. With it on, after each posted review the publish step keeps one issue titled `Review classifier degraded`, authored by the App, in step with the review's classification. A degraded classification opens the issue when none is open (GitHub notifies watchers) or rewrites its body when one is open, so repeated failures do not add comments. A normal classification comments on the open issue and closes it. The body names the pull request and head and carries the same note as the review body, with no provider error text.

- It fails open. It runs last in the publish step and is bounded in time. Any failure is logged as one workflow warning and changes nothing else: the verdict, statuses, gate result and exit code are identical to a run with the key off. A degraded review whose issue token is missing warns; a normal review without the token is silent.
- Token: a separate App installation token with only `permission-issues: write`, minted by the reusable `review.yml` only when the key is on, in a `continue-on-error` step, for the same reason as the check-run token: a permission the installation lacks fails the mint, and that must not stop the review.
- Consumer-side change: none to the caller workflow. The owner adds the repository permission `Issues: Read and write` to the review App and each installation accepts it before the key is enabled.

## Dashboard comment

```yaml
dashboard_comment: true   # boolean, default false; any other value is refused
```

With the key off (the default) nothing changes. With it on, after Theseus posts a verdict review that carries a protocol record, it creates one comment on the pull request (marked `<!-- review-dashboard: v1 -->`, authored by the App) and afterwards edits that same comment in place after every such review. It shows the verdict and head, and a table of the open findings: severity mark and word, `D<n>`, the neutralised title, and a link to the finding's review thread or `no thread`. It says it is non-authoritative.

- It is not a review and not a command. The verdict review, its protocol record and the `review-verdict` status stay authoritative; no reader, the gate, deduplication or a digest parses the comment, and the edit detectors (which read reviews and review threads) never see it. Verdict reviews and threads are still never edited; this is the only post Theseus edits.
- It never starts with a command prefix (`/review`, `Stand-in`, `Dispute:`, `Owner instruction`), and finding titles are rendered with the phrases the gate and request workflows match (`Stand-in review`, `Omp candidate check`, `Review adjudication`) broken by a space before the colon. The workflows select comments by those phrases only, so creating or editing the dashboard starts no gate or verdict run and is not taken as a command; the existing consumer callers need no change. The App's own comment is also ignored by the readers that look for attester comments, because the App is not an attester.
- A run that posts no record-bearing review ("not reviewed") leaves the dashboard as it was; it shows the head it describes. A stale run (the head has moved) writes nothing.
- It fails open. It runs last in the publish step, after the verdict, status and gate are posted, the minimise step and the check-run mirror, and is bounded in time. A failed or refused post or edit is logged as a workflow warning and changes nothing else. It uses the same App installation token that posts the review, which `review.yml` mints with `statuses: write`, `pull-requests: write` and `contents: read`; no `issues: write` is requested. GitHub's REST documentation says creating or updating an issue comment (a pull request is an issue) needs the fine-grained permission "Issues" (write) or "Pull requests" (write), at least one of the two, so `pull-requests: write` is enough ([Create an issue comment](https://docs.github.com/en/rest/issues/comments#create-an-issue-comment)).

## Disputing a finding

Every finding on a line inside the diff gets a review thread carrying the finding marker, including a finding carried into a round from an author-supplied local record, which previously had none. A finding that cannot be anchored (its line is outside the diff) has no thread, and the review body lists it with its detail in a collapsed block. Every finding is shown with its visible id, `<mark> **<Severity>** · D<n> · <title>`, in the thread's first line and in the body, and each thread ends with a footer saying how to contest it. Two disputes reach the same re-judgement and escalation:

- a reply starting with `Dispute:` on the finding's thread (from an owner, member or collaborator), as before;
- a pull request comment `Dispute: D<n> - <reason>` from a login in `consumer.attesters`. The prefix is matched case-insensitively; the rest of the grammar is exact (`D<n>`, one space, `- `, a non-empty reason). The comment must be unedited, from a user account, posted after the review that first listed that finding in the current cycle, and name a finding that is still open. The reason is data, shown to the reviewer like a thread reply, which must restate it in `claim` and answer it.

A re-judgement runs on `/review` or when the sweep finds an unanswered dispute. Two dispute re-reviews of one patch that leave the finding open escalate it, after which only an attester's `Review adjudication: WITHDRAW|MAINTAIN D<n> - <reason>` settles it. `WITHDRAW` needs no escalation: it clears any finding that is open on the latest review record's head under SHIP WITH FIXES, including one the reviewer raised again under a new id after an earlier ruling, and the same rule applies to `--adjudicate` on a local review. `MAINTAIN` keeps a finding open and applies only to an escalated finding or an open finding carried from a local findings record (a claimed prior). A ruling never suppresses a later finding: a reviewer that raises the same defect again under a new id needs its own ruling. An adjudication that cannot apply (unknown or closed id, a `MAINTAIN` of a finding that is neither escalated nor claimed, an edited comment, a malformed comment, a non-attester) changes nothing and is named in the gate's blocked message. One for another head, or on a closed or merged pull request, changes nothing and is recorded only in the planning run.

## Pre-existing findings

The findings schema has an optional `origin` (`introduced`, the default, or `pre-existing`). This is a reviewer claim, not verified evidence that the defective behavior existed at the base commit. An unchanged finding span cannot prove that: new callers, initialization or inputs elsewhere can introduce a defect at an unchanged operation. Until trusted base-behavior evidence can be verified, all findings remain blocking and count toward the defect limit, including Medium and Low findings with `protocol.pre_existing: advisory`. The setting remains accepted, but currently behaves like `block` (the default); no new advisory entries or verified `(pre-existing)` tags are emitted. Existing review records retain their historical advisory entries.

## Reviewer guidance

`consumer.review_guidance` names a repository-relative text file of reviewer guidance: the domain checks this repository wants on top of the generic template rules. Theseus reads it from the trusted checkout of the gated base branch (a local review reads it from the base ref), never from the pull request head, so a change that edits the file does not alter its own review; the edit takes effect once it merges. The file is trusted owner text and appears in the brief under `CONSUMER GUIDANCE`, outside the fenced data sections. It cannot override the template rules, the decision rules or the response contract.

The file must be a non-empty UTF-8 regular file (not a symlink) of at most 16384 bytes. A missing, empty, oversized or non-UTF-8 file makes the plan fail (exit 2) rather than review without it, in a local review too, which also refuses a base-branch symlink; the gate check fails the same way, so a bad file that merged to the base blocks every pull request until it is fixed. Keep the file in a directory the trusted checkout includes (`trusted_paths` defaults to `.github`), and list it in the classifier `gate_paths` so a change to it is reviewed as review machinery. Omit the key for no guidance; the brief then shows `none`.

## Owner decision records

`consumer.decision_records` lists repository-relative files in which the owner records decisions the reviewer must treat as binding, such as an acceptance-bar document. The list comes from the trusted policy and is shown to the reviewer under `CONSUMER GUIDANCE`. A reviewer finding that argues against a listed record carries `settled_by` (the record path and the decision's exact quote of at least 40 characters). Theseus withholds a Medium or Low finding (a Critical or High one is never withheld on the reviewer's claim), and says so in the summary, only when the path is listed, the file is readable in the trusted checkout of the gated base (a regular file under 64 KiB, not a symlink), its head copy has exactly the trusted copy's bytes, and the quote appears in it. A decision stated in chat, in the pull request text, in an unlisted file or in a record the change edits binds nothing, and findings that contradict the evidence still surface. Every listed record must exist in the trusted checkout as a regular file (not a symlink) of valid UTF-8 and at most 64 KiB, so keep it inside the trusted checkout's `trusted_paths` (default `.github`); a missing or unsafe record fails the plan, in a local review too. Every listed record must also match a classifier `gate_paths` pattern, so an edit to it is gate-reviewed and takes effect once it merges. The quote must be the whole text of a section of the record: everything from a Markdown heading to the next heading of the same or a higher level, subsections included (the quote must start with the section's heading line, preceded by its parent headings, so a qualifying heading cannot be dropped; whitespace and case are folded), or the whole file when it has no headings (text before the first heading counts as a parent of every section, so a record with a preamble can only be quoted whole; lines in fenced or indented code are never headings). A section binds alone only when none of its parent headings has text of its own, so no list item, nested exception, lead-in, subsection or heading can be split from the context that qualifies it. The quote is and at most 4000 characters, and share at least three non-stopword words of four or more letters with the finding's title and detail. Withheld findings are named at the head of the summary.

`consumer.verify_invisible_claims: true` (default false) targets a known false positive: the review brief prefixes an `@` that could name a file with a zero-width space (U+200B) to defuse mentions (a plain dotted identifier such as `@pytest.mark.skip` is left alone; a decorator whose arguments hold `/`, `\`, `:`, `~`, a second `@` or non-ASCII text is not), and the reviewer sometimes reports it as an invisible character in the file, which it is not (the templates now say so). With the option on, a finding of any severity is withheld, and named in the summary, only when all it says is that a U+200B or zero-width character before an `@` makes a Python file invalid, and the file is printable ASCII of at most 256 KiB that Python parses and that uses the `@` token it names as a decorator. Every sentence must match a fixed form of that claim, and the title may add only words from the decorated name, so a claim with other text, with a suggested change the review would publish, or worded in a new way is kept. A wrong cited line inside the file does not matter. The title alone never causes withholding: a finding whose detail makes only a generic claim, or that also reports anything else, is kept.

## Author statement

With `brief.include_intent: true` the brief opens its fenced change data with the pull request title, the first 2000 characters of the description (review and local-record markers and HTML comments removed) and up to three same-repository issues the description closes, fixes, resolves or refs (title and 1000 characters of text each). A local review uses the branch's commit messages instead. All of it is untrusted data: sanitized (links, mentions and credentials removed), inside the existing fences, and never part of a template slot; the template only says to judge whether the change does what the statement says.

## Structured findings

`brief.structured_findings: true` (boolean, default false; anything else is refused) adds two rules to the reviewer brief: write the `detail` of each defect as up to three short paragraphs starting `Problem:`, `Impact:` and `Fix:`, and keep titles to 80 characters or fewer. A gate review additionally opens its summary with one sentence stating the decision and the main reason; the mandatory bypass analysis stays and is never replaced by that lead. When the flag is on, a finding thread shows a leading `Problem:`, `Impact:` or `Fix:` label of a prose line in bold; detail without the labels is shown as it always was. Nothing else changes: no schema key, marker or fingerprint, and the flag off leaves the brief and every thread byte-identical.

## Suggestion blocks

`brief.suggestions: true` (boolean, default false; anything else is refused) lets a reviewer attach a mechanical fix to a defect: an optional `suggestion` object `{"mechanical": true, "replacement": "<text>"}` on the defect. The finding thread then carries a GitHub `suggestion` block after the detail, above the dispute footer, so the author can commit it in one click. The thread still states the finding and the footer, and the suggestion carries no trust: the committed change is reviewed like any other on the next head. A suggestion is shown only when all of these hold; otherwise it is silently left out and the thread is the same as without it:

- the defect has a thread, and the span of the thread comment is exactly the defect's own `line` to `end_line` (or `line` alone), with every line inside the diff and present in the head file;
- the span and the replacement are at most 20 lines, and the replacement differs from the head text of the span;
- the file is not a gate path (`classifier.gate_paths`), a soundness or machine-read path, a file under `.github/`, a file named by the `consumer` section, a `review.yml`/`review.yaml` policy or a `theseus-lock.json`;
- the replacement survives the same sanitization as every model string unchanged (links, mentions, credentials and HTML comments make it unusable, because a redacted suggestion would commit wrong code), contains no carriage return, and the head file uses no carriage returns.

The block is fenced with a backtick run longer than any run inside the replacement, so the replacement cannot close the fence or inject markdown. A malformed `suggestion` never fails the verdict; it is dropped.

## Reading review output

Tooling that reads Theseus reviews or threads must use the markers, not the prose; the verdict of a body is its `<!-- review-verdict: v2 ... -->` marker (bodies written through 0.2.8 have the `### review-verdict:` heading instead, which readers still accept). The grammar and the reading rules are in [review-markers.md](review-markers.md).
