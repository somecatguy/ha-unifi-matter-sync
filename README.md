# UniFi Matter Sync

A Home Assistant custom integration that compares the Matter devices in Home
Assistant with the Thread client list of a UniFi Network console and
**reports** which Matter over Thread devices UniFi does not know about yet.
In an opt in write mode it can also **add** them to UniFi, one device per run,
on demand or on an optional schedule. It also provides Thread health sensors
and a mesh card that draws which device routes through which.

It is **report only by default**. It **never deletes** anything in UniFi or in
Home Assistant, and it never writes to UniFi unless you switch on write mode
and confirm a run. In Matter, the only change it can make is the opt in
`remove_stale_fabric` action (off by default), which removes UniFi's stale
fabric from one device you name, see
[Stale UniFi fabric](docs/stale-fabric.md).

## Requirements

- Home Assistant 2026.10.0 or newer with the Matter integration set up.
- One or more UniFi consoles running UniFi Network 11 (tested: 11.0.104 on a
  UCG Ultra; newer versions are checked automatically, see
  [compatibility](docs/compatibility.md)). With more than one console or site,
  give each entry its own Thread network, see
  [More than one UniFi console or site](docs/multiple-consoles.md).
- A dedicated local UniFi account.

## Install

UniFi Matter Sync is in the default [HACS](https://hacs.xyz) catalog.

1. In HACS, search for **UniFi Matter Sync** and choose **Download**, or open
   it directly:

   [![Open your Home Assistant instance and show the repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=somecatguy&repository=ha-unifi-matter-sync&category=integration)
2. Restart Home Assistant.
3. Go to **Settings > Devices & services > Add integration** and pick
   **UniFi Matter Sync**.

## Safety in five bullets

- **Report only by default.** Nothing is sent to UniFi except reads and the
  login until you choose write mode `api` and confirm a run (or switch on the
  optional [automatic sync](docs/automatic-sync.md), off by default).
- **One device per run, one request each.** Only devices reported as
  `missing` are added, never retried automatically. Ambiguous, skipped,
  `present_offline` and unconfirmed devices are never added.
- **Never deletes in UniFi.** The UniFi client can only send GET, POST and one
  opt in name PUT (off by default; when on, Home Assistant overwrites UniFi
  names, see [Name sync](docs/name-sync.md)) to a short allowlist of paths.
  Remove a failed or unwanted node yourself.
- **Pinned TLS, no secrets in logs.** The console certificate is pinned after
  you confirm its fingerprint. Pairing codes, passwords and addresses are never
  logged or shown.
- **Write mode is proven on one setup.** View Only works for the report. Site
  Admin is the lowest role verified to send the add request. Adds have been
  verified live on UniFi Network 11.0.104 (a plug and a bulb, including by the
  scheduled sync). Other UniFi versions and some failure paths are untested,
  see [Known limitations](docs/known-limitations.md).

## Setup

1. On the console, create a dedicated **local** account (for example
   `ha-matter-sync`) with the Network role **View Only**. See
   [UniFi account and permissions](docs/unifi-account-permissions.md).
2. Add the integration and enter the console address (for example
   `192.0.2.1`), the account, its password and the site (usually `default`).
   Keep write mode `report_only`.
3. Compare the SHA-256 certificate fingerprint shown by the setup with the one
   in your browser's certificate viewer for the console URL. Confirm only if
   they match.
4. Choose the Thread network this console is responsible for (preselected
   when UniFi lists one).
5. Press **Run setup doctor** on the UniFi Matter Sync service device and fix
   anything marked **Problem**, see [Setup doctor](docs/doctor.md).
6. Press **Run report (dry run)** and open the notification
   **UniFi Matter Sync report**. It starts with one sentence such as "1 device
   is missing in UniFi. Nothing was changed." and then groups the devices, with
   a next step for each group.
7. Optional, to add missing devices (read the Safety bullets above and
   [Write mode](docs/write-mode.md) first): raise the account to
   **Network: Site Admin**, set write mode to `api` in the options, then open
   **Developer tools > Actions**, switch to YAML mode, choose
   `unifi_matter_sync.sync` and run:

   ```yaml
   action: unifi_matter_sync.sync
   data:
     dry_run: false
     confirm: true
   ```

   > **Warning:** this adds one missing device to UniFi per run. Afterwards,
   > lower the account role and set write mode back to `report_only`.

## Add the mesh card

1. Open a dashboard, choose **Edit dashboard**, then **Add card**.
2. Search for **Thread mesh topology** and pick it.
3. Choose the Thread network sensor named **Channel** as the entity and save.

See [Thread topology](docs/thread-topology.md) for the options and what the
colours mean.

## Blueprints

Ready made automations that notify you through your own notify service. Each
link imports the blueprint into your Home Assistant, see
[Automations and blueprints](docs/automations.md).

- [Notify when a device is missing in UniFi](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fmissing_device.yaml)
- [Notify when a Thread device stays disconnected](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fthread_disconnected.yaml)
- [Notify when a Thread signal stays weak](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fthread_signal_low.yaml)
- [Notify when automatic sync pauses](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fauto_sync_paused.yaml)

## Learn more

- [How it works](docs/how-it-works.md): what it reads, what it does and never does
- [Safety model](docs/safety-model.md): allowlist, pinned TLS, latches, version gate
- [How devices are matched](docs/matching.md): mappings, IPv6, names, nodes without a live client
- [States and outcomes](docs/states-and-outcomes.md): report states and write run results
- [Setup doctor](docs/doctor.md): the first run checklist and what each check means
- [Write mode](docs/write-mode.md): adds, safety rules, one device per run, what is never added
- [Name sync](docs/name-sync.md): opt in, Home Assistant names overwrite UniFi names, in automatic syncs or on demand
- [Automatic sync](docs/automatic-sync.md): optional schedule, pausing, re-adding vanished devices
- [Sleepy devices](docs/sleepy-devices.md): battery devices UniFi may not see
- [UniFi account and permissions](docs/unifi-account-permissions.md): roles, requests, finding the lowest role
- [Configuration](docs/configuration.md): setup fields, entities, options and services
- [Events and notifications](docs/events-and-notifications.md): events, repair issues, notify service
- [More than one UniFi console or site](docs/multiple-consoles.md): Thread network scope per entry, refusal rules, upgrade
- [Stale UniFi fabric](docs/stale-fabric.md): devices that still hold UniFi's fabric
- [Thread health sensors](docs/thread-health.md) and [Thread topology](docs/thread-topology.md): signal and connectivity sensors, the mesh card
- [Troubleshooting](docs/troubleshooting.md) and [Connection handling](docs/connection-handling.md): failed adds, rollback, retries, logging
- [Known limitations](docs/known-limitations.md), [Roadmap](docs/roadmap.md), [Development](docs/development.md) and [Publishing checklist](docs/PUBLISHING.md)

Found a bug or want a feature? Please file a
[GitHub issue](https://github.com/somecatguy/ha-unifi-matter-sync/issues).

## License

MIT, see [LICENSE](LICENSE).
