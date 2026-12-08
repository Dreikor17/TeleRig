/* TeleRig FT8 sending (the FT8 tab's Send / CQ): contacts made the way WSJT-X and OpenX6X00 make them, from
 * this page, on the same rules as PTT and an SSTV picture. What to send next is ft8-qso.js's (the sequence);
 * this file sends it, one message a slot, and logs what it makes.
 *
 * Who starts what:
 *   - a click on a message picks its station (or a call typed in the box); nothing goes out until Send;
 *   - CQ calls CQ, and sending it is the go-ahead to work the station that answers (and the next caller,
 *     once that contact is over);
 *   - from the first message on, each answer is answered in the next slot of ours (ft8.js tr:ft8, an early
 *     look at each slot so the answer makes the very next one).
 * It stops by itself: once there is nothing more to send (the contact done, or its retries run out, see
 * ft8-qso.js); after WATCHDOG transmissions with no click from the operator (WSJT-X's TX watchdog); when a
 * claim is refused or lost (another owner, STOP, a hidden tab, a dropped connection, the radio out of USB /
 * DATA-USB or out of an amateur band: the server checks every slot, backend/ft8tx.py).
 *
 * One slot is one ptt claim ({action: "ptt", tx: true, ft8: true}): the server holds it for the slot only
 * (16.5 s at most). The audio (ft8-encode.js: the message's 79 tones, GFSK, 0.5 s of silence first as FT8
 * starts) streams as the mic's 16 kHz frames on the TX path taken once for the whole run (RadioAudio.txBegin),
 * the server forwarding it only while this tab owns TX with ptt (I10). A grant that comes late shifts the
 * message later (decoders take about 2 s); later than LATE_MS, the slot is skipped. This station always
 * sends on its own TX audio frequency (Hold TX), whoever it answers.
 *
 * Once both reports are known (the contact is confirmed) it goes, as "Done" says, to the Log contact card
 * (logger.js, Logger.offer: filled in, the operator checks it and saves; the default), straight into the log
 * (logbook.js, POST /api/me/log, with the park being activated), or nowhere. The Log key always offers it.
 *
 * Nothing here parses text as HTML.
 *
 * window.Ft8Tx = { busy(), wantsEarly(), summary(), next() }
 */
(function () {
  "use strict";
  if (typeof document === "undefined") return;
  const E = window.FT8Encode, Q = window.Ft8Qso;
  const $ = (id) => document.getElementById(id);
  const pane = $("dmPaneFt8"), goBtn = $("ft8Call"), cqBtn = $("ft8Cq"), dxIn = $("ft8Dx"), nextSel = $("ft8Next");
  const statusEl = $("ft8TxStatus"), hzIn = $("ft8TxHz"), perSel = $("ft8TxPeriod"), gridIn = $("ft8Grid");
  const levelIn = $("ft8TxLevel"), levelVal = $("ft8TxLevelVal"), logSel = $("ft8LogMode"), meEl = $("ft8TxMe");
  const retrySel = $("ft8Retries"), logBtn = $("ft8LogNow"), callersEl = $("ft8Callers"), callerList = $("ft8CallerList");
  if (!E || !Q || !pane || !goBtn || !cqBtn || !dxIn || !nextSel || !statusEl) return;
  const tile = pane.closest ? pane.closest(".grid-stack-item") : null;

  const FS = 16000, SLOT_MS = 15000, LEAD_S = 0.5, TAIL_S = 0.26;
  const PICK_MS = 450;                   // the message is chosen this long before its slot
  const CLAIM_MS = 300;                  // ... and TX claimed this long before it
  const LATE_MS = 1500;                  // a grant later than this into the slot: the slot is skipped
  const WATCHDOG = 12;                   // transmissions after the operator's last click (about 6 minutes): then it stops
  const IDLE_SLOTS = 2;                  // slots of ours with nothing to send: then it stops
  const READY_MS = 5000, ANSWER_MS = 3000, END_MARGIN_MS = 100;
  const LEAD = Math.round(0.12 * FS), CHUNK = 1024, MAX_BURST = FS / 2, TICK_MS = 40;
  const HZ_MIN = 200, HZ_MAX = 2900;
  const KEY_HZ = "telerig.ft8.tx.hz", KEY_GRID = "telerig.ft8.grid", KEY_LEVEL = "telerig.ft8.tx.level",
        KEY_PER = "telerig.ft8.tx.period", KEY_LOG = "telerig.ft8.logmode", KEY_RETRY = "telerig.ft8.retries";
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
  const clampHz = (v) => Math.max(HZ_MIN, Math.min(HZ_MAX, Math.round(v) || 1500));
  const txHz = () => clampHz(+(hzIn && hzIn.value));
  if (hzIn) {
    const v = +ls(KEY_HZ);
    hzIn.value = String(v >= HZ_MIN && v <= HZ_MAX ? v : 1500);
    hzIn.addEventListener("change", () => { const v2 = clampHz(+hzIn.value); hzIn.value = String(v2); ls(KEY_HZ, String(v2)); touch(); render(); });
  }
  if (gridIn) {
    gridIn.value = ls(KEY_GRID) || "";
    gridIn.addEventListener("input", () => { ls(KEY_GRID, gridIn.value.trim()); fillNext(); render(); });
  }
  if (perSel) {
    const v = ls(KEY_PER);
    if (v === "0" || v === "1" || v === "auto") perSel.value = v;
    perSel.addEventListener("change", () => { ls(KEY_PER, perSel.value); });
  }
  if (retrySel) {
    const v = ls(KEY_RETRY);
    if (v && [...retrySel.options].some((o) => o.value === v)) retrySel.value = v;
    retrySel.addEventListener("change", () => ls(KEY_RETRY, retrySel.value));
  }
  if (logSel) {
    const v = ls(KEY_LOG) || (ls("telerig.ft8.autolog") === "0" ? "off" : "ask");   // the old checkbox: off stays off
    logSel.value = ["ask", "auto", "off"].includes(v) ? v : "ask";
    logSel.addEventListener("change", () => ls(KEY_LOG, logSel.value));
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

  // ---- the sequence ----
  let byHand = false;                    // the Log key: offered to the logger whatever "Done" says
  let done = [];                         // the contacts made since Send / CQ, for the closing word
  let lastDx = "";                       // the station last sent to
  const seq = Q.create({ me: myCall, grid: grid4, retries: () => +(retrySel && retrySel.value) || 6, onLog: (c) => { done.push(c.call); logQso(c, byHand); } });
  let per = null;                        // the slots we send in (parity), set by a pick or a CQ
  let active = false;                    // sending: from Send / CQ until it stops
  let sinceClick = 0;                    // transmissions since the operator's last click (the watchdog)
  let idle = 0;                          // slots of ours with nothing to send
  let note = "";
  let lastSlot = Math.floor(Date.now() / SLOT_MS);
  const seen = new Set();                // "slot|message" already handled (an early and a full decode)
  const touch = () => { sinceClick = 0; idle = 0; };
  const nextPer = () => {
    const nextT = Math.ceil((Date.now() + CLAIM_MS + 100) / SLOT_MS) * SLOT_MS;
    const pv = perSel ? perSel.value : "auto";
    return pv === "0" ? 0 : pv === "1" ? 1 : parity(nextT);
  };

  function fillNext() {                  // the six messages, the next one chosen
    const list = seq.messages(), next = seq.next();
    while (nextSel.firstChild) nextSel.removeChild(nextSel.firstChild);
    let chosen = "";
    for (let i = 1; i <= 6; i++) {
      const o = document.createElement("option");
      o.value = String(i);
      o.textContent = "Tx" + i + "  " + (list[i - 1] || "—");
      o.disabled = !list[i - 1];
      if (next && !chosen && list[i - 1] === next) chosen = String(i);
      nextSel.appendChild(o);
    }
    if (!chosen) {
      const o = document.createElement("option");
      o.value = ""; o.textContent = next || "Nothing to send";
      o.disabled = true;
      nextSel.insertBefore(o, nextSel.firstChild);
    }
    nextSel.value = chosen;
  }
  nextSel.addEventListener("change", () => {
    const i = +nextSel.value;
    if (i >= 1 && i <= 6 && seq.setNext(i)) { if (i === 6 || per === null) per = nextPer(); touch(); refresh(); }
    fillNext(); render();
  });
  dxIn.addEventListener("change", () => {
    const v = dxIn.value.trim().toUpperCase();
    if (!v || v === seq.view().dx) return;
    if (!seq.call(v)) { note = "That doesn't read as a callsign (or yours isn't set yet)."; render(); return; }
    per = nextPer();                                        // a typed call: its slots aren't known, CQ's choice
    note = ""; touch(); refresh(); fillNext(); render();
  });
  dxIn.addEventListener("keydown", (e) => { if (e.key === "Enter") dxIn.dispatchEvent(new Event("change")); });

  // the decoded messages of a slot (ft8.js tr:ft8): handled once each (an early and a full look)
  document.addEventListener("tr:ft8", (e) => {
    const d = (e && e.detail) || {};
    if (!Array.isArray(d.decodes) || !myCall()) return;
    const fresh = d.decodes.filter((m) => { const k = d.start + "|" + m.text; if (seen.has(k)) return false; seen.add(k); return true; });
    while (seen.size > 400) seen.delete(seen.values().next().value);
    if (!fresh.length) return;
    const before = seq.next();
    seq.rx(fresh.map((m) => ({ text: m.text, snr: m.snr, freq: m.freq, start: d.start })), !active);
    if (seq.next() !== before) { idle = 0; refresh(); }
    renderCallers(); fillNext(); render();
  });
  // a click on a message in the list (ft8.js tr:ft8pick) or in Calling you: its station, in its opposite slots
  function pickMsg(d) {
    if (!myCall()) { note = "Set your callsign first (account menu, Change callsign…)."; render(); return; }
    const r = seq.pick(d);
    if (!r) { note = "No station to answer in that message."; render(); return; }
    per = 1 - parity(+d.start || Date.now());
    dxIn.value = r.dx;
    note = ""; touch(); refresh(); renderCallers(); fillNext(); render();
  }
  document.addEventListener("tr:ft8pick", (e) => pickMsg((e && e.detail) || {}));
  // the next message changed after this slot's was made: make it again, if none of it is on the air yet
  function refresh() {
    if (!slot || !active) return;
    const text = seq.next();
    if (slot.text === text) return;
    if (slot.phase === "air" && slot.sent > LEAD_S * FS - 2 * LEAD) return;     // its tones are going out
    if (!text) {                                                                // nothing more: this slot isn't used
      clearTimeout(slot.timer); clearInterval(slot.timer);
      if (slot.phase !== "wait") releasePtt();
      slot = null;
      return;
    }
    const tones = E.message(text);
    if (!tones) return;
    slot.pcm = E.synth(tones, slot.hz, FS, level(), LEAD_S, TAIL_S);
    slot.text = text;
  }

  // ---- the TX path and the slots ----
  let path = "off";                      // off | opening | ready
  let pathTimer = 0;
  let slot = null;                       // { T, text, pcm, phase: wait | claim | air, t0, sent, timer }
  let handled = 0;                       // the last slot start acted on
  function blocked() {
    const st = state();
    if (!can()) return "Only operators can send.";
    if (!st.connected) return "Connect a radio to send.";
    if (!canPtt()) return "This radio can't be keyed from TeleRig.";
    if (!/^(USB|DATA-USB)$/.test(st.mode_name || "")) return "Set the radio to USB or DATA-USB to send FT8.";
    if (!myCall()) return "Set your callsign first (account menu, Change callsign…).";
    const o = otherOwner();
    if (o) return "Busy: " + (o.external ? "the radio's front panel" : (o.user || "someone")) + " is transmitting.";
    try { if (window.SstvTx && window.SstvTx.busy()) return "A picture is being sent."; } catch (_) {}
    return "";
  }
  function start(cq) {
    const why = blocked();
    if (why) { note = why; render(); return; }
    if (cq) {
      if (!seq.cq()) { note = "Set your callsign first (account menu, Change callsign…)."; render(); return; }
      per = nextPer();
      dxIn.value = "";
    } else if (!seq.next()) {
      note = "Click a message in the list (or type a call), then press Send.";
      render(); return;
    }
    const text = seq.next();
    if (!E.pack(text)) { note = "That message doesn't fit FT8: " + text; render(); return; }
    if (per === null) per = nextPer();
    active = true; note = ""; done = []; lastDx = ""; touch();
    openPath();
    fillNext(); render();
  }
  function openPath() {
    if (path !== "off") return;
    const A = audio();
    if (!A || !A.txBegin || !A.txPush || !A.txEnd || !ctl()) { stop("Sending needs the radio's audio path, which is not available here.", true); return; }
    if (!A.txBegin()) { stop("The radio's TX audio is busy in this tab.", true); return; }
    path = "opening";
    clearTimeout(pathTimer);
    pathTimer = setTimeout(() => { if (path === "opening") stop("Nothing sent: the radio's TX audio did not open.", true); }, READY_MS);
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
  // every way out: unkeyed, the path given back. keep: the contact stays picked (Send carries on with it);
  // else the sequence stops too (a CQ ended, a contact over)
  function stop(why, keep) {
    if (slot && slot.timer) { clearTimeout(slot.timer); clearInterval(slot.timer); }
    if (slot && (slot.phase === "claim" || slot.phase === "air")) releasePtt();
    slot = null;
    active = false;
    closePath();
    if (!keep) seq.stop();
    note = why || "";
    if (why) say(why);
    fillNext(); render();
  }
  // the slot loop: a slot boundary (the sequence's clock), then ours: choose, claim, send, release
  function loop() {
    const now = Date.now(), s = Math.floor(now / SLOT_MS);
    if (s !== lastSlot) { lastSlot = s; seq.newSlot(); renderCallers(); fillNext(); }
    if (!active || slot || path !== "ready" || per === null) return;
    // the next slot of ours that hasn't been acted on, from just under way to ahead
    let T = Math.ceil((now - LATE_MS + CLAIM_MS) / SLOT_MS) * SLOT_MS;
    if (parity(T) !== per) T += SLOT_MS;
    if (T <= handled) T += 2 * SLOT_MS;
    if (T - now > PICK_MS) return;
    handled = T;
    const text = seq.next();
    if (!text) {
      if (++idle >= IDLE_SLOTS) {
        const v = seq.view();
        const dx = v.dx || lastDx;
        stop(done.length ? "Done: worked " + done.join(", ") + "." : dx ? "No answer from " + dx + ": stopped." : "Nothing more to send: stopped.");
      }
      render(); return;
    }
    idle = 0;
    lastDx = seq.view().dx || (/^CQ /.test(text) ? "" : lastDx);
    if (sinceClick >= WATCHDOG) { stop("Stopped after " + WATCHDOG + " transmissions without a click: press Send or CQ to go on.", true); return; }
    const why = blocked();
    if (why) { stop("Stopped: " + why, true); return; }
    const tones = E.message(text);
    if (!tones) { stop("Stopped: that message can't be sent (" + text + ").", true); return; }
    const pcm = E.synth(tones, txHz(), FS, level(), LEAD_S, TAIL_S);
    slot = { T, text, hz: txHz(), pcm, phase: "wait", t0: 0, sent: 0, timer: 0 };
    slot.timer = setTimeout(claim, Math.max(0, T - CLAIM_MS - Date.now()));
    render();
  }
  function claim() {
    if (!slot || !active) return;
    slot.timer = 0;
    slot.phase = "claim";
    const ok = ctl().send({ action: "ptt", tx: true, ft8: true });   // the only claim this file ever sends
    if (!ok) { stop("Stopped: the claim could not be sent (is the tab in the background?).", true); return; }
    slot.timer = setTimeout(() => { if (slot && slot.phase === "claim") { releasePtt(); stop("Stopped: no answer from the server.", true); } }, ANSWER_MS);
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
    if (!owned()) { stop("Stopped: the transmission ended before the message did.", true); return; }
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
      seq.sent(s.text);
      try { window.Ft8Panel && window.Ft8Panel.noteTx(s.T, s.text, s.hz); } catch (_) {}
      fillNext();
    }
    render();
  }
  const pad = (n) => String(n).padStart(2, "0");
  const hhmmss = (ms) => { const d = new Date(ms); return pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds()); };

  // ---- the log ----
  async function logQso(c, hand) {
    const how = hand ? "ask" : (logSel ? logSel.value : "ask");
    if (how === "off") { toast("Contact with " + c.call + " made (not logged: Done is set to don't log).", "info"); return; }
    const st = state(), dial = +(st.tx_freq || st.freq) || 0;
    const qso = { call: c.call, on: c.on, off: c.off, hz: Math.round(dial + txHz()), mode: "FT8", sent: c.sent, rcvd: c.rcvd };
    if (c.grid) qso.grid = c.grid;
    const me = myCall(); if (/^[A-Z0-9/]{3,16}$/.test(me)) qso.my_call = me;
    const g = myGrid(); if (/^[A-R]{2}[0-9]{2}([A-X]{2})?$/i.test(g)) qso.my_grid = g;
    if (st.radio) qso.radio = st.radio;
    const LG = window.Logger;
    if (how === "ask" && LG && LG.offer) { LG.offer(qso, "FT8" + (c.late ? " (its last message came late)" : "")); return; }
    if (LG && LG.station) Object.assign(qso, LG.station());          // the park being activated
    try {
      const L = window.Logbook;
      if (!L || !L.add) throw new Error("The logbook is not available on this page.");
      const j = await L.add(qso);
      toast(j && j.dup ? c.call + " was logged already." : "Logged " + c.call + (c.late ? " (its last message came late)" : "") + ".", "info");
    } catch (err) {
      toast("Not logged: " + ((err && err.message) || "the logbook refused it") + ".", "error");
    }
  }
  if (logBtn) logBtn.addEventListener("click", () => { byHand = true; try { seq.logNow(); } finally { byHand = false; } render(); });

  // ---- the stations calling us ----
  function renderCallers() {
    if (!callersEl || !callerList) return;
    const list = seq.callers(), dx = seq.view().dx;
    callersEl.hidden = !list.length;
    while (callerList.firstChild) callerList.removeChild(callerList.firstChild);
    for (const c of list) {
      const r = document.createElement("div");
      r.className = "ft8-row me" + (c.call === dx ? " picked" : "");
      r.dataset.text = c.text; r.dataset.snr = String(c.snr); r.dataset.hz = String(c.hz); r.dataset.start = String(c.start);
      const sp = (cls, t) => { const x = document.createElement("span"); x.className = cls; x.textContent = t; r.appendChild(x); };
      sp("db", (c.snr >= 0 ? "+" : "") + c.snr); sp("dt", ""); sp("hz", String(c.hz)); sp("msg", c.text);
      callerList.appendChild(r);
    }
  }
  if (callerList) callerList.addEventListener("click", (e) => {
    const r = e.target && e.target.closest ? e.target.closest(".ft8-row") : null;
    if (r) pickMsg({ text: r.dataset.text, snr: +r.dataset.snr, freq: +r.dataset.hz, start: +r.dataset.start });
  });

  // ---- events from app.js ----
  document.addEventListener("tr:mic", (e) => {
    const m = (e && e.detail) || {};
    if (path === "opening" && m.ready) { clearTimeout(pathTimer); path = "ready"; render(); }
  });
  document.addEventListener("tr:error", (e) => {
    const code = String(((e && e.detail) || {}).code || "");
    if (path === "opening" && code.indexOf("tx_") === 0) stop("Nothing sent: " + (((e.detail || {}).message) || "the radio's TX audio could not open."), true);
  });
  document.addEventListener("tr:tx", () => {
    if (slot && slot.phase === "claim" && owned()) { goAir(); return; }
    if (slot && slot.phase === "air" && !owned()) { stop("Stopped: the transmission ended before the message did.", true); return; }
    render();
  });
  document.addEventListener("tr:busy", (e) => {
    const m = (e && e.detail) || {};
    if (!slot || slot.phase !== "claim" || m.action !== "ptt") return;
    stop("Stopped: " + (m.owner === "FRONT PANEL" ? "the radio's front panel" : (m.owner || "someone")) + " is transmitting.", true);
  });
  document.addEventListener("tr:denied", (e) => {
    const m = (e && e.detail) || {};
    if (!slot || slot.phase !== "claim" || m.action !== "ptt") return;
    stop(m.reason === "out_of_band" ? "Stopped: FT8 goes out only in USB or DATA-USB, inside an amateur band."
                                    : "Stopped: the server refused (" + (m.reason || "denied") + ").", true);
  });
  document.addEventListener("tr:call", () => { fillNext(); render(); });

  goBtn.addEventListener("click", () => { if (active) { stop("Stopped.", true); return; } touch(); start(false); });
  cqBtn.addEventListener("click", () => { if (active) { stop("Stopped."); return; } touch(); start(true); });

  // ---- what the panel shows ----
  function setStatus(t) { if (statusEl.textContent !== t) statusEl.textContent = t; }
  function render() {
    const me = myCall(), v = seq.view();
    if (meEl) meEl.textContent = me || "—";
    goBtn.textContent = active ? "STOP" : "Send";
    goBtn.classList.toggle("on", !!(slot && slot.phase === "air"));
    goBtn.classList.toggle("stop", active);
    cqBtn.hidden = active;
    goBtn.disabled = !active && (!!blocked() || !seq.next());
    cqBtn.disabled = !!blocked();
    if (logBtn) logBtn.hidden = !seq.canLog();
    if (tile) tile.classList.toggle("ft8-on-air", !!(slot && slot.phase === "air"));
    const rep = v.dx ? (v.sent ? " · sent " + v.sent : "") + (v.rcvd ? " · rcvd " + v.rcvd : "") + (v.logged ? " · logged" : "") : "";
    if (active) {
      const pt = per === 0 ? ":00/:30" : ":15/:45";
      if (path !== "ready") { setStatus("Opening the radio's TX audio…"); return; }
      if (slot && slot.phase === "air") { setStatus("On the air: " + slot.text + " at " + slot.hz + " Hz" + rep + "."); return; }
      if (slot) { setStatus("Next: " + slot.text + " at " + hhmmss(slot.T) + rep + "."); return; }
      setStatus((v.dx ? "Working " + v.dx + rep : "Calling CQ") + " in the " + pt + " slots" +
                (v.next ? "; " + v.next + " waits" : "") + " (" + sinceClick + " of " + WATCHDOG + " before it stops).");
      return;
    }
    const why = blocked();
    setStatus(note || why || (v.dx && seq.next() ? "Ready: Send answers " + v.dx + " with " + seq.next() + rep + "."
                                                 : "Click a message to pick a station, then Send. Or press CQ."));
  }
  setInterval(loop, 50);
  setInterval(() => { if (!active) render(); }, 1000);
  fillNext();
  render();

  window.Ft8Tx = {
    busy: () => active,
    wantsEarly: () => active,
    next: () => seq.next(),
    summary: () => (slot && slot.phase === "air" ? "TX " + slot.text : active ? "FT8 " + (seq.view().dx || "CQ") : ""),
  };
})();
