# Automatic sync

The optional scheduled report, and in write mode a scheduled add of at most one device per run. [Back to the README](../README.md)

Off by default. Switch it on under **Settings > Devices & services > UniFi
Matter Sync > Configure > Settings > Automatic sync** and pick an interval:
15 minutes, 1 hour (the default), 6 hours or 24 hours. The interval is only
used while the toggle is on.

## What it does

- The first run starts 5 minutes after the toggle is switched on, after
  Home Assistant starts, or after the interval changes, so Matter and UniFi
  are ready. Then it runs every interval. Manual runs never wait.
- With write mode `report_only`, each run is the normal read-only report
  (the sensors are updated). So you can stay on report only and still get
  scheduled reports.
- The report notification `unifi_matter_sync_report` is updated by an
  automatic run only when something changed: the set of missing devices,
  the reason a report was blocked (or that it is no longer blocked), or an
  add was attempted. A notification you dismissed therefore does not come
  back on every interval. A manual run (the button or the `sync` service)
  always updates it. For a continuous view use the "Missing in UniFi" sensor
  or the `unifi_matter_sync_changed` event.
- With write mode `api` (which needs the **Site Admin** role for adds, see
  [UniFi account and permissions](unifi-account-permissions.md)), each run
  is the normal guarded write run with **at most one device per run**. It
  uses exactly the same checks as a manual write run, see
  [Write mode](write-mode.md).
- With **Sync Home Assistant names to UniFi** on, each run then renames the
  differing UniFi nodes, see
  [Name sync](name-sync.md#automatic-renaming).
- A run is skipped quietly while a manual report, write run or share code is
  active. Runs never overlap, and a failing run never stops the schedule.
- The sensor "Last automatic sync" shows when the last automatic run happened
  and its result keyword and counts as attributes, plus why the run added
  nothing (see [Why a run added nothing](#why-a-run-added-nothing)).

## Why a run added nothing

`nothing_added` alone does not say why. The "Last automatic sync" sensor has
these attributes for that:

- `adds_off_reason`: why this run was only a report, or empty when adds were
  allowed. `report_only` (write mode is not `api`), `write_latched` (write
  mode was switched off, see the repair issue), `adds_paused` (an earlier
  automatic add failed, see [Pausing](#pausing)) or `auto_sync_off`.
- `hold_reason`: why this run did not count for the debounce, or empty.
  `no_fabric` (Home Assistant's Matter fabric is unknown),
  `console_restarted` (the Network application has been up less than 15
  minutes), `uptime_unknown` (UniFi did not report its uptime),
  `node_list_unreadable` (UniFi's Matter node list could not be read),
  `empty_node_list` (that list is empty while Thread clients are listed) or
  `blocked` (the report or the write run was blocked, for example an
  untested UniFi Network version).
- `devices`: one entry per device that is missing, stale, or skipped as
  sleepy, unavailable or recently added (`pending`), at most 20; the number
  left out is in `devices_not_listed`. Each entry has:
  - `name`: the device name, sanitised like in the report;
  - `outcome`: `not_settled`, `skipped`, `stale_unifi_fabric`,
    `fabric_unknown`, `added`, `failed` or another write run outcome (see
    [States and outcomes](states-and-outcomes.md#write-run-results));
  - `reason`: for `not_settled` the hold reason or `debounce` (seen in too
    few runs so far); for `skipped` one of `add_record`, `pending_attempt`,
    `mapping`, `thread_not_confirmed`, `fabrics_full`,
    `missing_unconfirmed`, `one_add_per_run`, `sleepy`, `unavailable`,
    `pending`, or the `adds_off_reason`;
  - `observations`: in how many automatic runs in a row the device was
    confirmed missing;
  - `earliest_add`: for a device the debounce is still holding, the earliest
    run time at which an automatic add is allowed, at the earliest: it assumes
    every run until then confirms the device missing and nothing holds, so a
    console restart (uptime guard) or a changed UniFi node count delays it.
    Empty otherwise.

`skipped` with `add_record` means the integration added this device before
(and, with [re-adding](#adding-devices-again-that-disappeared-from-unifi) on,
that a condition for adding it again is not met yet).
The report says "has an add record, clear it in the integration settings if
you removed it from UniFi on purpose": clear it under "Clear add records for
these devices" in the options.

The attributes hold only names, keywords, counts and times, never a node id,
code or address. `devices` and `devices_not_listed` are not recorded in the
history database.

## Debounce: one report is not enough

A device can be absent from UniFi's lists for a while without UniFi having
lost it: the Network application restarting or updating (its lists fill up
again gradually), a Thread re-parent, a border router reboot. So an
automatic run adds a device only when its absence has settled:

- the device was confirmed missing (`missing`, not `missing_unconfirmed`) in
  **2 consecutive automatic runs**, the first and the last **at least 10
  minutes apart**;
- UniFi's Matter node list had the same number of entries in those runs;
- the console did not restart in between (its uptime is longer than the
  time since the first of those runs);
- in the current run the Network application has been up **at least 15
  minutes**, its uptime is known, the Matter node list could be read, and
  that list is not empty while Thread clients are listed.

Any run that does not meet the last point, or does not confirm the device
missing, starts the count again. A held device ends the run as
`not_settled` with the reason in the report; nothing is opened or sent and
automatic adds do not pause. With the 15 minute interval the earliest
automatic add is on the second run after the device went missing. The
10 minute span is shorter than the shortest interval, so in practice the rule
is two consecutive confirmed runs.

An automatic run skipped because another entry holds the global write lock
is not an observation and does not end a streak, so after a long write run
an add can come one interval later than the sensor's earliest time.

The uptime is the `uptime` value of the `stat/sysinfo` response the
integration already reads for the version check; no extra request is made.
It is believed to be the Network application's uptime, which has not been
verified live. If a console does not send it, automatic adds never happen
(reports keep running); use a manual write run instead.

The count is kept in memory only, so after a restart of Home Assistant or a
reload of the integration it starts again. Automatic report only runs count
too (for example while adds are paused or write mode is `report_only`).
Manual runs (the button, the `sync` service) are not debounced and do not
count.

## Adding devices again that disappeared from UniFi

A device that has an add record is normally never added again, even when
UniFi no longer lists it (`skipped` with `add_record`). With the opt in
setting **Add devices again that disappeared from UniFi** (Settings,
Advanced and dangerous, off by default, with the usual **I understand**
confirmation) Home Assistant is the master instead: a Thread device that is in
Home Assistant and gone from UniFi is put back. It needs write mode `api`.
It runs through the normal automatic run and the `sync` action, and every
guard of a normal add still applies (write latch, the check right before the
window, the fresh fabric read, the pending rules, one device per run).

Only a device with an add record whose report state is `missing` is a
candidate, and **all** of these must hold:

- UniFi's Matter node list could be read, is not empty while Thread clients
  are listed, the console's Network application has been up at least 15
  minutes with a known uptime, and Home Assistant's Matter fabric is known
  (the same trust rules as the debounce above).
- The device is available in Home Assistant, is not a sleepy device and is not
  on the ignored list.
- The device reports stable IPv6 addresses of its own. Matching is by IPv6
  evidence, so "no match" only means "gone" for a device that has evidence. A
  device without any (`missing_unconfirmed`, `present_offline`) is never added
  again.
- It was confirmed missing, with that evidence, in **3 consecutive automatic
  reports** (reports count while adds are paused or write mode is
  `report_only`, like the debounce), at least 10 minutes apart, with an
  unchanged UniFi node count and no console restart. The count starts again
  when the setting is switched on, when the Thread network scope changes or
  when Home Assistant restarts. A manual `sync` run is not a report that
  counts, but it adds the device when those automatic reports are already
  there.
- At most one device is added per run (a re-add always comes after any new
  device), one attempt per device every **6 hours**, and **3 failed attempts
  give the device up**.

The report row then says "It will be added again after 3 automatic reports
in a row confirm it missing (N so far)", or, when a condition fails, why it
is not added again (for example "UniFi's Matter node list could not be
read"). The "Last automatic sync" sensor shows the device as `not_settled`
with its observation count and `earliest_add` (counted for 3 reports), or as
`skipped` with `add_record` when a condition holds it.

A successful add replaces the add record and the stored mapping. A failed
attempt pauses automatic adds like any failed automatic add (see
[Pausing](#pausing)); resuming goes on with the same count. After the third
failed attempt the device is given up: a repair issue "Re-adding a device was
given up" names the cause (a refused commissioning means a stale UniFi fabric
most likely, see [Stale UniFi fabric](stale-fabric.md); `FAILED` usually
points at the network, see [Troubleshooting](troubleshooting.md); a window
failure; or an unknown outcome) and no more attempts are made. The issue
clears when the device is matched in UniFi again or when you clear its add
record under "Clear add records for these devices"; clearing the record
stays the way to stop a device from being added again for good. If you
removed a device from UniFi on purpose, clear its add record or put it on
the ignored list **before** you switch this on.

## Standing Site Admin credential

Automatic adds in write mode `api` need the **Site Admin** role, so the
account's password stays stored in the Home Assistant config entry and in every
Home Assistant backup for as long as automatic adds are on, and it is used
unattended every interval. Site Admin on the UniFi Network application can
change firewall rules, port forwards and networks. Anyone who can read a
backup, use a Home Assistant administrator account or reach the Home Assistant
host therefore also holds that power on your network.

- Prefer manual write runs: raise the role to Site Admin only while you add,
  then lower it again.
- Encrypt your Home Assistant backups and keep them off shared storage.
- Switch automatic adds off, and lower the role, when you do not need them.
- Use a password that is used nowhere else.

## Never added automatically

Devices that are ambiguous, skipped, sleepy (battery and ICD devices are never
added automatically), unavailable, `present_offline`, missing with the note
`missing_unconfirmed`, blocked by a pending attempt or an add record, devices
whose fabric table could not be read right before the window
(`fabric_unknown`), devices whose absence has not settled yet (`not_settled`,
see the debounce above), and anything while write mode is latched off, the
UniFi version is not cleared for writes, or Home Assistant's Matter fabric
cannot be identified. The same checks as for a manual write run
apply right before the window; see [Write mode](write-mode.md).

## Pausing

After any failed automatic add (`failed`, `window_failed`, `outcome_unknown`,
`timeout`, `error` or `write_unsupported`), automatic adds pause themselves.
The pause is stored and survives restarts. A repair issue "Automatic adds
paused" names the outcome and the sanitized code, and a notification shows the
device name and outcome. The repair issue is recreated from the stored pause
every time the integration starts, so it is still there after a restart (the
same holds for the "UniFi write mode switched off" issue of the write latch). Automatic reports keep running, and the failed device
additionally stays blocked by the usual pending rules, so there is no retry
storm. `in_progress_elsewhere` is not a failure: the next run simply tries
again. `fabric_unknown` does not pause either: no window was opened and
nothing was sent, and the next run reads the fabric table again. A device
that stays `fabric_unknown` keeps others behind it waiting, because a run
attempts one device at most; check its fabrics in Home Assistant.

Unloading or reloading the integration (for example after re-authentication)
stops a running automatic sync before the UniFi session is released. If that
cuts off an add after its request may have reached UniFi, the device stays
blocked as an unknown outcome and the window is left to expire.

## Resuming

While adds are paused, the Automatic sync toggle in the settings shows off.
Switch it on again and save to resume: that clears the pause and its repair
issue. Saving the settings with the toggle off (for example after changing
only the health interval) keeps the pause and the repair issue, and switches
automatic sync off. Choosing write mode `api` again only clears a write latch,
not the pause.

## Recommendation

First watch at least one manual write run on your own console before you let it
run unattended. An automatic sync in write mode `api` adds devices to UniFi
without anyone watching; the notification and the repair issue are how you
find out what happened. For events when devices become missing, see
[Events and notifications](events-and-notifications.md).
