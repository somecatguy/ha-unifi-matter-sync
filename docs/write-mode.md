# Write mode

How the opt in write mode adds missing devices to UniFi, and every guard around it. [Back to the README](../README.md)

Write mode is off by default (`report_only`). It needs write mode `api` in the
options and at least the **Site Admin** role for the UniFi account (see
[UniFi account and permissions](unifi-account-permissions.md)). The general
guards (allowlisted client, pinned TLS, write latch, store reset guard) are in
the [Safety model](safety-model.md).

Write mode has been tested only against fakes and a captured request shape,
not against a live console, except as described in
[Known limitations](known-limitations.md). Keep it at one device per run until
you have seen it work on your own console.

## What a write run does

- One device per run by default (`max_devices: 1`, at most 10), strictly one
  at a time, mains powered devices first.
- Only devices in state **missing** are added. Ambiguous and skipped devices
  never are. Sleepy devices are only added when targeted with `device_id`.
- Only one write run or share code at a time; a concurrent call is refused.
- If UniFi is already adding a device (queued or commissioning), the run
  refuses before opening any window.

## What is never added

- A device with a manual mapping, a stored mapping or an add record from an
  earlier run, even if UniFi no longer lists that client
  (`mapped_client_absent` or `already_added`). Check the UniFi UI, then fix
  the mapping or pick that device under "Clear add records for these
  devices". The clear only affects the devices you pick, and keeps a mapping
  whose UniFi client is still listed. UniFi usually lists devices added this
  way as "Node N", so a cleared device is not matched by name again; map it
  manually if it is still in UniFi.
- A device whose NetworkCommissioning feature map does not confirm Thread
  (`thread_not_confirmed`). The report still treats an unknown transport as
  Thread, as in 0.1.
- A device whose fabric table is full. When Home Assistant knows the device's
  fabric table (SupportedFabrics and CommissionedFabrics) and it is full, no
  window is opened (`fabrics_full`). When those attributes are missing
  nothing is checked.
- A device that UniFi no longer lists but that still holds UniFi's fabric
  (`stale_unifi_fabric`); see [Stale UniFi fabric](stale-fabric.md).
- Devices that are ambiguous, skipped, `present_offline` or missing with the
  note `missing_unconfirmed`.

## Checks right before the add

Right before opening a window the device is matched again against a fresh
UniFi list. This only catches a device UniFi lists under a mapping or a unique
name, vendor and model. A device someone added in the UniFi UI that UniFi
lists as "Node <id>" without vendor or model is **not** recognised, so it
would cost a window and UniFi decides what happens.

## One request, no retries

- UniFi gets exactly one add request per device. It is never retried
  automatically. If the response is lost, the integration looks for the new
  node in the UniFi node list instead of sending again. The only repeat is
  after a 401, which means UniFi did not process the request.
- The add counts as possibly sent from the moment the request starts, so a
  cancellation while it is in flight keeps the device blocked. Only answers
  that prove UniFi did not process it (connection never established, 401,
  403, 404, 405, 429 or another 4xx) lift the block again.

## Failures and pending blocks

- A failure, timeout, unknown outcome, commissioning window error
  (`window_failed`) or cancellation aborts the rest of the run. The
  commissioning window is revoked (best effort, at most 10 seconds; the log
  only says "revoked" or "revoke unsupported") only when this run opened it,
  and never while UniFi was last seen queueing or commissioning the device,
  not even after the wait timed out; then the window is left to expire by
  itself.
- After UniFi reports FAILED, the device is not tried again for 30 minutes.
  When the add may have reached UniFi but the outcome is unknown (timeout,
  lost response, auth error while waiting, cancellation), the device stays
  blocked with no time limit. A later run resolves it from the UniFi node
  list, by the node id, or by the single new node whose `created_at` lies
  between 2 minutes before the attempt and the window plus 90 seconds after
  it. Several candidates, or any node without a plausible millisecond
  `created_at`, keep it blocked. "Clear pending add attempts for these
  devices" in the options lifts the block for the devices you pick only.

## After a successful add

When UniFi reports success, a permanent add record (UniFi node id, time,
Network version) is stored, plus the mapping to the UniFi client id when
UniFi gives one. **What is guaranteed:** that device is never added again
automatically. **What is not:** that the next report shows it as matched.
That only happens when the UniFi client id from the node list equals the id in
the active client list, which has not been verified; otherwise the device
keeps showing as missing (with `already_added` in write runs) until you map it
manually.

A Matter node that gets a new node id in Home Assistant (for example after
re-pairing it) is treated as a new device.

The add records, pending blocks and the `store_reset` marker belong to the
config entry. **Deleting and re-adding the integration entry loses all of
them**, so the new entry cannot know what was added before. Before you enable
write mode on a re-added entry, review the UniFi Network UI by hand and map
the devices that are already there.

## Fabric slot warning

Matter devices support a limited number of fabrics (often 5). Every device
added to UniFi uses one fabric slot on that device. Check how many fabrics
your devices already use before adding them. What UniFi does when a device has
no free slot has not been verified; it is treated like any other failure and
the UniFi `error_code` is shown.

A device that UniFi no longer lists but that still holds UniFi's fabric is
reported as `stale_unifi_fabric` and never added; see
[Stale UniFi fabric](stale-fabric.md) for the manual fix.

## Related

[States and outcomes](states-and-outcomes.md), [Automatic sync](automatic-sync.md),
[Configuration](configuration.md), [Troubleshooting](troubleshooting.md).
