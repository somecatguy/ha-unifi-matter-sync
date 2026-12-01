/*
 * UniFi Matter Sync: Thread mesh topology card.
 *
 * A Lovelace card that draws the Thread mesh from the topology_nodes
 * attribute of the Thread network sensor named Channel. Plain ES module:
 * no build step, no dependencies, no network requests.
 *
 * Safety: every string from the state object is untrusted. The DOM is built
 * with createElement, createElementNS and textContent only; nothing is ever
 * parsed as HTML and no attribute ever holds an untrusted URL or id.
 *
 * The pure functions below (cleanText, signalClass, parseNodes, buildForest,
 * layoutForest, wrapText, nodeLines, describeNode, summarise) have no browser dependency and are
 * tested with node (tests/js/topology_card.test.mjs).
 */

export const CARD_TYPE = "unifi-matter-sync-topology-card";
export const DEFAULT_ENTITY = "sensor.thread_network_channel";
export const STRONG_DBM = -65;
export const FAIR_DBM = -80;
// At most this many nodes are drawn; the rest is counted as hidden.
export const MAX_RENDER_NODES = 300;
// At most this many entries are read from the attribute at all.
export const MAX_INPUT_NODES = 1000;
export const MAX_LABEL_CHARS = 26;
export const MAX_COMPACT_LABEL_CHARS = 20;
// A name wraps over at most this many lines inside its box, then is cut.
export const MAX_NAME_LINES = 2;
export const MAX_NETWORK_CHARS = 32;
export const MAX_TITLE_CHARS = 60;
const KINDS = new Set(["router", "device", "unknown"]);
const UNKNOWN_LABEL = "Parent unknown";
const UNNAMED = "unnamed";
const ELLIPSIS = "...";
// C0 and C1 controls, zero width and bidirectional formatting characters.
const CONTROL_CHARS =
  /[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/g;

/** Return value as plain single line text, at most limit characters. */
export function cleanText(value, limit = MAX_LABEL_CHARS) {
  if (value === null || value === undefined) return "";
  if (typeof value !== "string" && typeof value !== "number") return "";
  let text = String(value);
  // Bound the work done on hostile input before any regex runs.
  if (text.length > limit * 8 + 64) text = text.slice(0, limit * 8 + 64);
  text = text.replace(CONTROL_CHARS, " ").replace(/\s+/g, " ").trim();
  const chars = Array.from(text);
  if (chars.length > limit) {
    text = chars.slice(0, Math.max(limit - 3, 1)).join("").trimEnd() + "...";
  }
  return text;
}

/** Return a whole dBm value, or null when the value is not a plausible signal. */
export function parseSignal(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  if (value < -200 || value > 50) return null;
  return Math.round(value);
}

/** Return strong, fair, weak or unknown for a signal in dBm. */
export function signalClass(dbm) {
  if (typeof dbm !== "number" || !Number.isFinite(dbm)) return "unknown";
  if (dbm >= STRONG_DBM) return "strong";
  if (dbm >= FAIR_DBM) return "fair";
  return "weak";
}

/**
 * Validate the topology_nodes attribute. Returns a list of plain nodes with
 * cleaned fields. Entries that are not objects or have no usable id are
 * dropped, duplicate ids keep the first entry, and at most MAX_INPUT_NODES
 * entries are read.
 */
export function parseNodes(raw) {
  const nodes = [];
  if (!Array.isArray(raw)) return nodes;
  const seen = new Set();
  const count = Math.min(raw.length, MAX_INPUT_NODES);
  for (let i = 0; i < count; i += 1) {
    const item = raw[i];
    if (item === null || typeof item !== "object" || Array.isArray(item)) continue;
    const id = cleanText(item.id, 64);
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const parent = typeof item.parent === "string" ? cleanText(item.parent, 64) : "";
    const kind = KINDS.has(item.kind) ? item.kind : "device";
    nodes.push({
      id,
      parent: parent || null,
      label: cleanText(item.label, 64) || UNNAMED,
      signal: parseSignal(item.signal_dbm),
      offline: item.offline === true,
      network: cleanText(item.network, MAX_NETWORK_CHARS) || null,
      kind,
    });
  }
  return nodes;
}

/**
 * Number nodes that share a label inside one Thread network. Returns a map
 * from node id to 1, 2, ... in the order of the list, only for labels that
 * occur more than once. Parent unknown entries are never numbered.
 */
export function labelOrdinals(nodes) {
  const groups = new Map();
  for (const node of Array.isArray(nodes) ? nodes : []) {
    if (node.kind === "unknown") continue;
    const key = `${node.network || ""}\u0000${node.label}`;
    const ids = groups.get(key);
    if (ids) ids.push(node.id);
    else groups.set(key, [node.id]);
  }
  const out = new Map();
  for (const ids of groups.values()) {
    if (ids.length < 2) continue;
    ids.forEach((id, i) => out.set(id, i + 1));
  }
  return out;
}

function rootRank(kind) {
  if (kind === "router") return 0;
  if (kind === "unknown") return 2;
  return 1;
}

/**
 * Build one tree group per Thread network from parsed nodes.
 *
 * A device without a usable parent (none, missing, itself, or part of a
 * reference loop) is placed under the Parent unknown group of its network,
 * never under a border router. At most maxNodes nodes are kept, in breadth
 * first order so a kept node always has its parent kept too.
 *
 * Returns { groups: [{ network, roots }], total, shown, hidden } where each
 * tree node is { id, label, kind, signal, offline, network, ordinal, children }
 * and ordinal is 0 unless the label is shared inside the network.
 */
export function buildForest(nodes, maxNodes = MAX_RENDER_NODES) {
  const list = Array.isArray(nodes) ? nodes : [];
  const byId = new Map();
  const ordinals = labelOrdinals(list);
  for (const node of list) {
    byId.set(node.id, { ...node, children: [], ordinal: ordinals.get(node.id) || 0 });
  }
  const roots = [];
  const unknownGroups = new Map();
  const netKey = (network) => network || "";
  const unknownGroup = (network) => {
    const key = netKey(network);
    let group = unknownGroups.get(key);
    if (!group) {
      group = {
        id: `unknown-group:${key}`,
        label: UNKNOWN_LABEL,
        kind: "unknown",
        signal: null,
        offline: false,
        network: network || null,
        parent: null,
        children: [],
      };
      unknownGroups.set(key, group);
      roots.push(group);
    }
    return group;
  };
  // A root Parent unknown group from the integration is reused per network.
  for (const node of byId.values()) {
    const key = netKey(node.network);
    if (node.kind === "unknown" && node.parent === null && !unknownGroups.has(key)) {
      unknownGroups.set(key, node);
    }
  }
  for (const node of byId.values()) {
    const parent = node.parent !== null ? byId.get(node.parent) : undefined;
    if (parent && parent !== node) {
      parent.children.push(node);
    } else if (node.kind === "device") {
      unknownGroup(node.network).children.push(node);
    } else {
      roots.push(node);
    }
  }
  // Every node sits in exactly one children list or in roots, so only nodes
  // in a reference loop are unreachable from the roots. Each loop is cut at
  // its first unreached node, which moves under Parent unknown (a root).
  const reached = new Set();
  const visit = (start) => {
    const stack = [start];
    while (stack.length) {
      const cur = stack.pop();
      if (reached.has(cur)) continue;
      reached.add(cur);
      for (const child of cur.children) stack.push(child);
    }
  };
  for (const root of roots) visit(root);
  for (const node of byId.values()) {
    if (reached.has(node)) continue;
    const parent = byId.get(node.parent);
    if (parent) parent.children = parent.children.filter((c) => c !== node);
    unknownGroup(node.network).children.push(node);
    visit(node);
  }
  // Keep at most maxNodes nodes, breadth first. The seen set is a second
  // guard against loops.
  roots.sort((a, b) => rootRank(a.kind) - rootRank(b.kind));
  const kept = new Set();
  const seen = new Set();
  const queue = roots.slice();
  let total = 0;
  for (let i = 0; i < queue.length; i += 1) {
    const cur = queue[i];
    if (seen.has(cur)) continue;
    seen.add(cur);
    total += 1;
    if (kept.size < maxNodes) kept.add(cur);
    for (const child of cur.children) queue.push(child);
  }
  for (const node of kept) {
    node.children = node.children.filter((c) => kept.has(c));
  }
  const keptRoots = roots.filter((r) => kept.has(r));
  const groups = [];
  const byNetwork = new Map();
  for (const root of keptRoots) {
    const key = netKey(root.network);
    let group = byNetwork.get(key);
    if (!group) {
      group = { network: root.network || null, roots: [] };
      byNetwork.set(key, group);
      groups.push(group);
    }
    group.roots.push(root);
  }
  return { groups, total, shown: kept.size, hidden: total - kept.size };
}

/** Return the layout metrics for normal or compact mode. */
export function metrics(compact) {
  return compact
    ? { boxW: 220, boxH: 26, gap: 6, indent: 20, pad: 8, header: 22, groupGap: 8, lineH: 14 }
    : { boxW: 210, boxH: 40, gap: 10, indent: 28, pad: 8, header: 26, groupGap: 12, lineH: 15 };
}

/**
 * Lay out the forest as an indented tree: the border router at the top
 * left, each child one row below and one indent step to the right, joined
 * by rounded elbow connectors. One section per Thread network. This stays
 * readable at phone width, where a wide top down tree would not.
 *
 * Returns { width, height, items, links, headers }.
 */
export function layoutForest(forest, compact = false) {
  const m = metrics(compact);
  const items = [];
  const links = [];
  const headers = [];
  const groups = forest && Array.isArray(forest.groups) ? forest.groups : [];
  const showHeaders = groups.length > 1 || groups.some((g) => g.network);
  let y = m.pad;
  let maxRight = m.pad + m.boxW;
  for (const group of groups) {
    if (showHeaders) {
      headers.push({ network: group.network, x: m.pad, y: y + m.header - 8 });
      y += m.header;
    }
    // Depth first, iterative, so long chains cannot overflow the stack.
    const stack = group.roots
      .slice()
      .reverse()
      .map((node) => ({ node, depth: 0, parent: null }));
    while (stack.length) {
      const { node, depth, parent } = stack.pop();
      const lines = nodeLines(node, compact);
      const item = {
        node,
        depth,
        lines,
        x: m.pad + depth * m.indent,
        y,
        w: m.boxW,
        h: m.boxH + (lines.length - 1) * m.lineH,
      };
      items.push(item);
      maxRight = Math.max(maxRight, item.x + item.w);
      if (parent) {
        const sx = parent.x + m.indent / 2;
        const sy = parent.y + parent.h;
        const ey = item.y + item.h / 2;
        const r = Math.min(8, Math.max(ey - sy, 0));
        links.push({
          from: parent,
          to: item,
          d: `M${sx} ${sy}V${ey - r}Q${sx} ${ey} ${sx + r} ${ey}H${item.x}`,
        });
      }
      y += item.h + m.gap;
      for (let i = node.children.length - 1; i >= 0; i -= 1) {
        stack.push({ node: node.children[i], depth: depth + 1, parent: item });
      }
    }
    y += m.groupGap;
  }
  return {
    width: maxRight + m.pad,
    height: Math.max(y - m.groupGap - m.gap + m.pad, m.pad * 2),
    items,
    links,
    headers,
  };
}

/** Return the CSS classes of a node. */
export function nodeClasses(node) {
  const classes = ["node", `kind-${node.kind}`];
  if (node.kind === "device") classes.push(`sig-${signalClass(node.signal)}`);
  if (node.offline) classes.push("offline");
  return classes;
}

/** Return the short status line drawn under the name. */
export function statusText(node) {
  if (node.kind === "router") return "Border router";
  if (node.kind === "unknown") return "Parent not known";
  const parts = [];
  parts.push(node.signal === null ? "no signal data" : `${node.signal} dBm`);
  if (node.offline) parts.push("offline");
  return parts.join(", ");
}

/** Return the ordinal suffix of a node, such as " #2", or an empty string. */
export function ordinalSuffix(node) {
  return node.ordinal > 0 ? ` #${node.ordinal}` : "";
}

/**
 * Wrap text over at most maxLines lines of at most width characters.
 * Breaks at spaces, splits words longer than a line, and ends the last line
 * with "..." when the text does not fit. The tail (the ordinal) always stays
 * whole at the end of the last line, so duplicates remain distinguishable.
 */
export function wrapText(text, width, maxLines = MAX_NAME_LINES, tail = "") {
  const lines = [];
  let current = "";
  for (const word of String(text).split(" ")) {
    if (!word) continue;
    const chars = Array.from(word);
    for (let i = 0; i < chars.length; i += width) {
      const part = chars.slice(i, i + width).join("");
      if (!current) {
        current = part;
      } else if (i === 0 && Array.from(current).length + 1 + part.length <= width) {
        current += ` ${part}`;
      } else {
        lines.push(current);
        current = part;
      }
    }
  }
  if (current || !lines.length) lines.push(current);
  const tailLen = Array.from(tail).length;
  if (lines.length <= maxLines) {
    const last = lines.length - 1;
    if (!tail || Array.from(lines[last]).length + tailLen <= width) {
      lines[last] += tail;
      return lines;
    }
    if (lines.length < maxLines) {
      lines.push(tail.trim());
      return lines;
    }
  }
  const kept = lines.slice(0, maxLines);
  const room = Math.max(width - ELLIPSIS.length - tailLen, 1);
  const last = Array.from(kept[maxLines - 1]).slice(0, room).join("").trimEnd();
  kept[maxLines - 1] = last + ELLIPSIS + tail;
  return kept;
}

/** Return the lines of the name drawn in the box of a node. */
export function nodeLines(node, compact = false) {
  if (node.kind === "unknown") return [UNKNOWN_LABEL];
  const width = compact ? MAX_COMPACT_LABEL_CHARS : MAX_LABEL_CHARS;
  const label = cleanText(node.label, 64) || UNNAMED;
  return wrapText(label, width, MAX_NAME_LINES, ordinalSuffix(node));
}

/** Return the full sentence a screen reader gets for one node. */
export function describeNode(node) {
  const name = (cleanText(node.label, 64) || UNNAMED) + ordinalSuffix(node);
  if (node.kind === "router") return `Border router ${name}`;
  if (node.kind === "unknown") return "Parent unknown: devices whose parent is not known";
  const signal =
    node.signal === null
      ? "no signal data"
      : `signal ${node.signal} dBm, ${signalClass(node.signal)}`;
  return `${name}, ${signal}${node.offline ? ", offline" : ""}`;
}

/** Return a one sentence summary of the forest. */
export function summarise(forest) {
  let devices = 0;
  let offline = 0;
  const stack = [];
  for (const group of forest.groups) stack.push(...group.roots);
  while (stack.length) {
    const node = stack.pop();
    if (node.kind === "device") {
      devices += 1;
      if (node.offline) offline += 1;
    }
    stack.push(...node.children);
  }
  const nets = forest.groups.length;
  const parts = [
    `Thread mesh: ${devices} device${devices === 1 ? "" : "s"}`,
    `${nets} network${nets === 1 ? "" : "s"}`,
    `${offline} offline`,
  ];
  if (forest.hidden > 0) parts.push(`${forest.hidden} not drawn`);
  return parts.join(", ");
}

/** Return the network header text, with the channel when it is known. */
export function networkTitle(network, networks) {
  const name = cleanText(network, MAX_NETWORK_CHARS);
  if (!name) return "Thread network";
  let channel = null;
  if (Array.isArray(networks)) {
    for (const net of networks) {
      if (net && typeof net === "object" && cleanText(net.name, MAX_NETWORK_CHARS) === name) {
        const value = parseSignal(net.channel);
        if (value !== null && value > 0) channel = value;
      }
    }
  }
  return channel === null ? `Thread network ${name}` : `Thread network ${name}, channel ${channel}`;
}

/** Validate a card configuration and return a normalised copy. */
export function normaliseConfig(config) {
  if (config === null || typeof config !== "object" || Array.isArray(config)) {
    throw new Error("Invalid configuration");
  }
  const entity = config.entity === undefined ? DEFAULT_ENTITY : config.entity;
  if (typeof entity !== "string" || !/^sensor\.[a-z0-9_]{1,200}$/.test(entity)) {
    throw new Error("entity must be a sensor entity id");
  }
  if (config.title !== undefined && config.title !== null && typeof config.title !== "string") {
    throw new Error("title must be text");
  }
  if (config.compact !== undefined && typeof config.compact !== "boolean") {
    throw new Error("compact must be true or false");
  }
  return {
    entity,
    title: cleanText(config.title, MAX_TITLE_CHARS),
    compact: config.compact === true,
  };
}

/* Browser part: only defined where custom elements exist. */

const SVG_NS = "http://www.w3.org/2000/svg";

const STYLE = `
:host {
  display: block;
  --umst-strong: var(--success-color, #43a047);
  --umst-fair: var(--warning-color, #ffa600);
  --umst-weak: var(--error-color, #db4437);
  --umst-unknown: var(--disabled-text-color, #9e9e9e);
  --umst-offline: var(--error-color, #db4437);
  --umst-router: var(--primary-color, #03a9f4);
}
.content { padding: 0 16px 16px; }
.content.no-header { padding-top: 16px; }
.toolbar { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }
.summary { color: var(--secondary-text-color); font-size: 0.9em; }
button.toggle {
  font: inherit; font-size: 0.85em; cursor: pointer; border-radius: 6px;
  padding: 4px 10px; color: var(--primary-color, #03a9f4);
  background: transparent; border: 1px solid var(--divider-color, #bdbdbd);
}
button.toggle:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 2px; }
svg.mesh { display: block; width: 100%; height: auto; overflow: visible; }
.mesh text { font-family: inherit; }
.mesh .name { fill: var(--primary-text-color, #212121); font-size: 13px; font-weight: 500; }
.mesh .meta { fill: var(--secondary-text-color, #727272); font-size: 11px; }
.mesh .header { fill: var(--secondary-text-color, #727272); font-size: 12px; font-weight: 600; }
.mesh .link { fill: none; stroke: var(--divider-color, #bdbdbd); stroke-width: 1.5; }
.mesh .box { fill: var(--card-background-color, #fff); stroke: var(--umst-unknown); stroke-width: 1.5; }
.mesh .accent { fill: var(--umst-unknown); }
.mesh .sig-strong .box { stroke: var(--umst-strong); }
.mesh .sig-strong .accent { fill: var(--umst-strong); }
.mesh .sig-fair .box { stroke: var(--umst-fair); }
.mesh .sig-fair .accent { fill: var(--umst-fair); }
.mesh .sig-weak .box { stroke: var(--umst-weak); }
.mesh .sig-weak .accent { fill: var(--umst-weak); }
.mesh .kind-router .box { stroke: var(--umst-router); stroke-width: 2; }
.mesh .kind-router .accent { fill: var(--umst-router); }
.mesh .kind-unknown .box { stroke-dasharray: 3 3; fill: transparent; }
.mesh .kind-unknown .name { font-style: italic; }
.mesh .offline .box { stroke: var(--umst-offline); stroke-dasharray: 6 4; }
.mesh .offline .name { fill: var(--secondary-text-color, #727272); }
.legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-top: 10px; font-size: 0.8em; color: var(--secondary-text-color); }
.legend span.swatch { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; border: 2px solid transparent; box-sizing: border-box; }
.swatch.strong { background: var(--umst-strong); }
.swatch.fair { background: var(--umst-fair); }
.swatch.weak { background: var(--umst-weak); }
.swatch.unknown { background: var(--umst-unknown); }
.swatch.offline { border: 2px dashed var(--umst-offline); }
.swatch.router { border: 2px solid var(--umst-router); }
.empty { color: var(--secondary-text-color); padding: 8px 0; }
.note { color: var(--secondary-text-color); font-size: 0.85em; margin-top: 6px; }
ul.list { margin: 0; padding-left: 18px; color: var(--primary-text-color); }
ul.list ul { padding-left: 18px; }
ul.list li { margin: 2px 0; }
ul.list li.offline { color: var(--secondary-text-color); }
.list-network { font-weight: 600; margin-top: 6px; }
.sr-only {
  position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
  overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
}
`;

let instanceCounter = 0;

function svgEl(name, attrs) {
  const el = document.createElementNS(SVG_NS, name);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
  }
  return el;
}

function htmlEl(name, className, text) {
  const el = document.createElement(name);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

function defineCard() {
  class UnifiMatterSyncTopologyCard extends HTMLElement {
    constructor() {
      super();
      instanceCounter += 1;
      this._uid = `umst-${instanceCounter}`;
      this._config = null;
      this._hass = null;
      this._stateObj = undefined;
      this._listView = false;
      this._nodeCount = 0;
      this._rendered = false;
      this.attachShadow({ mode: "open" });
    }

    static getStubConfig(hass) {
      let entity = DEFAULT_ENTITY;
      const states = hass && hass.states ? hass.states : {};
      const found = Object.keys(states).filter(
        (id) =>
          id.startsWith("sensor.") &&
          states[id] &&
          states[id].attributes &&
          Array.isArray(states[id].attributes.topology_nodes),
      );
      // The legacy default only when it is the single topology sensor; with
      // several consoles pick the first one found instead.
      if (found.length > 1 || (found.length === 1 && !states[DEFAULT_ENTITY])) {
        entity = found[0];
      }
      return { entity };
    }

    setConfig(config) {
      this._config = normaliseConfig(config);
      this._stateObj = this._currentState();
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      if (!this._config) return;
      const stateObj = this._currentState();
      // Home Assistant replaces a state object when it changes, so an
      // identical object means there is nothing new to draw.
      if (this._rendered && stateObj === this._stateObj) return;
      this._stateObj = stateObj;
      this._render();
    }

    _currentState() {
      const hass = this._hass;
      if (!hass || !hass.states || !this._config) return undefined;
      return hass.states[this._config.entity];
    }

    getCardSize() {
      return Math.max(2, Math.min(12, 1 + Math.ceil(this._nodeCount / 2)));
    }

    getGridOptions() {
      return { columns: 12, min_columns: 6 };
    }

    _render() {
      const root = this.shadowRoot;
      if (!root || !this._config) return;
      while (root.firstChild) root.removeChild(root.firstChild);
      const style = document.createElement("style");
      style.textContent = STYLE;
      root.appendChild(style);
      const card = document.createElement("ha-card");
      if (this._config.title) card.header = this._config.title;
      const content = htmlEl("div", this._config.title ? "content" : "content no-header");
      card.appendChild(content);
      root.appendChild(card);
      this._nodeCount = 0;
      this._rendered = Boolean(this._hass);
      if (!this._hass) return;
      const stateObj = this._stateObj;
      if (!stateObj) {
        content.appendChild(
          htmlEl("div", "empty", `Entity not found: ${cleanText(this._config.entity, 80)}`),
        );
        return;
      }
      const attrs = stateObj.attributes || {};
      if (!Array.isArray(attrs.topology_nodes)) {
        const text =
          stateObj.state === "unavailable"
            ? "The Thread topology is unavailable right now. Thread health polling must be on and UniFi reachable."
            : "No Thread topology yet. It appears after the first Thread health poll.";
        content.appendChild(htmlEl("div", "empty", text));
        return;
      }
      const forest = buildForest(parseNodes(attrs.topology_nodes));
      if (forest.shown === 0) {
        content.appendChild(htmlEl("div", "empty", "No Thread devices to draw yet."));
        return;
      }
      this._nodeCount = forest.shown;
      const summary = summarise(forest);
      const toolbar = htmlEl("div", "toolbar");
      toolbar.appendChild(htmlEl("div", "summary", summary));
      const toggle = htmlEl("button", "toggle", this._listView ? "Show diagram" : "Show list");
      toggle.type = "button";
      toggle.setAttribute("aria-pressed", this._listView ? "true" : "false");
      toggle.addEventListener("click", () => {
        this._listView = !this._listView;
        this._render();
        const again = this.shadowRoot.querySelector("button.toggle");
        if (again) again.focus();
      });
      toolbar.appendChild(toggle);
      content.appendChild(toolbar);
      const svg = this._drawSvg(forest, attrs.networks, summary);
      const list = this._drawList(forest, attrs.networks);
      if (this._listView) {
        svg.setAttribute("aria-hidden", "true");
        svg.style.display = "none";
      } else {
        list.className = "sr-only";
      }
      content.appendChild(svg);
      content.appendChild(list);
      content.appendChild(this._drawLegend());
      const hiddenUpstream =
        typeof attrs.topology_nodes_hidden === "number" && attrs.topology_nodes_hidden > 0
          ? Math.round(attrs.topology_nodes_hidden)
          : 0;
      const hidden = forest.hidden + hiddenUpstream;
      if (hidden > 0) {
        content.appendChild(
          htmlEl("div", "note", `${hidden} more node${hidden === 1 ? " is" : "s are"} not drawn to keep the card small.`),
        );
      }
    }

    _drawSvg(forest, networks, summary) {
      const compact = this._config.compact;
      const layout = layoutForest(forest, compact);
      const titleId = `${this._uid}-title`;
      const svg = svgEl("svg", {
        class: "mesh",
        viewBox: `0 0 ${layout.width} ${layout.height}`,
        preserveAspectRatio: "xMinYMin meet",
        role: "img",
        "aria-labelledby": titleId,
        focusable: "false",
      });
      // Do not blow small trees up to huge text on wide dashboards.
      svg.style.maxWidth = `${Math.round(layout.width * 1.5)}px`;
      const title = svgEl("title", { id: titleId });
      title.textContent = `${summary}. Use Show list for a text version.`;
      svg.appendChild(title);
      for (const header of layout.headers) {
        const text = svgEl("text", { class: "header", x: header.x, y: header.y });
        text.textContent = networkTitle(header.network, networks);
        svg.appendChild(text);
      }
      const linkLayer = svgEl("g", { class: "links" });
      for (const link of layout.links) {
        linkLayer.appendChild(svgEl("path", { class: "link", d: link.d }));
      }
      svg.appendChild(linkLayer);
      for (const item of layout.items) {
        const node = item.node;
        const group = svgEl("g", { class: nodeClasses(node).join(" ") });
        const tip = svgEl("title");
        tip.textContent = describeNode(node);
        group.appendChild(tip);
        group.appendChild(
          svgEl("rect", { class: "box", x: item.x, y: item.y, width: item.w, height: item.h, rx: 6, ry: 6 }),
        );
        group.appendChild(
          svgEl("rect", { class: "accent", x: item.x + 3, y: item.y + 5, width: 4, height: item.h - 10, rx: 2 }),
        );
        const lineH = metrics(compact).lineH;
        const name = svgEl("text", { class: "name", x: item.x + 13, y: item.y + (compact ? 17.5 : 17) });
        item.lines.forEach((line, index) => {
          const span = svgEl("tspan", { x: item.x + 13, dy: index === 0 ? 0 : lineH });
          span.textContent = line;
          name.appendChild(span);
        });
        group.appendChild(name);
        const meta = compact
          ? svgEl("text", { class: "meta", x: item.x + item.w - 8, y: item.y + 17, "text-anchor": "end" })
          : svgEl("text", { class: "meta", x: item.x + 13, y: item.y + item.h - 8 });
        meta.textContent = compact && node.kind !== "device" ? "" : statusText(node);
        group.appendChild(meta);
        svg.appendChild(group);
      }
      return svg;
    }

    _drawList(forest, networks) {
      const wrap = htmlEl("div");
      wrap.setAttribute("role", "region");
      wrap.setAttribute("aria-label", "Thread mesh as a list");
      for (const group of forest.groups) {
        if (forest.groups.length > 1 || group.network) {
          wrap.appendChild(htmlEl("div", "list-network", networkTitle(group.network, networks)));
        }
        const top = htmlEl("ul", "list");
        const stack = group.roots
          .slice()
          .reverse()
          .map((node) => ({ node, into: top }));
        while (stack.length) {
          const { node, into } = stack.pop();
          const li = htmlEl("li", node.offline ? "offline" : "", describeNode(node));
          into.appendChild(li);
          if (node.children.length) {
            const sub = htmlEl("ul");
            li.appendChild(sub);
            for (let i = node.children.length - 1; i >= 0; i -= 1) {
              stack.push({ node: node.children[i], into: sub });
            }
          }
        }
        wrap.appendChild(top);
      }
      return wrap;
    }

    _drawLegend() {
      const legend = htmlEl("div", "legend");
      legend.setAttribute("aria-hidden", "true");
      const entries = [
        ["router", "Border router"],
        ["strong", `Strong (${STRONG_DBM} dBm or more)`],
        ["fair", `Fair (to ${FAIR_DBM} dBm)`],
        ["weak", "Weak"],
        ["unknown", "No signal data"],
        ["offline", "Offline"],
      ];
      for (const [cls, text] of entries) {
        const item = htmlEl("span");
        item.appendChild(htmlEl("span", `swatch ${cls}`));
        item.appendChild(document.createTextNode(text));
        legend.appendChild(item);
      }
      return legend;
    }
  }

  if (!customElements.get(CARD_TYPE)) {
    customElements.define(CARD_TYPE, UnifiMatterSyncTopologyCard);
  }
  window.customCards = window.customCards || [];
  if (!window.customCards.some((card) => card && card.type === CARD_TYPE)) {
    window.customCards.push({
      type: CARD_TYPE,
      name: "Thread mesh topology",
      description:
        "Draws the Thread mesh from UniFi Matter Sync: border routers, parent links, signal and offline devices.",
      preview: false,
      documentationURL:
        "https://github.com/somecatguy/ha-unifi-matter-sync/blob/main/docs/thread-topology.md",
    });
  }
}

if (
  typeof window !== "undefined" &&
  typeof customElements !== "undefined" &&
  typeof HTMLElement !== "undefined"
) {
  defineCard();
}
