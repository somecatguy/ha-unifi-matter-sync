# Roadmap and feature requests

What is planned and where to ask for more. [Back to the README](../README.md)

- Open issues and planned work are tracked in the
  [GitHub issues](https://github.com/somecatguy/ha-unifi-matter-sync/issues).
- The [v1.0 HACS release milestone](https://github.com/somecatguy/ha-unifi-matter-sync/milestone/1)
  groups what is needed for 1.0.
- Stale UniFi fabric detection
  ([issue 1](https://github.com/somecatguy/ha-unifi-matter-sync/issues/1)) was
  planned earlier. It reads the device's fabric table,
  recognises a UniFi fabric by vendor id 5587 and reports a state instead of
  attempting an add that UniFi would reject. Fabrics are never removed
  automatically. See [Stale UniFi fabric](stale-fabric.md).
- Name sync from Home Assistant to UniFi
  ([issue 12](https://github.com/somecatguy/ha-unifi-matter-sync/issues/12))
  is built as an opt in `sync_names` action for Matter nodes (preview first,
  Home Assistant is the master, preview first, no schedule). It is verified only against fakes: the
  request is the maintainer's capture from the UniFi UI. Still open: a live
  check on a console, the lowest role, UniFi's name limits, and a schedule.
  Areas are not synced because no UniFi field for them is known. See
  [Name sync](name-sync.md) and [Name sync research](name-sync-research.md).
- A security review before 1.0.
- Submission to the HACS default list: done, merged in December 2026. See the
  [Publishing checklist](PUBLISHING.md).

Found a bug or want a feature? Please file a
[GitHub issue](https://github.com/somecatguy/ha-unifi-matter-sync/issues).
