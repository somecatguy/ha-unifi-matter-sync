# Safety model

The guards built into the client and the integration, independent of write mode. [Back to the README](../README.md)

Guards that only apply to adding devices are in [Write mode](write-mode.md).

- **Allowlisted client.** The UniFi client can only send GET, POST and one
  PUT, and only the (method, path) pairs in an allowlist: GET for sysinfo,
  the active client list, the Thread networks list and the Matter node list,
  POST for login, POST for adding one Matter device and PUT for setting the
  name of one Matter node (the opt in [Name sync](name-sync.md)). The full
  table is in [UniFi account and permissions](unifi-account-permissions.md).
  DELETE and PATCH cannot be sent at all, and the PUT works only on the
  one node path with a digits only node id and a body that is exactly
  `{"name": <text>}`. A contract test enforces this, allows exactly one name
  method and forbids any delete, remove, forget or unadopt method.
- **Standing credential with automatic adds.** Automatic adds keep a Site
  Admin password in the Home Assistant config entry and in its backups for as
  long as they are on. Read the warning in
  [Automatic sync](automatic-sync.md#standing-site-admin-credential) before
  enabling them.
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
  the setup code masked (seven asterisks and the last four digits); the
  client keeps only a keyed hash of those four digits, with a key that lives
  in memory for the running process, to recognise its own add after a lost
  response. No digit is stored, logged or shown. UniFi
  error codes are reduced to `[A-Z0-9_]` (anything else becomes `OTHER`)
  before they are logged or shown. Tests check this at DEBUG level and on
  every error path.
- **Version gate.** UniFi Network 11.0.104 has been tested with real
  devices. The versions listed under
  [Checked automatically](compatibility.md#checked-automatically) passed the
  automatic API checks; adding a real device is not proven on them. On the
  versions listed under
  [Reports verified](compatibility.md#reports-verified) only the reads are
  verified: reports run on them without a toggle, writes do not. Any other
  version creates a repair issue and pauses reports until you enable "Allow
  reports on an untested UniFi Network version". Writes on an untested or
  reports verified version need a second, separate toggle, "Allow writes on
  an untested UniFi Network version" (off by default). Only the options bind
  it: switching it on reads the console version, shows it, and binds the
  toggle to it once you confirm. If the version cannot be read, the toggle
  stays off. Writes run only on exactly the confirmed version; the toggle
  switches itself off when the detected version changes. Sync never binds
  it, so a toggle left on and unconfirmed never lets an automatic sync
  write; it shows as off until a version is confirmed. Each add record
  stores the Network version it was made on.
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
- **Records scoped to the Matter fabric.** A Matter node id is only unique
  within one fabric, and node ids start again after the Matter server is
  reset or reinstalled. Stored mappings, add records, pending attempts and
  the missing set therefore belong to Home Assistant's Matter fabric (its
  compressed fabric id, read from the Matter server, or from the device
  registry when all current nodes agree on one). When the fabric changes,
  the old records are kept in the store but never applied to the new
  fabric's nodes, their UniFi nodes stay claimed so a lost add is never
  matched to them, and write mode latches off with reason
  `matter_fabric_changed` when it is `api` or was used before (the run that
  notices the change adds nothing). A store written by an earlier version is
  bound to the first fabric that becomes known, without changing or dropping
  a record. While the fabric cannot be identified, reports work as before,
  but nothing is stored from them and every write run is blocked.
- **Debounced automatic adds.** An automatic run adds a device only after
  two consecutive automatic runs, at least 10 minutes apart, confirmed it
  missing with an unchanged UniFi node count and no console restart, and
  only while the Network application uptime (from the sysinfo response that
  is already read) is at least 15 minutes. Manual runs are not debounced.
  See [Automatic sync](automatic-sync.md#debounce-one-report-is-not-enough).
- **Re-adding is opt in and stricter.** By default a device with an add
  record is never added again. With **Add devices again that disappeared from
  UniFi** on (write mode `api` needed, confirmed with **I understand**), such
  a device is added again only when UniFi's node list was read, the console
  uptime guard holds, the device is available, not sleepy and not ignored,
  has IPv6 evidence of its own (no evidence is never "gone"), and was
  confirmed missing in 3 consecutive automatic reports. At most one add per
  run, a 6 hour rest per device after an attempt, and a repair issue after 3
  failed attempts. Every other guard of an add (latch, fabric check, pending
  rules, scope) stays, and clearing the add record always stops it. See
  [Automatic sync](automatic-sync.md#adding-devices-again-that-disappeared-from-unifi).
- **One entry per Thread network.** Home Assistant has one Matter fabric
  for every console, so a device one console does not list may be on another
  console's Thread network. With more than one entry, an entry only judges
  devices that report its own Thread network name (its scope); devices of
  another network are ignored, and a missing or stale verdict about a device
  of unknown owner (no network name, no scope, or a scope two entries share)
  is shown as skipped and never acted on. An entry without its own scope is
  report only: the `sync` action refuses writes, the automatic sync only
  reports and a repair issue says why. The check is repeated right before a
  window would be opened. See
  [More than one UniFi console or site](multiple-consoles.md).
- **One write at a time across entries.** A write run, a share code and a
  stale fabric removal of any entry hold one lock for the whole Home
  Assistant process; a second one is refused (an automatic run skips). Each
  entry keeps its own debounce, its own one add per run and its own store,
  write latch and pause.
- **Fails closed.** If the Matter integration or its client is not reachable,
  a repair issue is raised and nothing else happens.
- **Unknown evidence never opens a window.** Right before a commissioning
  window the device's fabric table must have been read from the device
  successfully and must not hold UniFi's fabric, and the UniFi Matter node
  list must have been read strictly; otherwise no window is opened
  (`fabric_unknown`, or `error`). The fabric filtered cache only counts when
  it shows UniFi's fabric. A report without the node list marks missing
  devices as not confirmed.
- **Revoke only when safe.** A window is revoked only when UniFi provably
  did not take the add; after that it is left to expire, because a revoke
  can abort a commissioning UniFi has started. See
  [Write mode](write-mode.md).
- **Unload order.** Unloading the entry stops a running automatic sync
  before the UniFi session is released; an add cut off this way stays
  blocked as an unknown outcome.
- **The one change to a device: stale UniFi fabric removal.** Everything
  above only reads from devices, apart from opening and revoking a
  commissioning window. The single exception is the
  `remove_stale_fabric` action, which sends one Matter RemoveFabric command
  to one device. It exists so the manual fix for a stale UniFi fabric
  (Manage fabrics in Home Assistant) can be done with the evidence the
  integration already checks. It is off by default (**Allow stale fabric removal (cannot be undone)**), admin only, one named device per call with
  `dry_run: false` and `confirm: true`, never run by a report, write run or
  the automatic sync, and never retried. The device must be
  `stale_unifi_fabric` in a match computed in that call (fresh fabric table
  read, strict UniFi node list, no pending attempt or add record, not sleepy,
  available). It removes only the single fabric with UniFi's vendor id
  (5587), refuses when there are none or several, and refuses unless Home
  Assistant's own fabric index is positively identified; Home Assistant's
  own fabric and other vendors' fabrics are never selected. The result is
  verified by reading the fabric table again. **It cannot be undone**: UniFi
  loses its access to the device and has to add it again. It sends no UniFi
  request other than the reads; the UniFi allowlist is unchanged. See
  [Stale UniFi fabric](stale-fabric.md#guarded-removal-with-the-remove_stale_fabric-action).
- **Name sync is the one rename, and it is opt in. Home Assistant
  overwrites UniFi names when it is on.** The `sync_names` action sets the
  name of each matched UniFi Matter node to the name of its Home Assistant
  device whenever the two differ, **also a name you set by hand in UniFi**.
  Automatic sync runs do the same without a preview or `confirm`, and pause
  after a refused or unverified rename.
  It is off by default (**Sync Home Assistant names to UniFi**),
  needs write mode `api`, the write latch and the process wide write lock
  like an add, shows a preview first, needs `confirm: true` for a real run,
  renames the nodes one after the other, reads the node list again before
  each PUT and afterwards, stops at the first refusal or unexpected answer
  and never retries. The old name of every node goes to the log and to an
  event, so it can be put back by hand. The request is the maintainer's
  capture from the UniFi Network 11 UI; its response, lowest role and name
  limits are not verified, so any unexpected answer stops the run and says so.
  See [Name sync](name-sync.md).
- **Admin only.** All services are registered as admin services. Note that
  automations and scripts run in the system context, so any automation you
  write can call them (the fabric removal also needs its option switched
  on).
