# Publishing checklist

Nothing in this repository has been published. These are the manual steps to
publish later. Run them from the repository root. Each step is a deliberate
decision; none of them is automated.

Sources checked: https://hacs.xyz/docs/publish/integration and
https://hacs.xyz/docs/publish/include (read 2026-11-29).

## 0. Before publishing

- [ ] Run the local gate: `scripts/gate.sh` (must be green).
- [ ] Verify the items in "Verify on a real Home Assistant" in the build
      report (Matter runtime data path, commissioning window, View Only role).
- [ ] Pin every GitHub Action to a full commit SHA. Search for
      `TODO_PIN_SHA` in `.github/workflows/` and replace each `@tag` or
      `@branch` with `@<40 character SHA>  # <tag>`. Look up a SHA with, for
      example:

      ```bash
      git ls-remote https://github.com/actions/checkout refs/tags/v4
      git ls-remote https://github.com/actions/setup-python refs/tags/v5
      git ls-remote https://github.com/home-assistant/actions refs/heads/master
      git ls-remote https://github.com/hacs/action refs/heads/main
      ```

      For annotated tags use the peeled `^{}` line. Commit the change.
- [ ] Confirm `custom_components/unifi_matter_sync/manifest.json` has
      `"version": "0.1.0"`; the release tag must be `v0.1.0`.

## 1. Create the GitHub repository

```bash
gh repo create somecatguy/ha-unifi-matter-sync \
  --public \
  --description "Home Assistant integration that reports Matter Thread devices missing in UniFi Network (report only)" \
  --homepage "https://github.com/somecatguy/ha-unifi-matter-sync" \
  --source . \
  --remote origin

gh repo edit somecatguy/ha-unifi-matter-sync \
  --enable-issues \
  --add-topic home-assistant \
  --add-topic hacs \
  --add-topic hacs-integration \
  --add-topic matter \
  --add-topic thread \
  --add-topic unifi

git push -u origin main
```

(If the local branch is called `master`, run `git branch -m main` first.)

## 2. Wait for CI

```bash
gh run list --repo somecatguy/ha-unifi-matter-sync
gh run watch --repo somecatguy/ha-unifi-matter-sync
```

All of Validate (hassfest and HACS action), Lint and Tests must pass with no
ignores. The HACS action checks the repository description, topics, issues,
brand images and `hacs.json`, so it can only pass after step 1.

## 3. Tag and release v0.1.0

HACS requires a full GitHub release (not only a tag) created after the
Actions pass. `zip_release` is not used: HACS downloads the
`custom_components/unifi_matter_sync/` folder directly.

```bash
git tag -a v0.1.0 -m "v0.1.0: report-only release"
git push origin v0.1.0
gh release create v0.1.0 \
  --repo somecatguy/ha-unifi-matter-sync \
  --title "v0.1.0" \
  --notes "First release. Report only: compares Matter Thread devices in Home Assistant with UniFi Network and reports what is missing. Never writes to UniFi and never deletes anything."
```

For later releases: bump `version` in `manifest.json`, commit, wait for CI,
then tag `vX.Y.Z` with the same number and create the release.

## 4. Add as a HACS custom repository

In Home Assistant: HACS > menu > Custom repositories > add
`https://github.com/somecatguy/ha-unifi-matter-sync`, type Integration.
Install, restart Home Assistant, then add the integration.

## 5. Optional: submit to the HACS default list

Only after the repository has been public, stable and passing for a while.

1. Check again that the HACS action and hassfest pass with no ignores, the
   repository has a description, issues enabled and topics, the license is
   detected by GitHub as MIT, and there is at least one full release.
2. Fork and branch:

   ```bash
   gh repo fork hacs/default --clone --remote
   cd default
   git checkout -b add-ha-unifi-matter-sync
   ```

3. Edit the file named `integration` and insert
   `"somecatguy/ha-unifi-matter-sync"` in **alphabetical order** (not at the
   end). Keep the JSON valid and sorted.
4. Commit, push and open the pull request from the personal account (not an
   organization) so maintainers can edit it:

   ```bash
   git commit -am "Add somecatguy/ha-unifi-matter-sync"
   git push -u origin add-ha-unifi-matter-sync
   gh pr create --repo hacs/default --fill
   ```

5. Fill out the pull request template completely. Review can take months.

## Rollback

- Unpublish a bad release: `gh release delete vX.Y.Z` and
  `git push origin :refs/tags/vX.Y.Z` (only if nobody depends on it).
- Remove the integration from Home Assistant and HACS as described in the
  README.
