// Health: whether everything Benji depends on is up, from /api/health (benji/health.py).
import { h, clear, icon, md, timeAgo, clock, errText, toast } from "./util.js";
import { get, post } from "./api.js";

const REFRESH_MS = 30000;
const GROUP_NOTE = {
  Devices: "Other devices on Tailscale, for information: one that's off or asleep isn't a fault.",
};

export function mount(root) {
  let alive = true;
  let timer = null;
  let data = null;
  let error = null;
  let busy = false;
  const head = h("section", { class: "card health-head" });
  const out = h("div", { class: "health-out" }, h("p", { class: "muted", text: "Loading…" }));
  root.append(h("h1", { text: "Health" }),
    h("p", { class: "lede", text: "Whether everything Benji depends on is up: its services, its own background loop, every connected service and this machine. Benji scans every 10 minutes and posts in #benji when something has been down two scans in a row, and again when it's back; the panel does the same for Benji itself." }),
    head, out);

  function drawHead() {
    clear(head);
    const saved = data && data.saved;
    const scanning = busy || (data && data.scanning);
    const btn = h("button", { type: "button", class: "btn primary", text: scanning ? "Scanning…" : "Scan now", disabled: scanning, onclick: scan });
    let line, sub;
    if (!saved) {
      line = h("p", { class: "health-summary muted", text: scanning ? "Scanning for the first time…" : "Not scanned yet." });
    } else {
      const counted = saved.results.filter((r) => r.status === "ok" || r.status === "down");
      const down = counted.filter((r) => r.status === "down");
      line = down.length
        ? h("p", { class: "health-summary bad-text" }, icon("cross"), h("span", { text: `${down.length} down: ${down.map((r) => r.name).join(", ")}` }))
        : h("p", { class: "health-summary good-text" }, icon("check"), h("span", { text: `All ${counted.length} online` }));
      sub = h("p", { class: "muted small", title: clock(saved.t), text: `Last scanned ${timeAgo(saved.t)} (took ${saved.took} s).` });
    }
    head.append(h("div", { class: "row between" }, h("div", {}, line, sub), btn));
    if (error) head.append(h("p", { class: "error-note", text: error }));
  }

  function item(r) {
    const mark = r.status === "ok" ? icon("check") : r.status === "down" ? icon("cross") : h("span", { class: "status-dot", "aria-hidden": "true" });
    const label = { ok: "OK", down: "Down", off: "Off", info: r.online === false ? "Offline" : r.online ? "Online" : "Info" }[r.status] || r.status;
    return h("li", { class: `${r.status}${r.online === false ? " offline" : ""}` }, mark,
      h("div", {}, h("strong", { text: r.name }), h("span", { class: "visually-hidden", text: ` (${label})` }),
        h("span", { class: "muted", text: ` ${r.detail || ""}` }),
        r.status === "down" && r.fix ? h("p", { class: "fix" }, h("strong", { text: "To fix: " }), md(r.fix)) : null));
  }

  function drawResults() {
    const saved = data && data.saved;
    if (!saved) {
      clear(out);
      if (!error) out.append(h("p", { class: "empty", text: "No results yet: press Scan now." }));
      return;
    }
    clear(out);
    const groups = [];
    for (const r of saved.results) {
      let g = groups.find((x) => x.name === r.group);
      if (!g) groups.push(g = { name: r.group, results: [] });
      g.results.push(r);
    }
    for (const g of groups) {
      const down = g.results.filter((r) => r.status === "down").length;
      out.append(h("section", { class: "card" },
        h("div", { class: "row between" }, h("h2", { text: g.name }),
          down ? h("span", { class: "chip bad", text: `${down} down` }) : null),
        GROUP_NOTE[g.name] ? h("p", { class: "muted small", text: GROUP_NOTE[g.name] }) : null,
        h("ul", { class: "checks health-list" }, g.results.map(item))));
    }
  }

  function draw() { drawHead(); drawResults(); }

  async function load() {
    try {
      data = await get("api/health");
      error = null;
    } catch (e) {
      error = `Couldn't load the results: ${errText(e)}`;
    }
    if (!alive) return;
    draw();
    return data;
  }

  async function scan() {
    if (busy) return;
    busy = true; drawHead();
    try {
      data = await post("api/health/scan", {});
      error = null;
    } catch (e) {
      toast(`The scan failed: ${errText(e)}`, "error");
    }
    busy = false;
    if (alive) draw();
  }

  function tick() {
    timer = setTimeout(async () => { if (!busy) await load(); if (alive) tick(); }, REFRESH_MS);
  }

  load().then((d) => {
    // Nothing scanned lately (Benji scans every 10 minutes while it runs): scan now.
    const saved = d && d.saved;
    if (alive && d && !d.scanning && (!saved || Date.now() / 1000 - saved.t > 2 * d.every)) scan();
  });
  tick();
  return () => { alive = false; clearTimeout(timer); };
}
