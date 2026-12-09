// Usage: Benji's own Claude API tokens (benji/token_log.py) and the owner's Claude plan
// (benji/panel/claude_usage.py), from /api/usage, drawn with the Stats page's charts.
import { h, clear, errText } from "./util.js";
import { get } from "./api.js";
import { chart, attachHover, legend } from "./page-stats.js";

const REFRESH_MS = 5 * 60 * 1000;
const fmtDate = (d) => new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const fmtDay = (d) => new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
const fmtWhen = (t) => new Date(t * 1000).toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" });
const fmtHour = (t) => new Date(t * 1000).toLocaleTimeString(undefined, { hour: "numeric" });
const fmtMoney = (d) => (d == null ? "–" : d === 0 ? "$0" : d < 0.00995 ? `${(d * 100).toFixed(2)}¢` : d < 0.995 ? `${(d * 100).toFixed(1)}¢` : `$${d.toFixed(2)}`);
const fmtTok = (n) => (n == null ? "–" : n >= 1e9 ? `${(n / 1e9).toFixed(1)}B` : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(Math.round(n)));
const fmtPct = (p) => (p == null ? "–" : `${p < 10 && p % 1 ? p.toFixed(1) : Math.round(p)}%`);
const fmtEst = (p) => (p == null ? "–" : `≈${Math.round(p)}%`);
const KINDS = [["in", "New input", 1], ["cw", "Written to the cache", 2], ["cr", "Read from the cache", 3], ["out", "Output", 4]];
const computerName = (c) => (c === "hyde" ? "hyde" : c === "nates-laptop" ? "Laptop" : c);

export function mount(root) {
  let days = 14;
  let view = "charts";
  let data = null;
  let alive = true;
  const out = h("div", { class: "stats-out" });
  const sel = h("select", { id: "usage-range", "aria-label": "Period" }, ...[7, 14, 30, 90].map((d) => h("option", { value: String(d), text: `Last ${d} days`, selected: d === days })));
  const seg = h("div", { class: "seg", role: "group", "aria-label": "View" });
  const bC = h("button", { type: "button", text: "Charts" }), bT = h("button", { type: "button", text: "Table" });
  seg.append(bC, bT);
  root.append(h("h1", { text: "Usage" }),
    h("p", { class: "lede", text: "What Benji spends on the Claude API, and how much of your Claude plan is used and by which computer." }),
    h("div", { class: "toolbar" }, h("label", { for: "usage-range", class: "visually-hidden", text: "Period" }), sel, seg), out);

  const wraps = [];
  const ro = new ResizeObserver(() => { if (view === "charts") redrawCharts(); });
  ro.observe(root);

  const tile = (label, value, sub) => h("div", { class: "tile" }, h("div", { class: "tile-label", text: label }), h("div", { class: "tile-value", text: value }), h("div", { class: "tile-sub", text: sub }));

  function benjiTiles(b) {
    const today = b.days[b.days.length - 1], sm = b.summary;
    return h("div", { class: "tiles" },
      tile("Today", fmtMoney(today.cost), `${today.requests} requests, ${fmtTok(today.tokens)} tokens`),
      tile(`Last ${days} days`, fmtMoney(sm.cost), `${sm.requests} requests, ${fmtTok(sm.tokens)} tokens`),
      tile("Per month at this rate", fmtMoney(sm.cost_per_month), sm.cost_per_month == null ? "not enough recorded yet" : "at API prices"),
      tile("Read from the cache", sm.cached_share == null ? "–" : `${Math.round(sm.cached_share * 100)}%`, "of the tokens sent, at a tenth of the price"));
  }

  function claudeTiles(c) {
    const n = c.now, comp = c.computers;
    const tiles = [];
    if (!n) tiles.push(tile("Your plan now", "–", c.error ? `couldn't read it: ${c.error}` : "no reading yet: the panel reads it every 10 minutes"));
    else {
      tiles.push(tile("5-hour window", fmtPct(n.five_hour), n.five_hour_resets ? `resets ${fmtWhen(n.five_hour_resets)}` : "not started"));
      tiles.push(tile("This week", fmtPct(n.weekly), n.weekly_resets ? `resets ${fmtWhen(n.weekly_resets)}` : ""));
    }
    for (const name of comp.computers) {
      const dollars = comp.week[name] || 0;
      tiles.push(tile(`${computerName(name)}, last 7 days`, fmtEst(dollars / comp.rate), `of a 5-hour window (${fmtMoney(dollars)} at API prices)`));
    }
    return h("div", { class: "tiles" }, ...tiles);
  }

  function specs() {
    const b = data.benji, c = data.claude;
    const bl = b.days.map((x) => ({ label: fmtDate(x.date), full: fmtDay(x.date) }));
    const groups = b.groups.map(([id, name], i) => ({ id, name, slot: i + 1 }));
    const p = c.plan;
    const short = p.starts.length && p.starts[p.starts.length - 1] - p.starts[0] < 2 * 86400;
    const pl = p.starts.map((t, i) => {
      const d = new Date(t * 1000);
      const newDay = i > 0 && new Date(p.starts[i - 1] * 1000).getDate() !== d.getDate();
      const end = new Date((t + p.bucket) * 1000);
      return { label: newDay ? d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) : short ? fmtHour(t) : "",
        full: `${d.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric" })} to ${end.toLocaleTimeString(undefined, { hour: "numeric" })} (highest reading)` };
    });
    const comp = c.computers;
    const cl = comp.days.map((x) => ({ label: fmtDate(x.date), full: fmtDay(x.date) }));
    return [
      { section: "Benji's Claude API use" },
      { id: "benji-cost", title: "Cost per day", sub: "Every request Benji makes to Claude, at API prices, by what it was for. Days before Dec 9 come from Benji's log, which didn't say what each request was for.", kind: "stacked", days: bl, fmt: fmtMoney,
        axisFmt: (v) => (v >= 1 ? `$${v}` : `${Math.round(v * 1000) / 10}¢`),
        series: groups.map((g) => ({ name: g.name, slot: g.slot, values: b.days.map((x) => (x.by_group[g.id] || {}).cost || 0) })) },
      { id: "benji-tokens", title: "Tokens per day", sub: "What those requests sent and got back. Most of each prompt is read from the cache, which costs a tenth of new input.", kind: "stacked", days: bl, fmt: fmtTok,
        axisFmt: fmtTok,
        series: KINDS.map(([k, name, slot]) => ({ name, slot, values: b.days.map((x) => x.kinds[k]) })) },
      { section: "Your Claude plan" },
      { id: "plan", title: "How full the plan is", sub: "Claude Code's own figures for the whole account, read every 10 minutes from Dec 9 on. Gaps are times nothing was read.", kind: "lines", days: pl, fmt: fmtPct, yMax: 100, sparseLabels: true,
        axisFmt: (v) => `${Math.round(v)}%`,
        series: [{ name: "5-hour", slot: 1, values: p.five_hour }, { name: "Weekly", slot: 2, values: p.weekly }] },
      { id: "computers", title: "Claude Code use per day, by computer", sub: `Each computer's Claude Code replies priced at API rates, then as a share of one 5-hour window ($${comp.rate.toFixed(2)} per 1%, ${comp.rate_source === "learned" ? "learned by the Benji window" : "from the 5-hour windows hyde used up by itself in October"}). An estimate; on the laptop only Benji windows are seen, not other Claude Code or claude.ai.`, kind: "stacked", days: cl, fmt: fmtEst,
        axisFmt: (v) => `${Math.round(v)}%`,
        series: comp.computers.map((name, i) => ({ name: computerName(name), slot: i + 1, values: comp.days.map((x) => (x.cost[name] || 0) / comp.rate) })) },
    ];
  }

  function redrawCharts() {
    for (const w of wraps) {
      const width = w.host.clientWidth || 600;
      clear(w.host);
      const info = chart(w.spec, width);
      w.host.append(info.svg);
      attachHover(w.host, info, w.spec);
    }
  }

  function table(caption, head, rows) {
    return h("div", { class: "table-wrap" }, h("table", { class: "data" }, h("caption", { text: caption }),
      h("thead", {}, h("tr", {}, ...head.map((t, i) => h("th", { scope: "col", class: i ? "num" : "", text: t })))),
      h("tbody", {}, ...rows.map(([first, ...rest]) => h("tr", {}, h("th", { scope: "row", text: first }), ...rest.map((v) => h("td", { class: "num", text: v })))))));
  }

  function tables() {
    const b = data.benji, c = data.claude, comp = c.computers;
    const highest = {};
    c.plan.starts.forEach((t, i) => {
      const d = new Date(t * 1000);
      const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
      const e = highest[key] || (highest[key] = { five: null, week: null });
      if (c.plan.five_hour[i] != null) e.five = Math.max(e.five ?? 0, c.plan.five_hour[i]);
      if (c.plan.weekly[i] != null) e.week = Math.max(e.week ?? 0, c.plan.weekly[i]);
    });
    return [
      table("Benji's Claude API use per day", ["Date", "Cost", "Requests", "Tokens", ...b.groups.map((g) => g[1])],
        b.days.map((x) => [fmtDay(x.date), fmtMoney(x.cost), String(x.requests), fmtTok(x.tokens), ...b.groups.map(([id]) => fmtMoney((x.by_group[id] || {}).cost || 0))])),
      table("Your Claude plan per day", ["Date", "Highest 5-hour %", "Highest weekly %", ...comp.computers.map((n) => `${computerName(n)} (est. % of 5 h)`), ...comp.computers.map((n) => `${computerName(n)} at API prices`)],
        comp.days.map((x) => [fmtDay(x.date), fmtPct((highest[x.date] || {}).five), fmtPct((highest[x.date] || {}).week),
          ...comp.computers.map((n) => fmtEst((x.cost[n] || 0) / comp.rate)), ...comp.computers.map((n) => fmtMoney(x.cost[n] || 0))])),
    ];
  }

  function draw() {
    clear(out); wraps.length = 0;
    bC.className = view === "charts" ? "on" : ""; bT.className = view === "table" ? "on" : "";
    bC.setAttribute("aria-pressed", String(view === "charts")); bT.setAttribute("aria-pressed", String(view === "table"));
    if (!data) { out.append(h("p", { class: "muted", text: "Loading…" })); return; }
    if (view === "table") { out.append(benjiTiles(data.benji), claudeTiles(data.claude), ...tables()); return; }
    for (const sp of specs()) {
      if (sp.section) {
        out.append(h("h2", { class: "usage-section", text: sp.section }), sp.section.startsWith("Benji") ? benjiTiles(data.benji) : claudeTiles(data.claude));
        continue;
      }
      const host = h("div", { class: "chart-host" });
      const empty = !sp.series.some((se) => se.values.some((v) => v));
      out.append(h("section", { class: "card chart" }, h("h2", { text: sp.title }), h("p", { class: "muted small", text: sp.sub }),
        sp.series.length > 1 ? legend(sp.series) : "", empty ? h("p", { class: "empty", text: "Nothing recorded in this period yet." }) : host));
      if (!empty) wraps.push({ host, spec: sp });
    }
    redrawCharts();
  }

  async function load(full) {
    if (full) out.classList.add("reloading");
    try {
      data = await get(`api/usage?days=${days}`);
    } catch (e) {
      if (full) { clear(out); out.append(h("p", { class: "error-note", text: `Couldn't load usage: ${errText(e)}` })); }
      out.classList.remove("reloading");
      return;
    }
    out.classList.remove("reloading");
    if (alive) draw();
  }
  sel.addEventListener("change", () => { days = Number(sel.value); load(true); });
  bC.addEventListener("click", () => { view = "charts"; draw(); });
  bT.addEventListener("click", () => { view = "table"; draw(); });
  const timer = setInterval(() => load(false), REFRESH_MS);
  draw(); load(true);
  return () => { alive = false; clearInterval(timer); ro.disconnect(); };
}
