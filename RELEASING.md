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

The workflow then bumps the version in `pyproject.toml`/`uv.lock`, verifies the changelog section exists, builds and checks the sdist/wheel, publishes to PyPI, creates the GitHub Release with auto-generated notes, deploys the versioned docs, commits the version bump to the release branch through the GitHub API, so the commit is signed and shows as verified and the branch can be merged back to `main`, and creates the `vX.Y.Z` tag.

Notes:

- Patching an older `release/*` branch (a backport) publishes its docs without stealing the `latest` alias from a newer stable release.
- Reruns are safe: PyPI publish uses `skip-existing`, and the bump commit is rejected if the branch moved during the run.

## Verifying release provenance

Every release carries signed build provenance, so anyone can confirm a wheel or sdist was built by this repo's release workflow and not swapped or tampered with. Two attestations are produced for the same `dist/*` files:

- **GitHub attestation** — the `Attest build provenance` step in `.github/workflows/release.yml` signs the artifacts via Sigstore and records the attestation in this repo's attestation store.
- **PyPI attestation (PEP 740)** — `gh-action-pypi-publish` emits one to PyPI for the same files.

Verify a downloaded artifact against the GitHub attestation:

```bash
gh attestation verify sap_aegis-X.Y.Z-py3-none-any.whl \
  --repo SAP/project-aegis \
  --signer-workflow SAP/project-aegis/.github/workflows/release.yml
```

`--repo` alone only asserts that *some* workflow in this repository signed the artifact; any other workflow that gained `attestations: write` could satisfy it. `--signer-workflow` requires the signature to come from `release.yml` specifically — the workflow gated by the admin-role and `pypi:sap-aegis` environment checks — so an artifact signed by any other path fails verification.

To pin to the exact release branch as well, add `--source-ref refs/heads/release/X.Y` (the `release/*` branch the release was cut from). It is optional because the branch differs per release and `--signer-workflow` already establishes provenance.

Verification matches the file's hash, so the same command works whether the file came from the GitHub Release or from PyPI.

**One expected detail when reading the provenance:** the attestation records the commit the workflow *started from* — the `release/*` branch tip at dispatch — not the commit the `vX.Y.Z` tag points to. The two differ by exactly one commit, because the workflow creates the automated version-bump commit (and the tag) *during* the run, after it has already checked out and built. So the attested source revision is the **parent** of the tagged release commit. This is normal and not a sign of tampering.
