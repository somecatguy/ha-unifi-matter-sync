# States and outcomes

The state of each device in a report and the result of each device in a write run. [Back to the README](../README.md)

## States

| State | Meaning |
|---|---|
| matched | Found in UniFi (manual mapping, learned mapping, IPv6 address or name match) |
| present_offline | UniFi lists a commissioned node of this model without a live Thread client. Never added |
| missing | No UniFi client was matched. With the note `missing_unconfirmed` the absence is not confirmed (IPv6, name or learned mapping pairing in this model, orphan nodes of this model, or UniFi's fabric on the device without proof that UniFi lost it) and it is never added automatically |
| stale_unifi_fabric | Missing, the device holds UniFi's fabric, and this run proves UniFi lost it. Never added; check UniFi first, see [Stale UniFi fabric](stale-fabric.md) |
| ambiguous | Cannot tell which UniFi client it is (for example identical bulbs without IPv6 evidence, a stored mapping that address evidence contradicts, or an address shared with a UniFi client of other vendor or model text). Never added. Map it manually in the options as a fallback |
| skipped | Not evaluated: unavailable, not_thread, bridge, test_node, ignored, sleepy or pending (added less than 30 minutes ago) |

Clients that only exist in UniFi are listed as "Only in UniFi (no action)".

See [How devices are matched](matching.md) for how a state is decided.

## Write run results

The `sync` service response holds the report plus `results`, one entry per
device. The values are:

`added`, `already_present`, `already_added`, `mapped_client_absent`,
`thread_not_confirmed`, `fabrics_full`, `fabric_unknown`, `not_missing`,
`pending_retry`,
`timeout`, `outcome_unknown`, `failed` (with the UniFi `error_code`),
`window_failed`, `missing_unconfirmed`, `in_progress_elsewhere`,
`write_unsupported`, `error` and `not_attempted`.
`in_progress_elsewhere` means a UniFi Matter node is QUEUED, COMMISSIONING,
PROVISIONING or UNVERIFIED, so no new add is started.

The response also holds `aborted`, `latched_reason` and `guidance`, plus the
counts `ipv6_evidence`, `missing_unconfirmed`, `present_offline`,
`orphan_nodes` and `node_list_available`. It never contains a code or an
address.

- `missing_unconfirmed` means the device is reported as missing but this is
  not confirmed (see [Missing but not confirmed](matching.md#missing-but-not-confirmed),
  [UniFi nodes without a live client](matching.md#unifi-nodes-without-a-live-client)
  and [Stale UniFi fabric](stale-fabric.md)). No window is opened and nothing
  is sent. When the fresh re-match right before a window finds it, the run
  goes on with the next device. Check the UniFi UI, then map it manually or
  share it by hand.
- `window_failed` means Home Assistant's Matter server raised while opening
  the commissioning window. The message is "Home Assistant's Matter server
  could not open a commissioning window (ExceptionClassName). Nothing was
  sent to UniFi." The log names only the exception class and, when present,
  its error code reduced to `[A-Z0-9_]`; the exception message is never
  logged or shown. Nothing stays pending, nothing is latched and the run
  stops. Try the "Share device" button in Home Assistant on the same device
  to see whether the Matter server can open a window at all.
- `mapped_client_absent` and `already_added` mean the device has a mapping or
  an add record but UniFi no longer lists the client; see
  [Write mode](write-mode.md). For `already_added` the run line and the
  report row say "has an add record, clear it in the integration settings
  if you removed it from UniFi on purpose".
- `not_settled` (automatic runs only) means the debounce still holds the
  device. The "Last automatic sync" sensor lists, per device, the outcome,
  the reason, the observation count and the earliest time an automatic add
  is allowed; see
  [Why a run added nothing](automatic-sync.md#why-a-run-added-nothing).
- `thread_not_confirmed` and `fabrics_full` are described in
  [Write mode](write-mode.md).
- `fabric_unknown` means the device's fabric table could not be read right
  before the window. No window is opened, nothing is sent or kept pending,
  and the run goes on with the next device; see [Write mode](write-mode.md).
- A missing device is also `missing_unconfirmed` in a report whose UniFi
  Matter node list could not be read (`node_list_available` false).
- A device reported as stale (`stale_unifi_fabric`) is never added; see
  [Stale UniFi fabric](stale-fabric.md).
- An auth or certificate error during a write run starts re-authentication
  (and the certificate repair issue), like a report does. A session that
  expired while logins are throttled gives a clear "try again in about a
  minute" error.
