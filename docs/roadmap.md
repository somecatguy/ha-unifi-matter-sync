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
  is blocked: no documented UniFi request renames a Thread client or a Matter
  node yet. See [Name sync research](name-sync-research.md) for the sources,
  the capture that would settle it and the planned guards.
- A security review before 1.0.
- Submission to the HACS default list. See the
  [Publishing checklist](PUBLISHING.md).

Found a bug or want a feature? Please file a
[GitHub issue](https://github.com/somecatguy/ha-unifi-matter-sync/issues).
