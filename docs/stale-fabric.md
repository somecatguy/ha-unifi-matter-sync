# Stale UniFi fabric

## What a stale fabric is

Every Matter controller that has commissioned a device owns one entry
(a fabric) in the device's own fabric table. Home Assistant has one, UniFi
has one once it has added the device, and other ecosystems (for example a
phone platform or a voice assistant) each have their own.

When UniFi drops or loses a device without telling the device (no
RemoveFabric is sent), UniFi no longer lists it, neither as a Thread client
nor in its Matter node list, but the device still holds UniFi's fabric. That
entry is stale. UniFi then rejects a new add with `COMMISSIONING_REJECTED`,
because the device refuses a second fabric from the same controller.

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
- right before a commissioning window would be opened, the target node is
  always read again without the cache;
- a read that fails, times out or returns something that cannot be parsed
  is unknown: it is not cached and changes nothing, the device is treated as
  before. There is no fallback to the cached attribute in that case, because
  the filtered cache would wrongly say that UniFi's fabric is absent.

The cached attribute is used only when the Matter client has no
`get_matter_fabrics` at all.

A device that would otherwise be reported as **missing** (also
`missing_unconfirmed`) and whose fabric table holds UniFi's fabric is
reported as **`stale_unifi_fabric`** with this message:

> This device still holds UniFi's fabric although UniFi does not list it.
> Remove the stale Ubiquiti fabric in Home Assistant (device menu, Manage
> fabrics), then run the report again.

Such a device is never added. Write mode opens no commissioning window for
it, also when you target it with `device_id`. Matched and present_offline
devices are not affected: a device UniFi already lists is expected to hold
UniFi's fabric. When the fabric table cannot be read, or holds an entry that
cannot be parsed, the device is treated exactly as before.

The integration **never removes a fabric itself**. That stays a manual
action.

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

1. Open the device in Home Assistant (**Settings > Devices & services >
   Matter**, then the device).
2. Open the device menu (three dots) and choose **Manage fabrics** (Swedish:
   **Hantera nätstrukturer**).
3. Remove only the fabric whose vendor is **Ubiquiti Inc.** (or labelled
   UniFi).
4. Run the report again. The device should now be reported as missing, and
   write mode can add it.

## What never to remove

- **Home Assistant's own fabric.** Removing it disconnects the device from
  Home Assistant; it then has to be reset and paired again.
- **Fabrics of other ecosystems** (for example a phone platform, a voice
  assistant or another hub). Removing one breaks that ecosystem's control of
  the device.

When unsure which entry is UniFi's, leave the table alone and check the
device in the UniFi Network UI first.
