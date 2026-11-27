// Wake word: record the owner's own clips (on the Benji machine's mic, through the voice hooks),
// play and delete them, set each phrase's threshold, and retrain the models.
import { h, clear, toast, errText, timeAgo, clock } from "./util.js";
import { get, post, del } from "./api.js";

const TIPS = {
  hey_benji: [
    "Say “Hey Benji” once per clip, the way you would to wake it.",
    "Vary it: near the mic and across the room, quiet and loud, quick and slow, tired and cheerful.",
    "A few with music or the TV on help too.",
  ],
  benji: [
    "Just “Benji”, the way you’d call it without the “Hey”.",
    "Vary distance, loudness, tone and speed, as for Hey Benji.",
  ],
  not_wake: [
    "Near-misses: “Benjamin”, “Benny”, “hey Ben”, “Ben, did you…”, “binge”, “bend”.",
    "Normal talk too: a sentence on the phone, reading something aloud, talking to someone in the room.",
    "These teach the model what must not wake Benji.",
  ],
};
const SCORE_LABEL = { hey_benji: "Hey Benji", benji: "Benji", hey_jarvis: "Hey Jarvis" };

function pct(n, d) { return Math.max(0, Math.min(1, d ? n / d : 0)); }

export function mount(root, { store }) {
  let data = null;
  let loadError = null;
  let phrase = "hey_benji";
  let recording = false;
  let alive = true;
  let stream = null;
  let lastClip = null;

  const counts = h("div", { class: "tiles wake-counts" });
  const seg = h("div", { class: "seg", role: "group", "aria-label": "Phrase to record" });
  const recBtn = h("button", { type: "button", class: "report-btn wake-rec" },
    h("span", { class: "report-label", text: "Record" }), h("span", { class: "report-sub", text: "Press, then say it" }));
  const stopBtn = h("button", { type: "button", class: "btn", text: "Stop", disabled: true });
  const bar = h("div", { class: "meter-fill" });
  const meter = h("div", { class: "meter", role: "meter", "aria-label": "Microphone level", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": "0" }, bar);
  const recNote = h("p", { class: "muted small", "aria-live": "polite" });
  const tips = h("ul", { class: "wake-tips" });
  const clipList = h("div", { class: "wake-clips" });
  const clipsTitle = h("h2", { class: "section-title" });
  const models = h("div", {});
  const retrainBox = h("div", {});
  const retrainLog = h("pre", { class: "job-out", "aria-label": "Retrain output", hidden: true });
  const reportBox = h("div", {});

  root.append(h("h1", { text: "Wake word" }),
    h("p", { class: "lede", text: "Record yourself saying the wake words so the models learn your voice; your clips count for more than the made-up ones when it retrains. Recording uses the Benji machine’s microphone (the one Benji listens on), so stand where you normally talk to it. Nothing you say while recording wakes Benji." }),
    counts,
    h("section", { class: "card" }, h("h2", { text: "Record a clip" }),
      h("div", { class: "row wake-pick" }, seg),
      tips,
      h("div", { class: "row wake-rec-row" }, recBtn, stopBtn),
      meter, recNote),
    clipsTitle, clipList,
    h("h2", { class: "section-title", text: "Models and thresholds" }), models,
    h("h2", { class: "section-title", text: "Retrain" }),
    h("section", { class: "card" }, retrainBox, retrainLog, reportBox));

  recBtn.addEventListener("click", record);
  stopBtn.addEventListener("click", async () => {
    stopBtn.disabled = true;
    try { await post("api/wake/record/stop"); } catch (e) { /* it ended by itself meanwhile */ }
  });

  function phraseInfo(id) { return data ? data.phrases.find((p) => p.id === id) : null; }

  function drawCounts() {
    clear(counts);
    if (!data) return;
    for (const p of data.phrases) {
      const fill = h("div", { class: "meter-fill", vars: { "--level": String(pct(p.count, p.target)) } });
      counts.append(h("div", { class: `tile${p.id === phrase ? " on" : ""}` },
        h("div", { class: "tile-label", text: p.label }),
        h("div", { class: "tile-value", text: String(p.count) }),
        h("div", { class: "tile-sub", text: p.count >= p.target ? `target ${p.target} reached` : `of about ${p.target}` }),
        h("div", { class: "meter wake-count-meter", "aria-hidden": "true" }, fill)));
    }
  }

  function drawPicker() {
    clear(seg);
    for (const p of data ? data.phrases : []) {
      const b = h("button", { type: "button", class: p.id === phrase ? "on" : "", "aria-pressed": String(p.id === phrase), text: p.label, disabled: recording });
      b.addEventListener("click", () => { phrase = p.id; draw(); });
      seg.append(b);
    }
    clear(tips);
    for (const t of TIPS[phrase] || []) tips.append(h("li", { text: t }));
  }

  function drawRecorder() {
    const live = store.conn === "ok" && store.hooks;
    recBtn.disabled = recording || !live || !data;
    recBtn.classList.toggle("pressed", recording);
    recBtn.querySelector(".report-sub").textContent = recording ? "Listening… stops when you do" : "Press, then say it";
    recBtn.querySelector(".report-label").textContent = recording ? "Recording" : `Record “${(phraseInfo(phrase) || {}).label || ""}”`;
    stopBtn.disabled = !recording;
    if (!live && !recording) recNote.textContent = "Benji’s voice hooks aren’t live, so there’s no microphone to record from. Start or restart Benji on the Home page.";
    else if (data && data.muted) recNote.textContent = "The mic is muted: unmute it on the Home page first.";
    else if (!recording && lastClip) recNote.textContent = lastClip;
    else if (!recording) recNote.textContent = "Press Record, wait a moment, say it once, then stay quiet: it stops by itself.";
  }

  function drawLevel() {
    const live = store.conn === "ok" && store.hooks;
    const l = live ? Math.min(1, Math.sqrt(store.level.rms || 0) * 1.6) : 0;
    bar.style.setProperty("--level", String(l));
    meter.setAttribute("aria-valuenow", String(Math.round(l * 100)));
    meter.classList.toggle("off", !live);
  }

  function scoresText(scores) {
    const bits = Object.entries(scores || {}).filter(([k]) => SCORE_LABEL[k]).map(([k, v]) => `${SCORE_LABEL[k]} ${Number(v).toFixed(2)}`);
    return bits.length ? `Scored: ${bits.join(", ")}` : "";
  }

  function clipCard(c) {
    const del_ = h("button", { type: "button", class: "btn quiet danger-text", text: "Delete" });
    del_.addEventListener("click", () => removeClip(c, del_));
    return h("article", { class: "report wake-clip", "data-id": c.id },
      h("header", { class: "report-head" },
        h("h3", { text: c.seconds != null ? `${c.seconds.toFixed(1)} s` : "Clip" }),
        h("span", { class: "muted", title: clock(c.t), text: timeAgo(c.t) }), del_),
      h("audio", { controls: true, preload: "none", src: `api/wake/clips/${encodeURIComponent(c.phrase)}/${encodeURIComponent(c.id)}/audio`, "aria-label": `Clip from ${clock(c.t)}` }),
      scoresText(c.scores) ? h("p", { class: "muted small", text: scoresText(c.scores) }) : null);
  }

  function drawClips() {
    clear(clipList);
    const info = phraseInfo(phrase);
    clipsTitle.textContent = info ? `Clips: ${info.label} (${info.count})` : "Clips";
    if (loadError) { clipList.append(h("p", { class: "error-note", text: `Couldn’t load the clips: ${loadError}` })); return; }
    if (!data) return;
    const mine = data.clips.filter((c) => c.phrase === phrase);
    if (!mine.length) clipList.append(h("p", { class: "empty", text: "No clips of this one yet. Record some above." }));
    for (const c of mine) clipList.append(clipCard(c));
  }

  function slider(p) {
    const th = p.threshold;
    const out = h("output", { class: "wake-th-value", text: th.value.toFixed(2) });
    const input = h("input", { type: "range", min: "0.05", max: "0.99", step: "0.01", value: String(th.value), "aria-label": `${p.label} threshold`, disabled: th.pinned });
    input.addEventListener("input", () => { out.textContent = Number(input.value).toFixed(2); });
    input.addEventListener("change", async () => {
      try {
        const res = await post("api/wake/threshold", { phrase: p.id, value: Number(input.value) });
        p.threshold = res.thresholds[p.id];
        if (p.id === "hey_benji") phraseInfo("benji").threshold = res.thresholds.benji;
        toast(`${p.label} now needs ${Number(input.value).toFixed(2)}. Benji uses it within a few seconds.`);
        drawModels();
      } catch (e) { toast(`Couldn’t save the threshold: ${errText(e)}`, "error"); }
    });
    const notes = [];
    if (th.pinned) notes.push(`Pinned by WAKE_THRESHOLD_${p.id.toUpperCase()} in .env: remove it there to use this slider.`);
    if (th.effective !== th.value) notes.push(`Benji uses ${th.effective.toFixed(2)}: bare Benji never needs less than Hey Benji.`);
    return h("div", { class: "wake-th" }, h("label", { text: "Threshold (higher: fewer false wakes, more misses)" }),
      h("div", { class: "row" }, input, out),
      ...notes.map((n) => h("p", { class: "muted small", text: n })));
  }

  function drawModels() {
    clear(models);
    if (!data) return;
    for (const p of data.phrases.filter((x) => x.threshold)) {
      const m = p.model || {};
      const chip = m.installed ? h("span", { class: "chip ok", text: "Trained model" }) : h("span", { class: "chip warn", text: "Stand-in (Vosk)" });
      const sub = m.installed ? `Installed ${timeAgo(m.t)}${m.previous ? "; the one before is kept" : ""}.`
        : "No model yet: Vosk listens for it meanwhile (a bare “Benji” is also checked by Whisper). The threshold applies once a model is installed.";
      models.append(h("section", { class: "card" }, h("header", { class: "report-head" }, h("h3", { text: p.label }), chip),
        h("p", { class: "muted small", text: sub }), slider(p)));
    }
    models.append(h("p", { class: "muted small", text: `Hey Jarvis still works as a fallback, at ${Number(data.hey_jarvis_threshold).toFixed(2)} (the Wake word sensitivity setting).` }));
  }

  function reportView(rep) {
    if (!rep) return null;
    const val = (...keys) => { for (const k of keys) if (rep[k] != null) return rep[k]; return null; };
    const recall = val("recall"), fa = val("false_accepts_per_hour", "fa_per_hour", "false_accepts_hour"), th = val("threshold"), inst = val("installed");
    const bits = [];
    if (val("phrase")) bits.push(["Phrase", SCORE_LABEL[rep.phrase] || rep.phrase]);
    if (recall != null) bits.push(["Recall", `${(Number(recall) * 100).toFixed(1)}% of wake clips heard`]);
    if (fa != null) bits.push(["False accepts", `${Number(fa).toFixed(2)} per hour`]);
    if (th != null) bits.push(["Threshold", Number(th).toFixed(2)]);
    if (inst != null) bits.push(["Installed", inst ? "yes" : "no (not better than the current model)"]);
    const raw = h("details", { class: "ctx" }, h("summary", { text: "Whole report" }), h("pre", { class: "job-out", text: JSON.stringify(rep, null, 2) }));
    return h("div", { class: "wake-report" }, h("h3", { text: "Latest report" }),
      h("dl", {}, ...bits.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })])), raw);
  }

  function drawRetrain() {
    clear(retrainBox); clear(reportBox);
    if (!data) return;
    const r = data.retrain;
    if (!r.available) {
      retrainBox.append(h("p", { class: "warn-text", text: `The trainer isn’t installed yet (${r.command} doesn’t exist), so retraining isn’t possible from here. Your clips are kept for when it is.` }));
    }
    const row = h("div", { class: "btn-row" });
    for (const [which, label] of [["hey_benji", "Retrain Hey Benji"], ["benji", "Retrain Benji"], ["all", "Retrain both"]]) {
      const b = h("button", { type: "button", class: which === "all" ? "btn primary" : "btn", text: label, disabled: !r.available || r.running });
      b.addEventListener("click", () => retrain(which));
      row.append(b);
    }
    retrainBox.append(row, h("p", { class: "muted small", text: r.running ? `Retraining ${r.current ? SCORE_LABEL[r.current] : ""}… it can take a while; you can leave this page.`
      : "Retraining uses every clip here plus made-up voices, and installs the new model only if it’s no worse than the current one. One at a time." }));
    for (const res of r.results || []) {
      retrainBox.append(h("p", { class: res.exit === 0 ? "good-text small" : "warn-text small",
        text: `${SCORE_LABEL[res.phrase] || res.phrase}: ${res.exit === 0 ? "finished" : `failed (exit ${res.exit})`}` }));
    }
    const lines = r.lines || [];
    retrainLog.hidden = !lines.length;
    if (lines.length && !stream) { retrainLog.textContent = lines.join("\n"); retrainLog.scrollTop = retrainLog.scrollHeight; }
    const rep = reportView(r.report);
    if (rep) reportBox.append(rep);
    if (r.running && !stream) follow();
  }

  function draw() { drawCounts(); drawPicker(); drawRecorder(); drawClips(); drawModels(); drawRetrain(); }

  async function load() {
    try { data = await get("api/wake"); loadError = null; } catch (e) { loadError = errText(e); }
    if (alive) draw();
  }

  async function record() {
    if (recording) return;
    recording = true;
    lastClip = null;
    const label = (phraseInfo(phrase) || {}).label;
    recNote.textContent = `Listening: say “${label}” now.`;
    drawPicker(); drawRecorder();
    try {
      const res = await post("api/wake/record", { phrase });
      const c = res.clip;
      const sc = scoresText(c.scores);
      lastClip = `Saved a ${c.seconds.toFixed(1)} s clip of “${label}”.${sc ? ` ${sc}.` : ""} Listen to it below; delete it if it’s cut off or wrong.`;
      if (data) { data.clips.unshift(c); const p = phraseInfo(c.phrase); if (p) p.count += 1; }
    } catch (e) {
      lastClip = `Not saved: ${errText(e)}`;
      toast(lastClip, "error");
    }
    recording = false;
    if (alive) draw();
  }

  async function removeClip(c, btn) {
    btn.disabled = true;
    try {
      await del(`api/wake/clips/${encodeURIComponent(c.phrase)}/${encodeURIComponent(c.id)}`);
      data.clips = data.clips.filter((x) => !(x.id === c.id && x.phrase === c.phrase));
      const p = phraseInfo(c.phrase); if (p) p.count -= 1;
      draw();
      toast("Clip deleted.");
    } catch (e) { btn.disabled = false; toast(`Couldn’t delete: ${errText(e)}`, "error"); }
  }

  async function retrain(which) {
    try {
      await post("api/wake/retrain", { phrase: which });
      data.retrain.running = true;
      data.retrain.results = [];
      retrainLog.textContent = "";
      drawRetrain();
      follow();
    } catch (e) { toast(`Couldn’t start retraining: ${errText(e)}`, "error"); }
  }

  function follow() {
    if (stream) stream.close();
    retrainLog.hidden = false;
    stream = new EventSource("api/wake/retrain/stream");
    stream.onmessage = (m) => {
      let ev;
      try { ev = JSON.parse(m.data); } catch { return; }
      if (ev.type === "state") {
        retrainLog.textContent = (ev.lines || []).join("\n");
      } else if (ev.type === "line") {
        retrainLog.textContent += (retrainLog.textContent ? "\n" : "") + ev.line;
      }
      retrainLog.scrollTop = retrainLog.scrollHeight;
      if (ev.type === "done" || (ev.type === "state" && !ev.running)) {
        stream.close(); stream = null;
        if (ev.type === "done") toast("Retraining finished.");
        load();
      }
    };
    stream.onerror = () => { if (stream && stream.readyState === EventSource.CLOSED) { stream = null; } };
  }

  const off = store.on((w) => {
    if (w === "level") drawLevel();
    if (w === "status" || w === "conn") { drawRecorder(); drawLevel(); }
  });
  draw(); drawLevel(); load();
  return () => { alive = false; off(); if (stream) stream.close(); };
}
