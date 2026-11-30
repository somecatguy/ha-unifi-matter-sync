# Thread topology view

A dashboard card that draws the Thread parent chain: which border router each
device hangs off, which devices act as Thread routers for others, the signal
strength where UniFi reports one, and which devices are offline.

The view is built from the Thread health data, so it needs Thread health
polling to be on (the default). It is read only: no extra request is made.

## What the view shows

- One root per Thread border router, then its children, then their children.
- Each device is a labelled box (Mermaid) or list item (Markdown): its name,
  the signal in dBm when UniFi reports one (for example `-72 dBm`) and the
  word `offline` when UniFi reports the device offline.
- Offline devices are also drawn with a dashed red outline in the Mermaid
  graph.
- Device names are the Home Assistant device names for matched devices and the
  UniFi names for the rest.
- A device that hangs off another Thread device is drawn under that device,
  linked by UniFi's own client id, so several devices with the same name stay
  separate. A device that hangs off a border router is drawn under the router
  whose name matches the parent name, when exactly one router in the device's
  own Thread network has that name.
- Every Thread network gets its own trees. A parent is linked only when it is
  certain. A device whose parent cannot be resolved (no parent given, a
  parent reference that is not a known client id, a parent name shared by
  two routers, or a parent in another Thread network) is drawn under a
  `Parent unknown` root of its own network, never under a border router
  that it may not belong to. A device whose network is not known is only
  linked when UniFi lists a single network or the router name is unique.
  A reference loop in the data is broken safely: the device becomes unknown.
- No MAC addresses, IPv6 addresses or UniFi ids are ever shown. Edges are built
  from ids internally, so several devices with the same name stay separate.
- Names are cleaned for display: markup characters, quotes, backticks, pipes
  and line breaks are replaced by spaces and long names are shortened.
- The output is capped (about 6000 characters per attribute). A very large
  network ends with a visible `... and N more` line.

## Assumptions not verified live

- The parent reference key. The parser reads `uplink_id`, `parent_id` or
  `uplink_mac` and the parent name from `uplink_name` or `parent_name`. These
  are guesses from the shapes seen so far, not a documented schema.
- Thread clients have no MAC in the data seen so far, so a Thread **router**
  parent can only be linked if UniFi sends the router's client id. If it sends
  an extended address or RLOC16, the device is shown under `Parent unknown`,
  and its Thread parent sensor still shows the parent name UniFi gave.
- The client field that holds the Thread network name (`network_name` or
  `thread_network_name`). Without it, membership is inferred only when UniFi
  lists exactly one network.
- Behaviour with several Thread networks has only been tested with synthetic
  data.

## Attributes

Both are state attributes of the Thread network sensor named Channel
(`sensor.thread_network_channel` by default). They are excluded from the
recorder database:

| Attribute | Content |
|---|---|
| `topology_mermaid` | A Mermaid `graph TD` definition, for a Mermaid renderer. |
| `topology_tree` | A Markdown nested list, readable anywhere. |

## Example Lovelace card

Check the entity id of the Channel sensor on your Thread network device and
change it if yours differs. Home
Assistant's Markdown card does not render Mermaid on its own; the first card
below uses the nested list (works everywhere), the second needs a Mermaid
capable card such as the community Mermaid card from HACS.

Markdown card with the tree:

````yaml
type: markdown
title: Thread topology
content: >-
  {{ state_attr('sensor.thread_network_channel', 'topology_tree') }}
````

Markdown card with a Mermaid code block (when your frontend or a custom card
renders Mermaid code blocks):

````yaml
type: markdown
title: Thread topology
content: >-
  ```mermaid

  {{ state_attr('sensor.thread_network_channel', 'topology_mermaid') }}

  ```
````

Use the attribute through a template as shown. Do not paste the attribute
value into the card by hand: it changes whenever the network changes.
