// The Improve page's wake word part (benji/panel/wake_tuning.py): thresholds worked out from
// every recording, and on each wake report the moment cut out of it to train on, with a switch
// to leave it out.
import { h, clear, toast, errText, confirmDialog } from "./util.js";
import { get, post } from "./api.js";

const NAME = { hey_benji: "Hey Benji", benji: "Benji", hey_jarvis: "Hey Jarvis" };
const ROWS = [["hey_benji", "“Hey Benji”"], ["benji", "“Benji”"], ["not_wake", "Not the wake word"]];
const POLL_MS = 2000;
const CUT_KINDS = new Set(["false_wake", "missed_wake"]);

const num = (x) => (x == null ? "—" : Number(x).toFixed(2));

export function wakeTuning() {
  let state = null;
  let loadError = null;
  let timer = null;
  let alive = true;
  let applying = false;
  const section = h("section", { class: "card wake-tuning" });
  const slots = new Map(); // report id -> the box on its card

  async function load() {
    clearTimeout(timer);
    try {
      state = await get("api/wake/tuning");
      loadError = null;
    } catch (e) { loadError = errText(e); }
    if (!alive) return;
    draw();
    if (state && state.running) timer = setTimeout(load, POLL_MS);
  }

  function table(res) {
    const head = h("tr", {}, ...["", "Recordings", "Threshold now", "Wake it now", "Suggested", "Would wake it"].map((t) => h("th", { scope: "col", text: t })));
    const body = h("tbody", {});
    for (const [id, label] of ROWS) {
      const p = res.phrases[id];
      const total = p.clips + p.cuts;
      const now = id === "not_wake" ? "—" : p.effective !== p.current ? `${num(p.current)} (${num(p.effective)} in effect)` : num(p.current);
      const sug = id === "not_wake" || !res.suggested ? "—" : num(res.suggested[id]);
      body.append(h("tr", {},
        h("th", { scope: "row", text: label }),
        h("td", { text: `${p.clips} clips, ${p.cuts} from reports` }),
        h("td", { class: "num", text: now }),
        h("td", { class: "num", text: `${p.woke_now} of ${total}` }),
        h("td", { class: "num", text: sug }),
        h("td", { class: "num", text: p.woke_suggested == null ? "—" : `${p.woke_suggested} of ${total}` })));
    }
    return h("div", { class: "table-wrap" }, h("table", { class: "data" },
      h("caption", { class: "visually-hidden", text: "Wake word thresholds and the recordings behind them" }), h("thead", {}, head), body));
  }

  function differs(res) {
    return res.suggested && ["hey_benji", "benji"].some((p) => Math.abs(res.suggested[p] - res.phrases[p].current) > 1e-6);
  }

  function drawSection() {
    clear(section);
    section.append(h("h2", { text: "Wake word thresholds" }),
      h("p", { class: "muted", text: "Worked out from every recording there is: your clips on the Wake word page and the moments cut out of the wake reports below, each scored again with the models installed now." }));
    if (loadError) { section.append(h("p", { class: "error-note", text: `Couldn’t load them: ${loadError}` })); return; }
    if (!state) { section.append(h("p", { class: "muted", text: "Loading…" })); return; }
    if (state.running) section.append(h("p", { class: "warn-text", text: `Working it out: ${state.step || "starting"}…` }));
    if (state.error) section.append(h("p", { class: "error-note", text: `Couldn’t work them out: ${state.error}` }));
    const res = state.result;
    if (!res) return;
    section.append(table(res));
    if (res.note) section.append(h("p", { class: "muted", text: res.note }));
    section.append(h("p", { class: "muted small", text: `“Wake it” counts recordings that would wake Benji: for the phrases that's good, for the rest it's a false wake. A false wake counts ${res.cost} times as much as a missed one, since Benji mostly listens while you're asleep or busy, when a false wake wakes or interrupts you; a miss only means saying it again. The two are chosen together (either one wakes Benji, and Benji never needs less than Hey Benji), and never below ${num(res.floors.hey_benji)} and ${num(res.floors.benji)}, the trainer's floors: recordings say nothing about everyday sound.` }));
    const pinned = ["hey_benji", "benji"].filter((p) => res.phrases[p].pinned);
    if (pinned.length) section.append(h("p", { class: "warn-text small", text: `A ${pinned.map((p) => `WAKE_THRESHOLD_${p.toUpperCase()}`).join(" and ")} setting overrides the file, so applying changes nothing until it's removed on the Settings page.` }));
    if (res.suggested) {
      const btn = h("button", { type: "button", class: "btn primary", text: differs(res) ? "Apply" : "Already applied" });
      btn.disabled = applying || state.running || !differs(res);
      btn.addEventListener("click", () => apply(res));
      section.append(h("div", { class: "btn-row" }, btn));
    }
  }

  async function apply(res) {
    const ok = await confirmDialog({
      title: "Change the wake word thresholds?",
      body: [`Hey Benji goes to ${num(res.suggested.hey_benji)} and Benji to ${num(res.suggested.benji)}, as if you'd moved the sliders on the Wake word page. Benji picks them up within a few seconds; you can move them back there.`],
      confirmLabel: "Apply thresholds",
    });
    if (!ok) return;
    applying = true;
    drawSection();
    try {
      await post("api/wake/tuning/apply", {});
      toast("Thresholds saved. Benji uses them within a few seconds.");
    } catch (e) { toast(`Couldn’t apply them: ${errText(e)}`, "error"); }
    applying = false;
    load();
  }

  function cutTitle(c) {
    if (c.role === "positive") return `The “${NAME[c.label]}” it didn’t wake for`;
    const as = NAME[c.phrase] ? ` as “${NAME[c.phrase]}”` : "";
    return `What woke it${as}${c.score != null ? ` (score ${num(c.score)})` : ""}`;
  }

  function cutView(c) {
    const sw = h("button", { type: "button", class: "switch", role: "switch", "aria-checked": String(!!c.use), "aria-label": `Use this for thresholds and training: ${cutTitle(c)}` },
      h("span", { class: "knob" }), h("span", { class: "switch-text", text: c.use ? "Used" : "Not used" }));
    sw.addEventListener("click", () => setUse(c, sw));
    const bits = [c.heard ? `Whisper heard “${c.heard}”` : "Whisper heard no words"];
    if (c.scores) bits.push(`scores now: ${["hey_benji", "benji"].map((p) => `${NAME[p]} ${num(c.scores[p])}`).join(", ")}`);
    bits.push(c.role === "positive" ? `trains “${NAME[c.label]}” to wake` : "trains both models not to wake");
    return h("div", { class: "wake-cut" },
      h("div", { class: "wake-cut-head" }, h("strong", { text: cutTitle(c) }), sw),
      h("audio", { controls: true, preload: "none", src: `api/wake/cuts/${encodeURIComponent(c.id)}/audio`, "aria-label": `Audio: ${cutTitle(c)}` }),
      h("p", { class: "muted small", text: bits.join(" · ") }),
      c.flag ? h("p", { class: "warn-text small", text: c.flag }) : null);
  }

  async function setUse(c, sw) {
    sw.disabled = true;
    try {
      const res = await post(`api/wake/cuts/${encodeURIComponent(c.id)}`, { use: !c.use });
      c.use = res.cut.use;
    } catch (e) { toast(`Couldn’t change it: ${errText(e)}`, "error"); }
    load();
  }

  function fill(box, id) {
    clear(box);
    if (!state) return;
    const cuts = state.cuts.filter((c) => c.report === id);
    const problem = state.problems[id];
    if (!cuts.length && !problem) {
      if (state.running) box.append(h("p", { class: "muted small", text: "Cutting out the moment to train on…" }));
      return;
    }
    box.append(h("h4", { text: "For training" }));
    if (problem) box.append(h("p", { class: "muted small", text: `Nothing from this report is used: ${problem}` }));
    for (const c of cuts) box.append(cutView(c));
  }

  function draw() {
    drawSection();
    for (const [id, box] of slots) {
      if (box.isConnected) fill(box, id);
      else slots.delete(id);
    }
  }

  // The box for a report's card: what was cut from it, filled in once the cuts are known.
  function cutsFor(r) {
    if (!CUT_KINDS.has(r.kind) || !r.has_audio) return null;
    const box = h("div", { class: "wake-cuts" });
    slots.set(r.id, box);
    fill(box, r.id);
    return box;
  }

  return { section, cutsFor, load, stop() { alive = false; clearTimeout(timer); } };
}
