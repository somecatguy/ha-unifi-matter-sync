# Thread topology view

A dashboard card that draws the Thread parent chain: which border router each
device hangs off, which devices act as Thread routers for others, the signal
strength where UniFi reports one, and which devices are offline.

> **Status:** the attributes described here arrive together with the Thread
> health sensors (issue 6). Until that release the Thread network sensor does
> not exist and the example card below shows nothing. The rendering code
> (`topology.py`) is already in the integration and has no Home Assistant
> dependency.

## What the view shows

- One root per Thread border router, then its children, then their children.
- Each device is a labelled box (Mermaid) or list item (Markdown): its name,
  the signal in dBm when UniFi reports one (for example `-72 dBm`) and the
  word `offline` when UniFi reports the device offline.
- Offline devices are also drawn with a dashed red outline in the Mermaid
  graph.
- A device whose parent is not known is shown directly under the first border
  router. A reference loop in the data is broken safely instead of drawn.
- No MAC addresses, IPv6 addresses or UniFi ids are ever shown. Edges are built
  from ids internally, so several devices with the same name stay separate.
- Names are cleaned for display: markup characters, quotes, backticks, pipes
  and line breaks are replaced by spaces and long names are shortened.
- The output is capped (about 6000 characters per attribute). A very large
  network ends with a visible `... and N more` line.

## Attributes

Both are state attributes of the Thread network sensor (they arrive with the
health sensors):

| Attribute | Content |
|---|---|
| `topology_mermaid` | A Mermaid `graph TD` definition, for a Mermaid renderer. |
| `topology_tree` | A Markdown nested list, readable anywhere. |

## Example Lovelace card

Replace the entity id with the id of your Thread network sensor. Home
Assistant's Markdown card does not render Mermaid on its own; the first card
below uses the nested list (works everywhere), the second needs a Mermaid
capable card such as the community Mermaid card from HACS.

Markdown card with the tree:

````yaml
type: markdown
title: Thread topology
content: >-
  {{ state_attr('sensor.thread_network', 'topology_tree') }}
````

Markdown card with a Mermaid code block (when your frontend or a custom card
renders Mermaid code blocks):

````yaml
type: markdown
title: Thread topology
content: >-
  ```mermaid

  {{ state_attr('sensor.thread_network', 'topology_mermaid') }}

  ```
````

Use the attribute through a template as shown. Do not paste the attribute
value into the card by hand: it changes whenever the network changes.
