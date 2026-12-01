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
 * layoutForest, wrapText, nodeLines, describeNode, summarise, t) have no
 * browser dependency and are tested with node (tests/js/topology_card.test.mjs).
 * Text for the user lives in STRINGS (en and sv), chosen from hass.language.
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
export const VIEW_KEY = "unifi-matter-sync-topology-view";
const ELLIPSIS = "...";
// C0 and C1 controls, zero width and bidirectional formatting characters.
const CONTROL_CHARS =
  /[\u0000-\u001f\u007f-\u009f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/g;

/*
 * All user facing text, one object per language. A missing key falls back to
 * English. Plural keys end in _one or _other (Intl.PluralRules categories).
 */
export const STRINGS = {
  en: {
    borderRouter: "Border router",
    parentNotKnown: "Parent not known",
    parentUnknown: "Parent unknown",
    parentUnknownDesc: "Parent unknown: devices whose parent is not known",
    noSignal: "no signal data",
    offline: "offline",
    signalDesc: "signal {dbm} dBm, {class}",
    strong: "strong",
    fair: "fair",
    weak: "weak",
    summary: "Thread mesh: {devices}, {networks}, {offline} offline",
    notDrawn: "{n} not drawn",
    device_one: "{n} device",
    device_other: "{n} devices",
    network_one: "{n} network",
    network_other: "{n} networks",
    threadNetwork: "Thread network",
    threadNetworkNamed: "Thread network {name}",
    threadNetworkChannel: "Thread network {name}, channel {channel}",
    hidden_one: "{n} more node is not drawn to keep the card small.",
    hidden_other: "{n} more nodes are not drawn to keep the card small.",
    showList: "Show list",
    showDiagram: "Show diagram",
    listLabel: "Thread mesh as a list",
    listHeading: "Devices as a list",
    diagramHint: "{summary}. The Show list button gives a text version.",
    legendLabel: "Legend",
    legendRouter: "Border router",
    legendStrong: "Strong ({dbm} dBm or more)",
    legendFair: "Fair ({from} to {to} dBm)",
    legendWeak: "Weak (below {dbm} dBm), marked !",
    legendUnknown: "No signal data",
    legendOffline: "Offline, muted box marked x",
    loading: "Loading...",
    entityNotFound:
      "Entity not found: {entity}. Pick the Thread network Channel sensor of UniFi Matter Sync in the card settings.",
    noTopology:
      "No Thread topology yet. It appears after the first Thread health poll. If the card should show another sensor, pick the Thread network Channel sensor of UniFi Matter Sync.",
    unavailable:
      "The Thread topology is unavailable right now. Turn on Thread health polling (Settings, Devices and services, UniFi Matter Sync, Configure, Thread health polling) and check that UniFi is reachable.",
    noDevices: "No Thread devices to draw yet.",
    detailHint: "Tap or focus a device for its details.",
    sampleNote: "Sample data. Pick your Thread network Channel sensor in the card settings.",
    sampleHub: "Hub",
    samplePlug: "Plug",
    sampleBulb: "Bulb",
    sampleSensor: "Sensor",
    editorEntity: "Thread network sensor",
    editorTitle: "Title",
    editorCompact: "Compact",
    editorNoSensor:
      "No Thread topology sensor found. Add UniFi Matter Sync and wait for the first Thread health poll.",
    pickerName: "Thread mesh topology",
    pickerDescription:
      "Draws the Thread mesh from UniFi Matter Sync: border routers, parent links, signal and offline devices.",
  },
  sv: {
    borderRouter: "Gr\u00e4nsrouter",
    parentNotKnown: "F\u00f6r\u00e4lder ok\u00e4nd",
    parentUnknown: "F\u00f6r\u00e4lder ok\u00e4nd",
    parentUnknownDesc: "F\u00f6r\u00e4lder ok\u00e4nd: enheter vars f\u00f6r\u00e4lder inte \u00e4r k\u00e4nd",
    noSignal: "ingen signaldata",
    offline: "fr\u00e5nkopplad",
    signalDesc: "signal {dbm} dBm, {class}",
    strong: "stark",
    fair: "hyfsad",
    weak: "svag",
    summary: "Thread-mesh: {devices}, {networks}, {offline} fr\u00e5nkopplade",
    notDrawn: "{n} ej ritade",
    device_one: "{n} enhet",
    device_other: "{n} enheter",
    network_one: "{n} n\u00e4tverk",
    network_other: "{n} n\u00e4tverk",
    threadNetwork: "Thread-n\u00e4tverk",
    threadNetworkNamed: "Thread-n\u00e4tverk {name}",
    threadNetworkChannel: "Thread-n\u00e4tverk {name}, kanal {channel}",
    hidden_one: "{n} nod till ritas inte f\u00f6r att h\u00e5lla kortet litet.",
    hidden_other: "{n} noder till ritas inte f\u00f6r att h\u00e5lla kortet litet.",
    showList: "Visa lista",
    showDiagram: "Visa diagram",
    listLabel: "Thread-mesh som lista",
    listHeading: "Enheter som lista",
    diagramHint: "{summary}. Knappen Visa lista ger en textversion.",
    legendLabel: "F\u00f6rklaring",
    legendRouter: "Gr\u00e4nsrouter",
    legendStrong: "Stark ({dbm} dBm eller b\u00e4ttre)",
    legendFair: "Hyfsad ({from} till {to} dBm)",
    legendWeak: "Svag (under {dbm} dBm), markerad !",
    legendUnknown: "Ingen signaldata",
    legendOffline: "Fr\u00e5nkopplad, d\u00e4mpad ruta markerad x",
    loading: "Laddar...",
    entityNotFound:
      "Entiteten hittades inte: {entity}. V\u00e4lj Kanal-sensorn f\u00f6r Thread-n\u00e4tverket fr\u00e5n UniFi Matter Sync i kortets inst\u00e4llningar.",
    noTopology:
      "Ingen Thread-topologi \u00e4n. Den visas efter f\u00f6rsta Thread-h\u00e4lsokontrollen. Ska kortet visa en annan sensor, v\u00e4lj Kanal-sensorn f\u00f6r Thread-n\u00e4tverket fr\u00e5n UniFi Matter Sync.",
    unavailable:
      "Thread-topologin \u00e4r inte tillg\u00e4nglig just nu. Sl\u00e5 p\u00e5 Thread health polling (Inst\u00e4llningar, Enheter och tj\u00e4nster, UniFi Matter Sync, Konfigurera) och kontrollera att UniFi \u00e4r n\u00e5bart.",
    noDevices: "Inga Thread-enheter att rita \u00e4n.",
    detailHint: "Tryck p\u00e5 eller fokusera en enhet f\u00f6r detaljer.",
    sampleNote: "Exempeldata. V\u00e4lj din Kanal-sensor f\u00f6r Thread-n\u00e4tverket i kortets inst\u00e4llningar.",
    sampleHub: "Nav",
    samplePlug: "Kontakt",
    sampleBulb: "Lampa",
    sampleSensor: "Sensor",
    editorEntity: "Thread-n\u00e4tverkssensor",
    editorTitle: "Rubrik",
    editorCompact: "Kompakt",
    editorNoSensor:
      "Ingen Thread-topologisensor hittades. L\u00e4gg till UniFi Matter Sync och v\u00e4nta p\u00e5 f\u00f6rsta Thread-h\u00e4lsokontrollen.",
    pickerName: "Thread-meshtopologi",
    pickerDescription:
      "Ritar Thread-meshen fr\u00e5n UniFi Matter Sync: gr\u00e4nsroutrar, f\u00f6r\u00e4ldral\u00e4nkar, signal och fr\u00e5nkopplade enheter.",
  },
};

/** Return the supported language for a hass object, "en" when unknown. */
export function languageOf(hass) {
  const raw = (hass && hass.locale && hass.locale.language) || (hass && hass.language) || "en";
  const base = String(raw).toLowerCase().split(/[-_]/)[0];
  return Object.prototype.hasOwnProperty.call(STRINGS, base) ? base : "en";
}

function fill(text, vars) {
  return text.replace(/\{(\w+)\}/g, (m, key) =>
    vars && Object.prototype.hasOwnProperty.call(vars, key) ? String(vars[key]) : m,
  );
}

/** Return the text for key in lang. With a count n, picks the plural form. */
export function t(lang, key, vars = {}, n = undefined) {
  const table = STRINGS[lang] || STRINGS.en;
  let name = key;
  if (typeof n === "number") {
    let category = "other";
    try {
      category = new Intl.PluralRules(lang).select(n);
    } catch (err) {
      category = n === 1 ? "one" : "other";
    }
    name = table[`${key}_${category}`] !== undefined ? `${key}_${category}` : `${key}_other`;
  }
  const text = table[name] !== undefined ? table[name] : STRINGS.en[name];
  return fill(text === undefined ? key : text, { ...vars, n });
}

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
export function layoutForest(forest, compact = false, lang = "en") {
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
      const lines = nodeLines(node, compact, lang);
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
export function statusText(node, lang = "en") {
  if (node.kind === "router") return t(lang, "borderRouter");
  if (node.kind === "unknown") return t(lang, "parentNotKnown");
  const parts = [];
  parts.push(node.signal === null ? t(lang, "noSignal") : `${node.signal} dBm`);
  if (node.offline) parts.push(t(lang, "offline"));
  return parts.join(", ");
}

/** Return the marker glyph of a node: x for offline, ! for weak, else "". */
export function nodeMarker(node) {
  if (node.kind !== "device") return "";
  if (node.offline) return "\u2715";
  if (signalClass(node.signal) === "weak") return "!";
  return "";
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
export function nodeLines(node, compact = false, lang = "en") {
  if (node.kind === "unknown") return [t(lang, "parentUnknown")];
  const width = compact ? MAX_COMPACT_LABEL_CHARS : MAX_LABEL_CHARS;
  const label = cleanText(node.label, 64) || UNNAMED;
  return wrapText(label, width, MAX_NAME_LINES, ordinalSuffix(node));
}

/** Return the full sentence a screen reader gets for one node. */
export function describeNode(node, lang = "en") {
  const name = (cleanText(node.label, 64) || UNNAMED) + ordinalSuffix(node);
  if (node.kind === "router") return `${t(lang, "borderRouter")} ${name}`;
  if (node.kind === "unknown") return t(lang, "parentUnknownDesc");
  const signal =
    node.signal === null
      ? t(lang, "noSignal")
      : t(lang, "signalDesc", { dbm: node.signal, class: t(lang, signalClass(node.signal)) });
  return `${name}, ${signal}${node.offline ? `, ${t(lang, "offline")}` : ""}`;
}

/** Return a one sentence summary of the forest. */
export function summarise(forest, lang = "en") {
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
  let text = t(lang, "summary", {
    devices: t(lang, "device", {}, devices),
    networks: t(lang, "network", {}, nets),
    offline,
  });
  if (forest.hidden > 0) text += `, ${t(lang, "notDrawn", { n: forest.hidden })}`;
  return text;
}

/** Return the network header text, with the channel when it is known. */
export function networkTitle(network, networks, lang = "en") {
  const name = cleanText(network, MAX_NETWORK_CHARS);
  if (!name) return t(lang, "threadNetwork");
  let channel = null;
  if (Array.isArray(networks)) {
    for (const net of networks) {
      if (net && typeof net === "object" && cleanText(net.name, MAX_NETWORK_CHARS) === name) {
        const value = parseSignal(net.channel);
        if (value !== null && value > 0) channel = value;
      }
    }
  }
  return channel === null
    ? t(lang, "threadNetworkNamed", { name })
    : t(lang, "threadNetworkChannel", { name, channel });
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
  if (config.demo !== undefined && typeof config.demo !== "boolean") {
    throw new Error("demo must be true or false");
  }
  const out = {
    entity,
    title: cleanText(config.title, MAX_TITLE_CHARS),
    compact: config.compact === true,
  };
  // demo shows sample data while the entity does not exist (card picker).
  if (config.demo === true) out.demo = true;
  return out;
}

/* Browser part: only defined where custom elements exist. */

export const EDITOR_TYPE = `${CARD_TYPE}-editor`;
const SVG_NS = "http://www.w3.org/2000/svg";

const STYLE = `
:host {
  display: block;
  --umst-strong: var(--success-color, #43a047);
  --umst-fair: var(--warning-color, #ffa600);
  --umst-weak: var(--error-color, #db4437);
  --umst-unknown: var(--disabled-text-color, #9e9e9e);
  --umst-offline: var(--secondary-text-color, #727272);
  --umst-router: var(--primary-color, #03a9f4);
}
.content { padding: 0 16px 16px; }
.content.no-header { padding-top: 16px; }
.toolbar { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; flex-wrap: wrap; }
.summary { color: var(--primary-text-color); font-size: 0.95em; }
button.toggle {
  font: inherit; font-size: 0.9em; cursor: pointer; border-radius: 6px;
  min-height: 32px; padding: 4px 12px; color: var(--primary-color, #03a9f4);
  background: transparent; border: 1px solid var(--divider-color, #bdbdbd);
}
button.toggle:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 2px; }
svg.mesh { display: block; width: 100%; height: auto; overflow: visible; }
.mesh text { font-family: inherit; }
.mesh .node { cursor: pointer; outline: none; }
.mesh .node:focus-visible .box { stroke-width: 3; }
.mesh .node:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 2px; }
.mesh .name { fill: var(--primary-text-color, #212121); font-size: 13px; font-weight: 500; }
.mesh .meta { fill: var(--primary-text-color, #212121); font-size: 12px; }
.mesh .marker { fill: var(--primary-text-color, #212121); font-size: 13px; font-weight: 700; }
.mesh .header { fill: var(--primary-text-color, #212121); font-size: 12px; font-weight: 600; }
.mesh .link { fill: none; stroke: var(--divider-color, #bdbdbd); stroke-width: 1.5; }
.mesh .box { fill: var(--card-background-color, #fff); stroke: var(--umst-unknown); stroke-width: 1.5; }
.mesh .accent { fill: var(--umst-unknown); }
.mesh .sig-strong .box { stroke: var(--umst-strong); }
.mesh .sig-strong .accent { fill: var(--umst-strong); }
.mesh .sig-fair .box { stroke: var(--umst-fair); }
.mesh .sig-fair .accent { fill: var(--umst-fair); }
.mesh .sig-weak .box { stroke: var(--umst-weak); stroke-width: 2.5; }
.mesh .sig-weak .accent { fill: var(--umst-weak); }
.mesh .kind-router .box { stroke: var(--umst-router); stroke-width: 2; }
.mesh .kind-router .accent { fill: var(--umst-router); }
.mesh .kind-unknown .box { stroke-dasharray: 3 3; fill: transparent; }
.mesh .kind-unknown .name { font-style: italic; }
.mesh .offline .box { stroke: var(--umst-offline); stroke-dasharray: 6 4; fill: var(--secondary-background-color, #e5e5e5); }
.mesh .offline .accent { fill: var(--umst-offline); }
.mesh .offline .meta { font-weight: 700; }
.detail { margin-top: 8px; min-height: 1.4em; color: var(--primary-text-color); font-size: 0.95em; }
.legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-top: 10px; font-size: 0.9em; color: var(--primary-text-color); }
.legend .swatch { display: inline-flex; align-items: center; justify-content: center; width: 14px; height: 14px; border-radius: 3px; margin-right: 5px; vertical-align: -2px; border: 2px solid transparent; box-sizing: border-box; font-size: 10px; font-weight: 700; line-height: 1; color: var(--primary-text-color); }
.swatch.strong { background: var(--umst-strong); }
.swatch.fair { background: var(--umst-fair); }
.swatch.weak { border: 2px solid var(--umst-weak); }
.swatch.unknown { background: var(--umst-unknown); }
.swatch.offline { border: 2px dashed var(--umst-offline); background: var(--secondary-background-color, #e5e5e5); }
.swatch.router { border: 2px solid var(--umst-router); }
.empty { color: var(--primary-text-color); padding: 8px 0; }
.note { color: var(--secondary-text-color); font-size: 0.9em; margin-top: 6px; }
.list-heading { font-weight: 600; margin: 4px 0; }
ul.list { margin: 0; padding-left: 18px; color: var(--primary-text-color); }
ul.list ul { padding-left: 18px; }
ul.list li { margin: 2px 0; }
ul.list li.offline { font-style: italic; }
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

/** Return the entity ids of sensors that carry a topology_nodes attribute. */
export function topologySensors(hass) {
  const states = hass && hass.states ? hass.states : {};
  return Object.keys(states).filter(
    (id) =>
      id.startsWith("sensor.") &&
      states[id] &&
      states[id].attributes &&
      Array.isArray(states[id].attributes.topology_nodes),
  );
}

/** Return sample topology_nodes for the card picker preview and the demo. */
export function sampleNodes(lang = "en") {
  const base = { offline: false, network: null, kind: "device" };
  return [
    { ...base, id: "s0", parent: null, label: t(lang, "sampleHub"), kind: "router" },
    { ...base, id: "s1", parent: "s0", label: t(lang, "samplePlug"), signal_dbm: -58 },
    { ...base, id: "s2", parent: "s1", label: t(lang, "sampleBulb"), signal_dbm: -72 },
    { ...base, id: "s3", parent: "s0", label: t(lang, "sampleSensor"), signal_dbm: -88 },
    { ...base, id: "s4", parent: "s0", label: t(lang, "sampleBulb"), signal_dbm: null, offline: true },
  ];
}

function readView() {
  try {
    return typeof localStorage !== "undefined" && localStorage.getItem(VIEW_KEY) === "list";
  } catch (err) {
    return false;
  }
}

function saveView(list) {
  try {
    if (typeof localStorage !== "undefined") localStorage.setItem(VIEW_KEY, list ? "list" : "diagram");
  } catch (err) {
    // Storage can be blocked; the view then lasts until the next reload.
  }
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
      this._listView = readView();
      this._nodeCount = 0;
      this._rendered = false;
      this._fit = [];
      this.attachShadow({ mode: "open" });
    }

    static getConfigElement() {
      return document.createElement(EDITOR_TYPE);
    }

    static getStubConfig(hass) {
      const found = topologySensors(hass);
      const states = hass && hass.states ? hass.states : {};
      if (found.length === 0) return { entity: DEFAULT_ENTITY, demo: true };
      // The legacy default only when it is the single topology sensor; with
      // several consoles pick the first one found instead.
      if (found.length > 1 || !states[DEFAULT_ENTITY]) return { entity: found[0] };
      return { entity: DEFAULT_ENTITY };
    }

    setConfig(config) {
      this._config = normaliseConfig(config);
      this._stateObj = this._currentState();
      this._render();
    }

    set hass(hass) {
      const languageChanged = languageOf(hass) !== languageOf(this._hass);
      this._hass = hass;
      if (!this._config) return;
      const stateObj = this._currentState();
      // Home Assistant replaces a state object when it changes, so an
      // identical object means there is nothing new to draw.
      if (this._rendered && stateObj === this._stateObj && !languageChanged) return;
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
      this._fit = [];
      this._rendered = Boolean(this._hass);
      const lang = languageOf(this._hass);
      if (!this._hass) {
        const loading = htmlEl("div", "empty", t(lang, "loading"));
        loading.setAttribute("role", "status");
        content.appendChild(loading);
        return;
      }
      let stateObj = this._stateObj;
      let sample = false;
      if (!stateObj && this._config.demo) {
        stateObj = { state: "", attributes: { topology_nodes: sampleNodes(lang) } };
        sample = true;
      }
      if (!stateObj) {
        content.appendChild(
          htmlEl("div", "empty", t(lang, "entityNotFound", { entity: cleanText(this._config.entity, 80) })),
        );
        return;
      }
      const attrs = stateObj.attributes || {};
      if (!Array.isArray(attrs.topology_nodes)) {
        const key = stateObj.state === "unavailable" ? "unavailable" : "noTopology";
        content.appendChild(htmlEl("div", "empty", t(lang, key)));
        return;
      }
      const forest = buildForest(parseNodes(attrs.topology_nodes));
      if (forest.shown === 0) {
        content.appendChild(htmlEl("div", "empty", t(lang, "noDevices")));
        return;
      }
      this._nodeCount = forest.shown;
      const summary = summarise(forest, lang);
      const toolbar = htmlEl("div", "toolbar");
      toolbar.appendChild(htmlEl("div", "summary", summary));
      // One constant meaning per label: the button names the view it switches
      // to, so it carries no aria-pressed state.
      const toggle = htmlEl("button", "toggle", t(lang, this._listView ? "showDiagram" : "showList"));
      toggle.type = "button";
      toggle.addEventListener("click", () => {
        this._listView = !this._listView;
        saveView(this._listView);
        this._render();
        const again = this.shadowRoot.querySelector("button.toggle");
        if (again) again.focus();
      });
      toolbar.appendChild(toggle);
      content.appendChild(toolbar);
      const detail = htmlEl("div", "detail", t(lang, "detailHint"));
      detail.setAttribute("aria-live", "polite");
      const svg = this._drawSvg(forest, attrs.networks, summary, lang, detail);
      const list = this._drawList(forest, attrs.networks, lang);
      if (this._listView) {
        svg.setAttribute("aria-hidden", "true");
        svg.style.display = "none";
        detail.style.display = "none";
      } else {
        list.className = "sr-only";
      }
      content.appendChild(svg);
      content.appendChild(detail);
      content.appendChild(list);
      this._fitNames();
      content.appendChild(this._drawLegend(lang));
      const hiddenUpstream =
        typeof attrs.topology_nodes_hidden === "number" && attrs.topology_nodes_hidden > 0
          ? Math.round(attrs.topology_nodes_hidden)
          : 0;
      const hidden = forest.hidden + hiddenUpstream;
      if (hidden > 0) {
        content.appendChild(htmlEl("div", "note", t(lang, "hidden", {}, hidden)));
      }
      if (sample) content.appendChild(htmlEl("div", "note", t(lang, "sampleNote")));
    }

    /** Squeeze names that are wider than their box, using the real glyph widths. */
    _fitNames() {
      for (const { el, max } of this._fit) {
        try {
          if (typeof el.getComputedTextLength !== "function") continue;
          if (el.getComputedTextLength() > max) {
            el.setAttribute("textLength", max);
            el.setAttribute("lengthAdjust", "spacingAndGlyphs");
          }
        } catch (err) {
          // Not laid out yet; the character based wrapping still applies.
        }
      }
    }

    _drawSvg(forest, networks, summary, lang, detail) {
      const compact = this._config.compact;
      const layout = layoutForest(forest, compact, lang);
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
      title.textContent = t(lang, "diagramHint", { summary });
      svg.appendChild(title);
      for (const header of layout.headers) {
        const text = svgEl("text", { class: "header", x: header.x, y: header.y });
        text.textContent = networkTitle(header.network, networks, lang);
        svg.appendChild(text);
      }
      const linkLayer = svgEl("g", { class: "links" });
      for (const link of layout.links) {
        linkLayer.appendChild(svgEl("path", { class: "link", d: link.d }));
      }
      svg.appendChild(linkLayer);
      const lineH = metrics(compact).lineH;
      for (const item of layout.items) {
        const node = item.node;
        const description = describeNode(node, lang);
        const group = svgEl("g", {
          class: nodeClasses(node).join(" "),
          tabindex: "0",
          role: "img",
          "aria-label": description,
        });
        // Tooltip on hover; the same sentence is shown for tap and keyboard.
        const tip = svgEl("title");
        tip.textContent = description;
        group.appendChild(tip);
        const show = () => {
          detail.textContent = description;
        };
        group.addEventListener("click", show);
        group.addEventListener("focus", show);
        group.addEventListener("keydown", (event) => {
          if (event && (event.key === "Enter" || event.key === " ")) {
            if (typeof event.preventDefault === "function") event.preventDefault();
            show();
          }
        });
        group.appendChild(
          svgEl("rect", { class: "box", x: item.x, y: item.y, width: item.w, height: item.h, rx: 6, ry: 6 }),
        );
        group.appendChild(
          svgEl("rect", { class: "accent", x: item.x + 3, y: item.y + 5, width: 4, height: item.h - 10, rx: 2 }),
        );
        const name = svgEl("text", { class: "name", x: item.x + 13, y: item.y + (compact ? 17.5 : 17) });
        const marker = nodeMarker(node);
        const room = compact && node.kind === "device" ? 82 : 21;
        item.lines.forEach((line, index) => {
          const span = svgEl("tspan", { x: item.x + 13, dy: index === 0 ? 0 : lineH });
          span.textContent = line;
          name.appendChild(span);
          this._fit.push({ el: span, max: item.w - room });
        });
        group.appendChild(name);
        const meta = compact
          ? svgEl("text", { class: "meta", x: item.x + item.w - (marker ? 24 : 8), y: item.y + 17, "text-anchor": "end" })
          : svgEl("text", { class: "meta", x: item.x + 13, y: item.y + item.h - 8 });
        meta.textContent = compact && node.kind !== "device" ? "" : statusText(node, lang);
        group.appendChild(meta);
        if (marker) {
          const mark = compact
            ? svgEl("text", { class: "marker", x: item.x + item.w - 8, y: item.y + 17, "text-anchor": "end" })
            : svgEl("text", { class: "marker", x: item.x + item.w - 10, y: item.y + item.h - 8, "text-anchor": "end" });
          mark.setAttribute("aria-hidden", "true");
          mark.textContent = marker;
          group.appendChild(mark);
        }
        svg.appendChild(group);
      }
      return svg;
    }

    _drawList(forest, networks, lang) {
      const wrap = htmlEl("div");
      wrap.setAttribute("role", "region");
      wrap.setAttribute("aria-label", t(lang, "listLabel"));
      wrap.appendChild(htmlEl("div", "list-heading", t(lang, "listHeading")));
      for (const group of forest.groups) {
        if (forest.groups.length > 1 || group.network) {
          wrap.appendChild(htmlEl("div", "list-network", networkTitle(group.network, networks, lang)));
        }
        const top = htmlEl("ul", "list");
        const stack = group.roots
          .slice()
          .reverse()
          .map((node) => ({ node, into: top }));
        while (stack.length) {
          const { node, into } = stack.pop();
          const li = htmlEl("li", node.offline ? "offline" : "", describeNode(node, lang));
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

    _drawLegend(lang) {
      // The legend is real text for screen readers; only the swatches are
      // decoration. Weak and offline carry a glyph, so colour is never the
      // only signal.
      const legend = htmlEl("div", "legend");
      legend.setAttribute("role", "group");
      legend.setAttribute("aria-label", t(lang, "legendLabel"));
      const entries = [
        ["router", "", t(lang, "legendRouter")],
        ["strong", "", t(lang, "legendStrong", { dbm: STRONG_DBM })],
        ["fair", "", t(lang, "legendFair", { from: STRONG_DBM - 1, to: FAIR_DBM })],
        ["weak", "!", t(lang, "legendWeak", { dbm: FAIR_DBM })],
        ["unknown", "", t(lang, "legendUnknown")],
        ["offline", "\u2715", t(lang, "legendOffline")],
      ];
      for (const [cls, glyph, text] of entries) {
        const item = htmlEl("span");
        const swatch = htmlEl("span", `swatch ${cls}`, glyph);
        swatch.setAttribute("aria-hidden", "true");
        item.appendChild(swatch);
        item.appendChild(document.createTextNode(text));
        legend.appendChild(item);
      }
      return legend;
    }
  }

  class UnifiMatterSyncTopologyCardEditor extends HTMLElement {
    constructor() {
      super();
      this._config = {};
      this._hass = null;
      this._form = null;
      this._note = null;
      this._include = null;
    }

    setConfig(config) {
      this._config = config && typeof config === "object" ? { ...config } : {};
      this._update();
    }

    set hass(hass) {
      this._hass = hass;
      this._update();
    }

    _schema(include) {
      const entity = include.length
        ? { domain: "sensor", include_entities: include }
        : { domain: "sensor" };
      return [
        { name: "entity", required: true, selector: { entity } },
        { name: "title", selector: { text: {} } },
        { name: "compact", selector: { boolean: {} } },
      ];
    }

    _update() {
      if (!this._hass) return;
      const lang = languageOf(this._hass);
      if (!this._form) {
        this._form = document.createElement("ha-form");
        this._form.addEventListener("value-changed", (event) => this._changed(event));
        this.appendChild(this._form);
        this._note = htmlEl("div");
        this.appendChild(this._note);
      }
      const found = topologySensors(this._hass);
      const current = this._config.entity;
      const include = found.slice();
      if (found.length && typeof current === "string" && !include.includes(current)) include.push(current);
      const key = include.join(",");
      if (key !== this._include) {
        this._include = key;
        this._form.schema = this._schema(include);
      }
      this._form.hass = this._hass;
      this._form.data = {
        entity: this._config.entity === undefined ? DEFAULT_ENTITY : this._config.entity,
        title: this._config.title || "",
        compact: this._config.compact === true,
      };
      this._form.computeLabel = (item) => {
        const keyName = { entity: "editorEntity", title: "editorTitle", compact: "editorCompact" }[item.name];
        return keyName ? t(lang, keyName) : item.name;
      };
      this._note.textContent = found.length ? "" : t(lang, "editorNoSensor");
    }

    _changed(event) {
      if (event && typeof event.stopPropagation === "function") event.stopPropagation();
      const value = event && event.detail && event.detail.value;
      if (!value || typeof value !== "object") return;
      const config = { ...this._config, ...value };
      if (!config.title) delete config.title;
      if (config.compact !== true) delete config.compact;
      this._config = config;
      this.dispatchEvent(
        new CustomEvent("config-changed", { detail: { config }, bubbles: true, composed: true }),
      );
    }
  }

  if (!customElements.get(EDITOR_TYPE)) {
    customElements.define(EDITOR_TYPE, UnifiMatterSyncTopologyCardEditor);
  }
  if (!customElements.get(CARD_TYPE)) {
    customElements.define(CARD_TYPE, UnifiMatterSyncTopologyCard);
  }
  window.customCards = window.customCards || [];
  if (!window.customCards.some((card) => card && card.type === CARD_TYPE)) {
    window.customCards.push({
      type: CARD_TYPE,
      name: STRINGS.en.pickerName,
      description: STRINGS.en.pickerDescription,
      preview: true,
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
