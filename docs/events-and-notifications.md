# Events and notifications

The integration tells you when a Matter device becomes missing in UniFi, so you
do not have to press the report button to find out. There are four parts: an
event on the Home Assistant bus, one repair issue per missing device, an
optional notify service, and two sensor attributes.

None of them contains a pairing code, an address or an id. Only device names,
models, states and a sanitized UniFi error code are used.

A report is any run of the report button, the `sync` service (dry run or
write) or the automatic sync. They all go through the same code, so a manual
and an automatic run behave the same.
A report that is blocked (for example an untested UniFi Network version) does
not change anything described here.

## The event

Event type: `unifi_matter_sync_changed`.

It is fired in two situations, told apart by the `reason` field.

### `reason: missing_changed`

Fired when the set of missing devices differs from the set in the previous
report. A report with the same set fires nothing. The last known set is stored,
so a restart or reload does not fire it again. On a fresh install the first
report fires only if at least one device is missing.

```yaml
entry_id: 01ABCDEF...          # the config entry id
reason: missing_changed
missing:                       # every device missing now
  - name: Globe lamp
    model: LAMPA Globe 1521lm
    state: missing
new_missing:                   # names that were not missing before (may be empty)
  - Globe lamp
```

### `reason: add`

Fired after every add attempt of a write run, once per device the run tried,
whatever the outcome. `missing` is the set after the run.

```yaml
entry_id: 01ABCDEF...
reason: add
missing: []                    # same object shape as above
device: Globe lamp             # device name
model: LAMPA Globe 1521lm
outcome: added                 # see below
error_code: null               # UniFi error code or null
```

`outcome` is one of: `added`, `already_present`, `not_missing`, `timeout`,
`failed`, `window_failed`, `outcome_unknown`, `in_progress_elsewhere`,
`write_unsupported`, `error`, `present_offline`, `thread_not_confirmed`,
`fabrics_full`, `pending_retry`, `already_added`, `mapped_client_absent`,
`missing_unconfirmed`. The same keywords are used in the `sync` service
response.

`error_code` is only a UniFi status code made of capital letters, digits and
underscores (for example `COMMISSIONING_REJECTED`). Anything else is replaced
by `OTHER`. It is `null` when there is no code.

When a write run adds the last missing device, both events fire: first
`missing_changed` (with an empty `missing` list), then `add`.

### Automation example

This sends a mobile notification when devices become missing, and another one
when an add fails.

```yaml
automation:
  - alias: "Matter device missing in UniFi"
    triggers:
      - trigger: event
        event_type: unifi_matter_sync_changed
        event_data:
          reason: missing_changed
    conditions:
      - condition: template
        value_template: "{{ trigger.event.data.new_missing | length > 0 }}"
    actions:
      - action: notify.mobile_app_phone
        data:
          title: "Missing in UniFi"
          message: "{{ trigger.event.data.new_missing | join(', ') }}"

  - alias: "Matter add did not work"
    triggers:
      - trigger: event
        event_type: unifi_matter_sync_changed
        event_data:
          reason: add
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.event.data.outcome in
             ['failed', 'timeout', 'window_failed', 'outcome_unknown'] }}
    actions:
      - action: notify.mobile_app_phone
        data:
          message: >-
            Adding {{ trigger.event.data.device }} to UniFi ended with
            {{ trigger.event.data.outcome }}.
```

Replace `notify.mobile_app_phone` with your own notify service.

Ready made blueprints (with import buttons) and more examples are in
[Automations and blueprints](automations.md).

## The name event

Event type: `unifi_matter_sync_name_synced`. Fired after every real name
change attempt of [Name sync](name-sync.md) (action or automatic run), also
when UniFi refused it. Fields: `entry_id`, `node_id` (the UniFi Matter node
id), `old` (the UniFi name before, or null), `new` (the name sent) and
`result` (`renamed`, `not_changed`, `unknown` or `refused`). The names are
the plain text of your devices, not shortened. The old name is also in the
Home Assistant log, so it can be put back by hand.

## Event entities

The same moments are also shown as two event entities on the service device,
so they appear in the logbook and can be used as a trigger without writing an
event trigger by hand. They are disabled by default: enable them under
Settings, Devices and services, Entities.

- `Missing devices` has the event types `missing_changed`, `add_succeeded` and
  `add_failed`. Attributes: `missing_count`, `missing_devices` and
  `new_missing` (at most 10 names), or for an add `device`, `model`,
  `outcome`, `error_code` and `missing_count`.
- `Maintenance` has the event types `fabric_removed` and `name_synced`.
  Attributes: `result`, and for a fabric removal also `device` and
  `error_code`.

The entities only listen to the bus events above, filtered by their own entry,
so the events and the blueprints are unchanged. They never carry a node id, an
entry id or the old and new name of a rename.

## Repair issues

Every missing device gets one repair issue (severity warning, not fixable). It
shows the device name and model and is cleared at the next report in which the
device is matched, present offline or skipped (for example ignored). Issue ids
are a hash of the device key, so no node number is exposed.

At most 20 devices get their own issue. If more are missing, one summary issue
says how many more there are. Repairs are refreshed by every report, so after
a Home Assistant restart they come back with the next report.

## More than one entry

Every repair issue title names its entry. An entry from before issue 16, and
a first entry, keep the original ids (for example the notification
`unifi_matter_sync_report` and the issue `auto_sync_paused`). An entry added
next to another one carries its entry id in every notification id and issue
id (for example `unifi_matter_sync_report_` followed by the entry id), and
its notification titles and notify messages name the entry. The event always
carries `entry_id`, so an automation can tell the entries apart. One entry's
report, reload or removal never touches another entry's issues or
notifications. See
[More than one UniFi console or site](multiple-consoles.md).

## Optional notify target

In the options, choose Settings and fill in "Notify service for new missing
devices", for example `notify.mobile_app_phone`. Empty (the default) turns it
off.

- It is called only when the set of missing devices grows, with a message
  that lists the names of the devices that are new, nothing else.
- If the service does not exist when it is called, nothing happens and only a
  debug log line is written. A failing service is tolerated the same way: the
  report, the event and the repairs are never affected.
- A value that is not in the form `domain.service` is refused in the form.

## Sensor attributes

The "Missing in UniFi" sensor has two attributes after a report has run:

| Attribute | Meaning |
|---|---|
| `missing_devices` | List of the names of the missing devices |
| `last_report` | Time of the report as an ISO 8601 timestamp |

They are absent until a report has run and while the last report was blocked.
