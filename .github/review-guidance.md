# Reviewer guidance

Theseus conventions for the automated reviewer. They add to the review template's rules; they never narrow those rules, and nothing here excludes a gate path or a soundness path from review.

## Shared omp settings

This repository holds no omp pin or model overlay. It reads both from BenchBox `develop`, named by `consumer.omp_source` in `.github/review.yml`. The deterministic gate checks that a pull request changing that setting leaves the pin and overlay in effect identical and that the owner has approved it for the exact head. The presence or absence of that approval is not a finding.
