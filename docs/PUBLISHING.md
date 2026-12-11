# Publishing checklist

All versions are published from `main`. Version 0.2.0 added the opt in write
mode, and 0.2.1 is a documentation only release (UniFi account permissions).
Version 0.4.0 adds an optional automatic sync (off by default, at most one
device per run in write mode api, adds pause after any failure). Version
0.3.1 also reads the UniFi Matter node list in every report and
treats a commissioned node without a live Thread client as presence
(present_offline), after a live write tried to add a device UniFi already
listed. Version 0.3.0 adds automatic matching by IPv6 address (never stored, derived
again each run), the window_failed and missing_unconfirmed outcomes, the
demotion of stored mappings that address evidence contradicts, and a
commissioning window fixed at the Matter server default of 300 s, always
opened with default arguments (the timeout field is removed).
These are the manual steps to publish. Run them from the repository root. Each
step is a deliberate decision; none of them is automated.

Sources checked: https://hacs.xyz/docs/publish/integration and
https://hacs.xyz/docs/publish/include (read 2026-11-29).

## 0. Before publishing

- [ ] Run the local gate: `scripts/gate.sh` (must be green).
- [ ] Verify the items in "Verify on a real Home Assistant" in the build
      report (Matter runtime data path, commissioning window, View Only role).
- [ ] For 0.2.0 also verify write mode live, with one device you can easily
      re-pair (the UniFi role Site Admin is already verified to send the add
      request with a fake code; check it also completes a real add), that the
      11 digit manual code is accepted (the QR payload is never sent), what
      UniFi reports when the device has no free fabric slot, and whether the
      commissioning window revoke works (log says "revoked" or "revoke
      unsupported"). Also check whether the matter/nodes `client_id` equals
      the active client list id (if not, added devices keep showing as
      missing), whether the fabric table
      attributes 0/62/2 and 0/62/3 are present in Home Assistant, and the
      real `created_at` clock against Home Assistant's clock (reconcile by
      time needs them to agree). Until then keep the README wording that
      write mode is tested only against fakes.
- [ ] For 0.4.0 verify live before publishing: the Automatic sync toggle
      and interval appear in the options Settings step; the first automatic
      run fires about 5 minutes after switching it on and then every chosen
      interval; the "Last automatic sync" sensor updates; after a failed
      automatic add, adds pause (repair issue "Automatic adds paused",
      notification with the outcome), reports keep running, and switching
      the toggle on again resumes.
- [ ] For 0.3.1 verify live before publishing: a report shows the device
      UniFi lists in Settings > Matter without a live client (the plug from
      the failed write) as present_offline, `orphan_nodes` is above zero and
      `node_list_available` is true; and whether the Matter node list read
      works with the View Only role (if not, the report must still work and
      say "UniFi Matter node list not available").
- [ ] For 0.3.0 verify live before publishing (live-sensitive, not yet
      verified live):
      - Run a report and read the `ipv6_evidence` counts in the response
        (or the "IPv6 evidence for N of M Matter nodes and K of L UniFi
        clients" line in the notification). N of 0 means Home Assistant has
        no readable NetworkInterfaces (0/51/0) for the nodes, or the address
        encoding guess was wrong. K of 0 means UniFi lists no addresses.
      - If N and K are above zero but no row says "via ipv6", compare one
        device by hand: its addresses in the Home Assistant Matter device
        diagnostics against the UniFi client details, to see whether the
        encoding, the Thread interface type or the exclusions are wrong.
      - Check that identical devices (the G95 and G60 bulbs) are matched
        "via ipv6", that no row says "stored mapping contradicts address
        evidence" unexpectedly, and which rows are `missing_unconfirmed`.
      - Check that a write run opens the commissioning window with the
        default arguments (fixed 300 s) without the unexplained `UnknownError`
        seen once with an explicit timeout, and what a failure shows (`window_failed`, the
        class name and any error code in the log).
      Until then keep the README wording that these areas are live-sensitive
      and not yet verified live.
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
- [ ] Confirm `custom_components/unifi_matter_sync/manifest.json` and
      `pyproject.toml` have the version being released (currently
      `"version": "0.4.0"`); the release tag must match, for example
      `v0.4.0`.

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

For later releases: bump `version` in `manifest.json`, `pyproject.toml` and
`tests/test_repo_hygiene.py`, commit, wait for CI, then tag `vX.Y.Z` with the
same number and create the release.

Example (the 0.2.0 release, already published):

```bash
git tag -a v0.2.0 -m "v0.2.0: opt in write mode"
git push origin v0.2.0
gh release create v0.2.0 \
  --repo somecatguy/ha-unifi-matter-sync \
  --title "v0.2.0" \
  --notes "Adds an opt in write mode: the sync service can add Matter Thread devices reported as missing to UniFi Network, one at a time, with dry_run false and confirm true. Report only stays the default. Write mode is tested only against fakes and a captured request shape. Never deletes anything."
```

## 4. Add as a HACS custom repository

The integration is now in the HACS default catalog, so users find it by
searching HACS. To test an unreleased fork or branch instead: HACS > menu >
Custom repositories > add the repository URL, type Integration.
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

- Roll forward. Publish a new patch version that reverts the change: revert
  the commit on `main`, bump the version as in step 3, wait for CI, then tag
  and release the new `vX.Y.Z`. Releases and tags are immutable once
  published (immutable releases will be enabled), so a published release or
  tag is never deleted or moved.
- Remove the integration from Home Assistant and HACS as described in the
  README.
