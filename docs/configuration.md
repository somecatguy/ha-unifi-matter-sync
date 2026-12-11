# Configuration

Setup fields, entities, options and services with their fields. [Back to the README](../README.md)

## Setup fields

1. Enter the console address (for example `192.0.2.1` or
   `unifi.example.invalid`), port 443, the username (for example
   `ha-matter-sync`), the password, the site (usually `default`) and the write
   mode. Keep `report_only` (the default) unless you want the `sync` service
   to add devices; you can change it later in the options.
2. The next step shows the console certificate fingerprint. Open the console
   URL in your browser, open the certificate viewer and compare the SHA-256
   fingerprint character by character. Only confirm if they match.
3. After the login, **Choose the Thread network** lists the Thread networks
   UniFi reports for this console and site. Pick the one whose Matter devices
   this entry is responsible for; with exactly one network it is preselected.
   **All Thread networks (no scope)** compares every Matter Thread device, as
   before, and is right when this is your only UniFi entry. With more than one
   entry, an entry without its own Thread network is report only. Two entries
   cannot have the same network. See
   [More than one UniFi console or site](multiple-consoles.md).

The integration can be added once per UniFi console and site. Adding the
same console and site again stops with "already configured".

For the account and its role see
[UniFi account and permissions](unifi-account-permissions.md).

## Changing the connection (reconfigure)

To change the console address, port, username, password, site or Thread
network without removing the integration, open **Settings > Devices &
services > UniFi Matter Sync > three dots menu > Reconfigure**. Write mode
stays in the options.

The **Thread network** field lists the networks of the last Thread health
poll and the current choice; you can also type a name. A new choice must be
one UniFi lists after the login, otherwise the form shows "UniFi does not
list this Thread network". An unchanged choice is kept even when UniFi's
network list cannot be read. A site that another entry of the same console
already has stops with "already configured"; the unique id of the entry
never changes.

1. The form is filled in with the current values, except the password: enter
   it again, also when it did not change.
2. The integration first reads only the console certificate. No username or
   password is sent yet.
3. What happens next depends on the certificate and the address:
   - **Same address, pinned certificate:** it logs in right away.
   - **Same address, different certificate:** a step shows the pinned and the
     new SHA-256 fingerprint. Compare the new one with your browser's
     certificate viewer for the console URL and only confirm if you replaced
     the certificate yourself. Pinning is never switched off.
   - **New address:** a step shows the pinned fingerprint and the one the new
     address presents, and always asks for a confirmation, even when they are
     equal. Until the login proves otherwise, a new address is treated as a
     possibly different console. The stored mappings, add records and pending
     add attempts belong to the old console.
4. After the confirmation it logs in, reads the console identity, the
   Thread client list and the Thread networks. If the console is a different one than the configured
   console, the flow stops with "This is a different UniFi console than the
   configured one" and nothing changes. To switch to another console, remove
   the integration and add it again.
5. On success the entry is saved and reloaded. Options, manual mappings, add
   records, pending add attempts, the write latch and the automatic add pause
   are kept.

Errors (invalid authentication, failed to connect) are shown on the form and
leave the current configuration unchanged. Re-authentication, which Home
Assistant starts by itself after a rejected login or a certificate change,
only asks for the username and password and keeps the address.

## Entities

- **Button** "Run report (dry run)": runs the report.
- **Sensor** "Missing in UniFi": number of devices reported as missing.
  Unknown until the first report.
- **Notification** `unifi_matter_sync_report`: a table with device,
  vendor/model, state and reason, and one line "IPv6 evidence for N of M
  Matter nodes and K of L UniFi clients". It contains no codes, addresses or
  serials. Manual runs always update it; automatic runs only when something
  changed, see [Automatic sync](automatic-sync.md). Home Assistant cannot
  translate persistent notifications, so their text is English.
- **Sensor** "Last automatic sync": when the last automatic run happened
  (timestamp), with the result keyword and counts as attributes. Unknown
  until the first automatic run.

Thread health sensors are described in [Thread health](thread-health.md), the
event and repair issues for missing devices in
[Events and notifications](events-and-notifications.md).

## Options

- **Settings** fields, in the sections of the form (**Sync and
  notifications**, **Thread health**, **Devices** and the collapsed
  **Advanced and dangerous** section). Switching write mode to
  `api`, **Allow stale fabric removal (cannot be undone)**, **No other UniFi console controls my Matter devices**, **Allow copying Home Assistant names to UniFi**, **Add devices again that disappeared from UniFi** on shows a
  confirmation step first (**I understand**); nothing is saved until
  you confirm:
  - **Write mode**: `report_only` (the default) or `api`, see
    [Write mode](write-mode.md). After the write latch switched write mode off,
    the settings show `report_only`; choosing `api` again clears the latch and
    allows one more try.
  - **Ignored devices**: Matter nodes that are never reported.
  - **Sleepy models**: vendor or model words (defaults: `BILRESA`,
    `HEIMAN Smoke`) of battery devices that bulk reports skip. Battery powered
    and ICD nodes are also treated as sleepy.
  - **Allow reports on an untested UniFi Network version**: off by default.
  - **Allow writes on an untested UniFi Network version**: a separate toggle,
    off by default, bound to the first untested version it is used on.
  - **Sync Home Assistant names to UniFi**: off by default. Renames on every
    automatic sync run, and is needed by the `sync_names` action. Home Assistant is then the master: matched
    UniFi Matter nodes get the Home Assistant name, replacing any name set in
    UniFi (write mode `api` also needed). While it is on, the report shows a
    name preview. See [Name sync](name-sync.md).
  - **Add devices again that disappeared from UniFi**: off by default. Home
    Assistant is then the master: a device this integration added earlier
    and that UniFi no longer lists is added again, one per run, after 3
    automatic reports confirmed it missing, with several more conditions
    (write mode `api` needed). See
    [Automatic sync](automatic-sync.md#adding-devices-again-that-disappeared-from-unifi).
  - **Allow stale fabric removal (cannot be undone)**: off by default. Needed by the
    `remove_stale_fabric` action, the only feature that changes a device;
    see [Stale UniFi fabric](stale-fabric.md#guarded-removal-with-the-remove_stale_fabric-action).
  - **No other UniFi console controls my Matter devices**: off by default. Also needed by
    `remove_stale_fabric`: it confirms that no other UniFi console (also one
    not set up in Home Assistant) controls your devices. Removal is refused
    when more than one entry exists.
  - **Clear pending add attempts for these devices** and **Clear add records
    for these devices**: both per device, see [Write mode](write-mode.md).
  - **Automatic sync** and **Automatic sync interval**, see
    [Automatic sync](automatic-sync.md).
  - **Notify service for new missing devices**: optional, a notify service such
    as `notify.mobile_app_phone`, see
    [Events and notifications](events-and-notifications.md). Leave it empty to
    turn it off.
  - **Thread health polling** (on by default; turn it off to stop all polling)
    and **Thread health interval** (1 to 60 minutes, default 5), see
    [Thread health](thread-health.md).
  - **Read the UniFi Matter node list for the drift sensor**: off by default.
    Each health poll then reads one more list, read only, for the UniFi
    drift sensor, see [Drift](thread-health.md#drift).
  - **Alert on unknown Matter fabrics**: off by default. A Matter fabric on
    the Thread network that is not in the known set raises a repair issue,
    see [Matter fabrics](thread-health.md#matter-fabrics).
  - **Thread link alerts**: off by default. Turns on the Weak Thread link
    and Thread parent flapping binary sensors, see
    [Link alerts](thread-health.md#link-alerts). The four fields below it
    tune them: **Weak signal threshold** (-120 to -40 dBm, default -90),
    **Polls below the threshold** (1 to 20, default 3), **Parent changes
    that count as flapping** (2 to 20, default 3) and **Parent flapping
    window** (5 to 1440 minutes, default 60).
- **Settings while Matter is not available:** the step still opens, so you
  can switch write mode or automatic sync off during a Matter outage. Devices
  are then shown by node number only, and a note above the form says so.
- **Settings while the integration is not loaded** (for example while it
  retries the connection): the two clear choices are hidden, because they
  change the stored state of a loaded integration. The other settings can be
  saved.
- **Map a device manually:** pick a Home Assistant Matter device, then pick
  the matching UniFi Thread client from a live list. Pick "(no manual
  mapping)" to clear a mapping.

## Languages

The setup and options dialogs, entity names, action descriptions, error
messages and repair issues are available in English and Swedish. Home
Assistant picks the language from your user profile. The persistent
notifications and report texts stay English, because Home Assistant cannot
translate them. The Swedish text was written with AI help and is open to
corrections from native speakers.

To add a language, copy `custom_components/unifi_matter_sync/strings.json`
to `translations/` using the language code as the file name (for example `sv.json`) and translate the values only. Keep
every key, every placeholder in curly braces and every technical word such
as `dry_run`, `confirm` and `report_only` unchanged, and use no HTML-like
text. The test in `tests/test_translations_sv.py` shows what is checked.

## Removing the integration

Delete the entry under **Settings > Devices & services > UniFi Matter Sync >
three dots menu > Delete**. This removes its entities, devices, storage file,
repair issues and notifications from Home Assistant. With more than one
entry, only that entry's own storage file, repair issues and notifications
go; the other entries keep theirs. It changes nothing in
UniFi or Matter: devices it added to UniFi, and the dedicated UniFi account,
stay until you remove them there. Details are in
[Troubleshooting](troubleshooting.md#removing-the-integration).

## Services

Every action has an optional `config_entry_id` field (**Config entry**). With
one entry it can be left out. With more than one entry the action uses the
entry you name, or, for an action with a device, the one entry whose Thread
network the device is on; otherwise it refuses with "it is not clear which
one to use" and changes nothing. The setup doctor needs the entry whenever
more than one is set up. See
[More than one UniFi console or site](multiple-consoles.md#actions-with-several-entries).

```yaml
action: unifi_matter_sync.sync
data:
  config_entry_id: 01JEXAMPLEENTRYID0000000000
  dry_run: true
response_variable: report
```

Which device to pick for `device_id`: the Matter node device. From Home
Assistant 2026.12 on, the Matter integration can split one device into child
devices, for example one per socket of a power strip. A child device stands
for its whole node: the report, an add, a share code, the sleepy device guide
and name sync act on the node, and the name used is always the node device's
name, never the child's. `remove_stale_fabric` refuses a child device (it
cannot be undone, so pick the main device on purpose). A bridged device
(a device behind a Matter bridge) is refused by every action, because
acting on it would act on the whole bridge. Child devices are handled from
the Home Assistant source, not yet verified on a live 2026.12 install.

### `unifi_matter_sync.sync`

Report (dry run, the default):

```yaml
action: unifi_matter_sync.sync
data:
  dry_run: true
response_variable: report
```

Report on one device (sleepy devices are included when targeted):

```yaml
action: unifi_matter_sync.sync
data:
  device_id: 0123456789abcdef0123456789abcdef
response_variable: report
```

Add missing devices to UniFi (write mode `api` only):

```yaml
action: unifi_matter_sync.sync
data:
  dry_run: false
  confirm: true
  max_devices: 1
response_variable: result
```

Fields: `dry_run` (default true), `confirm` (required true for a write),
`max_devices` (default 1, at most 10) and `device_id`.

- Without `confirm: true`, in `report_only`, or after the write latch, the call
  is refused with a translated error and nothing is sent.
- `device_id` limits the run to that device (this is also the only way a
  sleepy device is added).
- There is no `timeout` field. The commissioning window is fixed at the
  Matter server default of 300 seconds: the window is always opened with the
  Matter server's default arguments, which are believed, but not verified,
  to be the same call Home Assistant's own "Share device" button makes. An
  explicit timeout is not passed. One early attempt with an explicit timeout
  ended in `UnknownError` on a real device and a power cycle of that device
  fixed it; the cause is unexplained and was not shown to be the argument
  (python-matter-server's default is the same 300 seconds). This is
  live-sensitive and not yet verified live. The integration polls UniFi
  every 5 seconds for the window length plus 30 seconds.
- The response holds the report plus the per device `results`; see
  [States and outcomes](states-and-outcomes.md).

### `unifi_matter_sync.generate_share_code`

Generate a share code for one device:

```yaml
action: unifi_matter_sync.generate_share_code
data:
  device_id: 0123456789abcdef0123456789abcdef
  confirm: true
response_variable: share
```

- `confirm: true` is required.
- The window is fixed at the Matter server default of 300 seconds (no
  `timeout` field, see above). The response still reports `timeout: 300`.
- The code is returned **only** in the service response. It is never put in a
  notification or a log by this integration. If you call it from an
  automation or script with `response_variable`, the response (with the code)
  can end up in the saved automation trace.
- It is refused while a write run of any entry is active, and a write run is
  refused while a share is being generated: one at a time across all
  entries.
- The integration revokes a window only if this call opened it and something
  failed afterwards. If the call succeeds, the window simply expires after the
  timeout.
- For a sleepy device the response contains a warning: wake the device right
  before using the code.
- **Generating a code adds nothing to any fabric** unless someone uses the
  code within the window.

### `unifi_matter_sync.sync_names`

Off by default (needs **Allow copying Home Assistant names to UniFi**; a real
run also needs write mode `api` and no write latch, as for an add). Home
Assistant is the master: it renames the UniFi Matter node of every matched
device whose UniFi name differs, replacing any name set in UniFi, one after
the other, and stops at the first unexpected answer. Preview first (the
default):

```yaml
action: unifi_matter_sync.sync_names
data: {}
response_variable: preview
```

Then rename the nodes:

```yaml
action: unifi_matter_sync.sync_names
data:
  dry_run: false
  confirm: true
response_variable: renamed
```

Fields: `device_id` (optional, a Matter device; without it every device that
differs), `confirm` (needed when `dry_run` is false) and
`dry_run` (default true). The response holds `result` (`would_rename`,
`nothing_to_do`, `renamed`, `not_changed`, `unknown`, `refused`,
`changed_since_preview`), `dry_run`, `message`, `changes` (per renamed node:
`device`, `old`, `new`, `result`, `error`) and `devices` (one row per compared
device: `name`, `unifi_name`, `ha_name`, `action` (`would_rename`,
`already_equal` or `skipped`), `reason` and `message`). A refused request (403,
404 or 405) is a translated error and the feature stays off until the entry is
reloaded. Every guard and what is unverified: [Name sync](name-sync.md).

### `unifi_matter_sync.remove_stale_fabric`

Off by default (needs **Allow stale fabric removal (cannot be undone)** and
**No other UniFi console controls my Matter devices** in the settings, and a single entry; write mode api
and the untested version write toggle apply as for an add). Removes UniFi's stale fabric from one device that is
`stale_unifi_fabric` in a fresh check. Check first with a dry run (the
default):

```yaml
action: unifi_matter_sync.remove_stale_fabric
data:
  device_id: 0123456789abcdef0123456789abcdef
  confirm: false
response_variable: check
```

Then remove it:

```yaml
action: unifi_matter_sync.remove_stale_fabric
data:
  device_id: 0123456789abcdef0123456789abcdef
  dry_run: false
  confirm: true
response_variable: removal
```

Fields: `device_id` (required, exactly one device), `confirm` (required,
true to remove) and `dry_run` (default true). The response holds `name`,
`result` (`would_remove`, `removed`, `not_removed` or `unknown`), `dry_run`,
`error` (an error class or status, or null) and `message`. Every refusal is
a translated error and changes nothing. All rules are in
[Stale UniFi fabric](stale-fabric.md#guarded-removal-with-the-remove_stale_fabric-action).
