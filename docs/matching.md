# How devices are matched

How Home Assistant Matter nodes are paired with UniFi clients: mappings, IPv6 addresses, names, and nodes UniFi lists without a live client. [Back to the README](../README.md)

## Order of matching

Home Assistant and UniFi share no id, so each Home Assistant Matter node is
matched in this order, strongest first. A UniFi client is used at most once.

1. **Manual mapping** from the options. It is an explicit decision and always
   wins. When address evidence points elsewhere, the row is still matched
   and notes "manual mapping contradicts address evidence".
2. **Learned mapping**: a name match from an earlier run (or the client id
   UniFi returned for an add of this integration), stored and reused. When
   address evidence exclusively pairs that client with a different node, or
   that node with a different client, the learned mapping is not trusted and
   is removed from storage (the log shows only a count). If the node has its
   own exclusive IPv6 pair, that pair is used in the same run; otherwise the
   row is ambiguous for this run with "stored mapping contradicts address
   evidence; it was removed, run the report again". Name matching trusts
   names to be the same device in both systems: swapped names stay wrong
   until address evidence or a manual mapping corrects them.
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
5. **Evidence conflict**: a node still unmatched that shares a stable IPv6
   address with any UniFi client (a client of another vendor or model text,
   a client that overlaps other nodes too, or one already used by a
   mapping) is ambiguous with "This device shares an IPv6 address with a
   UniFi client that cannot be paired with it". An address match means UniFi
   probably has the device, so it is never missing and never added. The
   cross model pair itself is not made either: map it manually.
6. **Count per vendor and model** on whatever is left: no UniFi client left
   means missing, otherwise ambiguous.

## What IPv6 matching needs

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

## Missing but not confirmed

When IPv6 pairing used up the UniFi clients of a model, a node of that model
left over is reported as missing only with a note, `missing_unconfirmed`, and
is never added automatically, unless both of these hold: every UniFi client of
that model was paired by address evidence, and the node has its own addresses
that overlap no UniFi client at all. A model where no client was paired by
IPv6 behaves as before: no client left means missing and addable.

The same holds for names. When a UniFi client of the model was paired by a
name match or by a learned mapping (one that no add record of this
integration backs), a left over node of that model is `missing_unconfirmed`
("another device of this model was matched by name or by a learned mapping,
and names can be swapped"), unless the node and each such client both have
addresses and they do not overlap. So clearing add records never makes a
device addable while a client of its model is held by a name based mapping:
that client may be this very device.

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

## UniFi nodes without a live client

UniFi keeps a Matter node list (Settings > Matter) besides the list of live
Thread clients. (That a live client is always commissioned in UniFi's Matter
fabric is itself not verified, and `matter.status` is not used.) A device can
be listed there as commissioned while it does
not appear as a live Thread client (for example because it is offline or not
seen). Before 0.3.1 such a device looked missing, and a write run tried to
add it a second time, which UniFi rejected (`COMMISSIONING_REJECTED`).

Each report and each write run therefore also reads the UniFi Matter node
list (a GET request that was already allowed). An **orphan node** is a node
with status COMMISSIONED whose client id is missing or not in the live
Thread client list. Nodes that are not COMMISSIONED (FAILED, REMOVED, or
still in progress: QUEUED, COMMISSIONING, PROVISIONING, UNVERIFIED) are not
presence, and nodes without a device name are ignored. UniFi names these
nodes after the Matter model (product) name and knows no vendor, so they are
compared with the Home Assistant model, never with a name you gave the
device.

Two refinements keep the rule from hiding a new device:

- A node record without a client id may belong to any live client. Such
  records count as orphans only beyond the live clients of the same model
  that no node record references (the model of a client is its own model
  text or the model of the Home Assistant node it matched).
- A node record whose client id is an active client that is not a Thread
  client (Matter over Wi-Fi or Ethernet) is no orphan. The integration keeps
  those ids in memory from the same active client list, never logs them.

After all other matching, per vendor and model:

- If there are at least as many orphan nodes of that model as Home
  Assistant devices of that model still unmatched (available, Thread, not
  ignored), those devices are **present_offline**: never missing, never
  added, no window opened, also not for a targeted `device_id` (the write
  run answers `already_present`).
- A device whose own fabric table is readable and does not hold UniFi's
  fabric cannot be one of UniFi's nodes, so it is never present_offline. If
  orphans of its model remain that the other devices do not explain, it is
  `missing_unconfirmed`; otherwise the normal count applies.
- If there are fewer orphan nodes than unmatched devices, a device that
  would have been missing is reported as missing with the note
  `missing_unconfirmed` ("UniFi already lists N commissioned node(s) of this
  model without a live Thread client") and is never added: check which
  device is the missing one.
- Without orphan nodes nothing changes.

The report and the service response show the counts `present_offline`,
`orphan_nodes` and `node_list_available`. Diagnostics also show
`node_client_ids`: "node client ids found in active client list: X of Y". A
low X means UniFi leaves the client id unset or uses another id namespace,
and the orphan rule then rests on the model name alone. This relation
between the node list and the active client list is not verified on a live
console yet. If the node list cannot be read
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
