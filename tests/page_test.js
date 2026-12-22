// Runs the script of index.html against a minimal fake DOM.
const fs = require("fs"), path = require("path"), vm = require("vm"), assert = require("assert");
const html = fs.readFileSync(path.join(__dirname, "..", "index.html"), "utf8");
const script = html.match(/<script>([\s\S]*)<\/script>/)[1];

const els = {}, store = {}, calls = [], timers = [], streams = [], labels = [];
let onVisibility, fail = false;
const canvas = new Proxy({fillText: s => labels.push(s)}, {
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
      for (const m of v.matchAll(/id="(dr-[^"]+)"/g)) els[m[1]] = el();
    },
  });
  return e;
}
const peer = id => ({id, name: id, ip: "10.0.0.1", endpoint: null, state: "online", since: 1, age: 1,
  hist: [], down_bps: 0, up_bps: 0, down_total: 1, up_total: 1});
const replies = {
  "/api/daily": {a: {down: 1024, up: 0}, b: {down: 5 * 1048576, up: 2048}},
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
};
page.window = page;
const settle = () => new Promise(r => setTimeout(r, 10));

(async () => {
  vm.createContext(page);
  vm.runInContext(script, page);
  await settle();

  // daily cards: one request, sorted by traffic
  assert.equal(calls.filter(u => u === "/api/daily").length, 1);
  assert.deepEqual(els["daily-bar"].children.map(c => c.dataset.key), ["b", "a", "new"]);
  assert.match(els["dr-b"].innerHTML, /5\.0 МБ.*2\.0 КБ/);
  assert.match(els["dr-new"].textContent, /Сбор данных/);

  // graph: 1000 KB/s is 8 Mbit/s or 1 MB/s, names are escaped
  const graph = {start: 0, end: 864e5, peers: {a: {name: "<img src=x>", color: "#fff", data: [[0, 1000], [6e4, 500]]}}};
  for (const [bits, top] of [[true, "8.0 Мбит/с"], [false, "1.0 МБ/с"]]) {
    page.setUseBits(bits);
    labels.length = 0;
    page.drawCombinedGraph(graph);
    assert.equal(labels[0], top);
  }
  assert(!els["combined-legend"].innerHTML.includes("<img"));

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

  // server error, then recovery
  fail = true; page.loadDaily(); await settle();
  assert.match(els["dr-a"].innerHTML, /ошибка/);
  fail = false; page.loadDaily(); await settle();
  assert.match(els["dr-a"].innerHTML, /1\.0 КБ/);
})().catch(e => { console.error(e); process.exit(1); });
