# Thread health sensors

UniFi Network knows, for every Thread device, its signal strength, which
router or border router it hangs off, whether it is online and when it was
last seen, plus the Thread network itself (name, channel, device count,
border routers). UniFi Matter Sync shows this in Home Assistant, read only.

Status: built and tested against fakes and synthetic data only. The shape of
the UniFi `thread-networks` answer is an assumption (see
[Not verified live](#not-verified-live)).

## What is shown

On the existing device page of every **matched** Matter device:

| Entity | Type | Default | Notes |
|---|---|---|---|
| Thread signal | sensor, dBm, diagnostic | enabled | From the UniFi client record (`signal`, `signal_dbm` or `last_rssi`, kept only between -150 and 20). Unknown when UniFi sends no signal. The dBm unit is an assumption: it is not verified that UniFi's Thread signal is RSSI and not a link margin or LQI. |
| Thread connectivity | binary sensor, connectivity, diagnostic | enabled | On when UniFi says online, off when UniFi says offline. |
| Thread parent | sensor, text, diagnostic | disabled | Name of the router or border router the device uses. Attribute `parent_type`: `border_router` or `thread_device`. With link alerts on also `parent_changes_window` and `last_parent_change`. |
| Thread last seen | sensor, timestamp, diagnostic | disabled | When UniFi last saw the device. |
| Weak Thread link | binary sensor, problem, diagnostic | disabled | On when the signal stayed below the threshold for several polls in a row. Needs the link alerts option, see [Link alerts](#link-alerts). Unknown while the option is off. |
| Thread parent flapping | binary sensor, problem, diagnostic | disabled | On when the device changed parent too often within the window. Needs the link alerts option. Attribute `parent_changes_window`. Unknown while the option is off. |

One extra device, **Thread network**, owned by this integration:

| Entity | Notes |
|---|---|
| Thread channel | Channel when UniFi lists one network, or when all listed networks use the same channel; unknown when several networks use different channels. Attributes: `network_name` (only with one network), `network_count`, `networks` (name, channel and device count of each network, at most 10) and the topology. |
| Thread devices | Devices on all Thread networks, as UniFi counts them. |
| Border routers online | Border routers UniFi reports as fresh. Attributes: `border_routers_total` and a `border_routers` list with name, model, online and `thread_version` (digits and dots, for example `1.3.0`, or null when UniFi sends none). |
| Matter fabrics | Diagnostic. Number of Matter fabrics UniFi lists for the Thread network, see [Matter fabrics](#matter-fabrics). Attribute `fabrics`: label, vendor id and vendor name of each, at most 10. Unavailable when UniFi lists no fabrics. |
| UniFi drift | Diagnostic, disabled by default. Needs the option **Read the UniFi Matter node list for the drift sensor**, see [Drift](#drift). |
| Border router stale | Binary sensor, problem, diagnostic, disabled by default. On when UniFi says a border router is not fresh, or last saw it more than 30 minutes ago. Attributes: `stale_count` and a `border_routers` list with name, stale and `last_seen` (kept out of the recorder). |
| Unknown Matter fabric | Binary sensor, problem, diagnostic, disabled by default. On when UniFi lists a fabric that is not in the known set, see [Matter fabrics](#matter-fabrics). Attributes: `unknown_count` and `unknown_fabrics` (labels, at most 10). |

Enable the disabled entities in the entity settings if you want them. Only
the Border router stale binary sensor carries a time that changes with every
poll, and that attribute is not recorded.

Since 1.2 the Thread connectivity sensor is a diagnostic entity (it no longer
sits next to the controls on the Matter device page), and the two Thread
network sensors that were named **Channel** and **Devices** are named
**Thread channel** and **Thread devices**. Only the display names changed: an
existing install keeps its entity ids (`sensor.thread_network_channel`,
`sensor.thread_network_devices`) and unique ids, so the topology card,
automations and dashboards keep working, and nothing is duplicated or
orphaned. A new install gets the same ids. The **Run report (dry run)** button
is now a diagnostic entity like **Run setup doctor**; its entity id is
unchanged. Home Assistant keeps a name you set yourself.

UniFi clients that match no Home Assistant device get **no entities**. They
only appear as a count (`unmatched_clients`) in the diagnostics.

### Privacy

No entity state or attribute contains an IP or IPv6 address, a MAC, an
extended PAN id, an extended address, a UniFi id or a Matter node id. The
parent reference UniFi sends (a border router MAC or another client id) is
used only to tell a border router parent from a Thread device parent; it is
never shown. Border router host names are read but never shown. Diagnostics
for this feature hold counts only.

## Link alerts

Off by default. Turn on **Thread link alerts** in the Thread health section
of the settings and enable the two binary sensors in the entity settings.
The state is kept in memory only: nothing is stored, and every restart (and
every poll gap that drops a device from the matches) starts the count over.

- **Weak Thread link** turns on after **Polls below the threshold**
  (default 3) polls in a row below **Weak signal threshold** (default -90).
  A poll without a signal neither counts nor resets. It turns off when the
  signal is back at the threshold plus 3, so a signal that hovers around the
  threshold does not switch the sensor on and off.
- **Thread parent flapping** turns on when the device changed parent
  **Parent changes that count as flapping** times (default 3) within
  **Parent flapping window** minutes (default 60). A change is a different
  parent than at the previous poll; a poll without a parent is ignored.

The Thread parent sensor gets two more attributes while the option is on:
`parent_changes_window` and `last_parent_change` (a time, kept out of the
recorder). A change of border router shows there and in `parent_type`; it
does not fire an event. The parent reference UniFi sends is compared inside
the integration only: no hash, MAC or id of a parent is stored or shown, only
the parent kind, its name and how often it changed.

The dBm unit is not verified: UniFi's Thread signal may not be RSSI, so check
the values of your own devices before you pick a threshold. Nothing about
these sensors is verified live.

## Drift

The UniFi drift sensor counts where UniFi's own lists, and Home Assistant,
disagree. Turn on **Read the UniFi Matter node list for the drift sensor**
(off by default) and enable the sensor. Each poll then also reads the UniFi
Matter node list (one more GET, read only; a role that may not read it only
leaves the sensor unavailable, nothing is switched off). The state is the
sum of:

- `commissioned_without_client`: commissioned UniFi Matter nodes whose
  client id is not in the active Thread client list (a Wi-Fi or Ethernet
  client is counted apart, in `commissioned_not_thread`).
- `channel_mismatch`: commissioned nodes whose channel is set and differs
  from the channels UniFi lists for its Thread networks.
- `device_count_mismatch`: Thread networks whose device count differs from
  the number of active Thread clients on them.
- `ha_network_unlisted`: Home Assistant Matter Thread nodes that report a
  Thread network UniFi does not list.
- `ha_channel_mismatch`: Home Assistant Matter Thread nodes that report
  another channel than UniFi lists for their network.

The attributes add context that is not counted as drift: `not_commissioned`
(nodes per status), `ended_by_error` (failed or removed nodes per error
code), and the controllers UniFi names (`controller_home_assistant`,
`controller_other`, `controller_unknown` when UniFi sends none). Counts and
keywords only, never an id, address or name.

With a Thread network scope set, the drift sensor still compares every
Thread network UniFi lists, as the setup doctor does: the UniFi Matter node
list is not per network, so a node on another network is not counted as
drift.

The Home Assistant side is only what each Matter node reports in its Thread
Network Diagnostics (network name, extended PAN id and channel, from the
Matter server's cache). Home Assistant's Thread integration and its datasets
are not read. The setup doctor runs the same comparisons with the lists it
reads anyway: `unifi_drift` for the UniFi lists and `ha_thread_dataset` for
the Home Assistant side, see [Setup doctor](doctor.md).

## Matter fabrics

UniFi can list the Matter fabrics on a Thread network (label, vendor id and
vendor name; which fields it sends is not verified live). The first poll that
sees at least one fabric stores the list as the **known set**, silently, so
an existing install starts without an alert. This first list is trusted
without asking. An empty list is not taken as the known set. Only a vendor id
and a hash of the label are stored, never the label.

The known set belongs to the entry's site and Thread network, stored as
hashes only. The same network keeps it: a network renamed in UniFi (same
extended PAN id) or an entry that gains the extended PAN id of the network it
already had. When Reconfigure picks another site or network the known set is
dropped, and the next poll that sees fabrics takes a new one, also trusted
without asking. If an unknown fabric alert was open at that moment, a warning
is logged.

After that, a fabric outside the known set turns on the Unknown Matter fabric
binary sensor. With the option **Alert on unknown Matter fabrics** on (off by
default) it also raises a repair issue, which lists the new fabrics and the
listed fabrics that are already in the known set, so you can check those too.
The issue goes away when the fabric is no longer listed or the option is
switched off. Labels are shown sanitised and are redacted in the diagnostics.

## How entities find their device

The health poll reuses the report matcher, with the same evidence in the
same order: manual mapping, stored (learned) mapping, stable IPv6 address
overlap, then name plus vendor plus model. Only devices the matcher reports
as **matched** get entities. Ambiguous, missing and skipped devices get none;
fix those with a manual mapping in the options (Map a device manually) and
the entities appear after the next poll, without a restart.

The poll runs the matcher **read only**: it never learns or stores a new
mapping, never publishes the report notification and never reads the UniFi
Matter node list. Mappings are only learned by a report (the button or the
`sync` service).

The entities are attached to the existing Matter device in Home Assistant,
so they show up on that device page next to the Matter entities. No second
device is created per Thread device. (Since Home Assistant 2026.8 a device
belongs to one config entry, so the integration links its entities to the
Matter device directly instead of registering a device with the same
identifiers, which would create a duplicate.)

A device whose UniFi client is no longer listed, or whose match is lost,
keeps its entities, and they show **unavailable** until it matches again.
When it has not matched in any successful poll for 24 hours, its entities
are removed (failed polls never count). When it matches again later, new
entities are created without a reload. When the Matter device is removed and
recommissioned with the same node id, the entities move to the new device.
Entities left over from before a restart are cleaned up the same way.

## Polling and load

- Option **Thread health polling** (Settings step of the options), on by
  default. Turn it off to stop every request; the health entities then show
  unavailable.
- Option **Thread health interval**, 1 to 60 minutes, default 5.
- Each poll sends exactly one pair of GET requests: the active client list
  (the same request the report uses) and
  `/proxy/network/v2/api/site/{site}/thread-networks`. With the drift option
  on, a third GET reads the Matter node list. Nothing is ever written. A
  contract test pins the allowlist.
- The first poll runs about one minute after Home Assistant starts or the
  entry loads, then every interval. It never runs faster than the interval.
- Polls use the same UniFi session as the report, so the login throttle (one
  login per minute) and the 15 minute circuit breaker after an HTTP 429
  apply to polls as well.
- After a failed poll the next one runs after about one minute, then the
  wait doubles per failure up to four times the interval, until a poll
  succeeds, which resets it. See [connection handling](connection-handling.md).
- While a write run or `generate_share_code` holds the sync lock, polls are
  skipped and the last values are kept.
- Rejected credentials or a changed certificate stop polling and start the
  usual re-authentication (and the certificate repair issue), exactly like
  the report.
- If only the Thread network list fails (for example the console does not
  offer it, or the role may not read it), the network sensors show
  unavailable and the device sensors keep working. This never starts a
  re-authentication.
- Matter must be loaded: without it the poll fails and backs off.

With the default 5 minutes this is 24 GET requests per hour, 36 with the
drift option on.

## Example automation

Alert when a smoke sensor stays off the mesh for 15 minutes. The condition
on the Thread network sensor makes sure UniFi itself is reachable, so a
console restart does not raise a false alarm. Replace the entity ids with
yours.

```yaml
alias: Smoke sensor dropped off the Thread mesh
triggers:
  - trigger: state
    entity_id: binary_sensor.smoke_detector_thread_connectivity
    to:
      - "off"
      - unavailable
    for:
      minutes: 15
conditions:
  - condition: not
    conditions:
      - condition: state
        entity_id: sensor.thread_network_devices
        state: unavailable
actions:
  - action: notify.notify
    data:
      title: Thread device offline
      message: >-
        {{ state_attr(trigger.entity_id, 'friendly_name') }} has been
        {{ trigger.to_state.state }} for 15 minutes.
```

`unavailable` is included because UniFi may drop an offline device from the
active client list instead of listing it as offline (not verified live).

## Not verified live

- The `thread-networks` response shape. The parser accepts a list or a
  mapping with `data`, and several key spellings (`name` or `network_name`,
  `device_count`, `num_devices` or a `devices` list, `border_routers`,
  `borderRouters` or `tbrs`, `fresh`, `last_seen`). Anything it does not
  understand is skipped, never raised on.
- That the signal value is RSSI in dBm.
- The parent reference fields and the field that names a device's Thread
  network. A Thread router parent that UniFi does not give as a client id is
  shown as an unknown parent in the topology
  (see [Thread topology](thread-topology.md)).
- Behaviour with several Thread networks.
- Whether UniFi lists offline Thread devices with status offline or drops
  them from the active list.
- Which UniFi role may read the Thread network list.
- The Matter node fields `channel`, `controller` and `has_identify`, the
  border router `thread_version` and the fabric list of a Thread network
  (`fabrics` with `label`, `vendor_id` and `vendor_name`). Each is read
  tolerantly: an unusable value reads as unknown, never as an error.
- Whether the Matter node list names its client as `client_id` or
  `thread_client_id`: both are read, `client_id` first.
- That the entities appear on the Matter device page in the Home Assistant
  frontend as expected.
