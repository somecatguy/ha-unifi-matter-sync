# Name sync research

Whether the integration can copy Home Assistant names (and areas) to UniFi for
Matter and Thread devices, what was checked, what is still unknown and what is
needed before it can be built. Tracked in
[issue 12](https://github.com/somecatguy/ha-unifi-matter-sync/issues/12).
[Back to the roadmap](roadmap.md)

## Update 2026-12-01: closed, the UniFi UI has no rename

The maintainer checked the UniFi Network 11 UI by hand: a Matter node or
Thread client has no name field or rename option anywhere in the Matter
settings or the client panel. The only request seen while using the Matter
page was the add request (`POST .../matter/nodes` with `setup_code`). With no
rename in the UI there is no rename request to verify, so name sync is not
possible and issue 12 was closed as not planned. This could change if a later
UniFi Network version adds a rename. The notes below are kept for that case.

## Verdict (before that check)

**Not buildable yet.** No source documents a UniFi Network 11 request that
renames a Thread client or a Matter node in a way that is both documented and
consistent with what this integration already knows. Nothing was implemented
and no endpoint was guessed. The client still cannot send PUT, PATCH or DELETE,
and the contract test still forbids any rename method.

The closest lead is a route named in a community project that decompiled the
Network Application package: `PUT /api/site/{siteName}/matter/nodes/{nodeId}`,
summarised by the vendor as "Update settings for a Matter device". Its request
body, its identifier, its role requirement and whether it changes the name at
all are not known. That is not enough to send a write to someone's console.

Research date: 2026-12-01. Only public sources and this repository were used.
No console was queried and no private capture was used.

## What the integration already knows

From the code and the synthetic fixtures (shapes captured from Network
11.0.104, values replaced):

- Thread devices come from
  `GET /proxy/network/v2/api/site/{site}/clients/active?includeMatterThreadClients=true`
  as records with `type` `MATTER_THREAD`. Their `id` is a sequential number
  as a string. They have **no MAC address** and no user table `_id`. The name
  shows up as `name` or `display_name`, often equal to `model_name` or the
  Matter product name.
- Matter nodes come from `GET /proxy/network/v2/api/site/{site}/matter/nodes`
  with `node_id` (a number), `client_id` (the matching client `id`, or null),
  `name` (null on the observed nodes), `device_name` (null) and
  `display_name` (for example `Node 1000007`, the UniFi default).
- The add request (`POST .../matter/nodes`) sends only the manual pairing
  code. `name` is not sent, see `async_add_matter_device` in
  `custom_components/unifi_matter_sync/unifi/client.py`.
- `unifi/endpoints.py` allows only GET and POST and exactly six requests. The
  contract test (`tests/test_contract.py`) forbids method names containing
  delete, remove, forget, unadopt or rename.

So a usable rename request would have to address a Thread client by its
numeric id or a Matter node by `node_id`, without a MAC.

## Sources checked

| Source | What it offers for names | Fits Thread clients? |
|---|---|---|
| This repository: `docs/`, `tests/fixtures/`, `unifi/endpoints.py`, `unifi/client.py`, [Known limitations](known-limitations.md) | No rename request. Known limitations already says no rename endpoint is known. | Not applicable |
| Issue 12 text | States that no rename endpoint is known for Thread nodes and discovery is needed first. No linked issues. | Not applicable |
| Official UniFi Network API, version 10.1.68 (`https://apidoc-cdn.ui.com/network/v10.1.68/integration.json`) | Clients: `GET /v1/sites/{siteId}/clients`, `GET /v1/sites/{siteId}/clients/{clientId}` and `POST /v1/sites/{siteId}/clients/{clientId}/actions`. The only actions are `AUTHORIZE_GUEST_ACCESS` and `UNAUTHORIZE_GUEST_ACCESS`. Client types are `WIRED`, `WIRELESS`, `VPN` and `TELEPORT`. No rename, no Matter, no Thread. | No |
| Official UniFi Network API, version 11.0.97 (public mirror at `https://opastorello.github.io/unifi-api-docs/network/v11.0.97/openapi.json`) | Same three client routes, same two actions, same four client types. No Matter or Thread paths. The 11.0.104 spec was not reachable on the public CDN. | No |
| Art of WiFi UniFi API client (`https://github.com/Art-of-WiFi/UniFi-API-client`, `src/Client.php`) | `set_sta_name`: `/api/s/{site}/upd/user/{user_id}` with `{"name": ...}`; an empty name clears it. `edit_client_name`: `PUT /api/s/{site}/rest/user/{_id}` with `_id` and `name`. Both address the legacy user table record (`_id`), which belongs to a MAC based client. No Matter or Thread functions; its only v2 routes are fingerprints, AP groups and the system log. | No: Thread clients have no MAC and no `_id` in the observed data |
| aiounifi (`https://github.com/Kane610/aiounifi`), the library behind the Home Assistant UniFi integration (pinned as `aiounifi==102` in Home Assistant core) | Client requests are `GET /rest/user`, `GET /stat/sta` and `POST /cmd/stamgr` (block, reconnect, forget). No rename and no Matter or Thread support. A code search of `homeassistant/components/unifi` for "matter" found nothing. | No |
| sirkirby/unifi-mcp (`https://github.com/sirkirby/unifi-mcp`) | `rename_client` looks the client up by MAC, then sends `PUT /rest/user/{_id}` with `{"name": ...}`, falling back to `PUT /upd/user/{_id}`. Its Matter manager only reads. | No: needs a MAC and a user table `_id` |
| enuno/unifi-mcp-server, discovery record `docs/research/matter-thread-network-11-discovery.md` (`https://github.com/enuno/unifi-mcp-server`) | Lists eleven Matter routes decoded from the Network Application 11.0.97 package, including `PUT /api/site/{siteName}/matter/nodes/{nodeId}` ("Update settings for a Matter device") and `PUT /api/site/{siteName}/matter/nodes/{nodeId}/ai-icon`. The record states these are derived, not observed, and that only the two GET routes were implemented. No request body is given. | Unknown: the route exists in the package, the body is not documented |

## Other derived routes, known to exist, not used

The same third-party record lists further Matter routes. Like the PUT they
are derived from the package and not observed, and no request body is given.
They are listed only so future work does not rediscover them. None is
verified, none is sent by this integration, and none may be assumed to work:

- `DELETE /api/site/{siteName}/matter/nodes/{nodeId}` ("Unpair a Matter
  node"). Relevant to the stale fabric problem (see
  [Stale UniFi fabric](stale-fabric.md)), but whether UniFi sends
  RemoveFabric itself when unpairing is unknown.
- A `commissioning-window` route for Matter nodes. Its method, body and
  effect are unknown.

## What is unknown

For `PUT .../v2/api/site/{site}/matter/nodes/{nodeId}`, the only candidate
(the `/v2` prefix is assumed by analogy with the two GET routes confirmed
from the UI bundle; the source gives only `/api/site/{siteName}/...` for the
PUT and does not confirm the prefix):

1. **Whether it renames at all.** "Update settings" may cover the name, the
   icon, the area or something else.
2. **The request body.** Which keys it takes (`name`, `device_name`,
   `display_name` or another key), whether it is a partial update or a full
   replacement of the node settings. A full replacement could reset fields
   the integration does not send, which would be a destructive write.
3. **The identifier.** Whether `{nodeId}` is `node_id`, `client_id` or an
   internal id.
4. **What UniFi accepts for names.** Maximum length, allowed characters,
   whether emoji or non Latin letters are kept, whether an empty string
   resets to the default `Node N` name, and whether leading or trailing
   spaces are trimmed.
5. **Where the name shows up.** Whether a node rename also changes the
   `name` or `display_name` of the Thread client in `clients/active`.
6. **The role.** Whether Site Admin is enough or Full Admin is needed, and
   how a refused account answers (403, 404 or 405).
7. **Version stability.** Whether the route and body are the same on Network
   11.0.104 and later.

For Thread clients in `clients/active`, no rename request is known at all.

For **areas**, no source shows a UniFi field for an area, room or location
on a Matter node or a Thread client. Area sync is out of scope until such a
field is found.

## What capture would settle it

This needs the UniFi web UI on a console the maintainer controls, with one
device that is safe to rename. It must not be done by the integration and the
results must be redacted before they are shared or committed.

1. Use a test site or a single non critical Thread device. Note its current
   UniFi name.
2. Open the browser developer tools, Network tab, with **Preserve log** on.
3. Rename the device in the UniFi UI from the Matter settings page, and again
   from the client panel if that also offers a rename.
4. For each request sent, record: method, path with ids replaced by
   placeholders, query string, request body **key names and value types**
   (not values), response status and response body key names.
5. Check whether the body contains only the name or the whole node object.
   If it is the whole object, note every key, because the integration would
   then have to send them back unchanged.
6. Afterwards read `GET .../matter/nodes` and
   `GET .../clients/active?includeMatterThreadClients=true` and note which
   fields changed (`name`, `device_name`, `display_name`) and whether the
   path id was `node_id` or `client_id`.
7. Repeat with: a 64 and a 128 character name, a name with an emoji and a
   non Latin letter, a name with leading spaces, and an empty name (to see
   whether UniFi restores `Node N`). Record the status and the stored value.
8. Repeat the rename with a Network **Site Admin** account and a **View
   Only** account to learn the lowest role and the refusal status.
9. Put the device's original name back.
10. Turn the redacted result into a synthetic fixture under
    `tests/fixtures/` (fake ids and names), in the same style as the existing
    ones.

Until then the safe test is none: the integration must not probe a write
route to see whether it exists.

## Proposed design once the request is known

Only if the capture shows a narrow, name only request (partial update, one
node, no other fields touched):

- **Off by default.** An options flow setting, with a `data_description`
  that explains what is written and that it never overwrites a name set in
  UniFi.
- **Never automatic.** Only a service, `unifi_matter_sync.sync_names`,
  admin only, with a required `confirm` and a `dry_run` mode that returns a
  preview (device, current UniFi name, proposed name) without sending
  anything.
- **One device per run.** Each call renames at most one device. No loops over
  all devices.
- **Strong matches only.** Only devices matched by a stored mapping or by an
  exclusive IPv6 match. Name based or ambiguous matches are skipped.
- **Never overwrite a user name.** Rename only when the UniFi name is empty or
  equals the Matter default (`Node N` or the plain model or product name).
  Anything else is treated as set by the user and left alone.
- **Re-read before writing.** Read the node list right before the write and
  skip if the name changed since the preview.
- **Exact allowlist entry.** The single new request added to
  `ALLOWED_REQUESTS` in `unifi/endpoints.py` with its exact method and path
  template, PUT allowed for that one pair only, the contract tests updated to
  match, and the row added to
  [UniFi account and permissions](unifi-account-permissions.md) and
  [Safety model](safety-model.md).
- **No retries.** A refusal (403, 404 or 405) latches the feature off for
  the session and raises a repair issue; any other error is reported once.
- **Name hygiene.** Trim, cap at the length UniFi accepts, and refuse
  control characters. Names are never logged beyond the sanitised display
  name already used in reports.
- **Areas** only if a documented field exists, under the same guards.
- **Honest verification.** Anything tested only against fakes is stated as
  such in the docs until verified on a console.

[Back to the roadmap](roadmap.md)
