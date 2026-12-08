# Reviewer guidance

Theseus conventions for the automated reviewer. They add to the review template's rules; they never narrow those rules, and nothing here excludes a gate path or a soundness path from review.

## Omp pin-only pull requests

A pull request whose only change is the omp version and build pin in `.github/review.yml` (the `omp.version` value and each build's URL and SHA-256) is judged on that diff and on the recorded candidate-check result this repository requires for a pin change. Judge whether the URLs and digests are well-formed and consistent with the version, and whether the required candidate-check result is recorded for them. The bump process, the bump workflow design, release provenance, gateway authorization and rollout ordering are out of scope for such a pull request and are not findings against it. This does not relax any check: a pull request that changes anything beyond the pin is reviewed in full.
