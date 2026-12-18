---
name: new-release
description: Step-by-step guide for shipping a new version of SatLit. Use this skill whenever changes are ready to be released to users — it covers versioning, README review, pushing to main, the vX.Y.Z git tag and the GitHub Release.
---

# Release Skill

Follow these steps in order every time a new version is shipped.

## How versioning works in this repo

Two things must always agree:

- **`VERSION` file** (e.g. `0.7.2`) — the single source of truth. The app reads it for the version shown in Settings and for the auto-update check, which compares the local `VERSION` with `VERSION` on `origin/main`.
- **Git tag `vX.Y.Z`** (e.g. `v0.7.2`) — a permanent label on the commit where `VERSION` says `X.Y.Z`. GitHub builds the Releases list and the "Latest" badge from these tags.

Tags are never edited or moved: every release gets a new tag. `tests/test_version.py` fails if `VERSION` is not plain `X.Y.Z`, if it is older than the latest tag, or if any tag sits on a commit whose `VERSION` differs. The `Release` GitHub Action (`.github/workflows/release.yml`) runs on every pushed `v*.*.*` tag: it fails if the tag does not match `VERSION`, and creates the GitHub Release with generated notes if none exists yet.

---

## 1. Confirm the next version number

Read the current version:

```bash
cat VERSION
```

Ask the user: **"The current version is X.Y.Z — what should the next version be?"**

Wait for confirmation before proceeding. Do not assume a version bump on your own.

Use semantic versioning:
- **Patch** (X.Y.**Z**) — bug fixes, small tweaks, no new features
- **Minor** (X.**Y**.0) — new features, backward-compatible
- **Major** (**X**.0.0) — breaking changes or major redesigns

---

## 2. Review the README

Read `README.md` in full. Cross-reference it against all changes being released and ask yourself:

- Does the **Features** section reflect new or removed functionality?
- Does the **Datasets** table need a new row?
- Does the **Roadmap** have items that are now completed and should be checked off?
- Does the **Usage / Workflow** section still accurately describe the steps?
- Does the **Architecture** section still reflect the actual structure?

If any section is stale or missing coverage of the new changes, summarize exactly what you plan to change and ask for approval before editing. If nothing needs changing, say so and skip README edits.

---

## 3. Bump the VERSION file

Update `VERSION` to the confirmed version number (plain text, no `v` prefix, no extra whitespace or trailing newline):

```bash
printf '0.2.0' > VERSION
```

Then run the version tests:

```bash
python -m pytest tests/test_version.py -q
```

They must pass before continuing. Run the full suite (`python -m pytest -q`) as well when the release includes code changes.

---

## 4. Stage and commit

Stage only the files changed in this release (be explicit — avoid `git add .`):

```bash
git add VERSION <file1> <file2> ...
```

Write a commit message that:
- Starts with a conventional prefix: `feat:`, `fix:`, `refactor:`, `docs:`, or `release:`
- Clearly describes **what** changed and **why** in plain language
- Does **not** mention AI tools, assistants, or co-authors
- Uses the imperative mood ("add", "fix", "update" — not "added" or "adding")

Example:
```
feat: add auto-update system with one-click restart

Users who cloned the repo are now notified on startup when a new version
is available on main. A single button pulls the latest changes, reinstalls
dependencies, and restarts the server in place.
```

---

## 5. Merge into main

If the work was done directly on `main`, just push it (`git push origin main`) and skip to step 6.

Otherwise, ask for approval before merging. If approved:

```bash
git checkout main
git merge <working-branch> --no-ff -m "release: vX.Y.Z"
git push origin main
```

Stay on `main` — do not switch back to the working branch. Use `--no-ff` to keep the merge history readable.

Then ask if the working branch should be deleted. If yes:

```bash
git branch -d <working-branch>
```

---

## 6. Tag the release and publish it on GitHub

Only after `main` is pushed, and only on the commit where `VERSION` holds the new number. Draft short release notes from the changes since the previous tag (`git log vPREV..HEAD --oneline`): a **What's new** / **Fixed** / **Changed** list in plain language, plus how to update (sidebar update banner or `git pull`). Show the notes to the user and ask for approval before publishing — the tag and release are public.

If approved:

```bash
git tag -a vX.Y.Z -m "SatLit vX.Y.Z"
git push origin vX.Y.Z
gh release create vX.Y.Z --title "vX.Y.Z" --notes-file <notes.md> --latest --verify-tag
```

Write the notes file in a temporary location, not in the repo. Pushing the tag also starts the `Release` GitHub Action; because the release already exists, it only checks that the tag matches `VERSION`.

The user may instead publish from github.com (**Releases → Draft a new release**, new tag `vX.Y.Z` on `main`). That works too, as long as `VERSION` was bumped and pushed first.

If a tag was created on the wrong commit, do not move it: delete the release and the tag (`gh release delete vX.Y.Z --cleanup-tag`, then `git tag -d vX.Y.Z`), fix `main`, and tag again.

---

## 7. Final checks

After publishing, verify:
- `VERSION` on `main` matches the intended version, and `python -m pytest tests/test_version.py -q` passes
- `gh release list` shows `vX.Y.Z` as **Latest**, and the `Release` action run for the tag is green (`gh run list --workflow release.yml --limit 1`)
- The update banner will correctly detect this as a new version for users still on the previous release (their local `VERSION` is lower than `VERSION` on `origin/main`)
- The README reads accurately for a new user seeing the project for the first time
