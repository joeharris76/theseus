# Reviewer guidance

Theseus conventions for the automated reviewer. They add to the review template's rules; they never narrow those rules, and nothing here excludes a gate path or a soundness path from review.

## Omp pin-only pull requests

A pull request whose only change is the omp version and build pin in `.github/review.yml` (the `omp.version` value and each build's URL and SHA-256) is judged on that diff alone. Check that every build URL is https, uses the same host as the base pin's builds (`build.stencil.so`) and the same build directory as the other builds, that each platform key matches its file name suffix, and that each SHA-256 is 64 lowercase hexadecimal characters; a changed host is a finding. The owner's candidate-check evidence for the head is enforced by the deterministic omp bump check, not by this review; its presence or absence is not a finding. The bump process, the bump workflow design, gateway authorization and rollout ordering are out of scope for such a pull request and are not findings against it. This does not relax any check: a pull request that changes anything beyond the pin is reviewed in full.
