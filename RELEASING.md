# Releasing

Releases are cut by a repo **admin** via the **Build & Release** GitHub Actions workflow (`.github/workflows/release.yml`). It runs only from a `release/*` branch and publishes to PyPI.

## Release calendar

Aegis ships monthly on the **2nd Monday of the month** (`R` = release day). Features freeze one week before, so every release gets a full week of stabilisation.

| Milestone | When | What |
|---|---|---|
| **Feature Freeze** | R-7 (1st Mon) | Cut `release/X.Y` from `main`; only blocker fixes from here. |
| **Stabilise** | R-7 to R-3 | Smoke tests, vulnerability and licence scans, fix blockers on the release branch. |
| **Code Freeze** | R-3 (Fri) | Freeze the release branch — every gate checked, only blocker fixes from here. |
| **Release day + go/no-go** | R (2nd Mon) | Make the go/no-go call (recorded in the release issue); if go, tag, publish to PyPI and GitHub Releases, verify install, announce. |
| **Monitor** | R+1 to R+5 | Watch for regressions, hotfix if needed, retro. |

If `R` falls on a Singapore public holiday, release day moves to the next working day; the other milestones keep their dates.

Each release is tracked in a public issue (labelled `release`, opened from the **Release tracking / go-no-go** template and linked to the version's Milestone): the stabilisation checklist lives there and the go/no-go call is recorded as a comment. Exception: an embargoed security blocker is logged as "pending security fix" without details until it ships.

### Slipping a release

Sometimes a release has to move to the next cycle — a no-go at the gate, or a deliberate scope call. When that happens:

- The release manager and PM make the call (at go/no-go, or earlier once it's clear the scope won't land) and announce the new target: the next cycle's 2nd Monday.
- If `release/X.Y` was already cut, keep it — continue only blocker fixes and ship it on the new date. Don't re-cut unless the scope materially changed.
- Leave the `CHANGELOG.md` entries under `## [Unreleased]`; only move them into a dated `## [X.Y.Z]` section on the day you actually cut, so the date reflects the real release.
- The version number doesn't change because the date did — a slipped MINOR ships as the same MINOR.

## Versioning and branching policy

Aegis follows [Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH`); a normal monthly release bumps **MINOR**.

| Change | Bump | Example |
|---|---|---|
| Monthly release with new features | MINOR | `1.1.0` → `1.2.0` |
| Monthly release with fixes only | PATCH | `1.2.0` → `1.2.1` |
| Hotfix or security fix between releases | PATCH | `1.2.1` → `1.2.2` |
| Breaking change to the validator API or public interfaces | MAJOR | `1.x` → `2.0.0` |

- **Branches:** `main` is always the next release. At Feature Freeze the release manager cuts `release/X.Y` from `main` (e.g. `release/1.2`). After the cut, new features keep merging to `main` for the next cycle; only release-blocking fixes go to `release/X.Y` — merged to `main` first, then cherry-picked.
- **Tags:** `vX.Y.Z` for releases.
- **Breaking changes:** must be deprecated (with a warning and a migration note) for at least one MINOR release before removal.
- **Supported versions:** the latest MINOR release. Security fixes are backported to the previous MINOR when the PM and Tech Lead agree it is needed.

## Cutting a release

1. Create or check out the release branch for the cycle, e.g. `release/1.2`.
2. **Update the changelog** (required — the workflow fails without it): move the `## [Unreleased]` entries into a new dated section `## [X.Y.Z] - YYYY-MM-DD`, and leave a fresh empty `## [Unreleased]` on top.
3. Make sure the lockfile is current (`uv lock`), then commit and push the branch.
4. Run the workflow: **Actions → Build & Release → Run workflow**, selecting your `release/*` branch. Pick a version **bump** (`patch` / `minor` / `major`) or type an explicit **version** (e.g. `1.4.0`). The `version` input wins if both are set.

The workflow then bumps the version in `pyproject.toml`/`uv.lock`, verifies the changelog section exists, builds and checks the sdist/wheel, publishes to PyPI, creates the GitHub Release with auto-generated notes, deploys the versioned docs, and pushes the version-bump commit and `vX.Y.Z` tag back to the release branch.

Notes:

- Patching an older `release/*` branch (a backport) publishes its docs without stealing the `latest` alias from a newer stable release.
- Reruns are safe: PyPI publish uses `skip-existing`, and the tag/branch push is atomic.
