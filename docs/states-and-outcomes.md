# States and outcomes

The state of each device in a report and the result of each device in a write run. [Back to the README](../README.md)

## States

| State | Meaning |
|---|---|
| matched | Found in UniFi (manual mapping, learned mapping, IPv6 address or name match) |
| present_offline | UniFi lists a commissioned node of this model without a live Thread client. Never added |
| missing | Not found in UniFi. With the note `missing_unconfirmed` the absence is not confirmed (by address evidence, or because UniFi lists fewer orphan nodes of this model than there are unmatched devices) and it is never added automatically |
| ambiguous | Cannot tell which UniFi client it is (for example identical bulbs without IPv6 evidence, or a stored mapping that address evidence contradicts). Map it manually in the options as a fallback |
| skipped | Not evaluated: unavailable, not_thread, bridge, test_node, ignored, sleepy or pending (added less than 30 minutes ago) |

Clients that only exist in UniFi are listed as "Only in UniFi (no action)".

See [How devices are matched](matching.md) for how a state is decided.

## Write run results

The `sync` service response holds the report plus `results`, one entry per
device. The values are:

`added`, `already_present`, `already_added`, `mapped_client_absent`,
`thread_not_confirmed`, `fabrics_full`, `not_missing`, `pending_retry`,
`timeout`, `outcome_unknown`, `failed` (with the UniFi `error_code`),
`window_failed`, `missing_unconfirmed`, `in_progress_elsewhere`,
`write_unsupported`, `error` and `not_attempted`.

The response also holds `aborted`, `latched_reason` and `guidance`, plus the
counts `ipv6_evidence`, `missing_unconfirmed`, `present_offline`,
`orphan_nodes` and `node_list_available`. It never contains a code or an
address.

- `missing_unconfirmed` means the device is reported as missing but this is
  not confirmed (see [Missing but not confirmed](matching.md#missing-but-not-confirmed)
  and [UniFi nodes without a live client](matching.md#unifi-nodes-without-a-live-client)).
  No window is opened and nothing is sent. Check the UniFi UI, then map it
  manually or share it by hand.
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
  [Write mode](write-mode.md).
- `thread_not_confirmed` and `fabrics_full` are described in
  [Write mode](write-mode.md).
- A device reported as stale (`stale_unifi_fabric`) is never added; see
  [Stale UniFi fabric](stale-fabric.md).
- An auth or certificate error during a write run starts re-authentication
  (and the certificate repair issue), like a report does. A session that
  expired while logins are throttled gives a clear "try again in about a
  minute" error.
