# Thread topology view

A dashboard card that draws the Thread parent chain: which border router each
device hangs off, which devices act as Thread routers for others, the signal
strength where UniFi reports one, and which devices are offline.

The view is built from the Thread health data, so it needs Thread health
polling to be on (the default). It is read only: no extra request is made.

The integration ships its own card for this, the
[topology card](#the-topology-card). The attributes it reads can also be
shown with a Markdown card, see [Example Lovelace card](#example-lovelace-card).

## The topology card

The integration serves a Lovelace card named
`unifi-matter-sync-topology-card` and loads it in the frontend by itself.
There is nothing extra to install from HACS and no dashboard resource to add:
after the integration is set up (and the browser page reloaded once), the card
is available. It also shows up in the card picker as **Thread mesh topology**,
with a preview (sample data until a topology sensor exists) and a visual
editor: pick the Thread network sensor from a list that only holds sensors with
a topology, set a title and switch compact mode. YAML still works.

Minimal YAML (in a dashboard, add a card and choose Manual):

```yaml
type: custom:unifi-matter-sync-topology-card
```

All options:

```yaml
type: custom:unifi-matter-sync-topology-card
entity: sensor.thread_network_channel
title: Thread mesh
compact: false
```

| Option | Default | Meaning |
|---|---|---|
| `entity` | `sensor.thread_network_channel` | The Thread network sensor named Thread channel (called Channel before 1.2; the entity id is unchanged). Change it if your entity id differs. With more than one UniFi entry, each entry has its own Channel sensor (an entry added next to another one is named after its Thread network, for example `sensor.thread_network_home_channel`): use one card per entry. |
| `title` | none | Card header text. Without it the card has no header. |
| `compact` | `false` | Smaller boxes with the name and signal on one line. |
| `demo` | `false` | Set by the card picker when no topology sensor exists yet: shows sample data while the entity is missing. Remove it once the sensor exists. |

What the card draws:

- One section per Thread network, headed by the network name and its channel
  when UniFi reports one.
- Each tree starts with its border router at the top left; every child is one
  row lower and one step to the right, joined to its parent by a rounded
  connector. This indented layout stays readable on a phone, where a wide top
  down graph would shrink to unreadable text.
- Each device is a rounded box with its name and its signal in dBm. The box
  colour follows the signal: green for strong (-65 dBm or better), amber for
  fair (-66 down to -80 dBm), red for weak (below -80 dBm) and grey when UniFi
  reports no signal. Border routers use the theme's primary colour. Colour is
  never the only signal: weak devices carry a bold `!`, and the legend
  spells out every threshold.
- Offline devices are drawn differently from weak ones: a muted box with a
  dashed grey outline, a bold `offline` in the status line and a `x` marker.
  They do not use the red of weak devices.
- Long names wrap over up to two lines inside the box (the box grows taller)
  and are cut with `...` only beyond that. In a browser the name is also
  squeezed to the box when its real glyph width is larger than expected.
  Hover a box for a tooltip with the full name and signal. Each box can also
  be focused with the keyboard or tapped: the full description then shows
  under the drawing, so touch and keyboard users do not depend on hover.
- When several devices in the same Thread network share a name, such as
  identical bulbs, the card appends ` #1`, ` #2` and so on, in the order of
  the `topology_nodes` list, so they can be told apart.
- Devices whose parent is not known are grouped under a dashed
  `Parent unknown` box at the end of their network.
- A short summary line (devices, networks, offline count) and a legend.
- Text follows the Home Assistant language (English and Swedish, English for
  other languages), with proper singular and plural forms.
- Theme colours come from Home Assistant's CSS variables, so the card follows
  light and dark themes.

Accessibility: the drawing is an image with a text title for screen readers,
and the same tree is always present as a nested text list. The **Show list**
button (keyboard reachable) switches the card to that list, under a visible
heading, for everyone. The button names the view it switches to and the choice
is remembered in the browser. Meta text is 12 px and uses the primary text
colour of the theme for contrast.

The card shows `Loading...` until Home Assistant has sent its states. It shows
a short message instead of a drawing when the entity does not exist (with a
hint to pick the Thread network Channel sensor), when the sensor is
unavailable (with where to turn on Thread health polling: Settings, Devices
and services, UniFi Matter Sync, Configure), before the first Thread health
poll, or when there is nothing to draw.

Safety and limits: the card treats every name as untrusted text. It builds
the drawing from SVG elements and text nodes only (never HTML), wraps and shortens
long names, makes no network requests and loads nothing from outside Home
Assistant. At most 300 nodes are drawn; the integration itself sends at most
150 (see the attributes below) and the card notes how many were left out.

If the card does not appear after an update, reload the browser page: the
card URL changes with every integration version, so a normal reload is
enough.

## What the view shows

- One root per Thread border router, then its children, then their children.
- Each device is a labelled box (topology card and Mermaid) or list item
  (Markdown): its name, the signal in dBm when UniFi reports one (for example
  `-72 dBm`) and the word `offline` when UniFi reports the device offline.
- Offline devices are also drawn with a dashed red outline in the topology
  card and the Mermaid graph.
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

All are state attributes of the Thread network sensor named Channel
(`sensor.thread_network_channel` by default). They are excluded from the
recorder database:

| Attribute | Content |
|---|---|
| `topology_mermaid` | A Mermaid `graph TD` definition, for a Mermaid renderer. |
| `topology_tree` | A Markdown nested list, readable anywhere. |
| `topology_nodes` | The same forest as a list of entries, read by the topology card. |
| `topology_nodes_hidden` | How many entries were left out of `topology_nodes` by its size cap. |

Each `topology_nodes` entry has these keys:

| Key | Content |
|---|---|
| `id` | A synthetic id such as `n3`, only meaningful within this list. |
| `label` | The cleaned display name. |
| `parent` | The `id` of the parent entry, or `null` for a root. |
| `signal_dbm` | The signal in dBm, or `null` when UniFi reports none. |
| `offline` | `true` when UniFi reports the device offline. |
| `network` | The cleaned Thread network name, or `null` when not known. |
| `kind` | `router` (a border router), `device`, or `unknown` (the `Parent unknown` group). |

Entries are in breadth first order, so a parent always comes before its
children. The list holds at most 150 entries and about 24000 characters; no
UniFi id, MAC or address is ever included.

## Example Lovelace card

The [topology card](#the-topology-card) above is the simplest way. These
Markdown cards work too, for example in a dashboard that should not load
custom cards.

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
