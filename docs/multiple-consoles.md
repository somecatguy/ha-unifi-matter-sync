# More than one UniFi console or site

Since issue 16 the integration can be added more than once: one entry per
UniFi console and site. This page explains how the entries share Home
Assistant's single Matter side safely, what each entry is allowed to do, and
what happens to an existing installation after the upgrade.

## The problem

Home Assistant has one Matter fabric and one Matter server for all of its
Matter devices. Each UniFi console (or each site of one console) runs its own
Thread network. A Matter device that console A does not list is therefore not
necessarily missing in UniFi: it may be on the Thread network of console B.

If every entry compared every Matter device with its own console, each entry
would report the other console's devices as missing, and in write mode it
could add a device to the wrong console. So every entry needs a **scope**:
the Matter devices it is responsible for.

## The scope: one Thread network per entry

The scope of an entry is a Thread network name, chosen in setup (the
**Choose the Thread network** step) or later with **Reconfigure**. The list
shows the Thread networks UniFi reports for that console and site. When UniFi
lists exactly one network, setup preselects it.

Each Matter device reports the name of the Thread network it is on (Thread
Network Diagnostics, NetworkName). The integration reads it from the Matter
server's cache, never from the device. An entry is responsible for a device
when the device reports the entry's network (see below).

Since 1.2 the entry also stores the extended PAN id of the network
(Thread Network Diagnostics, ExtendedPanId) when UniFi lists one. Where both
the entry and the device have an id, the id decides: two networks with the
same name are told apart, and a renamed network stays in scope. Where either
side has no id, the name decides, so an entry created before 1.2 (name only)
works unchanged; Reconfigure fills in the id. A device whose id differs from
the entry's is never in scope (it fails closed). The id is never logged,
shown or included in diagnostics.

| Situation | What the entry does with a device |
|---|---|
| Only one entry, no scope | Every Matter Thread device is compared, as before issue 16. |
| Only one entry, scope set | Devices that report another network are ignored. Devices without a network name are compared. |
| Several entries, device on this entry's network | Compared normally: reported, matched, added when write mode allows it. |
| Several entries, device on another network | Ignored: never reported missing, never stale, never added, no health entities. The report counts it under "Matter nodes of another Thread network, not compared". |
| Several entries, device without a network name | A match still counts, but a missing or stale verdict is shown as skipped (`thread_scope_unknown`) and the device is never added. |
| Several entries, this entry has no scope | Same as the row above for every device that no other entry claims. Devices of another entry's network are ignored. |
| Several entries share the same scope | Devices on that network are skipped (`thread_scope_shared`) by both entries and never added. |

Wi-Fi and Ethernet Matter devices stay out of the comparison, exactly as
before.

Two entries cannot choose the same Thread network: setup and reconfigure
refuse it. If two consoles really use the same network name and UniFi lists no
extended PAN id for them, rename one of the Thread networks in UniFi first.

## Refusal rules

With more than one entry, an entry **without** its own scope (none chosen,
or the same as another entry's) is report only:

- the sync action with `dry_run: false` refuses with "this entry has no
  Thread network";
- the automatic sync runs reports only; its sensor shows
  `adds_off_reason: thread_scope`;
- a repair issue (**Thread network not chosen** or **Thread network shared by
  two entries**) names the entry and tells you to reconfigure it;
- `remove_stale_fabric` and `guide_sleepy_device` refuse a device the entry
  is not responsible for.

A disabled entry is ignored completely: it does not count as another entry,
so the remaining entry is back to the single entry rules. An entry that only
fails to load (setup error or retry) still counts, because its console may
come back. If the Thread network of an entry is renamed or re-formed so UniFi
no longer lists it, a repair issue (**Thread network not found in UniFi**)
asks you to reconfigure the entry; until then every device counts as outside
its scope.

Unknown scope means unknown evidence, so nothing is ever added on it. The
check is repeated right before a commissioning window would be opened, so an
entry added or reconfigured during a write run still stops it.

Adds stay one at a time across all entries: a write run, a share code and a
stale fabric removal hold one lock for the whole Home Assistant process. A
second one, from any entry, is refused with "Another UniFi Matter Sync entry
is adding or changing a device right now" (automatic runs skip quietly and
try again at the next interval). Reports and health polls of other entries
keep running.

## Actions with several entries

Every action has an optional **Config entry** field (`config_entry_id`). The
entry is chosen like this, and never guessed:

1. the config entry you name;
2. otherwise the only entry, when there is just one;
3. otherwise, for actions with a device, the one entry responsible for the
   device's Thread network.

Without a config entry, only loaded entries are considered (all of them only
when none is loaded). `generate_share_code` never needs an entry: when no
single entry can be told to own the device it uses the default sleepy model
list and the process wide lock instead of refusing.

Anything else is refused with "it is not clear which one to use". The setup
doctor has no device, so with several entries it always needs the entry.

## What is kept apart per entry

- Storage: one file per entry, as before.
- Repair issues and notifications: an entry created next to another one
  carries its entry id in every repair issue id and notification id, and its
  notifications name the entry. One entry's setup, reload or removal never
  touches another entry's issues or notifications. The **Matter integration
  not available** issue belongs to no entry and is removed with the last
  entry.
- Devices and entities: unique ids always started with the entry id. An
  entry created next to another one names its devices after its Thread
  network (or its site), for example **UniFi Matter Sync Home** and **Thread
  network Home**, so its entity ids differ from the first entry's.
- Health sensors and the topology: an entry with a scope shows only its own
  Thread network. Point the topology card at the Thread channel sensor of the entry
  you want with its `entity` option. The card picker pre-selects the first
  topology sensor it finds when several exist, so set `entity` in the card
  YAML to pick another console. The `missing_device` blueprint has an
  optional entry input, so you can create one automation per console.
- Events: `unifi_matter_sync_changed` carries `entry_id`, as before.
- Diagnostics: per entry, with a `scope` section of booleans and counts
  (never a network name).

## Upgrading an existing installation

Nothing changes for an installation with one entry:

- its unique id, store, entity ids and device names stay the same;
- its repair issue ids (for example `auto_sync_paused`) and notification ids
  (for example `unifi_matter_sync_report`) stay the original global ones, so
  automations and dashboards that use them keep working;
- it has no scope, so every Matter Thread device is compared as before.

No migration runs: an entry keeps the original ids as long as its data has
no entry label, and only an entry created while another one already exists
gets a label. So at most one entry uses the original ids.

When you add a second console, set the Thread network of the first entry too
(**Reconfigure**), otherwise it becomes report only and raises the **Thread
network not chosen** repair issue.

The unique id of an entry is the console id, plus the site for any site but
`default`. It never changes after setup, also not when the site is changed
with Reconfigure; the same console and site cannot be added twice.

## Limits

- A Thread network name is at most 16 bytes; a longer name is ignored (the
  Thread specification does not allow it).
- Scoping needs the Thread network name. A device whose Matter data has no
  NetworkName is never added while several entries exist.
- The scope uses the extended PAN id when both UniFi and the device give
  one, else the name. UniFi clients carry the network name only, so the
  Thread health sensors cannot tell two networks with the same name apart.
- Two consoles with the same Thread network name can both be scoped only when
  UniFi lists an extended PAN id for each; with a name only they share the
  scope.
- Tested with fakes only: no live installation with two consoles has been
  verified yet. See [Known limitations](known-limitations.md).

## How to check it

Run the setup doctor for each entry. Its **Thread network scope** check says
whether the entry has its own scope, whether UniFi still lists that network,
and how many Matter Thread devices report it.
