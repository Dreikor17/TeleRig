/* TeleRig FT8 sending (the FT8 tab's Call / CQ): contacts made the way WSJT-X makes them, from this page,
 * on the same rules as PTT and an SSTV picture.
 *
 * The operator starts every contact: a click on Call (the station picked in the list, or typed) or on CQ.
 * From then on the page answers in the usual order, one message per 15 s slot, in the slots opposite the
 * other station's:
 *     Tx1  THEM ME GRID      (a call)            Tx6  CQ ME GRID   (CQ)
 *     Tx2  THEM ME -07       (their report)
 *     Tx3  THEM ME R-07      (theirs, ours received)
 *     Tx4  THEM ME RR73      (both received: the contact is made)
 *     Tx5  THEM ME 73
 * and moves on when the other station's answer is decoded (ft8.js tr:ft8, an early look at each slot so
 * the answer goes out in the very next slot). Without an answer the same message goes again. It stops by
 * itself: after RR73 (unless they ask again) or 73; after WATCHDOG transmissions with no click from the
 * operator (WSJT-X's TX watchdog); when a claim is refused or lost (another owner, STOP, a hidden tab, a
 * dropped connection, the radio out of USB / DATA-USB or out of an amateur band: the server checks every
 * slot, backend/ft8tx.py). Nothing here transmits without a click that started it, and nothing repeats
 * past the watchdog.
 *
 * One slot is one ptt claim ({action: "ptt", tx: true, ft8: true}): the server holds it for the slot only
 * (16.5 s at most). The audio (ft8-encode.js: the message's 79 tones, GFSK, 0.5 s of silence first as FT8 starts)
 * streams as the mic's 16 kHz frames on the TX path taken once for the whole contact (RadioAudio.txBegin),
 * the server forwarding it only while this tab owns TX with ptt (I10). A grant that comes late shifts the
 * message later (decoders take about 2 s); later than LATE_MS, the slot is skipped.
 *
 * When a contact is made it is logged (logbook.js, POST /api/me/log) if "Log each contact" is on: their
 * call and grid, both reports, the time, the dial + the audio frequency, this station's call and grid.
 *
 * Nothing here parses text as HTML.
 *
 * window.Ft8Tx = { busy(), wantsEarly(), summary(), next() }
 */
(function () {
  "use strict";
  if (typeof document === "undefined") return;
  const E = window.FT8Encode;
  const $ = (id) => document.getElementById(id);
  const pane = $("dmPaneFt8"), goBtn = $("ft8Call"), cqBtn = $("ft8Cq"), dxIn = $("ft8Dx"), nextSel = $("ft8Next");
  const statusEl = $("ft8TxStatus"), hzIn = $("ft8TxHz"), perSel = $("ft8TxPeriod"), gridIn = $("ft8Grid");
  const levelIn = $("ft8TxLevel"), levelVal = $("ft8TxLevelVal"), logChk = $("ft8AutoLog"), meEl = $("ft8TxMe");
  if (!E || !pane || !goBtn || !cqBtn || !dxIn || !nextSel || !statusEl) return;
  const tile = pane.closest ? pane.closest(".grid-stack-item") : null;

  const FS = 16000, SLOT_MS = 15000, LEAD_S = 0.5, TAIL_S = 0.26;
  const PICK_MS = 450;                   // the message is chosen this long before its slot
  const CLAIM_MS = 300;                  // ... and TX claimed this long before it
  const LATE_MS = 1500;                  // a grant later than this into the slot: the slot is skipped
  const WATCHDOG = 10;                   // transmissions after the operator's last click: then it stops
  const READY_MS = 5000, ANSWER_MS = 3000, END_MARGIN_MS = 100;
  const LEAD = Math.round(0.12 * FS), CHUNK = 1024, MAX_BURST = FS / 2, TICK_MS = 40;
  const HZ_MIN = 200, HZ_MAX = 2900;
  const KEY_HZ = "telerig.ft8.tx.hz", KEY_GRID = "telerig.ft8.grid", KEY_LEVEL = "telerig.ft8.tx.level",
        KEY_PER = "telerig.ft8.tx.period", KEY_LOG = "telerig.ft8.autolog";
  const ls = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (_) {} return null; };
  const ctl = () => window.RadioControl || null;
  const audio = () => window.RadioAudio || null;
  const tx = () => window.RadioTx || null;
  const TRo = () => window.TR || null;
  const state = () => { const c = ctl(); try { return (c && c.state()) || {}; } catch (_) { return {}; } };
  const say = (m) => { try { TRo().srLive(m); } catch (_) {} };
  const toast = (m, k) => { try { TRo().toast(m, k || "info"); } catch (_) {} };
  const can = () => { const t = TRo(); try { return !!(t && t.can && t.can("tx")); } catch (_) { return false; } };
  const owned = () => { const t = tx(); try { return !!(t && t.ownedPtt && t.ownedPtt()); } catch (_) { return false; } };
  const myCall = () => { try { return String(window.DigitalPanel.call() || "").toUpperCase(); } catch (_) { return ""; } };
  const myGrid = () => String((gridIn && gridIn.value) || "").trim();
  const grid4 = () => { const g = myGrid(); return /^[A-R]{2}[0-9]{2}/i.test(g) ? g.slice(0, 2).toUpperCase() + g.slice(2, 4) : ""; };
  const parity = (ms) => Math.round(ms / SLOT_MS) % 2;     // 0: :00 / :30, 1: :15 / :45
  function otherOwner() {
    const t = tx(), T = TRo();
    let o = null;
    try { o = t && t.owner ? t.owner() : null; } catch (_) { o = null; }
    if (!o) return null;
    try { if (T && T.isTxOwner && T.isTxOwner()) return null; } catch (_) {}
    return o;
  }
  function canPtt() {
    const st = state(), c = ctl();
    let list = [];
    try { list = (c && c.radios && c.radios()) || []; } catch (_) { list = []; }
    const p = list.find((x) => x && x.id === st.radio), cap = (p && p.capabilities) || {};
    return "ptt" in cap ? !!cap.ptt : true;
  }

  // ---- the settings, kept by this browser ----
  if (hzIn) {
    const v = +ls(KEY_HZ);
    hzIn.value = String(v >= HZ_MIN && v <= HZ_MAX ? v : 1500);
    hzIn.addEventListener("change", () => { const v2 = clampHz(+hzIn.value); hzIn.value = String(v2); ls(KEY_HZ, String(v2)); touch(); render(); });
  }
  const clampHz = (v) => Math.max(HZ_MIN, Math.min(HZ_MAX, Math.round(v) || 1500));
  const txHz = () => clampHz(+(hzIn && hzIn.value));
  if (gridIn) {
    gridIn.value = ls(KEY_GRID) || "";
    gridIn.addEventListener("input", () => { ls(KEY_GRID, gridIn.value.trim()); fillNext(); render(); });
  }
  if (perSel) {
    const v = ls(KEY_PER);
    if (v === "0" || v === "1" || v === "auto") perSel.value = v;
    perSel.addEventListener("change", () => { ls(KEY_PER, perSel.value); });
  }
  if (logChk) {
    logChk.checked = ls(KEY_LOG) !== "0";
    logChk.addEventListener("change", () => ls(KEY_LOG, logChk.checked ? "1" : "0"));
  }
  if (levelIn) {
    const v = +ls(KEY_LEVEL);
    if (v >= 5 && v <= 100) levelIn.value = String(v);
    const show = () => {
      if (levelVal) levelVal.textContent = levelIn.value + "%";
      const lo = +levelIn.min || 0, hi = +levelIn.max || 100;
      levelIn.style.setProperty("--p", Math.round((levelIn.value - lo) / (hi - lo) * 100) + "%");
    };
    levelIn.addEventListener("input", () => { ls(KEY_LEVEL, levelIn.value); show(); });
    show();
  }
  const level = () => Math.max(5, Math.min(100, +(levelIn && levelIn.value) || 50)) / 100;

  // ---- the contact ----
  // q: the contact being made (or set up): dx their call, grid theirs, sent / rcvd the reports, idx the
  // message sent next (1..6), per the slot parity sent in, on the time it began, done after RR73 / 73,
  // again: they asked for RR73 again, logged
  let q = fresh("");
  let active = false;                    // sending: the operator's Call / CQ until it stops
  let sinceClick = 0;                    // transmissions since the operator's last click (the watchdog)
  let note = "";
  const seen = new Set();                // "slot|message" already acted on (an early and a full decode)
  const rpt = (snr) => { const n = Math.max(-30, Math.min(49, Math.round(+snr || 0))); return (n < 0 ? "-" : "+") + String(Math.abs(n)).padStart(2, "0"); };
  const isGrid = (t) => /^[A-R]{2}[0-9]{2}$/.test(t) && t !== "RR73";
  const isRpt = (t) => /^[+-][0-9]{2}$/.test(t);
  const isRRpt = (t) => /^R[+-][0-9]{2}$/.test(t);
  const bare = (w) => String(w || "").replace(/[<>]/g, "");
  const same = (w, c) => { const b = bare(w); return !!c && (b === c || b.split("/").includes(c)); };
  const isCall = (w) => /^[A-Z0-9/<>]{3,}$/.test(w) && /[0-9]/.test(w) && /[A-Z]/.test(bare(w));
  function msg(i) {
    const me = myCall(), g = grid4(), dx = q.dx;
    switch (i) {
      case 1: return dx && me ? (dx + " " + me + (g ? " " + g : "")) : "";
      case 2: return dx && me ? dx + " " + me + " " + q.sent : "";
      case 3: return dx && me ? dx + " " + me + " R" + q.sent : "";
      case 4: return dx && me ? dx + " " + me + " RR73" : "";
      case 5: return dx && me ? dx + " " + me + " 73" : "";
      case 6: return me ? "CQ " + me + (g ? " " + g : "") : "";
    }
    return "";
  }
  function fillNext() {                  // the six messages, the next one chosen
    if (!nextSel) return;
    while (nextSel.firstChild) nextSel.removeChild(nextSel.firstChild);
    for (let i = 1; i <= 6; i++) {
      const o = document.createElement("option");
      o.value = String(i);
      o.textContent = "Tx" + i + "  " + (msg(i) || "—");
      o.disabled = !msg(i);
      nextSel.appendChild(o);
    }
    nextSel.value = String(q.idx);
  }
  nextSel.addEventListener("change", () => { const i = +nextSel.value; if (i >= 1 && i <= 6 && msg(i)) { q.idx = i; q.again = false; } touch(); render(); });
  dxIn.addEventListener("input", () => {
    const v = dxIn.value.trim().toUpperCase();
    if (v !== q.dx) { q = fresh(v); q.idx = v ? 1 : 6; }
    touch(); fillNext(); render();
  });
  // fixed: our report went out (Tx2 / Tx3), so it stays as sent
  function fresh(dx) { return { dx: dx || "", grid: "", sent: "-10", fixed: false, rcvd: "", idx: dx ? 1 : 6, per: null, on: 0, again: false, logged: false, sent4: false }; }
  const touch = () => { sinceClick = 0; };

  // a message the other station sent us: the next message, as WSJT-X's sequence has it
  function answer(extra, snr) {
    if (snr !== undefined && !q.fixed) q.sent = rpt(snr);
    if (isRRpt(extra)) { q.rcvd = extra.slice(1); if (q.idx === 4 && q.sent4) q.again = true; q.idx = 4; }
    else if (isRpt(extra)) { q.rcvd = extra; q.idx = 3; }
    else if (extra === "RR73" || extra === "RRR") { q.idx = 5; }
    else if (extra === "73") { if (q.idx >= 4 || q.rcvd) { finishQso("73 received"); return; } }
    else { if (isGrid(extra)) q.grid = extra; if (q.idx === 6 || q.idx === 1) q.idx = 2; }
  }
  // the decoded messages of a slot (ft8.js tr:ft8): one addressed to this station moves the contact on
  document.addEventListener("tr:ft8", (e) => {
    const d = (e && e.detail) || {}, me = myCall();
    if (!active || !me || !Array.isArray(d.decodes)) return;
    for (const m of d.decodes.slice().sort((a, b) => b.snr - a.snr)) {
      const key = d.start + "|" + m.text;
      if (seen.has(key)) continue;
      const w = String(m.text || "").trim().split(/\s+/);
      if (w.length < 2 || !same(w[0], me)) continue;
      const de = bare(w[1]), extra = w[2] || "";
      if (q.dx && !same(w[1], q.dx)) continue;
      if (!q.dx) {                                          // an answer to our CQ: the first one is worked
        if (q.idx !== 6 || !isCall(w[1])) continue;
        q.dx = de; q.on = Math.floor(Date.now() / 1000);
        dxIn.value = de;
      }
      seen.add(key);
      if (seen.size > 200) seen.delete(seen.values().next().value);
      q.per = 1 - parity(d.start);
      answer(extra, m.snr);
      fillNext(); refresh(); render();
    }
  });
  // the contact moved on after this slot's message was made: make it again, if nothing of it is on the air yet
  function refresh() {
    if (!slot || !active || slot.idx === q.idx) return;
    if (slot.phase === "air" && slot.sent > LEAD_S * FS - 2 * LEAD) return;   // its tones are going out
    const text = msg(q.idx), tones = text ? E.message(text) : null;
    if (!tones) return;
    slot.pcm = E.synth(tones, slot.hz, FS, level(), LEAD_S, TAIL_S);
    slot.text = text; slot.idx = q.idx;
  }
  // a click on a message in the list (ft8.js tr:ft8pick): who to call, and in which slots
  document.addEventListener("tr:ft8pick", (e) => {
    const d = (e && e.detail) || {}, me = myCall();
    const w = String(d.text || "").trim().split(/\s+/);
    if (!w.length || !w[0]) return;
    let dx = "", grid = "", extra = null;
    if (w[0] === "CQ") {                                   // CQ CALL [GRID] or CQ MOD CALL [GRID]
      const rest = w.slice(1);
      const ci = rest.length >= 2 && !isGrid(rest[1]) && isCall(rest[1]) ? 1 : 0;
      dx = bare(rest[ci] || ""); grid = isGrid(rest[ci + 1] || "") ? rest[ci + 1] : "";
    } else if (w.length >= 2) {
      dx = bare(w[1]);                                     // the sender
      if (me && same(w[0], me)) extra = w[2] || "";        // they called us: carry on from their message
      else if (isGrid(w[2] || "")) grid = w[2];
    }
    if (!dx || !isCall(dx) || (me && dx === me)) return;
    if (dx !== q.dx || !active) q = fresh(dx);
    q.grid = grid || q.grid;
    q.per = 1 - parity(+d.start || Date.now());
    if (!q.fixed) q.sent = rpt(d.snr);
    if (!q.on) q.on = Math.floor(Date.now() / 1000);
    if (extra !== null) answer(extra, d.snr);
    dxIn.value = dx;
    touch(); fillNext();
    if (d.go && !active) start(); else render();
  });

  // ---- the TX path and the slots ----
  let path = "off";                      // off | opening | ready
  let pathTimer = 0;
  let slot = null;                       // { T, text, pcm, phase: claim | air | done, t0, sent, timer }
  let handled = 0;                       // the last slot start acted on
  function blocked() {
    const st = state();
    if (!can()) return "Only operators can send.";
    if (!st.connected) return "Connect a radio to send.";
    if (!canPtt()) return "This radio can't be keyed from TeleRig.";
    if (!/^(USB|DATA-USB)$/.test(st.mode_name || "")) return "Set the radio to USB or DATA-USB to send FT8.";
    if (!myCall()) return "Type your callsign in CW's Your call field first.";
    const o = otherOwner();
    if (o) return "Busy: " + (o.external ? "the radio's front panel" : (o.user || "someone")) + " is transmitting.";
    try { if (window.SstvTx && window.SstvTx.busy()) return "A picture is being sent."; } catch (_) {}
    return "";
  }
  function start(cq) {
    const why = blocked();
    if (why) { note = why; render(); return; }
    if (cq) {
      q = fresh("");
      dxIn.value = "";
      const nextT = Math.ceil((Date.now() + CLAIM_MS + 100) / SLOT_MS) * SLOT_MS;
      const pv = perSel ? perSel.value : "auto";
      q.per = pv === "0" ? 0 : pv === "1" ? 1 : parity(nextT);
      q.idx = 6;
    } else {
      if (!q.dx) { note = "Pick a station in the list, or type their call, then press Call."; render(); return; }
      if (q.per === null) {                                // a typed call: its slots aren't known, CQ's choice
        const nextT = Math.ceil((Date.now() + CLAIM_MS + 100) / SLOT_MS) * SLOT_MS;
        const pv = perSel ? perSel.value : "auto";
        q.per = pv === "0" ? 0 : pv === "1" ? 1 : parity(nextT);
      }
      if (!q.on) q.on = Math.floor(Date.now() / 1000);
    }
    if (!msg(q.idx)) { note = "That message can't be made: check your call and grid."; render(); return; }
    if (!E.pack(msg(q.idx))) { note = "That message is too long for FT8."; render(); return; }
    active = true; sinceClick = 0; note = "";
    openPath();
    fillNext(); render();
  }
  function openPath() {
    if (path !== "off") return;
    const A = audio();
    if (!A || !A.txBegin || !A.txPush || !A.txEnd || !ctl()) { stop("Sending needs the radio's audio path, which is not available here."); return; }
    if (!A.txBegin()) { stop("The radio's TX audio is busy in this tab."); return; }
    path = "opening";
    clearTimeout(pathTimer);
    pathTimer = setTimeout(() => { if (path === "opening") stop("Nothing sent: the radio's TX audio did not open."); }, READY_MS);
  }
  function closePath() {
    clearTimeout(pathTimer);
    if (path === "off") return;
    path = "off";
    const A = audio();
    try { if (A && A.txEnd) A.txEnd(); } catch (_) {}
  }
  function releasePtt() {
    const t = tx(), c = ctl();
    if (!c) return;
    if (owned()) c.send({ action: "ptt", tx: false });
    else if (t && t.ownedOrPending && t.ownedOrPending()) c.send({ action: "ptt", tx: false, auto: true });
  }
  function stop(why) {                   // every way out: unkeyed, the path given back, the contact kept
    if (slot && slot.timer) clearInterval(slot.timer);
    if (slot && (slot.phase === "claim" || slot.phase === "air")) releasePtt();
    slot = null;
    active = false;
    closePath();
    note = why || "";
    if (why) say(why);
    render();
  }
  function finishQso(why) {
    logQso();
    stop("Contact with " + q.dx + " done" + (why ? " (" + why + ")" : "") + ".");
    q.idx = 6;
  }
  // the slot loop: choose, claim, send, release
  function loop() {
    if (!active) return;
    const now = Date.now();
    if (slot) return;                                       // one slot at a time
    if (path !== "ready") return;
    // the next slot of ours (q.per) that hasn't been acted on, from just under way to ahead
    let T = Math.ceil((now - LATE_MS + CLAIM_MS) / SLOT_MS) * SLOT_MS;
    if (parity(T) !== q.per) T += SLOT_MS;
    if (T <= handled) T += 2 * SLOT_MS;
    if (T - now > PICK_MS) return;
    handled = T;
    // the message for this slot
    if (q.idx === 4 && q.sent4 && !q.again) { finishQso("RR73 sent"); return; }
    if (sinceClick >= WATCHDOG) { stop("Stopped after " + WATCHDOG + " transmissions without a click: press " + (q.dx ? "Call" : "CQ") + " to go on."); return; }
    const why = blocked();
    if (why) { stop("Stopped: " + why); return; }
    const text = msg(q.idx), tones = text ? E.message(text) : null;
    if (!tones) { stop("Stopped: that message can't be sent."); return; }
    const pcm = E.synth(tones, txHz(), FS, level(), LEAD_S, TAIL_S);
    slot = { T, text, idx: q.idx, hz: txHz(), pcm, phase: "wait", t0: 0, sent: 0, timer: 0 };
    const wait = Math.max(0, T - CLAIM_MS - Date.now());
    slot.timer = setTimeout(claim, wait);
    render();
  }
  function claim() {
    if (!slot || !active) return;
    slot.timer = 0;
    slot.phase = "claim";
    const ok = ctl().send({ action: "ptt", tx: true, ft8: true });   // the only claim this file ever sends
    if (!ok) { stop("Stopped: the claim could not be sent (is the tab in the background?)."); return; }
    slot.timer = setTimeout(() => { if (slot && slot.phase === "claim") { releasePtt(); stop("Stopped: no answer from the server."); } }, ANSWER_MS);
    render();
  }
  function goAir() {
    clearTimeout(slot.timer);
    const now = Date.now();
    // sample 0 is LEAD_S before the first tone: on time, at the slot's start; a late grant moves it all later
    slot.t0 = Math.max(slot.T, now + 100 - LEAD_S * 1000);
    if (slot.t0 - slot.T > LATE_MS) { releasePtt(); const s = slot; slot = null; note = "The " + hhmmss(s.T) + " slot was missed (TX came too late); the next one is used."; render(); return; }
    slot.phase = "air";
    slot.sent = 0;
    slot.timer = setInterval(tick, TICK_MS);
    tick();
  }
  function tick() {
    if (!slot || slot.phase !== "air") return;
    if (!owned()) { stop("Stopped: the transmission ended before the message did."); return; }
    const A = audio(), total = slot.pcm.length, el = Date.now() - slot.t0;
    if (el < -LEAD * 1000 / FS) return;
    const due = Math.min(total, Math.floor((el * FS) / 1000) + LEAD);
    if (slot.sent === 0 && el > 0) slot.sent = Math.min(total, Math.floor((el * FS) / 1000));   // silence already past
    let n = 0;
    while (slot.sent < due && n < MAX_BURST) {
      const k = Math.min(CHUNK, due - slot.sent, MAX_BURST - n);
      A.txPush(slot.pcm.subarray(slot.sent, slot.sent + k));
      slot.sent += k; n += k;
    }
    if (slot.sent >= total && el >= (total * 1000) / FS + END_MARGIN_MS) {
      const s = slot;
      clearInterval(s.timer);
      releasePtt();
      slot = null;
      sinceClick++;
      try { window.Ft8Panel && window.Ft8Panel.noteTx(s.T, s.text, s.hz); } catch (_) {}
      if (s.idx === 2 || s.idx === 3) q.fixed = true;
      if (s.idx === 4) { q.sent4 = true; q.again = false; logQso(); }
      if (s.idx === 5) { finishQso("73 sent"); return; }
    }
    render();
  }
  const pad = (n) => String(n).padStart(2, "0");
  const hhmmss = (ms) => { const d = new Date(ms); return pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds()); };

  // ---- the log ----
  async function logQso() {
    if (q.logged || !q.dx || !(logChk ? logChk.checked : true)) return;
    q.logged = true;
    const st = state(), dial = +(st.tx_freq || st.freq) || 0;
    const qso = { call: q.dx, on: q.on || Math.floor(Date.now() / 1000), off: Math.floor(Date.now() / 1000),
                  hz: Math.round(dial + (slot ? slot.hz : txHz())), mode: "FT8", sent: q.sent };
    if (q.rcvd) qso.rcvd = q.rcvd;
    if (q.grid) qso.grid = q.grid;
    const me = myCall(); if (/^[A-Z0-9/]{3,16}$/.test(me)) qso.my_call = me;
    const g = myGrid(); if (/^[A-R]{2}[0-9]{2}([A-X]{2})?$/i.test(g)) qso.my_grid = g;
    if (st.radio) qso.radio = st.radio;
    try {
      const L = window.Logbook;
      if (!L || !L.add) throw new Error("The logbook is not available on this page.");
      const j = await L.add(qso);
      toast(j && j.dup ? q.dx + " was logged already." : "Logged " + q.dx + ".", "info");
    } catch (err) {
      q.logged = false;
      toast("Not logged: " + ((err && err.message) || "the logbook refused it") + ".", "error");
    }
  }

  // ---- events from app.js ----
  document.addEventListener("tr:mic", (e) => {
    const m = (e && e.detail) || {};
    if (path === "opening" && m.ready) { clearTimeout(pathTimer); path = "ready"; render(); }
  });
  document.addEventListener("tr:error", (e) => {
    const code = String(((e && e.detail) || {}).code || "");
    if (path === "opening" && code.indexOf("tx_") === 0) stop("Nothing sent: " + (((e.detail || {}).message) || "the radio's TX audio could not open."));
  });
  document.addEventListener("tr:tx", () => {
    if (slot && slot.phase === "claim" && owned()) { goAir(); return; }
    if (slot && slot.phase === "air" && !owned()) { stop("Stopped: the transmission ended before the message did."); return; }
    render();
  });
  document.addEventListener("tr:busy", (e) => {
    const m = (e && e.detail) || {};
    if (!slot || slot.phase !== "claim" || m.action !== "ptt") return;
    stop("Stopped: " + (m.owner === "FRONT PANEL" ? "the radio's front panel" : (m.owner || "someone")) + " is transmitting.");
  });
  document.addEventListener("tr:denied", (e) => {
    const m = (e && e.detail) || {};
    if (!slot || slot.phase !== "claim" || m.action !== "ptt") return;
    stop(m.reason === "out_of_band" ? "Stopped: FT8 goes out only in USB or DATA-USB, inside an amateur band."
                                    : "Stopped: the server refused (" + (m.reason || "denied") + ").");
  });
  document.addEventListener("tr:call", () => { fillNext(); render(); });

  goBtn.addEventListener("click", () => { if (active) { stop("Stopped."); return; } touch(); start(false); });
  cqBtn.addEventListener("click", () => { if (active) { stop("Stopped."); return; } touch(); start(true); });

  // ---- what the panel shows ----
  function setStatus(t) { if (statusEl.textContent !== t) statusEl.textContent = t; }
  function render() {
    const me = myCall();
    if (meEl) meEl.textContent = me || "—";
    goBtn.textContent = active ? "STOP" : (q.dx ? "Call " + q.dx : "Call");
    goBtn.classList.toggle("on", !!(slot && slot.phase === "air"));
    goBtn.classList.toggle("stop", active);
    cqBtn.hidden = active;
    goBtn.disabled = !active && !!blocked();
    cqBtn.disabled = !!blocked();
    if (nextSel && nextSel.value !== String(q.idx)) nextSel.value = String(q.idx);
    if (tile) tile.classList.toggle("ft8-on-air", !!(slot && slot.phase === "air"));
    if (active) {
      const per = q.per === 0 ? ":00/:30" : ":15/:45";
      if (path !== "ready") { setStatus("Opening the radio's TX audio…"); return; }
      if (slot && slot.phase === "air") { setStatus("On the air: " + slot.text + " at " + slot.hz + " Hz."); return; }
      if (slot) { setStatus("Next: " + slot.text + " at " + hhmmss(slot.T) + "."); return; }
      setStatus((q.dx ? "Working " + q.dx : "Calling CQ") + " in the " + per + " slots. Next: " + msg(q.idx) +
                " (" + sinceClick + " of " + WATCHDOG + " before it stops).");
      return;
    }
    const why = blocked();
    setStatus(note || why || (q.dx ? "Ready to call " + q.dx + "." : "Click a message to answer it, or press CQ."));
  }
  setInterval(loop, 50);
  setInterval(() => { if (!active) render(); }, 1000);
  fillNext();
  render();

  window.Ft8Tx = {
    busy: () => active,
    wantsEarly: () => active,
    next: () => msg(q.idx),
    summary: () => (slot && slot.phase === "air" ? "TX " + slot.text : active ? "FT8 " + (q.dx || "CQ") : ""),
  };
})();
