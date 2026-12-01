# Sleepy devices

How to add a sleepy or battery device (for example a smoke sensor) to UniFi by hand, with the read only guide. [Back to the README](../README.md)

## Why they are skipped

Sleepy devices (devices that report they sleep, and the models listed under
**Sleepy models** in the options) answer only for a short time after they
wake. Bulk reports skip them, and write runs add them only when targeted with
`device_id`. The report row says:

> sleepy; use manual share, guide available: unifi_matter_sync.guide_sleepy_device

How a device is detected as sleepy, from what it reports:

- Thread RoutingRole (0/53/1) of Router, Leader or REED: never sleepy, even
  with a backup battery.
- RoutingRole SleepyEndDevice: sleepy.
- Otherwise an ICD Management attribute on the root endpoint: sleepy.
- A battery in the Power Source cluster counts only when no RoutingRole is
  known.

## The guide service

`unifi_matter_sync.guide_sleepy_device` takes one device (`device_id`) and
returns its answer in the service response only. It is an admin service.
Call it from **Developer tools > Actions** with "Return response" on:

```yaml
action: unifi_matter_sync.guide_sleepy_device
data:
  device_id: your_device_id
```

The guide is read only. It:

- opens no commissioning window and revokes none;
- never generates, requests, logs, stores, returns or shows a pairing code;
- sends UniFi only the read requests a report sends (sysinfo, the active
  client list and the Matter node list), never an add;
- reads the device's fabric table like a manual report does (a read sent
  to the device, see [Stale UniFi fabric](stale-fabric.md));
- changes nothing: no mapping is learned or dropped, no add record or
  pending attempt is written or cleared, no repair issue is created or
  removed, the report notification stays as it is.

It shows its answer as a persistent notification of its own, "UniFi Matter
Sync: add NAME by hand" (or "no guide for NAME"), and returns the same text
in the response: `eligible`, `reason`, `message`, `steps`, `time_limits`,
`commissioning_window_seconds`, `if_rejected`, `confirm_afterwards`, `notes`
and `docs`.

## When the guide applies

The guide builds a targeted report for the device with the same evidence
rules as the report and the write run. It gives steps only when all of these
hold:

- the device is sleepy and available in Home Assistant;
- it is **confirmed missing**: state `missing`, not `missing_unconfirmed`
  (the UniFi Matter node list was read and no other evidence says UniFi may
  have it), not `present_offline` and not `stale_unifi_fabric`;
- it has no add record, no pending add attempt (resolved or not), no stored
  mapping and no manual mapping;
- Home Assistant confirms it uses Thread, and it has a free fabric slot when
  it reports its fabric counts;
- the UniFi Network version is tested or allowed for reports, and Home
  Assistant's Matter fabric is known and matches the stored records.

Otherwise `eligible` is false and `reason` says why:

| Reason | What to do |
|---|---|
| `not_sleepy` | Use the report and write mode for this device |
| `unavailable` | Wake the device, wait until Home Assistant shows it as available, call the guide again |
| `not_missing` | The report shows another state (for example matched); nothing to add |
| `present_offline` | UniFi lists a node of this model without a live client; check the UniFi Matter device list |
| `stale_unifi_fabric` | Fix the stale fabric first, see [Stale UniFi fabric](stale-fabric.md) |
| `missing_unconfirmed` | The absence is not proven; check the UniFi Matter device list, map it manually if UniFi has it |
| `manual_mapping`, `stored_mapping` | A mapping points at a client UniFi does not list; check UniFi, then fix the mapping |
| `add_record` | An earlier add is recorded; check UniFi, clear the record only if you removed the device on purpose |
| `pending_attempt` | An earlier attempt may still be in UniFi; check UniFi, then clear pending attempts for this device |
| `thread_not_confirmed` | Home Assistant does not confirm Thread; the guide does not apply |
| `fabrics_full` | The device has no free fabric slot; free one in Manage fabrics, never Home Assistant's own |
| `report_blocked` | The report could not run (untested version, unknown or changed Matter fabric); the message says which |
| `not_evaluated` | The report did not evaluate the device; run the report and check its row |

## The manual add, step by step

1. Open the UniFi Network application and Home Assistant side by side, and
   have the device at hand.
2. Wake the device right before you share it, usually by pressing its
   button. Check its manual first: on some devices, for example smoke
   sensors, the button also runs a loud test alarm.
3. In Home Assistant open **Settings > Devices & services > Matter**, then
   the device page. In the Matter section choose **Share device**. Home
   Assistant opens a commissioning window and shows a pairing code. This is
   your action in Home Assistant's own UI; the integration never sees the
   code.
4. In the UniFi Network application choose **Add Device**, then **Matter**,
   and enter the code. Do it right away.
5. Keep the device awake until UniFi reports the add as done. If the window
   closes first, start again at step 2; Share device gives a new code.

### Time limits

The commissioning window lasts about 300 seconds (5 minutes) by default and
then closes by itself. The device must be awake while UniFi commissions it;
a sleepy device may fall asleep within seconds, so wake it again if UniFi is
still working.

### If UniFi shows COMMISSIONING_REJECTED

The device most likely still holds a stale UniFi fabric from an earlier
pairing. Do not retry right away. Check the UniFi Matter device list first.
Only if the device is not there, open the device page in Home Assistant,
choose **Manage fabrics** and remove only the entry of Ubiquiti Inc. (or
labelled UniFi), never Home Assistant's own fabric or another ecosystem's.
Then run the report and start again. See [Stale UniFi fabric](stale-fabric.md).

When the guide could not read the device's fabric table (it may have been
asleep), the response has a note: a stale UniFi fabric cannot be ruled out.

If UniFi shows `FAILED` or a timeout instead, the device was probably
asleep, or UniFi cannot reach it; see
[Network requirements](troubleshooting.md#network-requirements).

### Confirm afterwards

Run the report for this device: call `unifi_matter_sync.sync` with the
device as `device_id` (the bulk report skips sleepy devices). The device
should show as matched. If it still shows as missing, UniFi may list it
under another name (often "Node N"); map it manually in the options.

## What is verified

The guide's checks and texts are covered by tests against fakes only:
eligible and refused devices, no window, no code and no UniFi add request,
admin only, no state change and sanitised names. The UI paths (Share device
in Home Assistant, Add Device and Matter in UniFi Network 11.0.104) and the
wake behaviour of real sleepy devices have not been verified live with this
guide. Whether a given device stays awake long enough for UniFi depends on
the device.

## Related

[Write mode](write-mode.md), [Troubleshooting](troubleshooting.md),
[Stale UniFi fabric](stale-fabric.md), [States and outcomes](states-and-outcomes.md).
