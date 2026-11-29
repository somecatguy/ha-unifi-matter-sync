# UniFi Matter Sync

A Home Assistant custom integration that compares the Matter devices in Home
Assistant's Matter integration with the Thread client list of a UniFi Network
console, **reports** which Matter over Thread devices UniFi does not know about
yet, and (new in 0.2, opt in) **adds** them to UniFi one at a time.

It is **report only by default**. Write mode is new: it has been
tested only against fakes and a captured request shape, not against a live
console. Report only works with the **View Only** role for Network; write mode
needs at least **Site Admin** (see [UniFi account and
permissions](#unifi-account-and-permissions)). Keep it at one device per run
until you have seen it work on your own console.

Version 0.3 matches identical devices (for example several bulbs of the same
model and name) automatically by their IPv6 addresses, so a manual mapping is
only a fallback. See [How devices are matched](#how-devices-are-matched).

Version 0.4 adds an optional **automatic sync**, off by default. See
[Automatic sync](#automatic-sync).

## What it does

- Reads Matter nodes from Home Assistant's built-in Matter integration.
- Reads the Matter Thread client list from UniFi Network (read-only GET
  requests, plus the login POST).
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
- Optionally (off by default) runs the report on a schedule, and in write
  mode `api` adds at most one missing device per scheduled run.
- Fires an event, creates repair issues and can call a notify service when devices
  become missing: see [Events and notifications](docs/events-and-notifications.md).

A Thread topology card is available, see [docs/thread-topology.md](docs/thread-topology.md).

## What it does not do

- It **never deletes** anything, in UniFi, in Matter or in Home Assistant. A
  device UniFi failed to add stays in the UniFi list until you remove it in
  the UniFi Network UI.
- It **never writes to UniFi** unless write mode is `api` and either you
  call `sync` with `dry_run: false` and `confirm: true`, or you switched on
  the optional automatic sync (see [Automatic sync](#automatic-sync)).
- There is **no polling by default**. Reports and writes only run when you
  press the button or call the service, unless you switch on the optional
  automatic sync (off by default).
- Exception: the read only [Thread health sensors](docs/thread-health.md) poll two GET requests (clients, Thread networks) every 5 minutes by default.
- **Thread only.** Wi-Fi and Ethernet Matter devices are skipped.
- No renaming of devices, in UniFi or anywhere else.
- It never adds a device reported as ambiguous, skipped, `present_offline` or
  missing with the note `missing_unconfirmed`.

## How it works

- **What a report reads.** From UniFi: the Network version (sysinfo), the
  list of live Matter Thread clients and, since 0.3.1, the Matter node list
  (Settings > Matter). From Home Assistant: the devices of its Matter
  integration, with their model, vendor, availability and, when present,
  the addresses they report.
- **How matching works.** Manual mappings first, then stored mappings
  learned from earlier name matches, then IPv6 address evidence, then names
  plus vendor and model, then a count per vendor and model. See [How
  devices are matched](#how-devices-are-matched).
- **The states.** `matched`, `missing`, missing with the note
  `missing_unconfirmed`, `present_offline`, `ambiguous` and `skipped`. See
  [States](#states). Only plain `missing` devices are ever added.
- **What an add does, step by step.** The device is matched again against a
  fresh UniFi list; if UniFi already lists it, nothing happens. Otherwise
  Home Assistant opens a commissioning window on the device (default
  arguments, 300 seconds), the integration sends the 11 digit manual
  pairing code to UniFi in exactly one POST, then waits and polls the
  UniFi node list for the outcome. On a failure the window is revoked when
  that is safe. There are no retries.
- **When it runs.** Nothing runs unless you press the button, call a
  service, or switch on the optional automatic sync.
- **Nothing is ever deleted** in UniFi, in Matter or in Home Assistant.

## Safety model

- **Allowlisted client.** The UniFi client can only send GET and POST, and
  only the (method, path) pairs in an allowlist: GET for sysinfo, the active
  client list and the Matter node list, POST for login and POST for adding one
  Matter device. DELETE, PUT and PATCH cannot be sent at all. A contract test
  enforces this and also forbids any delete, remove, forget, unadopt or rename
  method.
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
- **No secrets in logs.** Response bodies are never logged. Share and setup
  codes, passwords, fingerprints and addresses never appear in logs,
  notifications, diagnostics, exceptions or the `sync` response. UniFi returns
  the setup code masked; the client drops that field when parsing. UniFi
  error codes are reduced to `[A-Z0-9_]` (anything else becomes `OTHER`)
  before they are logged or shown. Tests check this at DEBUG level and on
  every error path.
- **Version gate.** Only UniFi Network 11.0.104 has been tested. Any other
  version creates a repair issue and pauses reports until you enable "Allow
  reports on an untested UniFi Network version". Writes on an untested
  version need a second, separate toggle, "Allow writes on an untested UniFi
  Network version" (off by default). It is bound to the first untested
  version it is used on and switches itself off when the detected version
  changes. Each add record stores the Network version it was made on.
- **Write latch.** If UniFi refuses an add with 403, 404 or 405, answers in a
  way this version does not understand (`unexpected_response`), or lists a
  Matter node with an unknown status (`unknown_status:<STATUS>`), write mode
  is switched off for the entry (stored, survives restarts), a
  `write_unsupported` repair issue names the reason and the Network version,
  and the run returns `generate_share_code` guidance instead. When UniFi
  accepted the add (any 2xx) but the answer was unusable, the integration
  first waits for the outcome in the node list and latches afterwards. The
  write endpoint is never probed with a test request.
- **Store reset guard.** The first add sets a `write_history` marker in the
  config entry options. If the local store later loads without its history
  (deleted or restored from an old backup), write mode latches off with
  reason `store_reset`, because without the add records a device could be
  added twice. Choose write mode `api` in the options to re-arm it.
- **Fails closed.** If the Matter integration or its client is not reachable,
  a repair issue is raised and nothing else happens.
- **Admin only.** Both services are registered as admin services. Note that
  automations and scripts run in the system context, so any automation you
  write can call them.

### Write mode safety

- One device per run by default (`max_devices: 1`, at most 10), strictly one
  at a time, mains powered devices first.
- Only devices in state **missing** are added. Ambiguous and skipped devices
  never are. Sleepy devices are only added when targeted with `device_id`.
- A device is never added when it has a manual mapping, a stored mapping or
  an add record from an earlier run, even if UniFi no longer lists that
  client (`mapped_client_absent` or `already_added`). Check the UniFi UI,
  then fix the mapping or pick that device under "Clear add records for these
  devices". The clear only affects the devices you pick, and keeps a mapping
  whose UniFi client is still listed. UniFi usually lists devices added this
  way as "Node N", so a cleared device is not matched by name again; map it
  manually if it is still in UniFi.
- Only devices whose NetworkCommissioning feature map confirms Thread are
  added (`thread_not_confirmed` otherwise). The report still treats an
  unknown transport as Thread, as in 0.1.
- When Home Assistant knows the device's fabric table (SupportedFabrics and
  CommissionedFabrics) and it is full, no window is opened (`fabrics_full`).
  When those attributes are missing nothing is checked.
- Right before opening a window the device is matched again against a fresh
  UniFi list. This only catches a device UniFi lists under a mapping or a
  unique name, vendor and model. A device someone added in the UniFi UI that
  UniFi lists as "Node <id>" without vendor or model is **not** recognised,
  so it would cost a window and UniFi decides what happens.
- UniFi gets exactly one add request per device. It is never retried
  automatically. If the response is lost, the integration looks for the new
  node in the UniFi node list instead of sending again. The only repeat is
  after a 401, which means UniFi did not process the request.
- If UniFi is already adding a device (queued or commissioning), the run
  refuses before opening any window.
- A failure, timeout, unknown outcome, commissioning window error
  (`window_failed`) or cancellation aborts the rest of the run. The commissioning window is revoked (best effort, at most 10 seconds;
  the log only says "revoked" or "revoke unsupported") only when this run
  opened it, and never while UniFi was last seen queueing or commissioning
  the device, not even after the wait timed out; then the window is left to
  expire by itself.
- The add counts as possibly sent from the moment the request starts, so a
  cancellation while it is in flight keeps the device blocked. Only answers
  that prove UniFi did not process it (connection never established, 401,
  403, 404, 405, 429 or another 4xx) lift the block again.
- After UniFi reports FAILED, the device is not tried again for 30 minutes.
  When the add may have reached UniFi but the outcome is unknown (timeout,
  lost response, auth error while waiting, cancellation), the device stays
  blocked with no time limit. A later run resolves it from the UniFi node
  list, by the node id, or by the single new node whose `created_at` lies
  between 2 minutes before the attempt and the window plus 90 seconds after
  it. Several candidates, or any node without a plausible millisecond
  `created_at`, keep it blocked. "Clear pending add attempts for these
  devices" in the options lifts the block for the devices you pick only.
- When UniFi reports success, a permanent add record (UniFi node id, time,
  Network version) is stored, plus the mapping to the UniFi client id when
  UniFi gives one. **What is guaranteed:** that device is never added again
  automatically. **What is not:** that the next report shows it as matched.
  That only happens when the UniFi client id from the node list equals the
  id in the active client list, which has not been verified; otherwise the
  device keeps showing as missing (with `already_added` in write runs) until
  you map it manually.
- Only one write run or share code at a time; a concurrent call is refused.
- A Matter node that gets a new node id in Home Assistant (for example after
  re-pairing it) is treated as a new device.
- The add records, pending blocks and the `store_reset` marker belong to the
  config entry. **Deleting and re-adding the integration entry loses all of
  them**, so the new entry cannot know what was added before. Before you
  enable write mode on a re-added entry, review the UniFi Network UI by hand
  and map the devices that are already there.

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

## UniFi account and permissions

Create a dedicated **local** account on the console, for example named
`ha-matter-sync`. Never reuse your own administrator account, a cloud
(Ubiquiti SSO) account or an account with remote access.

### What the integration does with the account

The integration logs in with the account's username and password (a session
login, API keys are not used) and makes only these requests. Anything else is
refused by the client itself.

| Request | Purpose | Needed in |
|---|---|---|
| `POST /api/auth/login` | Log in | Report only and write mode |
| `GET .../stat/sysinfo` | Network version check | Report only and write mode |
| `GET .../v2/api/site/{site}/clients/active?includeMatterThreadClients=true` | List the Matter Thread devices UniFi already knows | Report only and write mode |
| `GET .../v2/api/site/{site}/matter/nodes` | Presence evidence for every report (optional, see "UniFi nodes without a live client"); in write mode also check for an add in progress and follow the add | Report only (optional) and write mode |
| `POST .../v2/api/site/{site}/matter/nodes` | Add exactly one device with a pairing code | Write mode only |

The integration never deletes, renames or edits anything in UniFi. It does not
touch firewall rules, networks, other administrators or any setting.

### Permissions by mode

| Mode | UniFi OS role | Status |
|---|---|---|
| Report only (default) | **Network: View Only**, no other application | **Verified** on Network 11.0.104 (UCG Ultra): login, version check and the Matter Thread client list all work. Whether View Only may also read the Matter node list (used since 0.3.1) is not verified; without it the report still works. |
| Write mode | **Network: Site Admin**, no other application | **Verified** on Network 11.0.104 (UCG Ultra): **Add Device** is offered in **Settings > Matter** and the console accepted an add request (tested with a fake pairing code, no device involved). With **View Only** the **Add Device** option is not offered, so View Only is not enough. **Hotspot** was not tested and is not expected to help (it is a guest portal role). **Full Admin** was not needed. |

On the tested console the Network application offers these roles: None, View
Only, Hotspot, Site Admin and Full Admin. Role names can differ on other
UniFi OS versions. It is not known whether View Only may read `matter/nodes`.
Since 0.3.1 every report reads it as presence evidence; when the role may
not read it, the report still works and says "UniFi Matter node list not
available". In write mode the account has Site Admin anyway. The first add of a real device has not been run yet, so Site Admin is
the lowest role known to work for the request, not a guarantee for every step
of a real commissioning.

### Finding the lowest role that can add devices (no real device needed)

Role names differ between UniFi OS versions, so check what your console
offers. Raise the role one step at a time and stop at the first that works:

1. Edit the account: local access only, remote access off, no SSO, no
   multi-factor authentication (the integration cannot answer a prompt), a
   long random password. Start with Network set to **View Only** and every
   other application set to no access.
2. Sign in to the console as that account in a private browser window and
   open **Settings > Matter**. If **Add Device** is missing, the role is not
   enough. Raise the Network permission one step and sign in again.
3. When **Add Device** appears, confirm that the add is really allowed with a
   fake pairing code. Enter `00000000000`. UniFi should create a node that
   ends as `FAILED` with `COMMISSIONING_REJECTED`. No device is touched and no
   Matter fabric slot is used. A refusal (403) or a missing button means the
   role is still too low.
4. Remove the failed node in the UniFi UI. The integration never deletes
   anything itself.
5. Use that role for the integration account, and nothing higher. On the
   tested console the first role that worked was **Site Admin**. If your
   console behaves differently, please report the role name and your Network
   version in an issue so this table can be completed.

### Recommendations

- Keep the account at **View Only** and `write_mode` at `report_only` for
  everyday use. Raise the role to **Site Admin** and switch write mode on only
  while you add devices, then lower both again.
- Do not give the account Super Admin or Owner, access to other
  applications, remote access or administrator management.
- The password is stored in the Home Assistant config entry, which is part of
  Home Assistant backups. Use a password that is used nowhere else.
- If the account lacks a permission the integration reports invalid
  authentication or access denied. In write mode a `403`, `404` or `405` on
  the add switches write mode off by itself and a repair issue says why.

## Setup

1. Enter the console address (for example `192.0.2.1` or
   `unifi.example.invalid`), port 443, the username `<UNIFI_USER>`, the
   password, the site (usually `default`) and the write mode. Keep
   `report_only` (the default) unless you want the `sync` service to add
   devices; you can change it later in the options.
2. The next step shows the console certificate fingerprint. Open the console
   URL in your browser, open the certificate viewer and compare the SHA-256
   fingerprint character by character. Only confirm if they match.

## Using it

- **Button** "Run report (dry run)": runs the report.
- **Sensor** "Missing in UniFi": number of devices reported as missing.
  Unknown until the first report.
- **Notification** `unifi_matter_sync_report`: a table with device,
  vendor/model, state and reason, and one line "IPv6 evidence for N of M
  Matter nodes and K of L UniFi clients". It contains no codes, addresses or
  serials.
- **Sensor** "Last automatic sync": when the last automatic run happened
  (timestamp), with the result keyword and counts as attributes. Unknown
  until the first automatic run.

### How devices are matched

Home Assistant and UniFi share no id, so each Home Assistant Matter node is
matched in this order, strongest first. A UniFi client is used at most once.

1. **Manual mapping** from the options. It is an explicit decision and always
   wins. When address evidence points elsewhere, the row is still matched
   and notes "manual mapping contradicts address evidence".
2. **Learned mapping**: a name match from an earlier run, stored and reused.
   When address evidence exclusively pairs that client with a different
   node, or that node with a different client, the learned mapping is not
   trusted: the row becomes ambiguous with "stored mapping contradicts
   address evidence".
3. **IPv6 address overlap**: the node and the UniFi client share at least one
   stable IPv6 address. Overlap is counted over every Home Assistant node
   (skipped ones included) and every UniFi client (already mapped ones
   included). A pair needs the node to overlap exactly one client and that
   client to overlap exactly one node, and the client must have the same
   vendor and model as the node, or no model at all. Any wider overlap is a
   conflict and blocks IPv6 pairing for everyone involved; nothing is
   guessed. These rows show "via ipv6". IPv6 matches are never stored: they
   are derived again on every run, so a wrong or stale pairing cannot become
   permanent.
4. **Name** plus vendor (with aliases) plus model, one to one, with
   availability only as a tie-breaker. A name pair is refused when address
   evidence speaks against it: both have addresses that do not overlap, or
   either one overlaps someone else.
5. **Count per vendor and model** on whatever is left: no UniFi client left
   means missing, otherwise ambiguous.

What IPv6 matching needs:

- The Matter node reports its own addresses in the GeneralDiagnostics
  NetworkInterfaces attribute (endpoint 0, cluster 0x33, attribute 0) and
  Home Assistant has it. Only addresses of interfaces of type Thread are
  used. An interface without a type counts only when it is the node's only
  interface and the NetworkCommissioning feature map confirms Thread.
- UniFi lists IPv6 addresses for the Thread client.
- Every address counts except these: link-local (fe80::/10), multicast,
  loopback, unspecified, IPv4-mapped, and Thread RLOC and ALOC addresses
  (interface identifier `0:ff:fe00:xxxx`, which change when the mesh
  re-parents). So the mesh-local ML-EID, OMR addresses, other ULAs, DUAs and
  global addresses all count.
- The parser accepts the address encodings seen in Matter server JSON (hex,
  base64, `hex:` or `b64:` prefixed, a list of byte values, raw bytes) and
  skips anything it cannot read. A node without readable addresses can never
  be matched by IPv6; it falls back to name and count, so it stays ambiguous
  while an unmatched UniFi client of the same model is left.

**Missing but not confirmed.** When IPv6 pairing used up the UniFi clients of
a model, a node of that model left over is reported as missing only with a
note, `missing_unconfirmed`, and is never added automatically, unless both of
these hold: every UniFi client of that model was paired by address evidence,
and the node has its own addresses that overlap no UniFi client at all. A
model where no client was paired by IPv6 behaves as before: no client left
means missing and addable.

Example: three identical bulbs in Home Assistant, two of them in UniFi. If
both UniFi bulbs share an address with one Home Assistant bulb each, those two
are matched via ipv6. If the third bulb reports addresses that UniFi does not
list, it is missing and a write run can add it. If the third bulb reports no
readable addresses, it is `missing_unconfirmed` and is left for you to check.

Re-commissioning a device in Home Assistant gives it a new node id, so a new
key. Any mapping of the old key is orphaned and harmless.

Addresses are evidence only. They are never logged or shown in the
notification, the service response, diagnostics or a repr; only the counts
are. Manual mapping in the options stays available as a fallback.

### UniFi nodes without a live client

UniFi keeps a Matter node list (Settings > Matter) besides the list of live
Thread clients. A device can be listed there as commissioned while it does
not appear as a live Thread client (for example because it is offline or not
seen). Before 0.3.1 such a device looked missing, and a write run tried to
add it a second time, which UniFi rejected (`COMMISSIONING_REJECTED`).

Each report and each write run therefore also reads the UniFi Matter node
list (a GET request that was already allowed). An **orphan node** is a node
with status COMMISSIONED whose client id is missing or not in the live
Thread client list. Nodes with status FAILED, QUEUED or COMMISSIONING are
not presence, and nodes without a device name are ignored. UniFi names these
nodes after the Matter model (product) name and knows no vendor, so they are
compared with the Home Assistant model, never with a name you gave the
device.

After all other matching, per vendor and model:

- If there are at least as many orphan nodes of that model as Home
  Assistant devices of that model still unmatched (available, Thread, not
  ignored), those devices are **present_offline**: never missing, never
  added, no window opened, also not for a targeted `device_id` (the write
  run answers `already_present`).
- If there are fewer orphan nodes than unmatched devices, a device that
  would have been missing is reported as missing with the note
  `missing_unconfirmed` ("UniFi already lists N commissioned node(s) of this
  model without a live Thread client") and is never added: check which
  device is the missing one.
- Without orphan nodes nothing changes.

The report and the service response show the counts `present_offline`,
`orphan_nodes` and `node_list_available`. If the node list cannot be read
(the role may not read it, a 403, 404 or 405, a connection error or an
answer this version does not understand), the report works exactly as in
0.3.0 and shows "UniFi Matter node list not available". This read never
switches write mode off; a write run still does its own strict check right
before it opens a window.

To resolve a present_offline device: open the Matter list in the UniFi
Network UI and check the node of that model. If the device is really gone,
remove the stale node in UniFi; the next report then shows the device as
missing and a write run can add it. If it is only offline, bring it back
online. The integration never removes anything in UniFi itself.

### States

| State | Meaning |
|---|---|
| matched | Found in UniFi (manual mapping, learned mapping, IPv6 address or name match) |
| present_offline | UniFi lists a commissioned node of this model without a live Thread client. Never added |
| missing | Not found in UniFi. With the note `missing_unconfirmed` the absence is not confirmed (by address evidence, or because UniFi lists fewer orphan nodes of this model than there are unmatched devices) and it is never added automatically |
| ambiguous | Cannot tell which UniFi client it is (for example identical bulbs without IPv6 evidence, or a stored mapping that address evidence contradicts). Map it manually in the options as a fallback |
| skipped | Not evaluated: unavailable, not_thread, bridge, test_node, ignored, sleepy or pending (added less than 30 minutes ago) |

Clients that only exist in UniFi are listed as "Only in UniFi (no action)".

### Options

- **Settings:** write mode (`report_only` or `api`), ignored devices, sleepy
  model words (defaults: `BILRESA`, `HEIMAN Smoke`; battery powered and ICD
  nodes are also treated as sleepy), allow reports on an untested UniFi
  Network version, allow writes on an untested version, "Clear pending add
  attempts for these devices" and "Clear add records for these devices"
  (both per device, see above). After the write latch switched
  write mode off,
  the settings show `report_only`; choosing `api` again clears the latch and
  allows one more try. Also "Automatic sync" and "Automatic sync interval",
  see [Automatic sync](#automatic-sync).
- **Map a device manually:** pick a Home Assistant Matter device, then pick
  the matching UniFi Thread client from a live list. Pick "(no manual
  mapping)" to clear a mapping.

### Services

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

- Without `confirm: true`, in `report_only`, or after the write latch, the call
  is refused with a translated error and nothing is sent.
- `device_id` limits the run to that device (this is also the only way a
  sleepy device is added).
- There is no `timeout` field. The commissioning window is fixed at the
  Matter server default of 300 seconds: the window is always opened with the
  Matter server's default arguments, which are believed, but not verified,
  to be the same call Home Assistant's own "Share device" button makes. An
  explicit timeout failed with `UnknownError` on a real device, so no
  timeout is passed until a shorter window is verified live. This is
  live-sensitive and not yet verified live. The integration polls UniFi
  every 5 seconds for the window length plus 30 seconds.
- The response holds the report plus `results` (one entry per device:
  `added`, `already_present`, `already_added`, `mapped_client_absent`,
  `thread_not_confirmed`, `fabrics_full`, `not_missing`, `pending_retry`,
  `timeout`, `outcome_unknown`, `failed` with the UniFi `error_code`,
  `window_failed`, `missing_unconfirmed`, `in_progress_elsewhere`,
  `write_unsupported`, `error` or `not_attempted`),
  `aborted`, `latched_reason` and `guidance`, plus `ipv6_evidence`,
  `missing_unconfirmed`, `present_offline`, `orphan_nodes` and
  `node_list_available` (counts only). It never contains a code or an
  address.
- `missing_unconfirmed` means the device is reported as missing but this is
  not confirmed (see "Missing but not confirmed" and "UniFi nodes without a
  live client" above). No
  window is opened and nothing is sent. Check the UniFi UI, then map it
  manually or share it by hand.
- `window_failed` means Home Assistant's Matter server raised while opening
  the commissioning window. The message is "Home Assistant's Matter server
  could not open a commissioning window (ExceptionClassName). Nothing was
  sent to UniFi." The log names only the exception class and, when present,
  its error code reduced to `[A-Z0-9_]`; the exception message is never
  logged or shown. Nothing stays pending, nothing is latched and the run
  stops. Try the "Share device" button in Home Assistant on the same device
  to see whether the Matter server can open a window at all.
- An auth or certificate error during a write run starts re-authentication
  (and the certificate repair issue), like a report does. A session that
  expired while logins are throttled gives a clear "try again in about a
  minute" error.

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
- It is refused while a write run is active, and a write run is refused while
  a share is being generated.
- The integration revokes a window only if this call opened it and something
  failed afterwards. If the call succeeds, the window simply expires after the
  timeout.
- For a sleepy device the response contains a warning: wake the device right
  before using the code.
- **Generating a code adds nothing to any fabric** unless someone uses the
  code within the window.

## Automatic sync

Off by default. Switch it on under **Settings > Devices & services > UniFi
Matter Sync > Configure > Settings > Automatic sync** and pick an interval:
15 minutes, 1 hour (the default), 6 hours or 24 hours. The interval is only
used while the toggle is on.

What it does:

- The first run starts 5 minutes after the toggle is switched on, after
  Home Assistant starts, or after the interval changes, so Matter and UniFi
  are ready. Then it runs every interval. Manual runs never wait.
- With write mode `report_only`, each run is the normal read-only report
  (notification and sensors are updated). So you can stay on report only
  and still get scheduled reports.
- With write mode `api` (which needs the **Site Admin** role for adds, see
  [UniFi account and permissions](#unifi-account-and-permissions)), each run
  is the normal guarded write run with **at most one device per run**. It
  uses exactly the same checks as a manual write run.
- A run is skipped quietly while a manual report, write run or share code is
  active. Runs never overlap, and a failing run never stops the schedule.

Never added automatically: devices that are ambiguous, skipped, sleepy
(battery and ICD devices are never added automatically), unavailable,
`present_offline`, missing with the note `missing_unconfirmed`, blocked by a
pending attempt or an add record, and anything while write mode is latched
off or the UniFi version is not cleared for writes.

**Pausing.** After any failed automatic add (`failed`, `window_failed`,
`outcome_unknown`, `timeout`, `error` or `write_unsupported`), automatic adds
pause themselves. The pause is stored and survives restarts. A repair issue
"Automatic adds paused" names the outcome and the sanitized code, and a
notification shows the device name and outcome. Automatic reports keep
running, and the failed device additionally stays blocked by the usual
pending rules, so there is no retry storm. `in_progress_elsewhere` is not a
failure: the next run simply tries again.

**Resuming.** While adds are paused, the Automatic sync toggle in the
settings shows off. Switch it on again and save to resume (saving it off
turns automatic sync off and clears the pause). Choosing write mode `api`
again after a latch works the same way.

Recommendation: first watch at least one manual write run on your own
console before you let it run unattended. An automatic sync in write mode
`api` adds devices to UniFi without anyone watching; the notification and
the repair issue are how you find out what happened.

## Fabric slot warning

Matter devices support a limited number of fabrics (often 5). Every device
added to UniFi uses one fabric slot on that device. Check how many fabrics
your devices already use before adding them. What UniFi does when a device has
no free slot has not been verified; it is treated like any other failure and
the UniFi `error_code` is shown.

A device that UniFi no longer lists but that still holds UniFi's fabric is reported as `stale_unifi_fabric` and never added; see [Stale UniFi fabric](docs/stale-fabric.md) for the manual fix.

## Rollback

- To undo anything you did in UniFi with a share code or with write mode,
  remove the device in the UniFi Network UI. The integration never removes
  anything itself.
- To stop all writes, set write mode to `report_only` in the options.
- To remove this integration: delete it under **Settings > Devices &
  services**, then uninstall it in HACS. It stores only its config entry and a
  small mapping file (`.storage/unifi_matter_sync.<entry_id>`).

## Troubleshooting

**COMMISSIONING_REJECTED on a real add.** UniFi accepted the add request but
the device refused to join. A likely cause is a stale fabric: the device
still holds a UniFi fabric (vendor name Ubiquiti) from an earlier pairing,
even though UniFi no longer lists the node. Fix it in Home Assistant: open
the device page, open the Matter actions menu, choose **Manage fabrics**
and remove only the stale **Ubiquiti** entry. Never remove Home Assistant's
own fabric or those of other ecosystems. Then run the report again.

**Opening the commissioning window fails** (`window_failed`). A device can
misbehave here; restarting it (power cycling) helped once. The failure
message names the failing step, so you can tell a window failure apart
from a UniFi failure.

**The device must be online.** A device that Home Assistant shows as
unavailable is skipped and is never added.

## Known limitations

- **Matter internals are unverified on the target release.** The integration
  reads `hass.config_entries.async_loaded_entries("matter")[0].runtime_data.adapter.matter_client`.
  This exists in the Home Assistant 2026.10.4 source used by the test harness,
  but has not been verified against a live 2026.11.x install. If it is
  missing, the integration fails closed with a repair issue.
- **Commissioning window API** (live-sensitive, not yet verified live) is
  always `MatterClient.open_commissioning_window(node_id)` with default
  arguments, believed but not verified to be equivalent to Home Assistant's
  own share button. It is assumed to return an object with
  `setup_manual_code`, `setup_qr_code` and `setup_pin_code`. The first live
  write attempt failed with `UnknownError` when a timeout was passed; the
  default argument call has not been verified live yet. There are no
  retries and no other parameters are set.
- **IPv6 matching** is verified only against fakes. Whether Home Assistant's
  Matter nodes carry NetworkInterfaces (0/51/0) with Thread addresses, and in
  which encoding, has not been checked on a live install. If they do not,
  the report shows "IPv6 evidence for 0 of M Matter nodes" and matching
  works as in 0.2.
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
- UniFi keeps the **last 4 digits** of every setup code it was given (the
  node list shows it masked as `*******1234`). The integration never stores
  or logs it.
- The Matter server add-on may log commissioning parameters at debug level.
  Keep its log level at info or higher while generating codes.
- **Write mode is verified only against fakes** and a request shape captured
  from the UniFi Network 11.0.104 web UI (`POST .../v2/api/site/<site>/matter/nodes`
  with the 11 digit manual code, then polling the node list). The **Site
  Admin** role was verified to be able to send the add request (with a fake
  code). Unverified: that a real device commissions end to end, whether UniFi
  would accept the `MT:` QR payload (only
  the 11 digit manual code is ever sent), the behaviour when a device has no
  free fabric slot, and whether revoking the commissioning window works on
  your Matter server version.
- UniFi has no known rename endpoint, so UniFi picks the name of an added
  device. Rename it in the UniFi UI if you like; matching keeps working
  through the stored mapping.
- **Controller id** comes from `anonymous_controller_id` in sysinfo. If it is
  missing, a hash of host and port is used instead.
- **Identical devices** (same vendor, model and name) are told apart only by
  IPv6 evidence. Without it they are reported as ambiguous and a manual
  mapping is the fallback.
- Only one UniFi console and the first loaded Matter entry are used by the
  services.

## Roadmap and feature requests

Planned, not implemented yet:

- **Stale UniFi fabric detection**
  ([issue 1](https://github.com/somecatguy/ha-unifi-matter-sync/issues/1)).
  Read the device's fabric table (attribute path 0/62/1), recognise a UniFi
  fabric by vendor id 5587 and report a new state instead of attempting an
  add that UniFi would reject. Fabrics will never be removed automatically.
  This is not implemented yet; until then, see
  [Troubleshooting](#troubleshooting).
- A security review before 1.0.
- Submission to the HACS default list.

Found a bug or want a feature? Please file a
[GitHub issue](https://github.com/somecatguy/ha-unifi-matter-sync/issues).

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
