// "What I actually said" on misheard reports, and the speech recognition fixes made from it
// (benji/panel/corrections.py): the fix-ups and hotwords in effect, and the fine-tuning data.
import { h, clear, toast, errText } from "./util.js";
import { get, post, del } from "./api.js";

const q = (text) => `“${text}”`;

function turnLabel(t) {
  const at = t.time ? `${new Date(t.time).toLocaleTimeString()}: ` : "";
  return `${at}${q(t.heard || "(nothing heard)")}`;
}

// The turn it most likely misheard: the last one not yet corrected that wasn't a stop or a
// report, else the last not yet corrected.
function likelyTurn(turns, done) {
  const open = (i) => !done.some((c) => c.turn === i);
  for (let i = turns.length - 1; i >= 0; i--) {
    const o = turns[i].outcome || "";
    if (open(i) && turns[i].heard && o !== "cancelled" && !o.startsWith("reported")) return i;
  }
  for (let i = turns.length - 1; i >= 0; i--) if (open(i)) return i;
  return turns.length - 1;
}

export function reportTurns(r) {
  const ctx = r.context || {};
  if (ctx.turns && ctx.turns.length) return ctx.turns;
  return ctx.last_turn && ctx.last_turn.heard ? [ctx.last_turn] : [];
}

// The box on a report card. onChange(r) after a correction is saved or taken back.
export function correctionBlock(r, onChange) {
  const turns = reportTurns(r);
  const box = h("div", { class: "stt-fix" });
  if (!turns.length) return null;
  const done = r.corrections || [];
  if (done.length) {
    const ul = h("ul", { class: "stt-fix-list" });
    for (const c of done) {
      const x = h("button", { type: "button", class: "btn quiet small", "aria-label": "Take back this correction", title: "Take back this correction", text: "×" });
      x.addEventListener("click", () => clearOne(r, c.turn, x, onChange));
      const clip = c.clip_seconds != null
        ? `Saved for fine-tuning (${c.clip_seconds.toFixed(1)} s clip).`
        : `Not in the fine-tuning data: ${c.clip_problem || "no clip"}.`;
      ul.append(h("li", {},
        h("span", { class: "stt-fix-text" }, h("span", { class: "muted", text: "Heard " }), q(c.heard || ""),
          h("span", { class: "muted", text: " · you said " }), q(c.said),
          h("span", { class: "muted small stt-fix-clip", text: clip })), x));
    }
    box.append(ul);
  }

  const id = `stt-${r.id}`;
  const input = h("input", { type: "text", id, maxlength: "500", autocomplete: "off", placeholder: "What you actually said" });
  const heard = h("p", { class: "small stt-fix-heard" });
  let pick = likelyTurn(turns, done);
  const choose = (i) => {
    pick = i;
    const t = turns[i];
    clear(heard).append(h("span", { class: "muted", text: "Benji heard " }), q(t.heard || "(nothing)"));
    const had = done.find((c) => c.turn === i);
    input.value = had ? had.said : (t.heard || "");
  };
  const row = h("div", { class: "report-notes-add" });
  if (turns.length > 1) {
    const sel = h("select", { "aria-label": "Which turn it misheard" },
      ...turns.map((t, i) => h("option", { value: String(i), text: turnLabel(t) })));
    sel.value = String(pick);
    sel.addEventListener("change", () => choose(Number(sel.value)));
    box.append(h("label", { class: "small muted", text: "Which turn it misheard" }), sel);
  }
  const save = h("button", { type: "button", class: "btn", text: "Save" });
  const submit = () => saveOne(r, pick, input, save, onChange);
  save.addEventListener("click", submit);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
  row.append(input, save);
  box.append(heard, h("label", { for: id, class: "small muted", text: "What I actually said (all of it, “Benji” too, as you said it)" }), row);
  choose(pick);

  if (r.kind === "misheard") return h("div", {}, h("h4", { class: "stt-fix-title", text: "What I actually said" }), box);
  return h("details", { class: "ctx", open: done.length > 0 }, h("summary", { text: "Did it mishear you? Say what you actually said" }), box);
}

async function saveOne(r, turn, input, btn, onChange) {
  const said = input.value.trim();
  if (!said) { input.focus(); return; }
  btn.disabled = input.disabled = true;
  btn.textContent = "Saving…"; // finding it in the audio takes a few seconds
  try {
    const upd = await post(`api/reports/${encodeURIComponent(r.id)}/corrections`, { turn, said });
    r.corrections = upd.corrections || [];
    const c = r.corrections.find((x) => x.turn === turn);
    toast(c && c.clip_seconds != null ? "Saved, and the clip added to the fine-tuning data." : "Saved.");
    onChange(r);
  } catch (e) {
    btn.disabled = input.disabled = false;
    btn.textContent = "Save";
    toast(`Couldn't save it: ${errText(e)}`, "error");
  }
}

async function clearOne(r, turn, btn, onChange) {
  btn.disabled = true;
  try {
    const upd = await del(`api/reports/${encodeURIComponent(r.id)}/corrections/${turn}`);
    r.corrections = upd.corrections || [];
    onChange(r);
  } catch (e) {
    btn.disabled = false;
    toast(`Couldn't take it back: ${errText(e)}`, "error");
  }
}

// The section listing what's in effect. refresh() after a correction changes.
export function fixesSection() {
  const body = h("div", { class: "stt-fixes" });
  const el = h("section", {},
    h("h2", { class: "section-title", text: "Speech recognition fixes" }),
    h("p", { class: "muted", text: "Made from what you type under “What I actually said” on misheard reports. Benji uses them from its next turn, with no restart. A fix-up only changes a whole request it heard exactly, or a word that isn’t English, so it can’t rewrite an ordinary sentence." }),
    body);

  function draw(s) {
    clear(body);
    if (!s.fixes.length && !s.hotwords.length) {
      body.append(h("p", { class: "empty", text: "No fixes yet." }));
    }
    if (s.fixes.length) {
      const ul = h("ul", { class: "stt-fix-list" });
      for (const f of s.fixes) {
        const text = f.kind === "whole"
          ? ["When all it hears is ", q(f.heard), ", take it as ", q(f.said)]
          : ["Wherever it hears ", q(f.heard), ", take it as ", q(f.said)];
        const seen = f.count > 1 ? ` (${f.count} times)` : "";
        const x = h("button", { type: "button", class: "btn quiet small", text: "Remove" });
        x.addEventListener("click", () => remove(f.kind, f.heard, x));
        ul.append(h("li", {}, h("span", { class: "stt-fix-text" }, ...text, h("span", { class: "muted", text: seen })), x));
      }
      body.append(ul);
    }
    if (s.hotwords.length) {
      const chips = h("div", { class: "chips" });
      for (const w of s.hotwords) {
        const b = h("button", { type: "button", class: "chip-btn", "aria-label": `Remove hint ${w}`, title: "Remove this hint", text: `${w} ×` });
        b.addEventListener("click", () => remove("hotword", w, b));
        chips.append(b);
      }
      body.append(h("p", { class: "small", text: "Words Whisper is told to expect, besides Benji and Jarvis:" }), chips);
    }
    const d = s.dataset;
    const mins = d.seconds >= 60 ? `${(d.seconds / 60).toFixed(1)} min` : `${d.seconds} s`;
    body.append(h("p", { class: "small muted", text: `Fine-tuning data: ${d.clips} clip${d.clips === 1 ? "" : "s"} (${mins}) in ${d.folder}. A fine-tune of Whisper is worth trying at a few hundred clips (about ${d.worth_trying}); see tools/finetune_whisper.py.` }));
  }

  async function remove(kind, heard, btn) {
    btn.disabled = true;
    try { draw(await post("api/stt/remove", { kind, heard })); toast("Removed."); }
    catch (e) { btn.disabled = false; toast(`Couldn't remove it: ${errText(e)}`, "error"); }
  }

  async function refresh() {
    try { draw(await get("api/stt")); }
    catch (e) { clear(body).append(h("p", { class: "error-note", text: `Couldn't load the fixes: ${errText(e)}` })); }
  }

  refresh();
  return { el, refresh };
}
