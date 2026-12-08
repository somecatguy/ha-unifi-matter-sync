# Name sync

Copy the names of Home Assistant Matter devices to their UniFi Matter nodes. Opt in, preview first, Home Assistant is the master. [Back to the README](../README.md)

UniFi lists an added device as `Node 1000007` or by its model name. Name sync
renames that UniFi node to the name you gave the device in Home Assistant.

**Home Assistant is the master.** With name sync on, a matched node gets the
Home Assistant name whenever the two names differ, **also when you set the
UniFi name by hand**. There is no "keep my UniFi name" switch. The old name of
every renamed node is written to the log and to an event, so you can put it
back by hand. It is **off by default**. When on, it runs with every
[automatic sync](automatic-sync.md) run and on demand. Tracked in
[issue 12](https://github.com/somecatguy/ha-unifi-matter-sync/issues/12).

**Verified against fakes only.** The request is the one rename the maintainer
captured from the UniFi Network 11 UI. The integration has not verified it on
a console, and several answers are unknown, see
[What is not verified](#what-is-not-verified).

## The request

One request, allowed on one path only:

```
PUT /proxy/network/v2/api/site/{site}/matter/nodes/{node_id}
{"name": "<new name>"}
```

`node_id` is the `node_id` of the Matter node list, sent only as digits. The
body holds the name and nothing else. DELETE, PATCH and every other PUT stay
impossible, see [Safety model](safety-model.md). There is no request for
Thread clients, Wi-Fi clients or areas, so those are not synced.

## Turn it on

In the integration settings, **Advanced and dangerous**:

- **Sync Home Assistant names to UniFi** (`name_sync`), off by
  default. Needed for everything below. Turning it on asks for a confirmation
  that says Home Assistant will overwrite UniFi names. While it is on, every
  report shows a **Name sync preview** section; a report itself never renames
  anything.

A real rename also needs write mode `api` (see [Write mode](write-mode.md)),
no write latch, a clear Thread network scope with more than one entry, and a
tested UniFi Network version (or the separate untested write toggle). It takes
the same process wide write lock as an add, so it never runs at the same time
as an add, a share code or a fabric removal of any entry.

## Automatic renaming

With **Automatic sync** also on, every run renames all differing nodes after
its report or add, with the same rules and checks as a real run of the action
(no preview or `confirm`). A name changed in Home Assistant therefore reaches
UniFi within one interval, and a name set by hand in UniFi is replaced at the
next run. Without automatic sync nothing is renamed by itself.

A run that may not write (write mode `report_only`, write latch, blocked
scope, lock held) renames nothing. If a rename is `refused`, `not_changed` or
`unknown`, automatic renaming pauses with a notification until the
integration is reloaded, so the same name is not sent on every run. Automatic
adds being paused does not pause renaming.

## Preview

```yaml
action: unifi_matter_sync.sync_names
data: {}
response_variable: preview
```

`dry_run` defaults to true. The response lists every compared device with the
UniFi name now (`name` or `display_name` of the node, or the client name), the
Home Assistant name and an action:

| Action | Meaning |
|---|---|
| `would_rename` | The node would be renamed to the Home Assistant name |
| `already_equal` | A UniFi name already equals it (compared ignoring case and extra spaces). Nothing is sent |
| `skipped` | Left alone, with a reason |

A dry run sends nothing to UniFi. It works with write mode `report_only`.

## Which nodes are renamed

Only devices that this entry compared and matched:

- the device must be `matched` by a manual mapping, a stored mapping or an
  IPv6 address. A match by name alone is skipped (`matched_by_name`) unless the
  names are already equal;
- ambiguous, missing, `present_offline` and unmatched devices are skipped
  (`not_matched`); devices the report did not compare (bridges, sleepy,
  ignored, another Thread network) have no row;
- UniFi must list exactly one `COMMISSIONED` node for the matched client
  (`no_unifi_node`, `several_unifi_nodes`, `node_not_commissioned`);
- the Home Assistant name must be something you chose: not empty, no control
  characters, at most 64 characters (`ha_name_invalid`), and not just the
  model or `Node N` (`no_ha_name`). An empty or invalid name is never sent;
- a node whose UniFi name (node `name`, node `display_name` or the client
  name, compared ignoring case and extra spaces) already equals the Home
  Assistant name is `already_equal`; every other matched node is renamed,
  whatever its UniFi name was.

## Rename the nodes

```yaml
action: unifi_matter_sync.sync_names
data:
  dry_run: false
  confirm: true
  device_id: 0123456789abcdef0123456789abcdef   # optional
response_variable: renamed
```

- **All differing nodes, one after the other**, under the write lock, or only
  the device you name with `device_id`. A child device (Home Assistant
  2026.12 and later, for example one socket of a power strip) stands for its
  node: the name sent is the node device's name, never the child's.
- The node list is read again before each request. If a node changed since
  the plan so it no longer differs, it is skipped (`changed_since_preview`).
- Each request is sent once and **never retried**, whatever the answer. The
  run **stops at the first** refusal or unexpected answer: the nodes after it
  are `not_attempted`.
- Afterwards the node list is read again and every node that was sent gets
  its own result: `renamed` (the name or display name is the new name),
  `not_changed` (it is not; check in UniFi), `unknown` (the list could not be
  read or the node is gone) or `refused`. An unexpected answer is also
  reported in `error` (for example `http_500`).
- A 403, 404 or 405 is a translated error ("UniFi refused the name change")
  when nothing was changed before it, and a `refused` result in the report
  otherwise. The feature then stays off until the integration entry is
  reloaded. Write mode for adds is not switched off by it.
- After each request the event `unifi_matter_sync_name_synced` is fired
  (`entry_id`, `node_id`, `old`, `new`, `result`, see
  [Events and notifications](events-and-notifications.md#the-name-event)) and
  a warning is logged with the old and the new name, so every rename can be
  put back by hand in the UniFi app.

## What is not verified

Everything below is unknown. The code treats each as "stop and report".

- The response status and body of the PUT. Any 2xx counts as accepted, and
  the node list read afterwards decides the result.
- The lowest account role. Site Admin is assumed, as for adds. View Only is
  expected to be refused.
- The maximum name length and the allowed characters. The client accepts 64
  characters at most, trimmed, without control characters, a deliberately
  conservative guess. A longer Home Assistant name is skipped, never cut.
- What an empty name does. The client never sends one.
- Whether the Thread client list (`clients/active`) shows the new name, and
  whether `name` or `display_name` of the node list does. Either one in the
  node list counts as renamed.
- Whether other Network versions than 11.0.104 behave the same.

Not built: syncing areas (no UniFi field is known), renaming Thread clients or
Wi-Fi clients, and renaming at the moment a device is renamed. See [Name sync research](name-sync-research.md)
for the sources and the capture steps that would settle the rest.

## Related

[Safety model](safety-model.md), [Write mode](write-mode.md),
[UniFi account and permissions](unifi-account-permissions.md),
[Configuration](configuration.md), [Known limitations](known-limitations.md).
