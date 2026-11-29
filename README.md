# UniFi Matter Sync

A Home Assistant custom integration that compares the Matter devices in Home
Assistant's Matter integration with the Thread client list of a UniFi Network
console, and **reports** which Matter over Thread devices UniFi does not know
about yet.

Version 0.1 is **report only**.

## What it does

- Reads Matter nodes from Home Assistant's built-in Matter integration.
- Reads the Matter Thread client list from UniFi Network (read-only GET
  requests, plus the login POST).
- Matches them and shows a report as one persistent notification, a
  "Missing in UniFi" sensor and a service response.
- Optionally opens a Matter commissioning window on one device you choose and
  returns the pairing code in the service response (`generate_share_code`).

## What it does not do

- It **never deletes** anything, in UniFi, in Matter or in Home Assistant.
- It **never writes to UniFi** in v0.1. Adding devices to UniFi is planned for
  v0.2 and is not implemented.
- There is **no automatic sync** and no polling. Reports only run when you
  press the button or call the service.
- **Thread only.** Wi-Fi and Ethernet Matter devices are skipped.
- No renaming of devices.

## Safety model

- **Read-only client.** The UniFi client can only send the (method, path) pairs
  in an allowlist: GET for sysinfo and the active client list, and POST for
  login. A contract test enforces this and also forbids any delete, remove,
  forget, unadopt or rename method.
- **Pinned TLS.** During setup the integration fetches the console certificate
  and shows its SHA-256 fingerprint. You compare it out of band with your
  browser's certificate viewer for the console URL and confirm. Every later
  connection must match it. There is no option to disable TLS verification. A
  changed certificate stops all traffic, raises a repair issue and asks you to
  re-authenticate and confirm the new fingerprint.
- **Dedicated session.** The integration uses its own HTTP session and cookie
  jar, never Home Assistant's shared session.
- **Login throttling.** At most one login per 60 seconds, one re-login after a
  401, and a 15 minute pause after a 429 from the console. Bad credentials go
  straight to re-authentication and never loop.
- **No secrets in logs.** Response bodies are never logged. Share codes,
  passwords, fingerprints and addresses never appear in logs, notifications or
  diagnostics. Tests check this at DEBUG level.
- **Version gate.** Only UniFi Network 11.0.104 has been tested. Any other
  version creates a repair issue and pauses reports until you enable "Allow
  untested UniFi Network version" in the options.
- **Fails closed.** If the Matter integration or its client is not reachable,
  a repair issue is raised and nothing else happens.
- **Admin only.** Both services are registered as admin services. Note that
  automations and scripts run in the system context, so any automation you
  write can call them.

## Requirements

- Home Assistant 2026.10.0 or newer with the Matter integration set up.
- A UniFi console running UniFi Network 11 (tested: 11.0.104).
- A dedicated local UniFi account.

## Installation (HACS custom repository)

1. In HACS, open the menu, choose **Custom repositories**.
2. Add `https://github.com/somecatguy/ha-unifi-matter-sync` with type
   **Integration**.
3. Install **UniFi Matter Sync** and restart Home Assistant.
4. Go to **Settings > Devices & services > Add integration** and pick
   **UniFi Matter Sync**.

## UniFi account

Create a dedicated **local** account on the console, for example named
`ha-matter-sync`, with the **View Only** role for UniFi Network. Do not reuse
an administrator or a cloud account.

> It is **UNVERIFIED** whether the View Only role may read the endpoints used
> (`stat/sysinfo` and the V2 active client list with Matter Thread clients).
> If setup fails with invalid authentication or access denied, check the
> role first.

## Setup

1. Enter the console address (for example `192.0.2.1` or
   `unifi.example.invalid`), port 443, the username `<UNIFI_USER>`, the
   password and the site (usually `default`). Write mode is shown as
   `report_only` and cannot be changed in v0.1.
2. The next step shows the console certificate fingerprint. Open the console
   URL in your browser, open the certificate viewer and compare the SHA-256
   fingerprint character by character. Only confirm if they match.

## Using it

- **Button** "Run report (dry run)": runs the report.
- **Sensor** "Missing in UniFi": number of devices reported as missing.
  Unknown until the first report.
- **Notification** `unifi_matter_sync_report`: a table with device,
  vendor/model, state and reason. It contains no codes, addresses or serials.

### States

| State | Meaning |
|---|---|
| matched | Found in UniFi (manual mapping, learned mapping or name match) |
| missing | Not found in UniFi |
| ambiguous | Cannot tell which UniFi client it is (for example identical bulbs). Map it manually in the options |
| skipped | Not evaluated: unavailable, not_thread, bridge, test_node, ignored, sleepy or pending (added less than 30 minutes ago) |

Clients that only exist in UniFi are listed as "Only in UniFi (no action)".

### Options

- **Settings:** ignored devices, sleepy model words (defaults: `BILRESA`,
  `HEIMAN Smoke`; battery powered and ICD nodes are also treated as sleepy),
  allow untested UniFi Network version.
- **Map a device manually:** pick a Home Assistant Matter device, then pick
  the matching UniFi Thread client from a live list. Pick "(no manual
  mapping)" to clear a mapping.

### Services

Report (dry run, the only mode in v0.1):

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

`dry_run: false` is rejected in v0.1 with "Write mode is not available in
version 0.1".

Generate a share code for one device:

```yaml
action: unifi_matter_sync.generate_share_code
data:
  device_id: 0123456789abcdef0123456789abcdef
  confirm: true
  timeout: 180
response_variable: share
```

- `confirm: true` is required.
- `timeout` is clamped to 120..300 seconds (default 180).
- The code is returned **only** in the service response. It is never put in a
  notification or a log.
- If anything fails after the window was requested, the integration tries to
  revoke the window. If the call succeeds, the window simply expires after
  the timeout.
- For a sleepy device the response contains a warning: wake the device right
  before using the code.
- **Generating a code adds nothing to any fabric** unless someone uses the
  code within the window.

## Fabric slot warning

Matter devices support a limited number of fabrics (often 5). When adding
devices to UniFi becomes available in v0.2, every device added will use one
fabric slot on that device. Check how many fabrics your devices already use
before doing that.

## Rollback

- To undo anything you did in UniFi with a share code, remove the device in
  the UniFi Network UI.
- To remove this integration: delete it under **Settings > Devices &
  services**, then uninstall it in HACS. It stores only its config entry and a
  small mapping file (`.storage/unifi_matter_sync.<entry_id>`).

## Known limitations

- **Matter internals are unverified on the target release.** The integration
  reads `hass.config_entries.async_loaded_entries("matter")[0].runtime_data.adapter.matter_client`.
  This exists in the Home Assistant 2026.10.4 source used by the test harness,
  but has not been verified against a live 2026.11.x install. If it is
  missing, the integration fails closed with a repair issue.
- **Commissioning window API** is assumed to be
  `MatterClient.open_commissioning_window(node_id, timeout=...)` returning an
  object with `setup_manual_code`, `setup_qr_code` and `setup_pin_code`. It is
  exercised only through fakes.
- **Revoking a window** has no direct client method. The integration tries a
  `revoke_commissioning` method, then an AdministratorCommissioning
  RevokeCommissioning command through `send_device_command` when the CHIP
  cluster objects are importable, and otherwise logs "revoke unsupported" and
  lets the window expire.
- **Thread detection** uses the NetworkCommissioning feature map on endpoint 0
  when available, otherwise a node is assumed to be Thread. Ignore it in the
  options if that is wrong.
- **UniFi field mapping** for the V2 active client list is based on the
  documented field names and has only been tested against synthetic data.
  Missing keys are tolerated.
- **Controller id** comes from `anonymous_controller_id` in sysinfo. If it is
  missing, a hash of host and port is used instead.
- **Identical devices** (same vendor, model and name) cannot be told apart
  from Home Assistant data. They are reported as ambiguous until you map them
  manually.
- Only one UniFi console and the first loaded Matter entry are used by the
  services.

## Development

```bash
uv python install 3.14
uv venv --python 3.14
uv pip install -r requirements_test.txt
scripts/gate.sh
```

The gate runs ruff, ruff format, mypy, JSON/YAML validation, a scan for em and
en dash characters and pytest with coverage (fail under 80 percent).

The test harness `pytest-homeassistant-custom-component` 0.13.375 pins Home
Assistant 2026.10.4. Brand images are generated by
`scripts/make_brand.py`.

An optional development Home Assistant is in `dev/docker-compose.yml`. It
binds to 127.0.0.1 only.

## License

MIT, see [LICENSE](LICENSE).
