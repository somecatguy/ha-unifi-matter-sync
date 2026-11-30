# Known limitations

What is unverified or not supported yet. [Back to the README](../README.md)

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
- **Revoking a window** has no direct client method in python-matter-server.
  The integration tries a `revoke_commissioning` method, then an
  AdministratorCommissioning RevokeCommissioning command through
  `send_device_command` when the CHIP cluster objects are importable, and
  otherwise logs "revoke unsupported" and lets the window expire. A revoke is
  only sent when UniFi provably did not take the code. Whether
  `send_device_command` with this command works on the installed Matter
  server has not been verified live.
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
- **Write mode is verified only against fakes** and a request shape captured
  from the UniFi Network 11.0.104 web UI (`POST .../v2/api/site/<site>/matter/nodes`
  with the 11 digit manual code, then polling the node list). The **Site
  Admin** role was verified to be able to send the add request (with a fake
  code). Unverified: that a real device commissions end to end, whether UniFi
  would accept the `MT:` QR payload (only the 11 digit manual code is ever
  sent), the behaviour when a device has no free fabric slot, and whether
  revoking the commissioning window works on your Matter server version.
  The integration has been used once to add a real device (a plug) to UniFi
  after a stale Ubiquiti fabric had been removed by hand; other device types
  are untested.
- UniFi has no known rename endpoint, so UniFi picks the name of an added
  device. Rename it in the UniFi UI if you like; matching keeps working
  through the stored mapping.
- **Controller id** comes from `anonymous_controller_id` in sysinfo. If it is
  missing, a hash of host and port is used instead.
- **Identical devices** (same vendor, model and name) are told apart only by
  IPv6 evidence. Without it they are reported as ambiguous and a manual
  mapping is the fallback.
- Only one UniFi console is supported: the integration can be set up once
  (a second setup stops with "already set up"), and the services use the
  first loaded Matter entry. Multi console support is tracked in
  [issue 16](https://github.com/somecatguy/ha-unifi-matter-sync/issues/16).
- Only UniFi Network 11.0.104 (UCG Ultra) has been tested, see the version gate
  in the [Safety model](safety-model.md).
