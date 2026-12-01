# Write mode

How the opt in write mode adds missing devices to UniFi, and every guard around it. [Back to the README](../README.md)

Write mode is off by default (`report_only`). It needs write mode `api` in the
options and at least the **Site Admin** role for the UniFi account (see
[UniFi account and permissions](unifi-account-permissions.md)). The general
guards (allowlisted client, pinned TLS, write latch, store reset guard) are in
the [Safety model](safety-model.md).

Write mode has been verified live on one setup (UniFi Network 11.0.104), see
[Known limitations](known-limitations.md) for what is and is not proven. Keep
it at one device per run until you have seen it work on your own console.

## What a write run does

- One device per run by default (`max_devices: 1`, at most 10), strictly one
  at a time, mains powered devices first.
- Only devices in state **missing** are added. Ambiguous and skipped devices
  never are. Sleepy devices are only added when targeted with `device_id`.
  To add one by hand instead, the read only guide in
  [Sleepy devices](sleepy-devices.md) checks it and lists the steps.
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
  manually if it is still in UniFi. The opt in setting **Add devices again
  that disappeared from UniFi** changes this for a device with an add record
  that is `missing` with IPv6 evidence of its own, under strict conditions:
  see [Automatic sync](automatic-sync.md#adding-devices-again-that-disappeared-from-unifi).
  A device with a manual mapping is never added again.
- A device whose NetworkCommissioning feature map does not confirm Thread
  (`thread_not_confirmed`). The report still treats an unknown transport as
  Thread, as in 0.1.
- A device whose fabric table is full. When Home Assistant knows the device's
  fabric table (SupportedFabrics and CommissionedFabrics) and it is full, no
  window is opened (`fabrics_full`). When those attributes are missing
  nothing is checked.
- A device that UniFi no longer lists but that still holds UniFi's fabric
  (`stale_unifi_fabric`); see [Stale UniFi fabric](stale-fabric.md).
- A device whose fabric table could not be read right before the window
  (`fabric_unknown`): the read failed or timed out, the device was
  unavailable, the answer could not be parsed, or the Matter server has no
  `get_matter_fabrics` and only the fabric filtered cache is there. Unknown
  is never taken as proof that UniFi's fabric is absent. Nothing is opened
  or sent, nothing stays pending and the run goes on with the next device.
- Devices that are ambiguous, skipped, `present_offline` or missing with the
  note `missing_unconfirmed`.

## Checks right before the add

Right before opening a window the device is matched again, with the same
rules as a report (manual and stored mapping, IPv6 evidence, name, vendor
and model, the orphan rule and the fabric rule, see
[How devices are matched](matching.md)), against fresh data:

- a fresh UniFi client list and a fresh UniFi Matter node list. The node list
  is read strictly: if it cannot be read the run stops with `error` (or
  latches write mode), so the orphan rule always runs on this last match.
  The same list is used for the check that no other add is queued or
  commissioning;
- the device's fabric table, read again from the device without the cache.
  The window opens only when that read succeeded and shows no UniFi fabric.

The device is added only when this last match is still plain `missing`
(and not `missing_unconfirmed`). If it is now `matched`, `present_offline`,
`ambiguous`, `stale_unifi_fabric` or `missing_unconfirmed`, no window is
opened.

This is only as good as UniFi's data. A device someone added in the UniFi UI
that UniFi lists as "Node N" without a usable vendor, model or client id can
slip past, and the matcher has no other evidence for it, so it would cost a
window and UniFi decides what happens. Whether UniFi's records carry the
fields the orphan rule needs is not verified live (see
[Known limitations](known-limitations.md)).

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
  (`window_failed`) or cancellation aborts the rest of the run.
- The commissioning window is revoked only when UniFi provably did not take
  the add: this run opened the window, the add request was not processed
  (nothing was sent, the connection was never established, a 401 whose
  re-login was throttled, 403, 404, 405, 429 or another 4xx) and the window
  has not expired yet. Once the request may have reached UniFi (queued,
  commissioning, FAILED, a timeout, a lost response or any unknown outcome),
  the window is left to expire by itself (at most 300 seconds). Per the
  Matter specification (RevokeCommissioning, Administrator Commissioning
  cluster) a revoke also aborts an armed fail safe, so it could
  abort a commissioning UniFi has started. The revoke is best effort and
  takes at most 10 seconds. python-matter-server has no revoke method of its
  own, so it is sent as an AdministratorCommissioning RevokeCommissioning
  command through `send_device_command`, which needs the CHIP cluster
  objects that Home Assistant's Matter integration installs. The log says
  "revoked", "revoke unsupported: no revoke command available" (no way to
  send it), "revoke not needed: window already closed" or "revoke failed"
  with the error class; when the window is left alone it says "window left
  to expire by itself".
- After UniFi reports FAILED, the device is not tried again for 30 minutes.
  When the add may have reached UniFi but the outcome is unknown (timeout,
  lost response, auth error while waiting, cancellation), the device stays
  blocked. A later run resolves it from the UniFi node list, by the node id
  UniFi returned, or else by a node whose `created_at` lies between 2
  minutes before the attempt and the window plus 90 seconds after it **and**
  whose masked setup code (UniFi shows `*******` and the last four digits)
  ends in the digits of the code that was sent. The comparison uses a keyed
  hash held in memory only: the digits are never stored, logged or shown.
  So a device someone adds by hand meanwhile is not taken for this one.
  Several matching nodes, a node without a plausible millisecond
  `created_at`, or a restart of Home Assistant before the outcome was found
  (the comparison value is gone then) keep it blocked.
- An unresolved attempt without a UniFi node id is released automatically
  only when it provably never reached UniFi: either Home Assistant stopped
  before the code was handed to the UniFi client (released once the window
  and 30 seconds are over), or the add request may have been sent but, one
  hour after the window, grace and slack ended, the UniFi node list is
  readable, every node in it has a plausible `created_at`, none was created
  during the attempt, and the device's fabric table was read without UniFi's
  fabric. The log then says "Pending add attempt released" with the reason.
  A released device is checked like any other before a new window (fresh
  fabric read, strict node list), so a release alone never adds anything.
- "Clear pending add attempts for these devices" in the options lifts the
  block for the devices you pick only. Use it after checking the UniFi UI
  when an attempt stays blocked, for example after a restart.

## After a successful add

When UniFi reports success, a permanent add record (UniFi node id, time,
Network version) is stored, plus the mapping to the UniFi client id when
UniFi gives one. **What is guaranteed:** that device is never added again
automatically, unless you switched on **Add devices again that disappeared
from UniFi** (off by default; a successful re-add then replaces the record).
**What is not:** that the next report shows it as matched.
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

## Removing a stale UniFi fabric is separate

Write mode only ever writes to UniFi. It never removes a fabric, also not
for a `stale_unifi_fabric` device. The **one feature that changes a device**
is the separate `remove_stale_fabric` action: it needs its own option,
**Allow stale fabric removal (cannot be undone)** (off by default), works on one named
device per call with `dry_run: false` and `confirm: true`, re-checks that
the device is `stale_unifi_fabric` in that call and removes only the one
fabric with UniFi's vendor id, never Home Assistant's own. It does not need
write mode `api` and sends nothing to UniFi except the reads that prove the
absence. A removed fabric cannot be restored: UniFi then has to add the
device again. It is never run by a write run or by the automatic sync.
Details and every guard: [Stale UniFi fabric](stale-fabric.md#guarded-removal-with-the-remove_stale_fabric-action).

## Names are separate

Write mode adds devices. Copying a Home Assistant name to a UniFi node is the
separate, opt in `sync_names` action, see [Name sync](name-sync.md). It uses
the same write mode, latch and write lock, but a run never adds a device and
an add never renames one.

## Related

[States and outcomes](states-and-outcomes.md), [Automatic sync](automatic-sync.md),
[Configuration](configuration.md), [Troubleshooting](troubleshooting.md).
