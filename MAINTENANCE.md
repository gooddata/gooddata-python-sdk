# Repository maintenance and release

## How to release
Manually run the [Bump version & trigger release](.github/workflows/bump-version.yaml) workflow and pick the
bump type. That is the whole release.

The workflow bumps the version, creates the `rel/X.Y.Z` branch, merges it to `master`, and pushes the tag
`vX.Y.Z`. That tag push triggers two workflows in parallel:

* [Build Python Package and Create Release](.github/workflows/build-release.yaml) — builds every component,
  creates the GitHub release, publishes to PyPI, and posts to `#releases`.
* [Netlify Deploy](.github/workflows/netlify-deploy.yaml) — builds and publishes the documentation
  (takes ~15 minutes, so the packages reach PyPI well before the docs go live).

The styling of the documentation is taken from the `master` branch. For more details see
[generate.sh](scripts/generate.sh).

### Recovering a stuck release
Both downstream workflows key off the tag, so a release that stalled can be resumed by hand:

* if the tag was never pushed, check out the `Release X.Y.Z` commit on `master`, tag it `vX.Y.Z`, and push the
  tag to the gooddata/gooddata-python-sdk repository (e.g. `git push <remote> vX.Y.Z`)
* if only the documentation failed, dispatch [Netlify Deploy](.github/workflows/netlify-deploy.yaml) manually;
  it does not need the tag

The tag has to be pushed with a personal access token. GitHub does not trigger workflows from pushes made with
the default `GITHUB_TOKEN`, so a tag pushed by a workflow using it would silently start nothing.

## Maintained release lines
A maintained line gets patch releases for security fixes and critical bugs, and nothing else: no features and no
dependency upgrades beyond what the fix itself needs. A patch only carries fixes that are already on `master`.

The list of maintained lines is the matrix in
[Maintained release lines CI](.github/workflows/maintained-lines-ci.yaml), which runs each line's unit tests and master's build
steps every Monday on its newest `rel/LINE.*` branch. A failure there means the line's CI has rotted; fix it then, not during an
urgent patch. To start or stop maintaining a line, add it to or remove it from that matrix and to the table below.

| Line | Maintained since | End of support | Notes |
|------|------------------|----------------|-------|
| 1.69 | 1.69.1 (2026-12-11) | not decided yet | Ships `meteorjson[orjson]`, which its maintainers support only until 2027-05-31; the line needs a patch moving off the orjson API before then. |

## How to patch an already released version
Use this whenever a release must contain a specific fix and *not* everything currently on `master` — whether
that is an old line (1.60 while `master` is at 1.73) or the newest one.

Do **not** use the [Bump version & trigger release](.github/workflows/bump-version.yaml) workflow for this. Its
last step is `git checkout master && git merge`, which would drag the old code and version numbers onto
`master`. Its `patch` bump type means "release master as a patch", not "patch the released line".

**Prerequisite:** the fix is already merged to `master`. The patch branch is never merged back, so this is what
keeps the fix from being lost in the next release.

1. **Prepare it.** Dispatch [Prepare patch release](.github/workflows/prepare-patch-release.yaml) with the line
   (`1.60`) and the commits on `master` to backport, oldest first; a PR's merge commit is fine. It takes the
   newest released `v1.60.*` tag as the base, so an already patched line keeps its earlier fixes, and the next
   patch version of that base (`v1.60.2` gives `1.60.3`). A failed or abandoned run can simply be run again. It creates `rel/1.60.3`, cherry-picks the commits, adds
   the `Release 1.60.3` version bump made with the uv version the line requires, and opens the pull request
   `patch/1.60.3` → `rel/1.60.3`. If a commit does not apply cleanly, it stops: backport [by hand](#by-hand).

2. **Review and merge the pull request.** The [pre-merge pipeline](.github/workflows/pre-merge.yaml) runs on it
   because it triggers on `rel/**`. If it fails for reasons unrelated to the fix, the line's CI has rotted; fix
   that on the same pull request (see [old-line pitfalls](#old-line-pitfalls)).

3. **Release it.** Dispatch [Build Python Package and Create Release](.github/workflows/build-release.yaml) with
   `RELEASE_TYPE=patch` and `BRANCH_NAME=rel/1.60.3`. It checks that the branch carries the `1.60.3` version,
   creates the `v1.60.3` tag, and publishes exactly like a regular release.

Do not push a patch tag yourself. A tag pushed with your credentials starts the workflows as they exist *at that
tag* — the release line's own, older copies. The workflow creates the tag with `GITHUB_TOKEN`, which starts
nothing, and runs master's copy instead. Three things then differ from a regular release, and
[release-tag-checks](.github/actions/release-tag-checks/action.yaml) handles all of them: the GitHub release does
not take the "Latest" badge from the newest version, its changelog covers only the patch (from the previous tag
by version, `v1.60.2`, not from whichever tag was pushed last), and the documentation is not rebuilt.

If a patch release does take the "Latest" badge, untick "Set as the latest release" on its GitHub release by hand.

### By hand
When *Prepare patch release* cannot cherry-pick a commit cleanly, do its steps yourself and then continue with
step 2 above:

```bash
git fetch <remote>
git checkout -b patch/1.60.3 v1.60.2                      # the newest release of the line
git push <remote> v1.60.2^{commit}:refs/heads/rel/1.60.3
git cherry-pick -x <sha-on-master>                       # -m 1 for a merge commit; resolve conflicts
uv sync --only-group release --locked                    # with the uv version the line requires
uv run python ./scripts/bump_doc_dependencies.py 1.60.3
make release-ci VERSION=1.60.3
git add -A && git commit -m "Release 1.60.3"
git push <remote> patch/1.60.3                           # open the PR into rel/1.60.3
```

The bump goes through the pull request too: `rel/*` branches are protected and require the `status-check` check.
The bump commands mirror the bump steps of [bump-version.yaml](.github/workflows/bump-version.yaml) and
[prepare-patch-release.yaml](.github/workflows/prepare-patch-release.yaml); if those workflows gain or reorder a
step, update this block with them. Run them on the line's checkout: like the prepare workflow, they use the line's
own scripts and Makefile, not master's.

A patch release runs master's [build-release.yaml](.github/workflows/build-release.yaml) against the line's tree,
so every change to how master builds or publishes has to keep working on the oldest maintained line. The weekly
[Maintained release lines CI](.github/workflows/maintained-lines-ci.yaml) also runs master's build commands on each
line to catch a change that does not.

### Old-line pitfalls
What the first patch (1.69.1) ran into:

* **The line pins an older uv.** `required-version` in its `pyproject.toml` rejects the uv on your machine, and
  the Makefile calls plain `uv`. The workflows install the pinned version on their own; by hand, put a wrapper
  first on `PATH`, e.g. a `uv` script containing `exec uvx -q uv@0.11 "$@"`.
* **The line's CI has rotted.** On 1.69 the test image let the `tox` group install a newer uv over the pinned
  one, and gooddata-eval had no `tox.ini`, so its tests resolved `gooddata-sdk~=1.69.1` from PyPI — which cannot
  exist before the release. Both had already been fixed on `master`; backport such fixes to the line.
  [Maintained release lines CI](.github/workflows/maintained-lines-ci.yaml) exists to catch this earlier.
* **PyPI's index lags.** For a few minutes after publishing, the JSON API shows the new version while installers,
  which read the simple index, still cannot resolve it.

### What the documentation will show
The docs site keeps the four newest release branches, sorted by `major.minor`, and a section is named after the
`major.minor` only. Consequences worth knowing before someone goes looking:

* A patch never publishes its own documentation — its tag starts no docs deploy, and the deploy is gated on the
  tag being on master anyway. `rel/1.72.1`
  does take over the `1.72` section from `rel/1.72.0`, but only at the next deploy from master: the following
  release, or a manual dispatch of [Netlify Deploy](.github/workflows/netlify-deploy.yaml) if you need it
  sooner.
* Both branches still occupy a slot of the four, so one patch inside the window drops the site from four
  displayed versions to three.
* Patching an old line (`rel/1.60.1` while `master` is at 1.73) falls outside the window entirely and never
  appears in the docs.

### How-to dev release
To publish current master as a dev release version, manually run the
[Build Python Package and Create Release](.github/workflows/build-release.yaml) workflow with `RELEASE_TYPE=dev` (the
default; optionally with a different `BRANCH_NAME`). A dev run bumps to the next `N.N.N.devN` version and publishes to PyPI only, with
no GitHub release and no Slack notification. Dev, patch and stable releases share one workflow on purpose: PyPI
shows a "Change of provenance" warning when a release is published from a different workflow file than the
previous one.

### Errors that may appear

* Github release could not be created as the same release already exists.
  Possible Solutions:
   - Delete the release and retry.
   - It's highly probable that also Pypi release exists, so it's easier to bump version and try with higher version tag
* Pypi upload failed with file already exists.
  The file with the same name ever existed, it does not matter that it no longer exists
  (see [the linkded document](https://test.pypi.org/help/#file-name-reuse))
  Possible solutions:
  - It's desirable to have a release in consistent state (all packages of the given version updoaded in pypi),
    so in case there was partial success, please upload rest of packages manually as described in
    [packaging documentation](https://packaging.python.org/en/latest/tutorials/packaging-projects/#uploading-the-distribution-archives)
    Credentials were distributed though LastPass
  - Another solution is to bump version and create new release

## readthedocs integration
Repository is integrated with readthedocs pages. Currently, we have set up three separate documentation projects:
- gooddata-sdk
- gooddata-pandas
- gooddata-fdw

The setup requires special configuration in project advanced settings:
- Field requirements file - set to `<project>/docs/requirements.txt`
- Field Python configuration file - set to `<project>/docs/conf.py`

Project environment variable `CWD_TO_ROOT_RELATIVE` must be set to `.` with public access.

### Webhooks to github
User used to create project integration must have admin rights to the repository and OAuth to organization must be
permitted. If any of it is missing, readthedocs will not be able to set up webhooks in the repository. Once webhooks
are created, user admin rights to repository can and should be revoked.

### Webhooks alternative
Even if webhooks are currently in use, they could be replaced with github action https://github.com/dfm/rtds-action.
Github action together with github-vault integration would make possible to maintain readthedocs setup without help of
other teams.
