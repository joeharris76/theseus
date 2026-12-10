# Pinned local review

`theseus local-review` is the pre-submission review a contributor runs before opening a pull request. It reviews the local diff against the consumer's gated base with the same engine, policy and templates CI uses, posts nothing to GitHub, and refuses to proceed on a Critical or High finding. It runs from the installed, hash-verified Theseus artifact; nothing is imported from a checkout, a previous export directory or the ambient environment.

## Running it

Run it through the consumer-owned first stage, so the bytes that execute are the ones the consumer's lock names:

```
theseus="$(python3 -I -S .github/theseus-bootstrap.py install --repo . --commit "$(git rev-parse origin/main)")"
"$theseus" local-review --policy .github/review.yml [--repo OWNER/NAME] [--base-ref REF] [--head REF] \
  [--rebuttals FILE | --adjudicate TEXT]
```

- The first stage is `bootstrap.py` (standard library only), carried by the consumer at a reviewed, pinned hash. `--commit` must be a full commit SHA of the consumer's gated branch; the installer reads the lock from that commit with `git show` and never from the working tree. See [bootstrap.md](bootstrap.md).
- Any failure to resolve the commit, read or parse the lock, fetch bytes or match a hash refuses before anything executes. There is no fallback to an older install, an export directory or a `theseus` on `PATH`. A warm install is re-verified on every call and is reused only when it matches the lock's artifact, dependencies, interpreter and platform.
- `install` re-verifies a warm install on every call, so running it before each review is the supported pattern; the printed executable is the only thing to run.

The working directory must be the consumer checkout (a git repository). `--policy` is a path inside it; the policy and every manifest it names are read from the base ref, not from the working tree, so a branch cannot change its own review rules. Without `--base-ref`, pass `--trusted-ref REF`: the base is `origin/<consumer.gated_base>` read from the policy at that commit, never from the working tree (a branch could otherwise pick the ref that supplies its own rules); with neither flag the review refuses. `--repo` falls back to `REVIEW_LOCAL_REPOSITORY`, then the origin remote.

The diff under review is built by `git diff` with `--attr-source` pointing at the empty tree, so a `.gitattributes` in the reviewed branch (`-diff`, `binary`, `diff=<driver>`, `eol` and the like) can never hide or reshape hunks. That flag needs git 2.40 or newer. When `git --version` reports an older release, or output that cannot be parsed, the review is unavailable (exit 2) with a message naming the requirement; it never drops the flag and falls back.

Each review phase runs as a child of the verified install: the same interpreter with `-I -B -S`, the running package's parent directory as the only added import path, and every `PYTHON*` variable removed from the phase environment. A `PYTHONPATH`, a user or system `theseus_reviewer`, or a checkout on the working directory is therefore never imported.

## Exit status

| Code | Meaning |
|---|---|
| 0 | No Critical or High finding; the pull request may be opened. |
| 1 | Refused: a blocking finding, an unanswered earlier finding, or an invalid option or rebuttal. |
| 2 | Unavailable: no classifier key, unreachable gateway, nothing servable, unreadable trusted inputs. The review never reports success when it could not run. |

The local attempt phase probes the gateway like the hosted one. A degraded gateway still reviews: the output says `Review degraded: <providers>; reviewed by <model>.` and the review follows the normal verdict rules. When nothing can run for availability alone (the gateway is unreachable or rejects the client token, nothing is served, or no served model can hold the change) the exit is 2 with the cause on stderr. The same holds when GitHub refuses the request for the pull request's review edit state, as a sandbox without GraphQL access does: the review history cannot be verified, so no recorded review is reused and nothing is reviewed. A malformed or missing edit state is not an outage and stays a refusal. Set `REVIEW_LOCAL_UNAVAILABLE_OUT=FILE` to have an exit-2 run write one line, `availability: <reason>`, to that file for those availability causes only; the file is left empty for every other exit-2 cause (no classifier key, a secret on disk, a hold, an invalid policy), so a caller can tell an outage from a refusal without parsing stderr. A run whose patch has an open Critical or High finding never writes the line, because it cannot become a draft. When the edit state is refused, that includes a finding open on the latest App review of the same patch, read over REST without its edit state, and a review list that cannot be read; those bodies are used only to refuse, never to reuse a decision. A cached or recorded review is used before the gateway is checked.

`--member` with `--result-json FILE` records a member review for batch consumers (both flags together, full commit SHAs only). The persisted member record schema string is `benchbox_member_review_v1`, unchanged. A local review never uses the policy's `evidence.derived_paths`: it keeps no memory across patches, so it reads generated data in full (see [consumer-policy.md](consumer-policy.md)). For the same reason a local review with a pull request never reuses a hosted decision that relied on derived data: it plans a fresh full local round instead. The same holds for a local findings record or cached outcome written by 0.2.21 to 0.2.23 that relied on derived data: it is never reused, and an `--adjudicate` ruling cannot clear it until the patch has been reviewed again.

## Findings, disputes and the record

Findings carry the identifiers and fingerprints CI assigns to the same patch. A refused review lists them (`[High] c1-D1 path:line title`). To dispute one, write the rebuttals file (a JSON object from finding id to a line starting `Dispute:` that cites `path:line`) and rerun with `--rebuttals FILE`; the same reviewer rejudges it under the evidence rules. A second maintained finding escalates. The owner may pass `--adjudicate "WITHDRAW D<n> - <reason>"` for any finding open on the latest local record under SHIP WITH FIXES, escalated or not; `MAINTAIN` still needs an escalated finding. A withdrawal with a cited disposition clears the finding and is recorded. A dispute re-review runs on an unchanged patch, so it cannot fix a finding. A verdict that says `SHIP` with a `fixed` disposition is invalid and is retried. A blocking verdict is retained with its current defects, and its `fixed` disposition is changed to `not_fixed` with a note that the finding stays open. The reviewer withdraws the finding when the head already handles the case. Set `REVIEW_LOCAL_RECORD_OUT=FILE` to have a passing run write its record for the pull request body; CI ingests it as claims, never as a verdict.

The identifiers are the ones the hosted review shows. A hosted review thread starts `<mark> **<Severity>** · D<n> · <title>`, so the `D<n>` in a local refusal (`c1-D1` is cycle 1, defect `D1`) is the id printed on the thread, and a hosted dispute names it as `Dispute: D<n> - <reason>`. The local output is not the hosted review body, so the hosted layout (verdict-first headline, collapsed notes) does not apply to it.

State lives under `~/.cache/theseus/local-review` (`THESEUS_LOCAL_STATE` overrides it): `records/`, `captures/`, `cache/` and the pool-block file. A consumer that already holds local findings and dispute state keeps them by pointing `THESEUS_LOCAL_STATE` at the existing directory (for example `~/.cache/<consumer>/local-review`); formats and finding identifiers are unchanged and nothing is copied or deleted. The review cache key covers the plan, the head tree and a digest of the trusted policy, manifests, omp config and the installed package bytes, so a different package or policy never reuses a result.

## Credentials

- Classifier key: `TYPESAFE_API_KEY` from the environment, or on macOS the keychain item of the same name (`security add-generic-password -s TYPESAFE_API_KEY -a "$USER" -w`).
- Classifier fallback key (optional, used only when the policy sets `classifier.fallback`): `OPENAI_API_KEY` from the environment. It reaches only the prepare, scan and finalize phases.
- Gateway client: `~/.omp/review-gateway/local-client.token` against `http://127.0.0.1:4000`, or in a cloud session (`THESEUS_EPHEMERAL_CLONE=1` or a set `REVIEW_CLOUD_GATEWAY_TOKEN`) `REVIEW_GATEWAY_URL` plus `REVIEW_CLOUD_GATEWAY_TOKEN`, reaching a tailnet-only gateway through the loopback proxy recorded in the status file.
- GitHub access: `GH_TOKEN`, `GITHUB_TOKEN` or `GH_ENTERPRISE_TOKEN`, used only for the pull-request lookup.

Every secret above is withheld from the reviewer: at start the process hands them over a pipe to a re-executed copy of itself with the secrets removed from its environment, gives each phase only the grants it needs, scans the work area and redacts captures. Captures keep a redacted excerpt only.

## What changed from the BenchBox launcher

The BenchBox launcher script exported `origin/develop` into a cache directory and ran the BenchBox reviewer CLI module from it. The installed command replaces that:

| BenchBox launcher | Installed |
|---|---|
| `--reviewer-ref` (export source) | the lock at `--commit` names the exact artifact |
| `--record-out FILE` | `REVIEW_LOCAL_RECORD_OUT=FILE` |
| implicit `origin/develop` base | `origin/<consumer.gated_base>` from the policy at `--trusted-ref` |
| the BenchBox launcher's cache directory | `~/.cache/theseus/local-review`, or the old directory through `THESEUS_LOCAL_STATE` |
| `BENCHBOX_EPHEMERAL_CLONE=1` (cloud session marker) | `THESEUS_EPHEMERAL_CLONE=1` |
| `.git/benchbox-cloud-gateway.status` (cloud gateway proxy record) | `.git/theseus-cloud-gateway.status`, same `gateway_proxy=` line |
| `BENCHBOX_OMP_CACHE`, `BENCHBOX_OMP_DOWNLOAD_MIRROR` | `THESEUS_OMP_CACHE`, `THESEUS_OMP_DOWNLOAD_MIRROR` |
| export directories under the launcher's cache directory | inert; never read or executed, and nothing deletes the findings beside them |

The consumer's launcher change, which switches `make` targets and `pr_arm` to the installed command, belongs to the consumer cutover, not to this repository.

## Verification

`tools/smoke_wheel.py` builds the wheel, installs it into a clean virtual environment outside the checkout and runs the local-review scenarios there against fake OMP, gateway and GitHub servers: clean review and capture redaction, blocking finding, rebuttal, withdrawal, escalation, adjudication, forged record, relative rebuttal path, concurrency lock and the cloud reachability cases.
