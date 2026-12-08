# Stale UniFi fabric

## What a stale fabric is

Every Matter controller that has commissioned a device owns one entry
(a fabric) in the device's own fabric table. Home Assistant has one, UniFi
has one once it has added the device, and other ecosystems (for example a
phone platform or a voice assistant) each have their own.

When UniFi drops or loses a device without telling the device (no
RemoveFabric is sent), the device still holds UniFi's fabric although UniFi
no longer has it. That entry is stale. UniFi then rejects a new add with
`COMMISSIONING_REJECTED`, because the device refuses a second fabric from the
same controller.

A device that holds a stale UniFi fabric is never added again by the opt in
**Add devices again that disappeared from UniFi** (see
[Automatic sync](automatic-sync.md#adding-devices-again-that-disappeared-from-unifi)):
it is `stale_unifi_fabric`, not `missing`. If such an attempt is refused
anyway, the repair issue points back here.

The integration cannot see directly that UniFi lost a device. It reports
`stale_unifi_fabric` only when all of these hold: the device is confirmed
missing, its own fabric table holds UniFi's fabric, and this run **proved**
the absence from UniFi (the node list was read, no unmatched record or client
could be the device, no conflict is open; the exact rules are below). In
any other case the device is `missing_unconfirmed`: a matching miss alone
is not evidence that UniFi lost the device.

## How the integration detects it

The integration asks Home Assistant's Matter server for each node's fabric
table with the same client call that sits behind Home Assistant's Manage
fabrics dialog (`get_matter_fabrics`). It keeps only two things per node:
whether UniFi's fabric is in the table, and how many entries the table has.
UniFi's fabric is recognised by its vendor id, 5587 (Ubiquiti Inc.). Only
when an entry has no readable vendor id does a label or vendor name
containing "UniFi" or "Ubiquiti" count. Fabric ids, root public keys, node
ids, labels and vendor names are never stored, logged or shown.

### Why not the cached node data

Version 0.5.0 read the OperationalCredentials Fabrics attribute (path
`0/62/1`) from the node data the Matter server keeps in memory. That list is
fabric scoped, and the Matter server keeps it up to date through a fabric
filtered subscription, so the cached copy only ever holds Home Assistant's
own entry. On a real system the report then said "UniFi fabric present on
0" although several devices were in UniFi. `get_matter_fabrics` reads the
attribute from the device again without fabric filtering, which returns
every controller's entry.

### Load and safety

`get_matter_fabrics` sends a read to the device, so:

- each read has an 8 second timeout, and at most 3 run at the same time;
- a result is cached in memory for 30 minutes (a fabric table rarely
  changes); the cache is never stored and is cleared when the integration
  unloads;
- only nodes that can end up missing are read: sleepy and unavailable nodes,
  bridges, non Thread, test and ignored nodes are skipped. A sleepy device
  is read on demand when you target it. An unavailable device is never read,
  because the Matter server would only return the filtered cache for it;
- a manual report (the Run report button, or the `sync` service as a
  report, which is the default) reads again, without the cache, every
  device whose cached result holds UniFi's fabric and that is missing,
  `stale_unifi_fabric` or ambiguous. Only those devices are read, with the
  same timeout and limit of 3 at a time, and the whole refresh stops after
  30 seconds. A read that fails or does not finish in time keeps the cached
  result: a failed read never makes UniFi's fabric count as removed.
  Automatic runs keep using the cache;
- when the result for a device came from the cache, the
  `stale_unifi_fabric` and `missing_unconfirmed` messages end with: "This
  fabric reading came from the cache and can be up to 30 minutes old; run
  the report by hand (button or sync service) to read it again.";
- right before a commissioning window would be opened, the target node is
  always read again without the cache;
- a read that fails, times out or returns something that cannot be parsed
  is unknown: it is not cached, the report treats the device as before, and
  a write run opens no window for it (`fabric_unknown`). There is no
  fallback to the cached attribute in that case, because the filtered cache
  would wrongly say that UniFi's fabric is absent.

The cached attribute is used only when the Matter client has no
`get_matter_fabrics` at all, and then only when it shows UniFi's fabric. A
cached table without UniFi's fabric proves nothing (the cache is fabric
filtered), so it counts as unknown and not as readable, and no device is
added on it.

"Missing" only means the matcher found no UniFi client for the device. It is
no proof that UniFi lost it: other vendor or model text, a client briefly
absent from the active list, an unreadable node list or a wrong learned
mapping all look the same. So a device that would be **missing** and whose
fabric table holds UniFi's fabric is reported as **`stale_unifi_fabric`**
only when this run proves the absence:

- the UniFi Matter node list was read in this run;
- every node record in it that is not FAILED belongs to a matched client
  (a record of a Matter over Wi-Fi client counts only for a device whose
  Thread transport is confirmed);
- the device is confirmed missing (not `missing_unconfirmed`) and shares no
  stable IPv6 address with any UniFi client;
- no unmatched UniFi client has a vendor or model text that could be this
  device (no model text at all, or one text containing the other);
- no device of a related vendor or model text has an unresolved conflict
  (ambiguous, or a manual mapping that address evidence contradicts).

Then the message is:

> This device still holds UniFi's fabric although UniFi lists neither a
> Thread client nor a Matter node for it. First check the UniFi Matter
> device list. Only if the device is not there, remove the stale Ubiquiti
> fabric in Home Assistant (device menu, Manage fabrics), then run the
> report again.

In every other case the device is `missing_unconfirmed` with this message,
which never asks you to remove anything before checking UniFi:

> This device holds UniFi's fabric, and UniFi's lists do not prove that
> UniFi lost it. It is never added automatically. Check the UniFi Matter
> device list first; remove the Ubiquiti fabric only if UniFi does not list
> this device.

Neither is ever added. Write mode opens no commissioning window for
it, also when you target it with `device_id`. Matched and present_offline
devices are not affected: a device UniFi already lists is expected to hold
UniFi's fabric. When the fabric table cannot be read, or holds an entry that
cannot be parsed, the device is treated exactly as before.

Reports, write runs and the automatic sync **never remove a fabric**. The
only way the integration removes one is the opt in `remove_stale_fabric`
action below, one device per call, which you have to switch on and call
yourself. Without it, removal stays a manual action.

## Is the fabric table readable on my server?

The report notification and the `sync` response show a line such as:

> Fabric table readable on 12 of 14 Matter nodes, UniFi fabric present on
> 9, stale UniFi fabric on 1.

The same counts are in `fabric_evidence` in the `sync` response and in the
diagnostics. This line is the live proof that the read works: "UniFi fabric
present on N" must be at least the number of your devices that UniFi lists
(matched and present offline rows), because each of them holds UniFi's
fabric. "Readable" counts only the nodes that were read (sleepy, unavailable
and other skipped nodes are not). If "UniFi fabric present" is still 0 while
UniFi lists several of your devices, the reads fail or the Matter server does
not return other controllers' fabrics on your setup, and this check has no
effect (behaviour is then the same as before).

## The manual fix in Home Assistant

1. Check the UniFi Network UI (Matter device list) first. If UniFi lists the
   device, do not remove anything: map it manually in the options instead.
2. Open the device in Home Assistant (**Settings > Devices & services >
   Matter**, then the device).
3. Open the device menu (three dots) and choose **Manage fabrics** (Swedish:
   **Hantera nätstrukturer**).
4. Remove only the fabric whose vendor is **Ubiquiti Inc.** (or labelled
   UniFi).
5. Run the report again by hand (button or `sync` service). It reads the
   device's fabric table again, so the device is reported as missing right
   away, without a reload, and write mode can add it. An automatic run may
   still show the old result for up to 30 minutes.

## Guarded removal with the `remove_stale_fabric` action

This is the **one feature of the integration that changes a device**. It
does the same as step 4 above (Manage fabrics, remove the Ubiquiti fabric)
for one device, but only when every check below passes. It exists because
the manual fix is the last step before a stale device can be added to UniFi
again, and the integration already holds all the evidence that the fabric
is stale. It is off by default and never runs on its own.

**What it cannot undo.** A removed fabric cannot be restored. UniFi then no
longer controls the device; to have it in UniFi again, UniFi has to add it
again (with write mode, or by hand with a share code). If UniFi did in fact
still use the device, removing its fabric cuts UniFi off from it. Home
Assistant's own fabric and other ecosystems' fabrics are never touched.

**A second UniFi console looks the same.** A device's fabric table only
shows the vendor id 5587, not which UniFi console owns the entry. A device
that belongs to a second console (also one that is not set up in Home
Assistant) and is missing from this console looks stale, and removing its
fabric cuts that other console off. That is why removal needs **No other UniFi console controls my Matter devices**
in the settings, and is refused while more than one
entry exists. The dry run assumes the same, and says so.

### How to use it

1. Switch on **Allow stale fabric removal (cannot be undone)** in the integration
   settings (off by default).
2. Check the UniFi Network UI (Matter device list) first, as for the manual
   fix.
3. Call `unifi_matter_sync.remove_stale_fabric` with the device and the
   default `dry_run: true`. The response says `would_remove` when every check
   passes; nothing is sent to the device.
4. Call it again with `dry_run: false` and `confirm: true`. The response says
   what a fresh read of the fabric table shows afterwards: `removed`,
   `not_removed` or `unknown`.
5. Switch the option off again, then run the report by hand.

Examples are in [Configuration](configuration.md#unifi_matter_syncremove_stale_fabric).

### Every guard

Each check refuses with a translated error, and nothing is sent to the
device, when it fails:

- **Opt in.** The option is off by default; while it is off every call is
  refused, also a dry run.
- **Only console.** The option **No other UniFi console controls my Matter devices** must be on
  and exactly one entry may exist; both also apply to a dry run.
- **Same gates as an add.** A real removal needs write mode api, no write
  latch, and on an untested UniFi Network version the separate, version
  bound write toggle (the report toggle is not enough). A dry run keeps the
  read tier gate.
- **Settled console.** Both a dry run and a removal are refused when the UniFi
  uptime is unknown or below 15 minutes, or when UniFi lists Thread clients
  but no Matter nodes (the same holds as the automatic add).
- **Recorded.** Every removal attempt logs the device name and entry id and
  fires the `unifi_matter_sync_fabric_removed` event (entry id, device,
  result, error; never a fabric index or id).
- **Explicit.** Admin only, exactly one `device_id` per call (no list, no
  pattern, no "all"), `confirm: true` and `dry_run: false` to remove. It is
  never called by a report, a write run or the automatic sync, and it never
  loops or retries.
- **One thing at a time.** Refused while a report, write run or share code
  holds the lock, and holds that lock itself.
- **The node device itself.** A child device (Home Assistant 2026.12 and
  later, for example one socket of a power strip) is refused with "select
  the main device instead", never resolved to its node, because the removal
  acts on the whole device. A bridged device is refused as not a Matter node
  device.
- **Home Assistant's fabric known.** The device must belong to Home
  Assistant's current Matter fabric (its compressed fabric id), and the
  stored records must be bound to that fabric (run a report once first).
- **Stale, computed now.** The device must be `stale_unifi_fabric` in a match
  computed in this call, with the same rules as a report: the UniFi client
  list and the Matter node list read in this call (the node list strictly:
  if it cannot be read the call is refused), and the device's fabric table
  read from the device in this call, without the cache. `missing_unconfirmed`
  or any other state refuses. The UniFi version gate applies as for a report.
- **Nothing pending.** No pending add attempt and no add record for the
  device.
- **Awake and available.** Sleepy (battery or ICD) and unavailable devices
  are refused.
- **The right fabric, and only that one.** In the fresh table every entry
  must have a readable fabric index and vendor id; one unreadable entry
  refuses. Home Assistant's own entry must be identified positively: the
  device's CurrentFabricIndex (the index Home Assistant's own session sees,
  the same value Home Assistant's Manage fabrics dialog uses) names exactly
  one entry, and that entry's fabric id equals the Matter server's fabric id;
  otherwise it refuses. Exactly one entry must have UniFi's vendor id, 5587
  (Ubiquiti Inc.), and it must not be Home Assistant's. No UniFi entry, or
  several, refuses. Labels and vendor names never count here, and no other
  vendor's fabric is ever selected.

Then one OperationalCredentials RemoveFabric command (cluster 0x003E, on
endpoint 0, with that fabric index) is sent through the Matter server's
`send_device_command`, the same way the integration sends a revoke. It is
not a timed command. It is sent once, never retried, and bounded to 15
seconds. Afterwards the fabric table is read from the device again and the
result is reported as verified: `removed` only when that read shows no
UniFi fabric and still shows Home Assistant's; `not_removed` when UniFi's
fabric is still there; `unknown` when the table could not be read. An error
from the command is reported as its class name, and the table is still read
again, because an error does not prove that nothing was removed.

No UniFi request is made for the removal itself. The only UniFi requests in
a call are the reads that prove the absence (sysinfo, the client list and
the Matter node list), with the same allowlist as a report. Fabric indexes,
fabric ids, node ids, labels and vendor names are never logged, stored or
returned; the log says only that a removal ran and its result, and the
response holds the sanitised device name.

Only verified with fakes and contract tests against the real Matter client
package, not yet on a real device (see
[Known limitations](known-limitations.md)).

## What never to remove

- **Home Assistant's own fabric.** Removing it disconnects the device from
  Home Assistant; it then has to be reset and paired again.
- **Fabrics of other ecosystems** (for example a phone platform, a voice
  assistant or another hub). Removing one breaks that ecosystem's control of
  the device.

When unsure which entry is UniFi's, leave the table alone and check the
device in the UniFi Network UI first.
