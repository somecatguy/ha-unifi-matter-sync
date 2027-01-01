# Setup doctor

A read only preflight of the whole chain: Home Assistant's Matter side, the
UniFi console, the account role, write mode and automatic sync. Every check
says ok, warning, problem or skipped, with a short detail and a fix hint that
links to the matching page. [Back to troubleshooting](troubleshooting.md)

## Running it

- The **Run setup doctor** button on the UniFi Matter Sync service device
  (a diagnostic entity). The result is the notification
  `unifi_matter_sync_doctor`.
- The admin only action `unifi_matter_sync.doctor`. It returns the result as
  its response and posts the same notification:

```yaml
action: unifi_matter_sync.doctor
response_variable: doctor
```

With more than one UniFi entry, name the entry with `config_entry_id`; an
entry created next to another one posts its own notification
`unifi_matter_sync_doctor_` followed by its entry id.

The response has `overall` (the worst status: problem, warning or ok),
`counts` per status and `checks`, a list with `key`, `status`, `detail`,
`hint` and `docs` (a link to the matching page) per check. Only one doctor
run at a time; a second call while one runs is refused. The doctor also runs
when the entry failed to load (for example while it retries setup): the
Matter and settings checks run, the UniFi checks are skipped.

## What it never does

- It sends no new kind of request to UniFi. It uses only the client's
  existing reads: `stat/sysinfo`, the active client list, the Matter node
  list and the Thread networks, see
  [UniFi account and permissions](unifi-account-permissions.md). Like every
  report, a read may log in first when there is no session. It never adds a
  device, never probes the write endpoint and never opens a commissioning
  window.
- It reads nothing from a device: the Matter side comes from the Matter
  server's cached node list. Fabric tables are not read; the stale fabric
  count comes from the last report.
- It changes nothing in Home Assistant: no repair issue is created or
  deleted, no re-authentication is started, and the store, the options, the
  automatic add debounce and the last report stay as they were.
- It shows no secrets: no host, username, password, fingerprint, pairing
  code, address, Matter fabric or node id, UniFi id or device name. A failure
  is named by its error class only (for example `UnifiConnectionError` or
  `TimeoutError`), never by its message.
- It is bounded: each UniFi read has 20 seconds and the whole run 60
  seconds. A read that does not fit is reported as a timeout.

## The checks

| Key | Checks | Not ok means |
|---|---|---|
| `integration` | The config entry is loaded. | Problem with the entry state (for example `setup_retry`). See [The password, address or certificate changed](troubleshooting.md#the-password-address-or-certificate-changed). |
| `matter_integration` | The Matter integration is loaded and its client lists nodes. | Problem: set up Matter and start the Matter server. See [Known limitations](known-limitations.md). |
| `matter_fabric` | Home Assistant's Matter fabric is known, and is the one the stored records belong to. | Unknown: warning (problem in write mode `api`), writes are blocked. Changed: warning, see [Safety model](safety-model.md). |
| `thread_nodes` | How many Matter Thread nodes there are, how many carry IPv6 evidence and how many are unavailable. | Warning when there are none, or none with IPv6 evidence, see [What IPv6 matching needs](matching.md#what-ipv6-matching-needs). |
| `unifi_reachable` | The console answered the sysinfo read. | Problem: check the address and port, see [troubleshooting](troubleshooting.md#the-password-address-or-certificate-changed). |
| `unifi_login` | The account is signed in. | Problem when refused, warning when logins are throttled. See [UniFi account and permissions](unifi-account-permissions.md). |
| `certificate` | A fingerprint is pinned and the console still presents it. | Problem: re-authenticate and compare the fingerprint with your browser. |
| `network_version` | Whether the UniFi Network version is tested, and the version gate state for reports and writes. | Untested: problem while reports are paused, warning once they are allowed. See [Compatibility](compatibility.md). |
| `client_list` | The active Thread client list is readable, and how many Thread clients it has. | Problem when not readable, warning when empty. |
| `matter_node_list` | The UniFi Matter node list is readable, and how many nodes it has. | Warning: reports work, missing devices are not confirmed. |
| `thread_networks` | The Thread networks are readable, how many and how many border routers are online. | Warning: only the Thread health sensors need it. See [Thread health](thread-health.md). |
| `thread_scope` | One entry, or this entry has its own Thread network that UniFi lists. Counts only, never a network name. | Problem with more than one entry when this entry has no Thread network or shares it with another entry; warning when UniFi no longer lists the chosen network. See [More than one UniFi console or site](multiple-consoles.md). |
| `unifi_drift` | Compares the client list, the Matter node list and the Thread networks it read: commissioned nodes without a Thread client, networks whose device count differs from the client list, nodes on another channel, plus nodes not commissioned and their controllers. Counts only. | Warning when any list disagrees, see [Drift](thread-health.md#drift). Skipped when the client list or node list was not read. |
| `ha_thread_dataset` | Compares the Thread network each Home Assistant Matter Thread node reports (name, extended PAN id and channel, from the Matter server's cache) with the networks UniFi lists. Home Assistant's Thread integration is not read. Counts only. | Warning when a node reports a network UniFi does not list, or another channel, see [Drift](thread-health.md#drift). Skipped when no node reports a Thread network. |
| `unifi_role` | What the role can do, as far as reads tell. A readable node list means View Only or higher. Whether the role may add devices is never tested, because that needs a write. | Refused node list: warning in report only mode (probably View Only), problem in write mode `api`. See [Permissions by mode](unifi-account-permissions.md#permissions-by-mode). |
| `write_mode` | Write mode, and whether the write latch is set (with its reason keyword). | Latched: problem in `api`, warning in `report_only`. See [Safety model](safety-model.md). |
| `automatic_sync` | Automatic sync on or off, its interval, whether it adds or only reports, and whether adds are paused. | Paused: warning, see [Resuming](automatic-sync.md#resuming). |
| `site_admin_credential` | The standing Site Admin credential warning. | Warning while automatic sync and write mode `api` are both on, see [Standing Site Admin credential](automatic-sync.md#standing-site-admin-credential). |
| `stale_fabric` | From the last report: on how many nodes the fabric table was readable and how many still hold a stale UniFi fabric. | Warning when any do, see [The manual fix](stale-fabric.md#the-manual-fix-in-home-assistant). Skipped until a report has run. |

## Not checked

- Network requirements (mDNS between the border router and the console,
  IPv6 routes to other Thread networks) cannot be seen with read only
  requests, see [Network requirements](troubleshooting.md#network-requirements).
- Whether the Matter server can open a commissioning window: that needs a
  real window. Use Home Assistant's own **Share device** action to check.
- Whether the role may add devices: that needs a write, see
  [Finding the lowest role](unifi-account-permissions.md#finding-the-lowest-role-that-can-add-devices-no-real-device-needed).
