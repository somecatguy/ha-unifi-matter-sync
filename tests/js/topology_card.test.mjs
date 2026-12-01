// Node tests for the topology card (custom_components/.../www/topology-card.js).
//
// Run: node tests/js/topology_card.test.mjs [nodes.json]
// tests/test_topology_card.py runs this with a nodes.json produced by the
// Python builder, so the card is checked against the real attribute shape.
//
// The browser part is exercised with a tiny fake DOM below. Setting
// innerHTML, outerHTML or calling insertAdjacentHTML on it throws, so any
// use of HTML parsing fails the tests.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const CARD = join(HERE, "..", "..", "custom_components", "unifi_matter_sync", "www", "topology-card.js");
const CONTRACT = process.argv[2];

// Fake DOM, just enough for the card.
class FakeNode {
  constructor(tag, ns) {
    this.tagName = tag;
    this.namespaceURI = ns || null;
    this.childNodes = [];
    this.attributes = {};
    this.style = {};
    this.listeners = {};
    this._text = "";
    this.className = "";
    this.parentNode = null;
  }
  set innerHTML(_v) { throw new Error("innerHTML used"); }
  set outerHTML(_v) { throw new Error("outerHTML used"); }
  insertAdjacentHTML() { throw new Error("insertAdjacentHTML used"); }
  get firstChild() { return this.childNodes[0] || null; }
  appendChild(child) { child.parentNode = this; this.childNodes.push(child); return child; }
  removeChild(child) { this.childNodes = this.childNodes.filter((c) => c !== child); return child; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  focus() { globalThis.__focused = this; }
  set textContent(v) { this.childNodes = []; this._text = String(v); }
  get textContent() { return this._text + this.childNodes.map((c) => c.textContent).join(""); }
  querySelector(sel) {
    const [tag, cls] = sel.split(".");
    for (const n of walk(this)) {
      if (n.tagName === tag && (!cls || String(n.className).split(" ").includes(cls))) return n;
    }
    return null;
  }
}
function* walk(node) {
  for (const c of node.childNodes) { yield c; yield* walk(c); }
}
const registry = new Map();
globalThis.window = globalThis;
globalThis.HTMLElement = class extends FakeNode {
  constructor() { super("custom"); }
  attachShadow() { this.shadowRoot = new FakeNode("#shadow"); return this.shadowRoot; }
};
globalThis.customElements = {
  get: (n) => registry.get(n),
  define: (n, c) => { if (registry.has(n)) throw new Error("defined twice"); registry.set(n, c); },
};
globalThis.document = {
  createElement: (t) => new FakeNode(t),
  createElementNS: (ns, t) => new FakeNode(t, ns),
  createTextNode: (t) => { const n = new FakeNode("#text"); n.textContent = t; return n; },
};
// Any network use fails the tests.
globalThis.fetch = () => { throw new Error("fetch used"); };
globalThis.XMLHttpRequest = class { constructor() { throw new Error("XMLHttpRequest used"); } };

const src = readFileSync(CARD, "utf8");
const card = await import(`data:text/javascript;base64,${Buffer.from(src).toString("base64")}`);

function n(id, parent, extra = {}) {
  return { id, label: `Node ${id}`, parent, signal_dbm: null, offline: false, network: "Net", kind: "device", ...extra };
}
const SAMPLE = [
  n("n0", null, { label: "Hub", kind: "router" }),
  n("n1", null, { label: "Parent unknown Net", kind: "unknown" }),
  n("n2", "n0", { label: "Plug", signal_dbm: -60 }),
  n("n3", "n1", { label: "Sensor", signal_dbm: -90, offline: true }),
  n("n4", "n2", { label: "Bulb", signal_dbm: -70 }),
];

function ids(forest) {
  const out = [];
  const stack = forest.groups.flatMap((g) => g.roots).reverse();
  while (stack.length) {
    const node = stack.pop();
    out.push(node.id);
    stack.push(...node.children.slice().reverse());
  }
  return out;
}

test("signal classes follow the thresholds", () => {
  assert.equal(card.signalClass(-40), "strong");
  assert.equal(card.signalClass(-65), "strong");
  assert.equal(card.signalClass(-66), "fair");
  assert.equal(card.signalClass(-80), "fair");
  assert.equal(card.signalClass(-81), "weak");
  assert.equal(card.signalClass(null), "unknown");
  assert.equal(card.signalClass(Number.NaN), "unknown");
  assert.equal(card.signalClass("-50"), "unknown");
});

test("cleanText strips controls and truncates untrusted text", () => {
  assert.equal(card.cleanText("  a\u0000b\nc\u202ed  "), "a b c d");
  assert.equal(card.cleanText({ toString: () => "x" }), "");
  assert.equal(card.cleanText(null), "");
  const long = card.cleanText("x".repeat(5000), 10);
  assert.equal(long, "xxxxxxx...");
  assert.equal(Array.from(card.cleanText("\u{1F600}".repeat(40), 10)).length, 10);
});

test("parseNodes validates every field and drops junk", () => {
  const nodes = card.parseNodes([
    null, 5, "x", [], { label: "no id" },
    { id: "a", label: "<img src=x onerror=alert(1)>", parent: 7, signal_dbm: "-50", offline: "yes", kind: "evil", network: { x: 1 } },
    { id: "a", label: "duplicate" },
    { id: "b", parent: "a", signal_dbm: -61.6, offline: true, kind: "router", network: "N" },
    { id: "c", signal_dbm: 9999 },
  ]);
  assert.deepEqual(nodes.map((x) => x.id), ["a", "b", "c"]);
  assert.deepEqual(nodes[0], {
    id: "a", parent: null, label: "<img src=x onerror=alert(1)>", signal: null,
    offline: false, network: null, kind: "device",
  });
  assert.equal(nodes[1].signal, -62);
  assert.equal(nodes[1].offline, true);
  assert.equal(nodes[2].signal, null);
  assert.equal(nodes[2].label, "unnamed");
  assert.deepEqual(card.parseNodes("nope"), []);
  assert.equal(card.parseNodes(Array.from({ length: 5000 }, (_, i) => ({ id: `x${i}` }))).length, card.MAX_INPUT_NODES);
});

test("buildForest builds trees in order with Parent unknown last", () => {
  const forest = card.buildForest(card.parseNodes(SAMPLE));
  assert.equal(forest.groups.length, 1);
  assert.equal(forest.groups[0].network, "Net");
  assert.deepEqual(ids(forest), ["n0", "n2", "n4", "n1", "n3"]);
  assert.deepEqual([forest.total, forest.shown, forest.hidden], [5, 5, 0]);
});

test("one tree group per Thread network", () => {
  const forest = card.buildForest(card.parseNodes([
    n("a", null, { kind: "router", network: "A" }),
    n("b", null, { kind: "router", network: "B" }),
    n("a1", "a", { network: "A" }),
    n("b1", "b", { network: "B" }),
  ]));
  assert.deepEqual(forest.groups.map((g) => g.network), ["A", "B"]);
  assert.deepEqual(forest.groups.map((g) => g.roots.map((r) => r.children.length)), [[1], [1]]);
});

test("orphans, dangling parents, self links and loops go to Parent unknown", () => {
  const forest = card.buildForest(card.parseNodes([
    n("r", null, { kind: "router" }),
    n("orphan", null),
    n("dangling", "ghost"),
    n("self", "self"),
    n("x", "y"),
    n("y", "z"),
    n("z", "x"),
    n("other", null, { network: "Other" }),
  ]));
  const all = ids(forest);
  assert.equal(all.length, 10); // 8 nodes plus 2 synthetic unknown groups
  assert.equal(new Set(all).size, 10);
  const net = forest.groups.find((g) => g.network === "Net");
  const unknown = net.roots.find((r) => r.kind === "unknown");
  assert.equal(net.roots[0].id, "r");
  assert.equal(net.roots.at(-1), unknown);
  assert.deepEqual(unknown.children.map((c) => c.id), ["orphan", "dangling", "self", "x"]);
  assert.deepEqual(unknown.children[3].children.map((c) => c.id), ["z"]);
  assert.equal(forest.groups.find((g) => g.network === "Other").roots[0].kind, "unknown");
});

test("the integration's Parent unknown node is reused, not duplicated", () => {
  const forest = card.buildForest(card.parseNodes([...SAMPLE, n("n5", null, { label: "Lost" })]));
  const unknowns = forest.groups[0].roots.filter((r) => r.kind === "unknown");
  assert.equal(unknowns.length, 1);
  assert.equal(unknowns[0].id, "n1");
  assert.deepEqual(unknowns[0].children.map((c) => c.id), ["n3", "n5"]);
});

test("the render cap keeps parents and counts hidden nodes", () => {
  const many = [n("r", null, { kind: "router" })];
  for (let i = 0; i < 500; i += 1) many.push(n(`d${i}`, i < 10 ? "r" : `d${i % 10}`));
  const forest = card.buildForest(card.parseNodes(many), 50);
  assert.equal(forest.shown, 50);
  assert.equal(forest.hidden, 451);
  assert.equal(ids(forest).length, 50);
  assert.equal(card.buildForest(card.parseNodes(many)).shown, card.MAX_RENDER_NODES);
});

test("a long chain lays out without recursion limits", () => {
  const chain = [n("r", null, { kind: "router" })];
  for (let i = 0; i < 900; i += 1) chain.push(n(`c${i}`, i === 0 ? "r" : `c${i - 1}`));
  const forest = card.buildForest(card.parseNodes(chain), 1000);
  const layout = card.layoutForest(forest);
  assert.equal(layout.items.length, 901);
});

test("layout places children below and indented, with elbow links", () => {
  const forest = card.buildForest(card.parseNodes(SAMPLE));
  const m = card.metrics(false);
  const layout = card.layoutForest(forest, false);
  assert.equal(layout.items.length, 5);
  assert.equal(layout.links.length, 3);
  assert.equal(layout.headers.length, 1);
  const byId = Object.fromEntries(layout.items.map((i) => [i.node.id, i]));
  assert.equal(byId.n0.x, m.pad);
  assert.equal(byId.n2.x, m.pad + m.indent);
  assert.equal(byId.n4.x, m.pad + 2 * m.indent);
  assert.ok(byId.n2.y > byId.n0.y && byId.n4.y > byId.n2.y && byId.n1.y > byId.n4.y);
  for (const item of layout.items) {
    assert.ok(item.x + item.w <= layout.width);
    assert.ok(item.y + item.h <= layout.height);
  }
  for (const link of layout.links) assert.match(link.d, /^M[\d.]+ [\d.]+V[\d.]+Q[\d. ]+H[\d.]+$/);
  // Readable at phone width: a three level tree fits 360 px unscaled.
  assert.ok(layout.width <= 330, `width ${layout.width}`);
  const compact = card.layoutForest(forest, true);
  assert.ok(compact.height < layout.height);
  assert.deepEqual(card.layoutForest({ groups: [] }).items, []);
});

test("node classes and texts", () => {
  const [hub, unknown, plug, sensor] = card.parseNodes(SAMPLE);
  assert.deepEqual(card.nodeClasses(hub), ["node", "kind-router"]);
  assert.deepEqual(card.nodeClasses(plug), ["node", "kind-device", "sig-strong"]);
  assert.deepEqual(card.nodeClasses(sensor), ["node", "kind-device", "sig-weak", "offline"]);
  assert.equal(card.statusText(plug), "-60 dBm");
  assert.equal(card.statusText(sensor), "-90 dBm, offline");
  assert.equal(card.statusText(hub), "Border router");
  assert.deepEqual(card.nodeLines(unknown), ["Parent unknown"]);
  assert.equal(card.describeNode(sensor), "Sensor, signal -90 dBm, weak, offline");
  const forest = card.buildForest(card.parseNodes(SAMPLE));
  assert.equal(card.summarise(forest), "Thread mesh: 3 devices, 1 network, 1 offline");
  assert.equal(card.networkTitle("Net", [{ name: "Net", channel: 15 }]), "Thread network Net, channel 15");
  assert.equal(card.networkTitle(null, null), "Thread network");
});

test("config validation", () => {
  assert.deepEqual(card.normaliseConfig({}), { entity: card.DEFAULT_ENTITY, title: "", compact: false });
  assert.deepEqual(
    card.normaliseConfig({ entity: "sensor.my_thread", title: "Mesh", compact: true }),
    { entity: "sensor.my_thread", title: "Mesh", compact: true },
  );
  for (const bad of [null, [], "x", { entity: "light.x" }, { entity: "sensor.X Y" }, { title: 5 }, { compact: "yes" }]) {
    assert.throws(() => card.normaliseConfig(bad));
  }
});

test("wrapText wraps at spaces over at most two lines", () => {
  assert.deepEqual(card.wrapText("Plug", 26), ["Plug"]);
  assert.deepEqual(card.wrapText("KAJPLATS E27 WS G60 clear 806lm", 26), ["KAJPLATS E27 WS G60 clear", "806lm"]);
  // Long words are split to the width, nothing is lost.
  assert.deepEqual(card.wrapText("a".repeat(30), 26), ["a".repeat(26), "aaaa"]);
  assert.deepEqual(card.wrapText("", 26), [""]);
});

test("wrapText never exceeds two lines and truncates only beyond that", () => {
  const text = "word ".repeat(40).trim();
  const lines = card.wrapText(text, 20);
  assert.equal(lines.length, card.MAX_NAME_LINES);
  assert.ok(lines.every((l) => Array.from(l).length <= 20), lines.join("|"));
  assert.ok(lines[1].endsWith("..."));
  assert.ok(!lines[0].endsWith("..."));
  // Exactly two full lines is not truncated.
  const exact = card.wrapText(`${"x".repeat(26)} ${"y".repeat(26)}`, 26);
  assert.deepEqual(exact, ["x".repeat(26), "y".repeat(26)]);
  const hostile = card.wrapText("\u{1F600}".repeat(500), 10);
  assert.equal(hostile.length, 2);
  assert.ok(hostile.every((l) => Array.from(l).length <= 10));
});

test("wrapText keeps the ordinal tail whole", () => {
  assert.deepEqual(card.wrapText("Bulb", 26, 2, " #2"), ["Bulb #2"]);
  assert.deepEqual(card.wrapText("KAJPLATS E27 WS G60 clear", 26, 2, " #12"), ["KAJPLATS E27 WS G60 clear", "#12"]);
  const cut = card.wrapText("word ".repeat(40).trim(), 20, 2, " #3");
  assert.equal(cut.length, 2);
  assert.ok(cut[1].endsWith("... #3"));
  assert.ok(cut.every((l) => Array.from(l).length <= 20));
});

test("same labels in one network get stable ordinals", () => {
  const bulbs = [
    n("a", null, { kind: "router", label: "Hub" }),
    n("b", "a", { label: "KAJPLATS E27 WS G60 clear 806lm" }),
    n("c", "a", { label: "Lamp" }),
    n("d", "a", { label: "KAJPLATS E27 WS G60 clear 806lm" }),
    n("e", "a", { label: "KAJPLATS E27 WS G60 clear 806lm", network: "Other" }),
    n("f", "b", { label: "KAJPLATS E27 WS G60 clear 806lm" }),
  ];
  const forest = card.buildForest(card.parseNodes(bulbs));
  const flat = new Map();
  const stack = forest.groups.flatMap((g) => g.roots);
  while (stack.length) {
    const node = stack.pop();
    flat.set(node.id, node);
    stack.push(...node.children);
  }
  assert.deepEqual(["b", "d", "f"].map((i) => flat.get(i).ordinal), [1, 2, 3]);
  assert.equal(flat.get("c").ordinal, 0);
  assert.equal(flat.get("e").ordinal, 0); // other network, not a duplicate
  assert.equal(flat.get("a").ordinal, 0);
  assert.equal(card.describeNode(flat.get("d")), "KAJPLATS E27 WS G60 clear 806lm #2, no signal data");
  const lines = card.nodeLines(flat.get("d"));
  assert.equal(lines.length, 2);
  assert.ok(lines[1].endsWith("#2"));
  // Parent unknown entries are never numbered.
  const twoUnknown = card.labelOrdinals(card.parseNodes([
    n("u1", null, { kind: "unknown", label: "Parent unknown" }),
    n("u2", null, { kind: "unknown", label: "Parent unknown" }),
  ]));
  assert.equal(twoUnknown.size, 0);
});

test("layout grows the box for a wrapped name and stays inside 360 px", () => {
  const long = "KAJPLATS E27 WS G60 clear 806lm";
  const forest = card.buildForest(card.parseNodes([
    n("r", null, { kind: "router", label: "Hub" }),
    n("a", "r", { label: long, signal_dbm: -60 }),
    n("b", "a", { label: long, signal_dbm: -70 }),
    n("c", "b", { label: "Lamp" }),
  ]));
  for (const compact of [false, true]) {
    const m = card.metrics(compact);
    const layout = card.layoutForest(forest, compact);
    const byId = Object.fromEntries(layout.items.map((i) => [i.node.id, i]));
    assert.equal(byId.r.h, m.boxH);
    assert.equal(byId.a.lines.length, 2);
    assert.equal(byId.a.h, m.boxH + m.lineH);
    assert.equal(byId.c.h, m.boxH);
    // Rows never overlap and stay inside the drawing.
    const sorted = layout.items.slice().sort((p, q) => p.y - q.y);
    for (let i = 1; i < sorted.length; i += 1) {
      assert.ok(sorted[i].y >= sorted[i - 1].y + sorted[i - 1].h + m.gap);
    }
    for (const item of layout.items) assert.ok(item.y + item.h <= layout.height);
    assert.ok(layout.width <= 330, `width ${layout.width}`);
  }
});

// Browser part with the fake DOM.

function makeCard(config, states) {
  const Cls = customElements.get(card.CARD_TYPE);
  const el = new Cls();
  el.setConfig(config);
  el.hass = { states };
  return el;
}

function texts(el) {
  return [...walk(el.shadowRoot)].map((x) => x._text).filter(Boolean);
}

test("the card is registered once with the card picker", () => {
  assert.ok(customElements.get(card.CARD_TYPE));
  assert.equal(window.customCards.filter((c) => c.type === card.CARD_TYPE).length, 1);
  const Cls = customElements.get(card.CARD_TYPE);
  // No topology sensor yet: the picker shows sample data.
  assert.deepEqual(Cls.getStubConfig({ states: {} }), { entity: card.DEFAULT_ENTITY, demo: true });
  assert.deepEqual(
    Cls.getStubConfig({ states: { "sensor.other": { attributes: { topology_nodes: [] } } } }),
    { entity: "sensor.other" },
  );
  const topo = { attributes: { topology_nodes: [] } };
  // Only the default: keep it. Several topology sensors: the first found.
  assert.deepEqual(
    Cls.getStubConfig({ states: { [card.DEFAULT_ENTITY]: topo } }),
    { entity: card.DEFAULT_ENTITY },
  );
  assert.deepEqual(
    Cls.getStubConfig({
      states: { "sensor.second": topo, [card.DEFAULT_ENTITY]: topo },
    }),
    { entity: "sensor.second" },
  );
});

test("the card draws an SVG with text nodes only", () => {
  const hostile = "<script>alert(1)</script>";
  const el = makeCard({ title: "Mesh" }, {
    [card.DEFAULT_ENTITY]: {
      state: "15",
      attributes: {
        networks: [{ name: "Net", channel: 15 }],
        topology_nodes: [...SAMPLE, n("n9", "n0", { label: hostile })],
        topology_nodes_hidden: 2,
      },
    },
  });
  const svg = el.shadowRoot.querySelector("svg");
  assert.ok(svg);
  assert.equal(svg.namespaceURI, "http://www.w3.org/2000/svg");
  assert.equal(svg.getAttribute("role"), "img");
  const title = svg.childNodes[0];
  assert.equal(title.tagName, "title");
  assert.equal(svg.getAttribute("aria-labelledby"), title.getAttribute("id"));
  const all = texts(el);
  assert.ok(all.includes("Thread network Net, channel 15"));
  assert.ok(all.includes("Plug"));
  assert.ok(all.includes("-60 dBm"));
  // Hostile text stays text, shortened, never an element.
  assert.ok(all.includes(card.cleanText(hostile)));
  assert.ok(![...walk(el.shadowRoot)].some((x) => x.tagName === "script"));
  assert.ok(all.some((t) => t.includes("2 more nodes are not drawn")));
  // A screen reader list mirrors the drawing.
  const list = el.shadowRoot.querySelector("ul.list");
  assert.ok(list);
  assert.ok(list.textContent.includes("Sensor, signal -90 dBm, weak, offline"));
  // The toggle switches to a visible list.
  const toggle = el.shadowRoot.querySelector("button.toggle");
  // The label names the view it switches to; no aria-pressed on top of it.
  assert.equal(toggle.getAttribute("aria-pressed"), null);
  assert.equal(toggle.textContent, "Show list");
  toggle.listeners.click();
  assert.equal(el.shadowRoot.querySelector("svg").getAttribute("aria-hidden"), "true");
  assert.equal(el.shadowRoot.querySelector("button.toggle").getAttribute("aria-pressed"), null);
  assert.equal(el.shadowRoot.querySelector("button.toggle").textContent, "Show diagram");
  assert.equal(el.getCardSize() >= 2, true);
});

test("each node gets a tooltip with the full name and signal, wrapped in tspans", () => {
  const full = "KAJPLATS E27 WS G60 clear 806lm";
  const el = makeCard({}, {
    [card.DEFAULT_ENTITY]: {
      state: "15",
      attributes: {
        topology_nodes: [
          n("r", null, { kind: "router", label: "Hub" }),
          n("a", "r", { label: full, signal_dbm: -60 }),
          n("b", "r", { label: full, signal_dbm: -85, offline: true }),
        ],
      },
    },
  });
  const groups = [...walk(el.shadowRoot)].filter((x) => x.tagName === "g" && String(x.attributes.class).startsWith("node"));
  assert.equal(groups.length, 3);
  const tips = groups.map((g) => g.childNodes[0]);
  assert.ok(tips.every((t) => t.tagName === "title"));
  assert.deepEqual(tips.map((t) => t.textContent), [
    "Border router Hub",
    `${full} #1, signal -60 dBm, strong`,
    `${full} #2, signal -85 dBm, weak, offline`,
  ]);
  const name = groups[1].childNodes.find((c) => c.attributes.class === "name");
  const spans = name.childNodes.filter((c) => c.tagName === "tspan");
  assert.equal(spans.length, 2);
  assert.equal(spans[1].getAttribute("dy"), String(card.metrics(false).lineH));
  assert.ok(spans[1].textContent.endsWith("#1"));
  // The status line sits at the bottom of the taller box.
  const box = groups[1].childNodes.find((c) => c.attributes.class === "box");
  const meta = groups[1].childNodes.find((c) => c.attributes.class === "meta");
  assert.equal(Number(meta.getAttribute("y")), Number(box.getAttribute("y")) + Number(box.getAttribute("height")) - 8);
});

test("no HTML parsing or network call is made while drawing wrapped names", () => {
  // The fake DOM throws on innerHTML, outerHTML, insertAdjacentHTML, fetch
  // and XMLHttpRequest; rendering hostile long names must not trip them.
  const hostile = "<img src=x onerror=alert(1)> ".repeat(8);
  const el = makeCard({}, {
    [card.DEFAULT_ENTITY]: {
      state: "15",
      attributes: { topology_nodes: [n("a", null, { label: hostile }), n("b", null, { label: hostile })] },
    },
  });
  assert.ok(![...walk(el.shadowRoot)].some((x) => x.tagName === "img"));
  assert.ok(texts(el).some((t) => t.includes("<img")));
  const code = readFileSync(CARD, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
  for (const word of ["innerHTML", "outerHTML", "insertAdjacentHTML", "DOMParser", "createContextualFragment", "eval(", "setTimeout", "setInterval"]) {
    assert.ok(!code.includes(word), word);
  }
});

test("the card only redraws when the state object changes", () => {
  const stateObj = { state: "15", attributes: { topology_nodes: SAMPLE } };
  const el = makeCard({}, { [card.DEFAULT_ENTITY]: stateObj });
  const first = el.shadowRoot.childNodes[1];
  el.hass = { states: { [card.DEFAULT_ENTITY]: stateObj } };
  assert.equal(el.shadowRoot.childNodes[1], first);
  el.hass = { states: { [card.DEFAULT_ENTITY]: { ...stateObj } } };
  assert.notEqual(el.shadowRoot.childNodes[1], first);
});

test("friendly empty states", () => {
  assert.ok(texts(makeCard({}, {})).some((t) => t.startsWith("Entity not found") && t.includes("Channel sensor")));
  assert.ok(
    texts(makeCard({}, { [card.DEFAULT_ENTITY]: { state: "unavailable", attributes: {} } }))
      .some((t) => t.includes("unavailable") && t.includes("Thread health polling") && t.includes("Configure")),
  );
  assert.ok(
    texts(makeCard({}, { [card.DEFAULT_ENTITY]: { state: "unknown", attributes: {} } }))
      .some((t) => t.startsWith("No Thread topology yet")),
  );
  assert.ok(
    texts(makeCard({}, { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: [] } } }))
      .includes("No Thread devices to draw yet."),
  );
  const Cls = customElements.get(card.CARD_TYPE);
  assert.throws(() => new Cls().setConfig({ entity: "switch.x" }));
});

test("compact mode draws one line per node", () => {
  const el = makeCard({ compact: true }, {
    [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: SAMPLE } },
  });
  const meta = [...walk(el.shadowRoot)].filter((x) => x.attributes.class === "meta");
  assert.ok(meta.some((x) => x.attributes["text-anchor"] === "end"));
});

if (CONTRACT) {
  test("the card reads the Python builder output", () => {
    const raw = JSON.parse(readFileSync(CONTRACT, "utf8"));
    const nodes = card.parseNodes(raw);
    assert.equal(nodes.length, raw.length);
    const forest = card.buildForest(nodes);
    assert.equal(forest.total, raw.length);
    const kinds = new Set(raw.map((x) => x.kind));
    for (const kind of kinds) assert.ok(["router", "device", "unknown"].includes(kind));
    // Every parent link of the builder is kept as is.
    const parentOf = new Map();
    const stack = forest.groups.flatMap((g) => g.roots.map((r) => [r, null]));
    while (stack.length) {
      const [node, parent] = stack.pop();
      parentOf.set(node.id, parent);
      for (const child of node.children) stack.push([child, node.id]);
    }
    for (const item of raw) assert.equal(parentOf.get(item.id), item.parent, item.id);
    // No synthetic groups: the builder already provides Parent unknown.
    assert.equal(parentOf.size, raw.length);
  });
}

test("config accepts the demo flag only as a boolean and only keeps true", () => {
  assert.deepEqual(card.normaliseConfig({ demo: true }), { entity: card.DEFAULT_ENTITY, title: "", compact: false, demo: true });
  assert.deepEqual(card.normaliseConfig({ demo: false }), { entity: card.DEFAULT_ENTITY, title: "", compact: false });
  assert.throws(() => card.normaliseConfig({ demo: "yes" }));
});

test("language follows hass.locale then hass.language and falls back to English", () => {
  assert.equal(card.languageOf({ locale: { language: "sv" } }), "sv");
  assert.equal(card.languageOf({ language: "sv-SE" }), "sv");
  assert.equal(card.languageOf({ language: "de" }), "en");
  assert.equal(card.languageOf(null), "en");
  // sv and en define exactly the same keys.
  assert.deepEqual(Object.keys(card.STRINGS.sv).sort(), Object.keys(card.STRINGS.en).sort());
});

test("plurals follow Intl.PluralRules", () => {
  const one = card.buildForest(card.parseNodes([n("a", null, { signal_dbm: -50 })]));
  assert.equal(card.summarise(one), "Thread mesh: 1 device, 1 network, 0 offline");
  assert.equal(card.summarise(one, "sv"), "Thread-mesh: 1 enhet, 1 nätverk, 0 frånkopplade");
  const two = card.buildForest(card.parseNodes([n("a", null), n("b", null, { network: "Other" })]));
  assert.equal(card.summarise(two), "Thread mesh: 2 devices, 2 networks, 0 offline");
  assert.equal(card.summarise(two, "sv"), "Thread-mesh: 2 enheter, 2 nätverk, 0 frånkopplade");
  assert.equal(card.t("en", "hidden", {}, 1), "1 more node is not drawn to keep the card small.");
  assert.equal(card.t("en", "hidden", {}, 3), "3 more nodes are not drawn to keep the card small.");
  assert.equal(card.t("sv", "hidden", {}, 1), "1 nod till ritas inte för att hålla kortet litet.");
});

test("node texts are translated", () => {
  const [hub, , plug, sensor] = card.parseNodes(SAMPLE);
  assert.equal(card.statusText(hub, "sv"), "Gränsrouter");
  assert.equal(card.statusText(sensor, "sv"), "-90 dBm, frånkopplad");
  assert.equal(card.describeNode(plug, "sv"), "Plug, signal -60 dBm, stark");
  assert.equal(card.networkTitle("Net", [{ name: "Net", channel: 15 }], "sv"), "Thread-nätverk Net, kanal 15");
  assert.deepEqual(card.nodeLines(card.parseNodes(SAMPLE)[1], false, "sv"), ["Förälder okänd"]);
});

test("the card renders in Swedish from hass.language", () => {
  const Cls = customElements.get(card.CARD_TYPE);
  const el = new Cls();
  el.setConfig({});
  el.hass = {
    language: "sv",
    states: { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: SAMPLE, topology_nodes_hidden: 1 } } },
  };
  const all = texts(el);
  assert.ok(all.includes("Visa lista"));
  assert.ok(all.some((t) => t.startsWith("Thread-mesh: 3 enheter")));
  assert.ok(all.some((t) => t.includes("1 nod till ritas inte")));
  assert.ok(all.includes("Svag (under -80 dBm), markerad !"));
  assert.ok(!all.includes("Show list"));
});

test("the legend gives every threshold, is real text and uses glyphs beyond colour", () => {
  const el = makeCard({}, { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: SAMPLE } } });
  const legend = el.shadowRoot.querySelector("div.legend");
  assert.equal(legend.getAttribute("aria-hidden"), null);
  const text = legend.textContent;
  assert.ok(text.includes("Strong (-65 dBm or more)"));
  assert.ok(text.includes("Fair (-66 to -80 dBm)"));
  assert.ok(text.includes("Weak (below -80 dBm)"));
  const swatches = [...walk(legend)].filter((x) => String(x.className).startsWith("swatch"));
  assert.ok(swatches.every((s) => s.getAttribute("aria-hidden") === "true"));
  assert.equal(swatches.find((s) => s.className === "swatch weak").textContent, "!");
  assert.equal(swatches.find((s) => s.className === "swatch offline").textContent, "✕");
});

test("weak and offline nodes carry different markers, not only colours", () => {
  const [, , plug, sensor] = card.parseNodes(SAMPLE);
  const weak = { ...sensor, offline: false };
  assert.equal(card.nodeMarker(plug), "");
  assert.equal(card.nodeMarker(weak), "!");
  assert.equal(card.nodeMarker(sensor), "✕");
  assert.equal(card.nodeMarker(card.parseNodes(SAMPLE)[0]), "");
  const el = makeCard({}, { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: [
    n("a", null, { signal_dbm: -90 }), n("b", null, { signal_dbm: -90, offline: true }),
  ] } } });
  const marks = [...walk(el.shadowRoot)].filter((x) => x.attributes.class === "marker").map((x) => x.textContent);
  assert.deepEqual(marks, ["!", "✕"]);
});

test("nodes are keyboard and tap reachable and show details outside the tooltip", () => {
  const el = makeCard({}, { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: SAMPLE } } });
  const detail = el.shadowRoot.querySelector("div.detail");
  assert.equal(detail.getAttribute("aria-live"), "polite");
  assert.equal(detail.textContent, "Tap or focus a device for its details.");
  const groups = [...walk(el.shadowRoot)].filter((x) => x.tagName === "g" && String(x.attributes.class).startsWith("node"));
  assert.ok(groups.every((g) => g.getAttribute("tabindex") === "0" && g.getAttribute("aria-label")));
  groups[1].listeners.focus();
  assert.equal(detail.textContent, "Plug, signal -60 dBm, strong");
  groups[4].listeners.click();
  assert.equal(detail.textContent, "Sensor, signal -90 dBm, weak, offline");
  let prevented = false;
  groups[1].listeners.keydown({ key: "Enter", preventDefault() { prevented = true; } });
  assert.ok(prevented);
  assert.equal(detail.textContent, "Plug, signal -60 dBm, strong");
});

test("the list view has a visible heading and the view is remembered", () => {
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, v),
  };
  try {
    const states = { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: SAMPLE } } };
    const el = makeCard({}, states);
    assert.ok(texts(el).includes("Devices as a list"));
    el.shadowRoot.querySelector("button.toggle").listeners.click();
    assert.equal(store.get(card.VIEW_KEY), "list");
    const again = makeCard({}, states);
    assert.equal(again.shadowRoot.querySelector("svg").getAttribute("aria-hidden"), "true");
    assert.equal(again.shadowRoot.querySelector("button.toggle").textContent, "Show diagram");
  } finally {
    delete globalThis.localStorage;
  }
});

test("a blocked localStorage does not break the card", () => {
  globalThis.localStorage = {
    getItem() { throw new Error("blocked"); },
    setItem() { throw new Error("blocked"); },
  };
  try {
    const el = makeCard({}, { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: SAMPLE } } });
    el.shadowRoot.querySelector("button.toggle").listeners.click();
    assert.equal(el.shadowRoot.querySelector("svg").getAttribute("aria-hidden"), "true");
  } finally {
    delete globalThis.localStorage;
  }
});

test("a loading state shows before hass is set", () => {
  const Cls = customElements.get(card.CARD_TYPE);
  const el = new Cls();
  el.setConfig({});
  const loading = el.shadowRoot.querySelector("div.empty");
  assert.equal(loading.textContent, "Loading...");
  assert.equal(loading.getAttribute("role"), "status");
});

test("names wider than their box are squeezed when the browser can measure", () => {
  const Cls = customElements.get(card.CARD_TYPE);
  const el = new Cls();
  el.setConfig({});
  const original = globalThis.document.createElementNS;
  globalThis.document.createElementNS = (ns, tag) => {
    const node = original(ns, tag);
    if (tag === "tspan") node.getComputedTextLength = () => 500;
    return node;
  };
  try {
    el.hass = { states: { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: [n("a", null, { label: "WWWWWWWWWWWWWWWWWWWWWWWW" })] } } } };
  } finally {
    globalThis.document.createElementNS = original;
  }
  const span = [...walk(el.shadowRoot)].find((x) => x.tagName === "tspan");
  assert.equal(span.getAttribute("lengthAdjust"), "spacingAndGlyphs");
  assert.ok(Number(span.getAttribute("textLength")) <= card.metrics(false).boxW);
});

test("the card picker preview shows sample data when no sensor exists", () => {
  assert.equal(window.customCards.find((c) => c.type === card.CARD_TYPE).preview, true);
  const Cls = customElements.get(card.CARD_TYPE);
  const stub = Cls.getStubConfig({ states: {} });
  const el = makeCard(stub, {});
  assert.ok(texts(el).includes("Plug"));
  assert.ok(texts(el).some((t) => t.startsWith("Sample data.")));
  // A missing entity without demo is still an error with a hint.
  assert.ok(texts(makeCard({}, {})).some((t) => t.startsWith("Entity not found")));
  // A real sensor wins over the demo flag.
  const real = makeCard(stub, { [card.DEFAULT_ENTITY]: { state: "15", attributes: { topology_nodes: [n("a", null, { label: "Real" })] } } });
  assert.ok(texts(real).includes("Real"));
  assert.ok(!texts(real).some((t) => t.startsWith("Sample data.")));
});

test("the visual editor uses ha-form with a filtered entity selector", () => {
  const Cls = customElements.get(card.CARD_TYPE);
  assert.equal(typeof Cls.getConfigElement, "function");
  const Editor = customElements.get(card.EDITOR_TYPE);
  assert.ok(Editor);
  const editor = new Editor();
  editor.setConfig({ entity: "sensor.thread_network_channel", title: "Mesh" });
  const topo = { state: "15", attributes: { topology_nodes: [] } };
  editor.hass = {
    language: "sv",
    states: { "sensor.thread_network_channel": topo, "sensor.other": { state: "1", attributes: {} } },
  };
  const form = editor.childNodes[0];
  assert.equal(form.tagName, "ha-form");
  assert.deepEqual(form.data, { entity: "sensor.thread_network_channel", title: "Mesh", compact: false });
  const entity = form.schema.find((s) => s.name === "entity");
  assert.deepEqual(entity.selector.entity, { domain: "sensor", include_entities: ["sensor.thread_network_channel"] });
  assert.deepEqual(form.schema.map((s) => s.name), ["entity", "title", "compact"]);
  assert.equal(form.computeLabel({ name: "compact" }), "Kompakt");
  let sent = null;
  editor.dispatchEvent = (event) => { sent = event; return true; };
  globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init.detail; } };
  try {
    form.listeners["value-changed"]({ detail: { value: { entity: "sensor.thread_network_channel", title: "", compact: true } }, stopPropagation() {} });
  } finally {
    delete globalThis.CustomEvent;
  }
  assert.equal(sent.type, "config-changed");
  assert.deepEqual(sent.detail.config, { entity: "sensor.thread_network_channel", compact: true });
  // No topology sensor at all: an explanation instead of an empty picker.
  const bare = new Editor();
  bare.setConfig({});
  bare.hass = { states: {} };
  assert.ok(bare.childNodes[1].textContent.startsWith("No Thread topology sensor found"));
});
