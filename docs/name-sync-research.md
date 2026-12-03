# Name sync research

Whether the integration can copy Home Assistant names (and areas) to UniFi for
Matter and Thread devices, what was checked, what is still unknown and what is
needed before it can be built. Tracked in
[issue 12](https://github.com/somecatguy/ha-unifi-matter-sync/issues/12).
[Back to the roadmap](roadmap.md)

## Verdict

**Buildable, and built as an opt in feature.** The maintainer captured one
rename from the UniFi Network 11 UI (2026-12-01): `PUT
/proxy/network/v2/api/site/{site}/matter/nodes/{node_id}` with the JSON body
exactly `{"name": "<new name>"}`, where `node_id` is the `node_id` of
`GET .../matter/nodes` (example `1000011`). That is the only verified
rename. It is implemented as the `sync_names` action, described in
[Name sync](name-sync.md). The earlier verdict below (no source documents
a rename) was true for public sources; it was settled by that capture.

Still **not verified**, and treated defensively in the code:

- the response status and body of the PUT (any 2xx counts as accepted, and the
  result is judged by reading the node list afterwards);
- the lowest account role (403, 404 and 405 are reported as a refusal and the
  feature stays off until reload);
- the maximum name length and the allowed characters (the client accepts at
  most 64 characters, trimmed, without control characters, a conservative
  guess, never truncating);
- what an empty name does (the client never sends one);
- whether `clients/active` shows the new name;
- whether `name` or `display_name` of the node list reflects it (both are
  read, either one counts);
- whether the route and body are the same on Network versions other than
  11.0.104.

Still unknown and **not built**: any rename of a Thread client in
`clients/active` (no request known), and areas (no UniFi field known).

Research date of the original note: 2026-12-01. Only public sources and this
repository were used for it. The text below is kept as the record of what
was checked before the capture.

The original verdict, kept for the record: not buildable. No source
documented a UniFi Network 11 request that renames a Thread client or a
Matter node in a way that is both documented and consistent with what this
integration already knows. The closest lead was a route named in a community
project that decompiled the Network Application package: `PUT
/api/site/{siteName}/matter/nodes/{nodeId}`, summarised by the vendor as
"Update settings for a Matter device". Its request body, its identifier and
its role requirement were not known. The capture settled the body and the
identifier.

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
- Before the capture, `unifi/endpoints.py` allowed only GET and POST and
  exactly six requests. It now allows seven: the name PUT is the one added.
  The contract test (`tests/test_contract.py`) still forbids method names
  containing delete, remove, forget or unadopt, allows exactly one name
  method and no other PUT, PATCH or DELETE.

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

## What capture would settle it (the rest of it)

The capture above settled the request. These steps are still the way to
settle what is unverified (response, roles, limits, empty names, where the
name shows up). Steps 7 and 8 need a console that can be experimented on.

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

## Design that was built from the capture

The capture shows a body of exactly the name, which is what the design
needed. What was built, against what was planned:

- **Off by default.** An options flow setting, with a `data_description`
  that explains what is written. Changed after review by the maintainer:
  Home Assistant is the master, so it does overwrite a name set in UniFi.
- **Never automatic.** Changed later by the maintainer: with `name_sync` on,
  automatic sync runs rename too. The service `unifi_matter_sync.sync_names`
  is admin only, with a required `confirm` and a `dry_run` mode that returns a
  preview (device, current UniFi name, proposed name) without sending
  anything.
- **Per run.** Changed after review: a call renames every matched device
  whose name differs, one after the other under the write lock, and stops at
  the first refusal or unexpected answer.
- **Strong matches only.** Built: only devices matched by a manual mapping, a
  stored mapping or IPv6. Name based, ambiguous and unmatched devices are
  skipped with a reason.
- **No protection for names set in UniFi.** Planned as "never overwrite a
  user name"; dropped on purpose. A name that differs is replaced, and the old
  name is logged and sent in the event so it can be restored by hand.
- **Re-read before writing.** Read the node list right before the write and
  skip if the name changed since the preview.
- **Exact allowlist entry.** The single new request added to
  `ALLOWED_REQUESTS` in `unifi/endpoints.py` with its exact method and path
  template, PUT allowed for that one pair only, the contract tests updated to
  match, and the row added to
  [UniFi account and permissions](unifi-account-permissions.md) and
  [Safety model](safety-model.md).
- **No retries.** Built: a refusal (403, 404 or 405) switches the feature off
  until the entry is reloaded and is a translated error (no repair issue, and
  write mode for adds is not latched); any other answer is reported once.
- **Name hygiene.** Built: trim, refuse an empty name, control characters and
  anything over 64 characters (a conservative guess, UniFi's limit is not
  known; nothing is truncated). Reports and responses show names sanitised.
  The one exception is deliberate: the old and new name of a real change are
  written to the log (escaped, 100 characters at most) and to the
  `unifi_matter_sync_name_synced` event, so the change can be put back by
  hand.
- **Areas** only if a documented field exists, under the same guards.
- **Honest verification.** Anything tested only against fakes is stated as
  such in the docs until verified on a console.

[Back to the roadmap](roadmap.md)
