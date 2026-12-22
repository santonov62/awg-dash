// Runs the script of index.html against a minimal fake DOM.
const fs = require("fs"), path = require("path"), vm = require("vm"), assert = require("assert");
const html = fs.readFileSync(path.join(__dirname, "..", "index.html"), "utf8");
const script = html.match(/<script>([\s\S]*)<\/script>/)[1];

const els = {}, store = {}, calls = [], timers = [], retries = [], streams = [], labels = [];
let onResize, texts = [];
let onVisibility, fail = false;
const canvas = new Proxy({
  fillText: (s, x) => { labels.push(s); texts.push({s, x, align: canvas.textAlign}); },
  measureText: s => ({width: s.length * 7}),
}, {
  get: (t, k) => k in t ? t[k] : () => {},
  set: (t, k, v) => (t[k] = v, true),
});
function el(){
  let inner = "";
  const e = {
    style: {}, dataset: {}, children: [], clientWidth: 900, clientHeight: 300, value: "600",
    getContext: () => canvas, querySelectorAll: () => [],
    appendChild(c){
      e.children = e.children.filter(x => x !== c).concat(c);
    },
  };
  Object.defineProperty(e, "innerHTML", {
    get: () => inner,
    set(v){
      inner = v;
      if (v === "") e.children = [];
      for (const m of v.matchAll(/id="(d[rnm]-[^"]+)"/g)) els[m[1]] = el();
    },
  });
  return e;
}
const peer = id => ({id, name: id, ip: "10.0.0.1", endpoint: null, state: "online", since: 1, age: 1,
  hist: [], down_bps: 0, up_bps: 0, down_total: 1, up_total: 1});
const replies = {
  "/api/traffic?period=today": {since: null, peers: {a: {down: 1024, up: 0}, b: {down: 5 * 1048576, up: 2048}}},
  "/api/traffic?period=month": {since: "21.12", peers: {a: {down: 9 * 1048576, up: 0}}},
  "/api/state": {ok: true, iface: "i", container: "c",
    totals: {down: 0, up: 0, online: 3, total: 3}, peers: ["a", "b", "new"].map(peer)},
};
const page = {
  console,
  document: {hidden: false, getElementById: id => els[id] ??= el(), createElement: el,
    addEventListener: (name, f) => { onVisibility = f; }},
  localStorage: {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); }},
  fetch(url){
    calls.push(url);
    return Promise.resolve({ok: !fail, status: 500, json: () => Promise.resolve(replies[url] || {peers: {}})});
  },
  EventSource: function(){ streams.push(this); this.close = () => { this.closed = true; }; },
  setInterval: f => timers.push(f),
  setTimeout: f => retries.push(f),
  addEventListener: (name, f) => { if (name === "resize") onResize = f; },
};
page.window = page;
const settle = () => new Promise(r => setTimeout(r, 10));

(async () => {
  vm.createContext(page);
  vm.runInContext(script, page);
  await settle();

  // daily cards: one request, sorted by traffic
  assert.equal(calls.filter(u => u.startsWith("/api/traffic")).length, 1);
  assert.deepEqual(els["daily-bar"].children.map(c => c.dataset.key), ["b", "a", "new"]);
  assert.match(els["dr-b"].innerHTML, /5\.0 МБ.*2\.0 КБ/);
  assert.match(els["dr-new"].textContent, /Сбор данных/);

  // another period: new totals and order, remembered; a late answer for the old one is ignored
  const choose = p => { els["traffic-period"].value = p; els["traffic-period"].onchange(); };
  page.loadDaily();
  choose("month");
  await settle();
  assert.equal(store.traffic_period, "month");
  assert.equal(els["daily-bar"].children[0].dataset.key, "a");
  assert.match(els["dr-a"].innerHTML, /9\.0 МБ/);
  assert.equal(els["dr-b"].textContent, "Нет данных");
  assert.match(els["traffic-since"].textContent, /данные с 21\.12/);
  choose("today");
  await settle();
  assert.equal(els["traffic-since"].textContent, "");

  // graph: 1000 KB/s is 8 Mbit/s or 1 MB/s, names are escaped
  const graph = {start: 0, end: 864e5, peers: {a: {name: "<img src=x>", color: "#fff", data: [[0, 1000], [6e4, 500]]}}};
  for (const [bits, top] of [[true, "8.0 Мбит/с"], [false, "1.0 МБ/с"]]) {
    page.setUseBits(bits);
    labels.length = 0;
    page.drawCombinedGraph(graph);
    assert.equal(labels[0], top);
  }
  assert(!els["combined-legend"].innerHTML.includes("<img"));

  // graph labels stay inside the canvas and apart, also after the width changes
  for (const width of [900, 339, 700]) {
    els["combined-graph"].clientWidth = width;
    texts = [];
    onResize();
    const box = t => t.align === "right" ? [t.x - t.s.length * 7, t.x]
                                         : [t.x - t.s.length * 3.5, t.x + t.s.length * 3.5];
    texts.forEach(t => assert(box(t)[0] >= 0 && box(t)[1] <= width, `${t.s} at ${width}`));
    const times = texts.filter(t => t.align === "center").map(box);
    assert(times.length >= 2);
    times.slice(1).forEach((b, i) => assert(b[0] > times[i][1], `time labels overlap at ${width}`));
  }
  assert.equal(els["combined-graph"].style.width, undefined);  // CSS keeps it at 100%

  // a card follows its client even when the order of clients stays the same
  const card = id => els["daily-bar"].children.find(c => c.dataset.key === id);
  const state = change => ({...replies["/api/state"],
    peers: replies["/api/state"].peers.map(p => p.id === "b" ? {...p, ...change} : p)});
  page.render(state({state: "offline"}));
  assert.equal(card("b").className, "daily-card off");
  page.render(state({state: "online", endpoint: "1.2.3.x", name: "renamed"}));
  assert.equal(card("b").className, "daily-card");
  assert.equal(els["dm-b"].textContent, "10.0.0.1 · 1.2.3.x");
  assert.equal(els["dn-b"].textContent, "renamed");

  // a hidden tab requests nothing and catches up when shown
  await settle();
  page.document.hidden = true;
  onVisibility();
  const before = calls.length;
  timers.forEach(f => f());
  await settle();
  assert(streams[0].closed);
  assert.equal(calls.length, before);
  page.document.hidden = false;
  onVisibility();
  await settle();
  assert.equal(streams.length, 2);
  assert(calls.length > before);

  // lost stream: the browser retries by itself, the page only warns
  const send = () => streams.at(-1).onmessage({data: JSON.stringify(replies["/api/state"])});
  streams[1].readyState = 0;
  streams[1].onerror();
  assert.equal(els.err.style.display, "block");
  assert.equal(retries.length, 0);
  send();
  assert.equal(els.err.style.display, "none");

  // refused stream: the browser gives up, the page opens a new one
  streams[1].readyState = 2;
  streams[1].onerror();
  assert.equal(els.err.style.display, "block");
  assert.equal(retries.length, 1);
  retries[0]();
  assert.equal(streams.length, 3);
  send();
  assert.equal(els.err.style.display, "none");

  // server error, then recovery
  fail = true; page.loadDaily(); await settle();
  assert.match(els["dr-a"].innerHTML, /ошибка/);
  fail = false; page.loadDaily(); await settle();
  assert.match(els["dr-a"].innerHTML, /1\.0 КБ/);
})().catch(e => { console.error(e); process.exit(1); });
