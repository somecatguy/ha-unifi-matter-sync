# Known limitations

What is unverified or not supported yet. [Back to the README](../README.md)

See the [compatibility matrix](compatibility.md) for what has been tested,
what is unverified and what is known not to work.

- **Matter internals are unverified on the target release.** The integration
  gets the Matter client with Home Assistant's public helper
  `homeassistant.components.matter.helpers.get_matter(hass).matter_client`.
  This exists in the Home Assistant 2026.10.4 source used by the test harness,
  but has not been verified against a live 2026.11.x install. If the Matter
  integration is not loaded or the client is missing, the integration fails
  closed with a repair issue.
- **Matter child devices** (Home Assistant 2026.12 and later, for example one
  device per socket of a power strip) are handled from the Home Assistant
  2026.12.0 source and checked against its real device registry outside the
  test harness, but not yet on a live install with such a device. A child
  device resolves to its node for every action except `remove_stale_fabric`,
  which refuses it. See [Configuration](configuration.md#services).
- **Commissioning window API** (live-sensitive, not yet verified live) is
  always `MatterClient.open_commissioning_window(node_id)` with default
  arguments (enhanced commissioning, 300 seconds, 1000 iterations in
  python-matter-server's defaults), believed but not verified to be
  equivalent to Home Assistant's own share button. It is assumed to return an
  object with `setup_manual_code`, `setup_qr_code` and `setup_pin_code`.
  The first live write attempt passed an explicit timeout and failed once
  with `UnknownError`; a power cycle of the device fixed it. **The cause is
  unexplained.** It was not shown to be the timeout argument: python-matter-
  server's default is the same 300 seconds, so an explicit 300 would be the
  same request, and a device state such as a window still open (the Matter
  specification answers that with status Busy) or an armed fail safe would
  look the same. The default argument call has not been verified live yet.
  A failed open that carries the status Busy, PAKEParameterError or
  WindowNotOpen gets a distinct message, recognised from the error text
  because the client exposes no status field. There are no retries and no
  other parameters are set.
- **IPv6 matching** was verified on one live install (UniFi Network 11.0.104,
  Home Assistant 2026.10): 10 of 11 Matter nodes carried Thread addresses and
  identical bulbs were told apart by them. Other setups may differ. If Matter
  nodes carry no addresses, the report shows "IPv6 evidence for 0 of M Matter
  nodes" and matching falls back to the mapping and name rules, which are less
  reliable for identical devices.
- **Revoking a window** has no client method in python-matter-server. The
  integration sends an AdministratorCommissioning RevokeCommissioning command
  through `send_device_command` when the CHIP cluster objects are importable
  (that is the only path in practice), and otherwise logs "revoke
  unsupported" and lets the window expire. A revoke is only sent when UniFi
  provably did not take the code, because per the Matter specification a
  revoke also aborts an armed fail safe, which could cancel a commissioning
  UniFi has started. Whether `send_device_command` with this command works
  on the installed Matter server has not been verified live.
- **"Listed as a Thread client" is not "commissioned in UniFi".** The matcher
  treats a device in UniFi's active Thread client list (requested with
  Matter Thread clients included) as present in UniFi. It is **not
  verified** that this list holds only devices commissioned into UniFi's
  Matter fabric: devices that are merely on UniFi's Thread network may be
  listed too. The `matter.status` field of a client is read and shown in
  diagnostics but is not used for any decision. If it distinguishes the two
  cases, such devices are reported as matched and never added. Check the
  UniFi Matter device list (Settings > Matter) when in doubt.
- **UniFi OS consoles only.** The request paths are the UniFi OS ones
  (`/api/auth/login` and `/proxy/network`). A self hosted UniFi Network
  application uses other paths and is not supported. Other consoles than the
  UCG Ultra are untested.
- **Network requirements are not checked.** See
  [Network requirements](troubleshooting.md#network-requirements).
- **Thread detection** uses the NetworkCommissioning feature map on endpoint 0
  when available, otherwise a node is assumed to be Thread. Ignore it in the
  options if that is wrong.
- **UniFi field mapping** for the V2 active client list is based on the
  documented field names and has only been tested against synthetic data.
  Missing keys are tolerated.
- UniFi keeps the **last 4 digits** of every setup code it was given (the
  node list shows it masked as `*******1234`). The integration compares them
  with the code it sent, only through a keyed hash held in memory, to
  recognise its own node after a lost add response; it never stores, logs or
  shows them. Other masking shapes are not trusted and keep the device
  blocked. The exact mask shape was observed once and is not verified on
  other Network versions.
- The Matter server add-on may log commissioning parameters at debug level.
  Keep its log level at info or higher while generating codes.
- **Write mode is verified on one setup.** It uses a request shape captured
  from the UniFi Network 11.0.104 web UI (`POST .../v2/api/site/<site>/matter/nodes`
  with the 11 digit manual code, then polling the node list). The **Site
  Admin** role can send the add request. Real devices have been added end to
  end on UniFi Network 11.0.104 (a UCG Ultra): a plug by a manual run, and a
  bulb and the plug again by the scheduled sync, one per run. Stale Ubiquiti
  fabrics had to be removed by hand first. Unverified: other UniFi versions,
  whether UniFi would accept the `MT:` QR payload (only the 11 digit manual
  code is ever sent), the behaviour when a device has no free fabric slot,
  the lost response and reconcile paths on a real console, and whether
  revoking the commissioning window works on your Matter server version.
  Other device types than a plug and an IKEA bulb are untested.
- **Stale UniFi fabric removal** (the `remove_stale_fabric` action, off by
  default) is verified only with fakes and with contract tests against
  matter-python-client 1.4.0 (the RemoveFabric command class, its cluster,
  that it is not a timed command, and the send_device_command signature).
  Not verified on a real device or Matter server: that the cached
  CurrentFabricIndex is Home Assistant's own index there, that
  `server_info.fabric_id` equals the fabric id of Home Assistant's entry, the
  shape of the command's answer, and how long a device takes to drop the
  fabric. Any of these failing makes the action refuse or report `unknown`,
  never remove another fabric.
- UniFi picks the name of an added device (an add request sends no name).
  The opt in [Name sync](name-sync.md) can copy the Home Assistant name
  afterwards. **Name sync is verified only against
  fakes.** The request is the maintainer's capture from the UniFi UI, but
  not verified by the integration on a console: UniFi's response body and
  status, the lowest account role, the maximum name length and allowed
  characters (64 characters is a conservative guess), what an empty name
  does, whether the Thread client list shows the new name and whether
  `name` or `display_name` of the node list reflects it are all unknown.
  After a change the integration reads the node list and says whether the
  name changed; it never retries. Wi-Fi clients and areas are not synced. With name sync on, Home Assistant
  overwrites names you set in UniFi.
- **Console uptime** for the automatic add debounce is the `uptime` field of
  `stat/sysinfo`. That it exists on Network 11.0.104 and restarts with the
  Network application (and not only with the console) is not verified live.
  Without it automatic adds never happen; manual write runs are not
  affected. The debounce count lives in memory and starts again after a
  restart or reload.
- **Matter fabric identification** reads
  `MatterClient.server_info.compressed_fabric_id` (present in
  python-matter-server's client, not verified on a live install) and falls
  back to the device registry identifiers. If the registry still holds
  another fabric's devices with the same node ids and the server value is
  missing, the fabric is unknown and write runs are blocked.
- **Not fabric scoped:** the manual mappings and ignored devices in the
  options, the per device health entities and the missing device repair
  issues are still keyed by the Matter node id. After a Matter server reset,
  review the manual mappings and ignored devices in the options. Records kept
  for an earlier fabric cannot be cleared from the options; they are never
  applied and only keep their UniFi nodes from being taken for a lost add.
  An older version of the integration installed over this one reads only the
  current fabric's records.
- **Controller id** comes from `anonymous_controller_id` in sysinfo. If it is
  missing, a hash of host and port is used instead.
- **Identical devices** (same vendor, model and name) are told apart only by
  IPv6 evidence. Without it they are reported as ambiguous and a manual
  mapping is the fallback.
- **More than one UniFi console or site** works only with a Thread network
  scope per entry: Home Assistant has one Matter fabric, so a device absent
  from one console may be on another console's network. With several
  entries, an entry without its own scope (or with the same scope as another
  entry) is report only, and a device that reports no Thread network name is
  never added. The scope is the network name plus the extended PAN id when
  UniFi lists one; two consoles with the same name need the id to be told
  apart. Verified
  with fakes only, not yet with two live consoles. See
  [More than one UniFi console or site](multiple-consoles.md).
- Only UniFi Network 11.0.104 (UCG Ultra) has been tested, see the version gate
  in the [Safety model](safety-model.md).
