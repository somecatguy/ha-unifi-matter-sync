# How it works

What the integration reads, what it does and what it never does. [Back to the README](../README.md)

## What it does

- Reads Matter nodes from Home Assistant's built-in Matter integration.
- Reads the Matter Thread client list from UniFi Network (read-only GET
  requests, plus the login POST). A device listed there is treated as
  present in UniFi; that this means "commissioned in UniFi" is not verified,
  see [Known limitations](known-limitations.md). Only UniFi OS consoles are
  supported.
- Matches them (manual mapping, learned mapping, IPv6 address, name, then a
  count per vendor and model) and shows a report as one persistent
  notification, a "Missing in UniFi" sensor and a service response.
- Optionally opens a Matter commissioning window on one device you choose and
  returns the pairing code in the service response (`generate_share_code`).
- With write mode `api`, `dry_run: false` and `confirm: true`, the `sync`
  service adds devices reported as **missing** to UniFi: it opens a Matter
  commissioning window on the device through Home Assistant, sends the
  11 digit manual pairing code to UniFi once and waits for UniFi to report
  the outcome.
- Optionally (off by default) copies the Home Assistant name of one
  device to its UniFi Matter node with the `sync_names` action, see
  [Name sync](name-sync.md).
- Optionally (off by default) runs the report on a schedule, and in write
  mode `api` adds at most one missing device per scheduled run. See
  [Automatic sync](automatic-sync.md).
- Fires an event, creates repair issues and can call a notify service when
  devices become missing: see
  [Events and notifications](events-and-notifications.md).
- A Thread topology card is available, see [Thread topology](thread-topology.md).
- Can be added once per UniFi console and site. Each entry is responsible
  for the Matter devices on its own Thread network (its scope), because Home
  Assistant has one Matter fabric for all consoles. See
  [More than one UniFi console or site](multiple-consoles.md).

Version history in short: write mode arrived in 0.2 (opt in), IPv6 address
matching in 0.3 (a manual mapping is only a fallback), the Matter node list
read in 0.3.1, and the optional automatic sync in 0.4.

## What it does not do

- It **never deletes** anything in UniFi or in Home Assistant. A device
  UniFi failed to add stays in the UniFi list until you remove it in the
  UniFi Network UI. In Matter it removes nothing either, with one opt in
  exception: the `remove_stale_fabric` action (off by default) removes
  UniFi's stale fabric from one device you name, see
  [Stale UniFi fabric](stale-fabric.md#guarded-removal-with-the-remove_stale_fabric-action).
- It **never writes to UniFi** unless write mode is `api` and either you
  call `sync` with `dry_run: false` and `confirm: true`, or you switched on
  the optional [automatic sync](automatic-sync.md).
- There is **no polling by default**. Reports and writes only run when you
  press the button or call the service, unless you switch on the optional
  automatic sync (off by default).
- Exception: the read only [Thread health sensors](thread-health.md) poll two
  GET requests (clients, Thread networks) every 5 minutes by default.
- **Thread only.** Wi-Fi and Ethernet Matter devices are skipped.
- No renaming of devices in Home Assistant. Renaming a UniFi Matter node
  to the Home Assistant name exists only as the opt in `sync_names`
  action (off by default, Home Assistant overwrites UniFi names, preview
  first), see
  [Name sync](name-sync.md).
- It never adds a device reported as ambiguous, skipped, `present_offline` or
  missing with the note `missing_unconfirmed`.

## The flow

- **What a report reads.** From UniFi: the Network version (sysinfo), the
  list of live Matter Thread clients and, since 0.3.1, the Matter node list
  (Settings > Matter). From Home Assistant: the devices of its Matter
  integration, with their model, vendor, availability and, when present,
  the addresses they report.
- **Which devices an entry compares.** With one entry, every Matter Thread
  device (or, with a Thread network chosen, the devices that do not report
  another network). With several entries, only the devices on the entry's
  own Thread network; a device whose owner is not known is never reported
  missing or added. See
  [More than one UniFi console or site](multiple-consoles.md#the-scope-one-thread-network-per-entry).
- **How matching works.** Manual mappings first, then stored mappings
  learned from earlier name matches, then IPv6 address evidence, then names
  plus vendor and model, then a count per vendor and model. See
  [How devices are matched](matching.md).
- **The states.** `matched`, `missing`, missing with the note
  `missing_unconfirmed`, `present_offline`, `ambiguous` and `skipped`. See
  [States and outcomes](states-and-outcomes.md). Only plain `missing` devices
  are ever added.
- **What an add does, step by step.** The device is matched again against a
  fresh UniFi list; if UniFi already lists it, nothing happens. Otherwise
  Home Assistant opens a commissioning window on the device (default
  arguments, 300 seconds), the integration sends the 11 digit manual
  pairing code to UniFi in exactly one POST, then waits and polls the
  UniFi node list for the outcome. On a failure the window is revoked when
  that is safe. There are no retries. See [Write mode](write-mode.md).
- **When it runs.** Nothing runs unless you press the button, call a
  service, or switch on the optional automatic sync.
- **Nothing is ever deleted** in UniFi, in Matter or in Home Assistant.

## Related

[Safety model](safety-model.md), [Write mode](write-mode.md),
[Known limitations](known-limitations.md).
