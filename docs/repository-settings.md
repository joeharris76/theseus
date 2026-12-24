# Repository settings

Owner actions on `joeharris76/theseus`. Repository, visibility, license and default branch are already in place; the remaining rows count as applied only once the owner applies and verifies them.

| Setting | Required value |
| --- | --- |
| Repository | `joeharris76/theseus` |
| Visibility | Public |
| License | MIT (`LICENSE`) |
| Default branch | `main` |
| Branch protection on `main` | Require pull request; require conversation resolution; no force pushes; no deletions; apply to administrators. Approving reviews are not required while the owner is the sole maintainer: the owner's full-diff review is recorded by the owner performing the merge. Linear history is not required so the extraction pull request can merge with a merge commit and keep its seed commit identity. |
| Required status checks | `test (py3.11)`, `test (py3.13)`, `test (windows, py3.12)`, `build and installed-wheel smoke`, `review eval corpus and score rule`; require branches up to date |
| Review gate on `main` | Ruleset `main-review-gate` (id 26804532) on the default branch, enforcement active, no bypass actors: required status check `review-gate` with expected source `integration_id` 5620429, the review App (`REVIEW_APP_ID` in `.github/review.yml`). Applied 2026-11-08 |
| Actions permissions | Allow-list of actions; default `GITHUB_TOKEN` read-only; approval required for all outside-collaborator workflow runs; "Allow GitHub Actions to create and approve pull requests" was turned on for a pin workflow that no longer exists, so the owner may turn it off (an approval from the workflow token does not satisfy `review-gate`, which only the review App posts). Applied 2026-12-05 |
| Actions execution protection | Repository Actions policy, enforcement active, `workflow_path` limited to `.github/workflows/review-gate.yml` and `.github/workflows/review-verdict.yml`, allowing the events `push`, `pull_request_target`, `issue_comment`, `workflow_run`, `workflow_dispatch` and `schedule`; see [hosted-workflows.md](hosted-workflows.md#public-repositories-allow-pull_request_target). Applied 2026-12-03 |
| Secrets/environments | No repository-level secrets; no secret-bearing environment reachable from fork or candidate workflows. The `review-eval` environment (deployment branches: `main`) holds the gateway client, tailnet client and classifier key the weekly eval reads; see [review-evals.md](review-evals.md#owner-setup) |
| Security | Private vulnerability reporting, Dependabot alerts and security updates enabled |
| Tags | Tag protection or ruleset restricting release tags to the owner |

The `review-gate` required check MUST stay restricted to the review App as its expected source (ruleset `integration_id`); without that, any workflow holding `statuses: write` could satisfy it. See [hosted-workflows.md](hosted-workflows.md#what-to-require-and-what-the-job-exit-means). Consumers rely on this ruleset for the Theseus commits between two locked versions that merged after it was applied on 2026-11-08; commits before that date merged under branch protection only; see [consumer-policy.md](consumer-policy.md).
