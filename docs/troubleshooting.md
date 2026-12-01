# Troubleshooting

Common failures, how to fix them, and how to roll back or remove the integration. [Back to the README](../README.md)

Start with the [setup doctor](doctor.md): the **Run setup doctor** button or
the `unifi_matter_sync.doctor` action checks Matter, the UniFi connection, the
account role, write mode and automatic sync read only, and names the page
below that fixes each finding.

## COMMISSIONING_REJECTED on a real add

UniFi accepted the add request but the device refused to join. A likely cause
is a stale fabric: the device still holds a UniFi fabric (vendor name
Ubiquiti) from an earlier pairing, even though UniFi no longer lists the node.
Fix it in Home Assistant: open the device page, open the Matter actions menu,
choose **Manage fabrics** and remove only the stale **Ubiquiti** entry. Never
remove Home Assistant's own fabric or those of other ecosystems. Then run the
report again. See also [Stale UniFi fabric](stale-fabric.md).

## A sleepy or battery device is skipped

Bulk reports skip sleepy devices ("use manual share, guide available").
Call `unifi_matter_sync.guide_sleepy_device` for the device: it checks that
the device is confirmed missing and lists the manual steps (Share device in
Home Assistant, then Add Device and Matter in UniFi), the time limits and
what to do on `COMMISSIONING_REJECTED`. It opens no window and never sees a
code. See [Sleepy devices](sleepy-devices.md).

## Network requirements

For UniFi to commission a device that Home Assistant opened a window on, UniFi
must find the device and reach it over IPv6. The integration cannot check any
of this, and UniFi shows only a failed add (`FAILED`, `COMMISSIONING_REJECTED`
or a timeout) when it does not work.

- **mDNS (DNS-SD).** UniFi looks for the device as a `_matterc._udp` service.
  A Thread device is announced through a Thread border router (its
  advertising proxy or SRP server), so mDNS must pass between the border
  router and the UniFi console. Check that multicast DNS is not blocked or
  filtered between the VLANs involved.
- **IPv6 routing.** The console must reach the device by IPv6. If the device is
  on a Thread network whose border router is not the one UniFi is attached to,
  UniFi needs a route to that network's off-mesh prefix (OMR prefix) through
  that border router, and the border router must advertise it on the LAN.
  Without it the add fails although the window is open.
- **Same or different Thread network.** The device is added to UniFi over IP,
  not by joining UniFi's Thread network, so it may stay on another Thread
  network, but only if the two points above hold.

A repeated `FAILED` with a healthy device usually points here. First check the
window with Home Assistant's own **Share** action and the UniFi Matter device
list, then the two points above.

## Opening the commissioning window fails (`window_failed`)

A device can misbehave here; restarting it (power cycling) helped once, and
the cause is unexplained. A device that still has a commissioning window open
or a commissioning attempt running answers with status Busy, which is shown as
its own message. The
failure message names the failing step, so you can tell a window failure apart
from a UniFi failure. Trying the "Share device" button in Home Assistant on the
same device shows whether the Matter server can open a window at all. See
[States and outcomes](states-and-outcomes.md).

## A write run says `fabric_unknown`

The device's fabric table could not be read right before the window, so it
is unknown whether UniFi's fabric is still on it, and nothing was opened or
sent. Common causes: the device is busy, sleepy or re-parenting in the Thread
mesh (the read times out after 8 seconds), or the Matter server has no
`get_matter_fabrics`. Try again later. Check that the report line "Fabric
table readable on N of M Matter nodes" counts the device; open **Manage
fabrics** in Home Assistant to see whether its table loads at all.

## An automatic run says `nothing_added`

Open the "Last automatic sync" sensor's attributes. `adds_off_reason` says
whether the run was only a report (write mode `report_only`, latched or
paused), `hold_reason` says whether the console or the lists were not
trusted in this run (restarted recently, uptime unknown, node list
unreadable or empty, Matter fabric unknown, blocked), and `devices` has one
entry per missing device with its outcome, reason, observation count and
`earliest_add`. A device with `not_settled` and reason `debounce` is added
by the first run at or after its `earliest_add`. A device `skipped` with
`add_record` was added by this integration before; if you removed it from
UniFi on purpose, clear its add record in the options (with the opt in
re-add setting on, the report row says what holds it). See
[Why a run added nothing](automatic-sync.md#why-a-run-added-nothing).

## A repair issue says re-adding a device was given up

Only with **Add devices again that disappeared from UniFi** on. Home
Assistant tried 3 times to add a device again after it disappeared from
UniFi, and every attempt failed. The issue text names the cause:

- Refused (`COMMISSIONING_REJECTED`): the device most likely still holds a
  stale UniFi fabric. Check the UniFi Matter device list; only if the device
  is not there, see [Stale UniFi fabric](stale-fabric.md).
- Failed: the device was probably asleep or UniFi could not reach it, see
  [Network requirements](#network-requirements).
- Window failed: see
  [Opening the commissioning window fails](#opening-the-commissioning-window-fails-window_failed).
- Unknown outcome: UniFi may have added it; check the UniFi Matter device
  list, then clear the pending attempt in the options.

No more attempts are made. The issue clears when the device matches in UniFi
again or when you clear its add record in the options (after that the
device is a new device again, added by the normal debounced add). Automatic
adds are also paused after a failed automatic attempt, see
[Pausing](automatic-sync.md#pausing). To stop a device from being added again
for good, clear its add record, put it on the ignored list or switch the
setting off.

## The report still says `stale_unifi_fabric` after removing the fabric

Run the report by hand (the button or the `sync` service). A manual report
reads the fabric table of such a device again, so it shows as missing
right away. Automatic runs use a cached reading that can be up to 30
minutes old, and their message says so. See
[Stale UniFi fabric](stale-fabric.md).

## A device stays `pending_retry`

An earlier add may have reached UniFi and its outcome is still unknown. A
later run resolves it from the UniFi node list when it can tell which node
is this device's (see [Write mode](write-mode.md)). The block is released
automatically only when the attempt provably never reached UniFi, and the
log then says "Pending add attempt released". Otherwise, after a Home
Assistant restart for example, it stays blocked: check the UniFi Network UI
for the device. If UniFi does not have it, pick the device under "Clear
pending add attempts for these devices" in the options. If UniFi has it,
map it manually instead.

## Revoke lines in the log

- "window left to expire by itself": the add request may have reached
  UniFi, so the window was not revoked on purpose (a revoke could abort
  UniFi's commissioning). It closes after at most 300 seconds.
- "revoke unsupported: no revoke command available": the Matter server
  offers no way to send RevokeCommissioning; the window expires by itself.
- "revoke not needed: window already closed" and "revoke failed" with an
  error class: the revoke was sent but not applied.

## The device must be online

A device that Home Assistant shows as unavailable is skipped and is never
added.

## The first request after a restart can fail once

After a Home Assistant restart the first request to UniFi can fail once. Run
the report again. Logins are throttled to at most one per 60 seconds, see
[Safety model](safety-model.md).

## The password, address or certificate changed

Do not delete the integration: that also deletes its mappings, add records
and pending add attempts. Use **Reconfigure** instead, see
[Changing the connection](configuration.md#changing-the-connection-reconfigure).

- **Rotated password or a new account:** reconfigure with the new username and
  password. A rejected login shows "Invalid authentication" on the form and
  changes nothing.
- **New certificate on the console:** reconfigure (or follow the
  re-authentication Home Assistant offers) and compare the new fingerprint
  with your browser before you confirm. If you did not replace the certificate
  yourself, do not confirm: something else may answer at that address.
- **New address (DHCP change, new DNS name):** reconfigure with the new
  address. You are always asked to confirm the fingerprint again. The flow
  stops with "This is a different UniFi console than the configured one" if
  the address belongs to another console; nothing is changed then.
- **"Failed to connect" on the form:** the console was not reachable at that
  address and port, or its certificate could not be read. Nothing was sent.
- **"The certificate changed while connecting":** the certificate changed
  between the fingerprint step and the login. Start the reconfigure again and
  compare the fingerprint.
- **Moving to a different console:** not supported by reconfigure, because the
  stored mappings and add records belong to the old console. Remove the
  integration and add it again.

## Other checks

- Invalid authentication or access denied: the account lacks a permission, see
  [UniFi account and permissions](unifi-account-permissions.md).
- A device shows as `present_offline` or `missing_unconfirmed`: see
  [How devices are matched](matching.md).
- Write mode switched itself off: a `write_unsupported` repair issue names the
  reason; see [Safety model](safety-model.md).

## Diagnostics bundle

Open the integration under **Settings > Devices & services**, choose
**Download diagnostics** and attach the file to a bug report (the issue
template asks what it shows). It is redacted, but look it over first.

It contains:

- Versions: the integration, Home Assistant, UniFi Network and Python.
- Settings as keywords, booleans and counts: write mode, automatic sync on or
  off and its interval, whether a notify target is set (not which one),
  Thread health polling, the untested version toggles, and how many manual
  mappings, ignored devices and sleepy models are set.
- The debounce settings for automatic adds.
- The last report: how many devices are in each state, the evidence counts
  (IPv6, node client ids, fabric evidence), warnings count, and per device
  vendor, model, state, reason and strength.
- The write section (write mode, latch reason, pending and added counts) and
  the last automatic run (time, result keyword, counts, pause reason).
- Thread health counts.
- Whether the Matter fabric is known (a yes or no) and how many records the
  store holds.

It never contains: UniFi host, username, password or certificate fingerprint,
pairing codes or QR payloads, the notify service name, the Matter fabric id,
Matter node ids, device ids, MAC addresses, IPv6 addresses, serial numbers,
UniFi client or node ids, border router or parent names, the manual mapping
and ignored device lists, or device names.

Device names are left out by default. The code can add them, cut to plain
letters and digits and 32 characters, when the stored option
`diagnostics_include_names` is true. There is no switch for it in the
options screen yet. A name can still hold a personal name, so review the file
before you share it.

## Rollback

- To undo anything you did in UniFi with a share code or with write mode,
  remove the device in the UniFi Network UI. The integration never removes
  anything itself.
- To stop all writes, set write mode to `report_only` in the options.
- To remove the integration, see below.

## Removing the integration

1. Delete it under **Settings > Devices & services > UniFi Matter Sync >
   three dots menu > Delete**.
2. Uninstall it in HACS and restart Home Assistant.

Deleting the entry removes everything the integration created in Home
Assistant: its config entry, its entities and devices, its storage file
(`.storage/unifi_matter_sync.<entry_id>`, with the mappings, add records,
pending attempts, the write latch and the automatic add pause), all of its
repair issues and its notifications (`unifi_matter_sync_report`,
`unifi_matter_sync_auto_add` and `unifi_matter_sync_doctor`).

It changes nothing in UniFi or Matter. Devices it added to UniFi stay in
UniFi, and the dedicated UniFi account stays. Remove them in the UniFi Network
UI if you no longer want them. Automations that listen for the
`unifi_matter_sync_changed` event or call its services are not changed;
remove or edit them yourself.
