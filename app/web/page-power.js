// Power: hyde's electricity use from /api/power (benji/panel/power.py), with the Stats page's charts.
import { h, clear, errText, toast } from "./util.js";
import { get, post } from "./api.js";
import { chart, attachHover, legend } from "./page-stats.js";

const REFRESH_MS = 15000;
const REDRAW_MS = 15 * 60 * 1000;
const PERIOD_NAME = { off: "off-peak", mid: "mid-peak", on: "on-peak" };
const PARTS = [["cpu", "Processor", 1], ["gpu", "Graphics card", 2], ["rest", "Rest of laptop", 3], ["chg", "Charging battery", 4]];
const fmtDate = (d) => new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const fmtDay = (d) => new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
const fmtHour = (t) => new Date(t * 1000).toLocaleTimeString(undefined, { hour: "numeric" });
const fmtTime = (t) => new Date(t * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
const fmtW = (w) => (w == null ? "–" : `${w < 10 ? w.toFixed(1) : Math.round(w)} W`);
const fmtKwh = (k) => (k == null ? "–" : `${k < 1 ? k.toFixed(3) : k.toFixed(2)} kWh`);
const fmtMoney = (d) => (d == null ? "–" : d < 1 ? `${(d * 100).toFixed(1)}¢` : `$${d.toFixed(2)}`);
const fmtPct = (f) => `${Math.round(f * 100)}%`;

export function mount(root) {
  let days = 14;
  let view = "charts";
  let data = null;
  let alive = true;
  let drawnAt = 0;
  const tilesBox = h("div", { class: "tiles" });
  const out = h("div", { class: "stats-out" });
  const settingsBox = h("div");
  const sel = h("select", { id: "power-range", "aria-label": "Period" }, ...[7, 14, 30, 90].map((d) => h("option", { value: String(d), text: `Last ${d} days`, selected: d === days })));
  const seg = h("div", { class: "seg", role: "group", "aria-label": "View" });
  const bC = h("button", { type: "button", text: "Charts" }), bT = h("button", { type: "button", text: "Table" });
  seg.append(bC, bT);
  root.append(h("h1", { text: "Power" }),
    h("p", { class: "lede", text: "How much electricity hyde uses and what it costs. The processor and graphics card are measured by their own sensors; the rest of the laptop is an estimate (it gets measured whenever hyde runs on battery)." }),
    h("div", { class: "toolbar" }, h("label", { for: "power-range", class: "visually-hidden", text: "Period" }), sel, seg), tilesBox, out, settingsBox);

  const wraps = [];
  const ro = new ResizeObserver(() => { if (view === "charts") redrawCharts(); });
  ro.observe(root);

  function tile(label, value, sub) {
    return h("div", { class: "tile" }, h("div", { class: "tile-label", text: label }), h("div", { class: "tile-value", text: value }), h("div", { class: "tile-sub", text: sub }));
  }

  function drawTiles() {
    clear(tilesBox);
    if (!data) return;
    const n = data.now, sm = data.summary, today = data.days[data.days.length - 1];
    let nowTile;
    if (!n) nowTile = tile("Right now", "–", "no reading yet: the panel takes one every 10 s");
    else if (!n.ac) nowTile = tile("Right now", fmtW(n.system), `on battery (${n.battery.percent ?? "?"}%), measured; nothing from the wall`);
    else nowTile = tile("Right now", fmtW(n.wall), `from the wall: processor ${fmtW(n.cpu)}, graphics ${fmtW(n.gpu)}, rest ${fmtW(n.rest)}${n.chg ? `, charging ${fmtW(n.chg)}` : ""}`);
    tilesBox.append(nowTile,
      tile("Today", fmtKwh(today.kwh), `${fmtMoney(today.cost)} so far`),
      tile(`Last ${days} days`, fmtMoney(sm.cost), `${fmtKwh(sm.kwh)}, average ${fmtW(sm.avg_w)}`),
      tile("Per month at this rate", fmtMoney(sm.cost_per_month), sm.kwh_per_month == null ? "not enough recorded yet" : `${sm.kwh_per_month} kWh`));
  }

  function specs() {
    const d = data.days;
    const dl = d.map((x) => ({ label: fmtDate(x.date), full: fmtDay(x.date) }));
    const r = data.recent;
    const rl = r.map((p) => ({ label: fmtHour(p.t), full: `${fmtTime(p.t)} to ${fmtTime(p.t + 900)}` }));
    const partsSeen = PARTS.filter(([k]) => d.some((x) => x.parts_kwh[k] > 0));
    return [
      { id: "recent", title: "The last 24 hours", sub: "Average power in each quarter hour. From the wall includes the power adapter's losses; gaps are times the panel wasn't recording.", kind: "lines", days: rl, fmt: fmtW,
        axisFmt: (v) => `${Math.round(v)} W`,
        series: [{ name: "From the wall", slot: 1, values: r.map((p) => p.wall ?? null) }, { name: "Processor", slot: 2, values: r.map((p) => p.cpu ?? null) }, { name: "Graphics", slot: 3, values: r.map((p) => p.gpu ?? null) }] },
      { id: "energy", title: "Electricity per day", sub: "Energy from the wall in kWh, split by what used it (the adapter's losses are shared out in proportion).", kind: "stacked", days: dl, fmt: fmtKwh,
        axisFmt: (v) => `${Math.round(v * 100) / 100}`,
        series: partsSeen.map(([k, name, slot]) => ({ name, slot, values: d.map((x) => x.parts_kwh[k]) })) },
      { id: "cost", title: "Cost per day", sub: "At the time-of-use prices below, by when the electricity was used. Delivery and regulatory charges on the bill aren't included.", kind: "columns", days: dl, fmt: fmtMoney,
        axisFmt: (v) => `${Math.round(v * 100)}¢`,
        series: [{ name: "Cost", slot: 1, values: d.map((x) => x.cost) }] },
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

  function draw() {
    clear(out); wraps.length = 0;
    drawnAt = Date.now();
    bC.className = view === "charts" ? "on" : ""; bT.className = view === "table" ? "on" : "";
    bC.setAttribute("aria-pressed", String(view === "charts")); bT.setAttribute("aria-pressed", String(view === "table"));
    drawTiles();
    if (!data) { out.append(h("p", { class: "muted", text: "Loading…" })); return; }
    if (!data.days.some((x) => x.kwh > 0) && !data.recent.some((p) => p.wall != null)) {
      out.append(h("p", { class: "empty", text: "Nothing recorded yet. The panel writes a reading every minute, so the charts fill in from now on." }));
      return;
    }
    if (view === "table") {
      const tbl = h("table", { class: "data" }, h("caption", { class: "visually-hidden", text: "Daily electricity" }),
        h("thead", {}, h("tr", {}, ...["Date", "Electricity", "Cost", ...PARTS.map((p) => p[1]), "Recorded"].map((t, i) => h("th", { scope: "col", class: i ? "num" : "", text: t })))),
        h("tbody", {}, ...data.days.map((x) => h("tr", {}, h("th", { scope: "row", text: fmtDay(x.date) }),
          h("td", { class: "num", text: fmtKwh(x.kwh) }), h("td", { class: "num", text: fmtMoney(x.cost) }),
          ...PARTS.map(([k]) => h("td", { class: "num", text: fmtKwh(x.parts_kwh[k]) })),
          h("td", { class: "num", text: fmtPct(x.coverage) })))));
      out.append(h("div", { class: "table-wrap" }, tbl));
      return;
    }
    for (const sp of specs()) {
      const host = h("div", { class: "chart-host" });
      out.append(h("section", { class: "card chart" }, h("h2", { text: sp.title }), h("p", { class: "muted small", text: sp.sub }), legend(sp.series), host));
      wraps.push({ host, spec: sp });
    }
    redrawCharts();
  }

  function numberField(label, value, unit, step, key) {
    const input = h("input", { type: "number", id: `power-${key}`, value: String(value), step, min: "0", inputmode: "decimal" });
    return { key, input, el: h("div", { class: "field" }, h("div", { class: "field-head" }, h("label", { for: `power-${key}`, text: label })),
      h("div", { class: "field-row" }, input, h("span", { class: "muted", text: unit }))) };
  }

  function drawSettings() {
    clear(settingsBox);
    if (!data) return;
    const c = data.config;
    const source = c.base_source === "measured" ? `measured on battery, last on ${new Date(c.base_measured_at * 1000).toLocaleDateString()}`
      : c.base_source === "set" ? "your own figure (battery measurements won't change it)" : "a starting guess until hyde runs on battery";
    const fields = [
      numberField("Off-peak price", c.prices.off, "¢/kWh (weekdays 7 pm to 7 am, weekends)", "0.1", "off"),
      numberField("Mid-peak price", c.prices.mid, "¢/kWh", "0.1", "mid"),
      numberField("On-peak price", c.prices.on, "¢/kWh", "0.1", "on"),
      numberField("Rest of the laptop", c.base_w, `W: RAM, SSD, Wi-Fi, fans (${source})`, "0.5", "base_w"),
      numberField("Screen, when it's on", c.screen_w, "W", "0.5", "screen_w"),
      numberField("Power adapter efficiency", Math.round(c.efficiency * 100), "%", "1", "efficiency"),
    ];
    const msg = h("span", { class: "field-msg" });
    const save = h("button", { type: "button", class: "btn primary", text: "Save" });
    save.addEventListener("click", async () => {
      const body = {};
      for (const f of fields) {
        const v = Number(f.input.value);
        if (f.input.value === "" || !Number.isFinite(v)) { msg.className = "field-msg bad"; msg.textContent = "Every field needs a number."; return; }
        body[f.key] = f.key === "efficiency" ? v / 100 : v;
      }
      save.disabled = true;
      try {
        const r = await post("api/power/config", body);
        data.config = r.config;
        toast("Saved. Costs are worked out again with the new prices.");
        load(true, true);
      } catch (e) {
        msg.className = "field-msg bad"; msg.textContent = `Not saved: ${errText(e)}`;
      }
      save.disabled = false;
    });
    const p = data.period;
    settingsBox.append(h("section", { class: "card power-form" }, h("h2", { text: "Prices and estimates" }),
      h("p", { class: "muted small", text: `Ontario time-of-use prices; it's ${PERIOD_NAME[p]} now (${c.prices[p]}¢/kWh). Winter (November to April): on-peak 7 to 11 am and 5 to 7 pm on weekdays, mid-peak 11 am to 5 pm. Summer swaps the two. Statutory holidays count as weekdays here.` }),
      ...fields.map((f) => f.el), h("div", { class: "btn-row" }, save, msg)));
  }

  // full: redraw the charts too; settings: redraw the price form (wiping anything typed in it).
  async function load(full, settings = false) {
    if (full) out.classList.add("reloading");
    try {
      data = await get(`api/power?days=${days}`);
    } catch (e) {
      if (full) { clear(out); out.append(h("p", { class: "error-note", text: `Couldn't load power use: ${errText(e)}` })); }
      out.classList.remove("reloading");
      return;
    }
    out.classList.remove("reloading");
    if (!alive) return;
    if (full || Date.now() - drawnAt > REDRAW_MS) draw(); else drawTiles();
    if (settings || !settingsBox.firstChild) drawSettings();
  }
  sel.addEventListener("change", () => { days = Number(sel.value); load(true); });
  bC.addEventListener("click", () => { view = "charts"; draw(); });
  bT.addEventListener("click", () => { view = "table"; draw(); });
  const timer = setInterval(() => load(false), REFRESH_MS);
  draw(); load(true);
  return () => { alive = false; clearInterval(timer); ro.disconnect(); };
}
