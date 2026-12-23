# Compatibility

What has been verified live, what is unverified and what is known not to
work. [Back to known limitations](known-limitations.md)

**Everything not listed under "Tested" is untested.** An untested setup may
work, may only report, or may be blocked by the version gate (see the
[Safety model](safety-model.md)). Please tell us what you find with the
compatibility report issue template.

## Tested

All of this was verified live on one install. It is one setup, not a
guarantee for others.

| Area | What | Result |
|---|---|---|
| UniFi Network | 11.0.104 on a UCG Ultra | Report and write mode verified |
| Home Assistant | 2026.10 | Verified |
| Matter plug | IKEA TOFSMYGGA | Added to UniFi end to end (by a manual run, and again by the scheduled sync) |
| Matter bulb | IKEA KAJPLATS | Added to UniFi end to end (by the scheduled sync) |
| Identical bulbs | Same vendor, model and name | Told apart by their IPv6 addresses and matched |
| Matter smoke sensor | HEIMAN, battery powered and sleepy | Skipped by design, never added |
| Wi-Fi plug | Shelly | Not applicable: it is not a Thread device, so it is not part of the comparison |

Notes:

- The scheduled sync added one device per run, after the debounce, see
  [Automatic sync](automatic-sync.md).
- Stale Ubiquiti fabrics on a device had to be removed by hand before an add
  worked, see [Stale UniFi fabric](stale-fabric.md).
- IPv6 matching was verified on one install, see
  [Known limitations](known-limitations.md).

## Checked automatically

The UniFi Network versions in the table below passed an automatic
certification run on the maintainer's console. That tool is not part of this
repository, and no version has been added this way yet. Reports and write
mode run on them without the untested version toggles. The run checks
that every list the integration reads parses with the integration's own code,
that the Network web UI declares the same Matter node statuses, error codes
and requests as the last checked version, and that a fake pairing code ends as
FAILED with COMMISSIONING_REJECTED. The run then renames and removes that node
again (the integration itself never removes anything).

**Certification does not prove that adding a real device works.** No real
device is commissioned. If an add fails on one of these versions, please open
a compatibility report.

<!-- BEGIN checked versions -->
| UniFi Network | Checked on | Result |
|---|---|---|
<!-- END checked versions -->

## Reports verified

On the UniFi Network versions in the table below, only the reads are
verified: raw responses of every list the integration reads were captured
from a real console of that version, sanitized, and committed as test
fixtures. The tests parse them with the integration's own code and check that
every key the parser reads is present, compared key by key with the tested
version.

Reports run on these versions without the untested version toggle. **Writes
are not verified on them.** An add, a name change or a stale fabric removal
still needs "Allow writes on an untested UniFi Network version", and the
toggle counts only when it is bound to exactly the running version. Only the
options bind it: when you switch it on there, the console version is read and
shown, and the toggle is bound once you confirm that version. If the version
cannot be read, the toggle stays off. An automatic sync never binds it, so
it never starts writing just because a version moved into this tier. A toggle
that was on before this rule shows as off: switch it on again and confirm the
version.

No version is listed yet. A version is added only together with its sanitized
raw capture fixtures and the key set comparison.

| UniFi Network | Captured on | Result |
|---|---|---|

## Unverified

Not shown to work or to fail. Details are in
[Known limitations](known-limitations.md).

- UniFi Network versions other than 11.0.104. The versions under
  [Checked automatically](#checked-automatically) passed the API checks only;
  adding a real device is not verified on them. On the versions under
  [Reports verified](#reports-verified) only the reads are verified.
- Consoles other than the UCG Ultra.
- Home Assistant versions other than 2026.10 (2026.10.0 is the minimum the
  integration declares).
- Matter device types and vendors other than the ones in the table above.
- Whether UniFi accepts the `MT:` QR payload (only the 11 digit manual code is
  sent).
- A device with no free fabric slot, the lost response and reconcile paths on
  a real console, and revoking the commissioning window on your Matter server
  version.
- The default argument commissioning window call, see the window notes in
  known limitations.

## Known not to work

- A self hosted UniFi Network application: only UniFi OS consoles are
  supported.
- Devices that are not on Thread, such as Wi-Fi devices: they are outside the
  comparison.
- Sleepy battery devices in bulk reports and adds: they are skipped by design.

## Not yet verified live

- More than one UniFi console or site per Home Assistant: supported since
  issue 16 with a Thread network scope per entry, tested with fakes only.
  See [More than one UniFi console or site](multiple-consoles.md).

## Report your result

Use the compatibility report issue template on GitHub. Remove names,
addresses, codes and fingerprints first. The
[diagnostics download](troubleshooting.md#diagnostics-bundle) is redacted
and safe to attach.
