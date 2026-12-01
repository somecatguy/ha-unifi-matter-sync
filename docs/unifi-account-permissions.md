# UniFi account and permissions

Which UniFi account and role the integration needs, which requests it sends, and how to find the lowest role for adding devices. [Back to the README](../README.md)

Create a dedicated **local** account on the console, for example named
`ha-matter-sync`. Never reuse your own administrator account, a cloud
(Ubiquiti SSO) account or an account with remote access.

## What the integration does with the account

The integration logs in with the account's username and password (a session
login, API keys are not used) and makes only these requests. Anything else is
refused by the client itself.

| Request | Purpose | Needed in |
|---|---|---|
| `POST /api/auth/login` | Log in | Report only and write mode |
| `GET /proxy/network/api/s/{site}/stat/sysinfo` | Network version check | Report only and write mode |
| `GET /proxy/network/v2/api/site/{site}/clients/active?includeMatterThreadClients=true` | List the Matter Thread devices UniFi already knows. Also sent by Thread health polling every health interval (default 5 minutes) | Report only and write mode |
| `GET /proxy/network/v2/api/site/{site}/thread-networks` | Thread network name, channel, device count and border routers for the Thread health sensors. Sent every health interval (default 5 minutes) while Thread health polling is on, which it is by default, see [Thread health](thread-health.md) | Report only and write mode |
| `GET /proxy/network/v2/api/site/{site}/matter/nodes` | Presence evidence for every report (optional, see [UniFi nodes without a live client](matching.md#unifi-nodes-without-a-live-client)); in write mode also check for an add in progress and follow the add | Report only (optional) and write mode |
| `POST /proxy/network/v2/api/site/{site}/matter/nodes` | Add exactly one device with a pairing code | Write mode only |
| `PUT /proxy/network/v2/api/site/{site}/matter/nodes/{node_id}` | Set the name of one Matter node, body exactly `{"name": <text>}`. Only the opt in [Name sync](name-sync.md), one request per node, never retried | Write mode and the name sync option. The lowest role is not verified; Site Admin is assumed |

A test compares this table with the client's request allowlist, so a request
cannot be added to the code without being listed here.

The integration never deletes anything in UniFi. Its only edit is the opt in
name of one Matter node (the `PUT` above, off by default). It does not touch
firewall rules, networks, other administrators or any setting.

## Permissions by mode

| Mode | UniFi OS role | Status |
|---|---|---|
| Report only (default) | **Network: View Only**, no other application | **Verified** on Network 11.0.104 (UCG Ultra): login, version check and the Matter Thread client list all work. Whether View Only may also read the Matter node list (used since 0.3.1) is not verified; without it the report still works. |
| Write mode | **Network: Site Admin**, no other application | **Verified** on Network 11.0.104 (UCG Ultra): **Add Device** is offered in **Settings > Matter** and the console accepted an add request (tested with a fake pairing code, no device involved). With **View Only** the **Add Device** option is not offered, so View Only is not enough. **Hotspot** was not tested and is not expected to help (it is a guest portal role). **Full Admin** was not needed. |

On the tested console the Network application offers these roles: None, View
Only, Hotspot, Site Admin and Full Admin. Role names can differ on other
UniFi OS versions. It is not known whether View Only may read `matter/nodes`.
Since 0.3.1 every report reads it as presence evidence; when the role may
not read it, the report still works and says "UniFi Matter node list not
available". In write mode the account has Site Admin anyway. The first add of
a real device had not been run when this was written, so Site Admin is the
lowest role known to work for the request, not a guarantee for every step of a
real commissioning.

## Finding the lowest role that can add devices (no real device needed)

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

## Recommendations

- Keep the account at **View Only** and `write_mode` at `report_only` for
  everyday use. Raise the role to **Site Admin** and switch write mode on only
  while you add devices, then lower both again.
- Do not give the account Super Admin or Owner, access to other
  applications, remote access or administrator management.
- The password is stored in the Home Assistant config entry, which is part of
  Home Assistant backups. Use a password that is used nowhere else.
- **Automatic adds keep a Site Admin credential permanently.** With automatic
  sync in write mode `api` the account must stay at Site Admin, so its password
  is stored in Home Assistant and in every Home Assistant backup for as long as
  automatic adds are on, and it is used unattended every interval. Site Admin
  on the Network application can change firewall rules, port forwards and
  networks, so anyone with a backup, a Home Assistant administrator account or
  access to the host holds that power too. Prefer manual write runs with a
  temporary role raise, encrypt your backups, and switch automatic adds off and
  lower the role when you do not need them. See
  [Automatic sync](automatic-sync.md#standing-site-admin-credential).
- If the account lacks a permission the integration reports invalid
  authentication or access denied. In write mode a `403`, `404` or `405` on
  the add switches write mode off by itself and a repair issue says why.
