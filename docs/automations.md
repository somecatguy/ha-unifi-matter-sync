# Automations and blueprints

Four ready made blueprints cover the common alerts. Each one is also given
below as plain YAML, for people who prefer to paste an automation.

All of them need only what the integration already exposes: the
`unifi_matter_sync_changed` event, the Thread health entities and the
attributes of the Last automatic sync sensor. See
[Events and notifications](events-and-notifications.md) and
[Thread health sensors](thread-health.md).

Status: written against the real event, entities and attributes of the
integration and checked by tests that parse the files. They have not been
imported into a live Home Assistant yet (see [Not verified live](#not-verified-live)).

## Import a blueprint

Select a button, confirm in Home Assistant, then create an automation from the
blueprint in Settings, Automations and scenes, Blueprints.

| Blueprint | What it does | Import |
|---|---|---|
| Missing device | Notify when a Matter device becomes missing in UniFi | [Import blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fmissing_device.yaml) |
| Thread device disconnected | Notify when a Thread device stays disconnected | [Import blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fthread_disconnected.yaml) |
| Thread signal low | Notify when a Thread signal stays weak | [Import blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fthread_signal_low.yaml) |
| Automatic sync paused | Notify when automatic adds pause themselves | [Import blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fsomecatguy%2Fha-unifi-matter-sync%2Fmain%2Fblueprints%2Fautomation%2Funifi_matter_sync%2Fauto_sync_paused.yaml) |

The files live in
`blueprints/automation/unifi_matter_sync/` in this repository. They need Home
Assistant 2026.10.0 or newer, like the integration. Importing copies the file
into your configuration, so a later change in the repository does not reach
you until you import again.

Every blueprint asks for a notify action (default `notify.notify`). Only an
action that starts with `notify.` is called, and leaving the field empty skips
it. Each one can also create a persistent notification.

## Notify when a device is missing in UniFi

Fires on the `missing_changed` event, only when at least one device is newly
missing, and names just those devices.

```yaml
alias: Matter device missing in UniFi
triggers:
  - trigger: event
    event_type: unifi_matter_sync_changed
    event_data:
      reason: missing_changed
conditions:
  - condition: template
    value_template: "{{ trigger.event.data.new_missing | length is gt 0 }}"
actions:
  - action: notify.notify
    data:
      title: Missing in UniFi
      message: >-
        Newly missing in UniFi: {{ trigger.event.data.new_missing | join(', ') }}.
        {{ trigger.event.data.missing | length }} device(s) missing in total.
```

The integration can send a similar message by itself, see
[Optional notify target](events-and-notifications.md#optional-notify-target).
Use only one of the two, or you get two messages.

## Notify when a Thread device stays disconnected

Uses the Thread connectivity binary sensor of each device. Replace the entity
id with yours. The condition on the Thread network Devices sensor keeps a UniFi
outage from raising a false alarm. `unavailable` is included because UniFi may
drop an offline device from the active client list.

```yaml
alias: Thread device disconnected
triggers:
  - trigger: state
    entity_id: binary_sensor.smoke_detector_thread_connectivity
    to:
      - "off"
      - unavailable
    for:
      minutes: 15
conditions:
  - condition: not
    conditions:
      - condition: state
        entity_id: sensor.thread_network_devices
        state: unavailable
actions:
  - action: notify.notify
    data:
      title: Thread device disconnected
      message: >-
        {{ state_attr(trigger.entity_id, 'friendly_name') }} has been
        {{ trigger.to_state.state }} for 15 minutes.
```

## Notify when a Thread signal stays weak

Uses the Thread signal sensor. A higher number is a stronger signal. It is not
verified that the value is RSSI in dBm, so look at the values of your own
devices before you choose a limit.

```yaml
alias: Thread signal weak
triggers:
  - trigger: numeric_state
    entity_id: sensor.smoke_detector_thread_signal
    below: -90
    for:
      minutes: 30
actions:
  - action: notify.notify
    data:
      title: Weak Thread signal
      message: >-
        {{ state_attr(trigger.entity_id, 'friendly_name') }} has had a weak
        Thread signal ({{ trigger.to_state.state }} dBm) for 30 minutes.
```

## Notify when automatic sync pauses

After a failed automatic add the integration pauses automatic adds. The
Last automatic sync sensor then has the attribute `adds_paused: true` and the
attribute `pause_reason` with the outcome keyword. See
[Pausing](automatic-sync.md#pausing) and [Resuming](automatic-sync.md#resuming).

```yaml
alias: Automatic sync paused
triggers:
  - trigger: state
    entity_id: sensor.unifi_matter_sync_last_automatic_sync
    attribute: adds_paused
    to: true
actions:
  - action: notify.notify
    data:
      title: Automatic sync paused
      message: >-
        Automatic adds are paused (reason:
        {{ state_attr('sensor.unifi_matter_sync_last_automatic_sync', 'pause_reason') }}).
        See the Automatic adds paused repair issue.
```

## Not verified live

- The blueprints and examples have not been imported into a running Home
  Assistant. Entity ids above are examples; yours depend on your device names.
- The import buttons point at the `main` branch of this repository and work
  once the files are merged there.
- The Thread entities depend on what UniFi reports, see
  [Thread health sensors](thread-health.md#not-verified-live).
