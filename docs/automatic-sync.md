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
- A run is skipped quietly while a manual report, write run or share code is
  active. Runs never overlap, and a failing run never stops the schedule.
- The sensor "Last automatic sync" shows when the last automatic run happened
  and its result keyword and counts as attributes.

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
(`fabric_unknown`), and anything while write mode is latched off or the UniFi
version is not cleared for writes. The same checks as for a manual write run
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
