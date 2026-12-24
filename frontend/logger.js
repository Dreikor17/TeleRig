/* TeleRig logger: the "Log contact" card, opened by the top bar's Log contact key (by hand) or offered when
 * a contact is confirmed (FT8 hands its finished contact here, ft8-tx.js), filled in from what is known:
 * the call, the reports, the grid, the radio's frequency and mode, the time, and the park this station is
 * activating. Save keeps it in the logbook (logbook.js, Logbook.add); Discard drops it (a second click).
 *
 * The card is not a modal: nothing behind it is blocked, it never covers the top bar (its STOP), and FT8 keeps
 * running while it is open. Contacts offered while one is being edited wait in a queue, kept in this browser
 * (localStorage) until they are saved or discarded, so a reload loses none. A card opened by hand takes the
 * focus; one offered by FT8 does not (typing elsewhere is never interrupted).
 *
 * A contact already in the log opens here too (logbook.js, a click on its callsign) to be corrected: Save then
 * replaces it (Logbook.update). What the card doesn't show (the station's call and grid of that day, power,
 * radio, the seconds) stays as it was logged, and My park as remembered for new contacts is left alone.
 *
 * Parks on the Air: "My park" is remembered (this browser) and filled into every contact until it is cleared;
 * the card's head shows the park and how many contacts it has today of the 10 an activation needs.
 *
 * Nothing here parses text as HTML, and nothing here talks to the radio.
 *
 * window.Logger = { open(), edit(qso), offer(qso, source), station() -> {my_pota, my_state}, pending() }
 */
(function () {
  "use strict";
  if (typeof document === "undefined") return;
  const $ = (id) => document.getElementById(id);
  const card = $("logCard"), form = $("lcForm"), btn = $("logBtn");
  if (!card || !form) return;
  const PEND_KEY = "telerig.log.pending", PARK_KEY = "telerig.pota.park", MYSTATE_KEY = "telerig.pota.state";
  const PEND_MAX = 50, ARM_MS = 4000, ACTIVATION = 10;
  const TRo = () => window.TR || null;
  const can = (what) => { const t = TRo(); try { return !!(t && t.can && t.can(what)); } catch (_) { return false; } };
  const state = () => { try { return (window.RadioControl && window.RadioControl.state()) || {}; } catch (_) { return {}; } };
  const toast = (m, k) => { try { TRo().toast(m, k || "info"); } catch (_) {} };
  const ls = {
    get(k) { try { return localStorage.getItem(k) || ""; } catch (_) { return ""; } },
    set(k, v) { try { if (v) localStorage.setItem(k, v); else localStorage.removeItem(k); } catch (_) {} },
  };
  // the modes a log names: [label, ADIF mode, ADIF submode], and how the radio's mode names map onto them
  const MODES = [["SSB", "SSB"], ["CW", "CW"], ["FM", "FM"], ["AM", "AM"], ["FT8", "FT8"], ["FT4", "MFSK", "FT4"],
                 ["RTTY", "RTTY"], ["PSK31", "PSK", "PSK31"], ["SSTV", "SSTV"], ["C4FM", "DIGITALVOICE", "C4FM"],
                 ["D-STAR", "DIGITALVOICE", "DSTAR"], ["JS8", "MFSK", "JS8"]];
  function fromRadio(m) {
    m = String(m || "");
    if (/^(USB|LSB)$/.test(m)) return "SSB";
    if (/^CW/.test(m)) return "CW";
    if (/FM$/.test(m) && m !== "C4FM") return "FM";
    if (m === "AM") return "AM";
    if (m === "C4FM") return "C4FM";
    if (m === "DV") return "D-STAR";
    if (/^RTTY/.test(m)) return "RTTY";
    if (/^DATA/.test(m)) return "FT8";
    return "SSB";
  }
  function labelOf(q) {                                  // "" for a mode the list doesn't have (PSK63, OLIVIA)
    const sm = q.mode === "SSB" ? "" : q.submode || "";
    const m = MODES.find((x) => x[1] === q.mode && (x[2] || "") === sm);
    return m ? m[0] : "";
  }
  const pad = (n) => String(n).padStart(2, "0");
  const utc = (s) => { const d = new Date(s * 1000); return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + " " + pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()); };
  const dayOf = (s) => { const d = new Date(s * 1000); return d.getUTCFullYear() + pad(d.getUTCMonth() + 1) + pad(d.getUTCDate()); };
  function parseTime(t) {
    const m = /^\s*(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?\s*$/.exec(t || "");
    if (!m) return null;
    const s = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) / 1000;
    return Number.isFinite(s) ? Math.floor(s) : null;
  }
  const PARK_RE = /^[A-Z0-9]{1,4}-[0-9]{4,6}$/;
  function parks(v) {                                    // "us-1234 us-5678" -> "US-1234,US-5678", or null if one is bad
    const out = [];
    for (const p of String(v || "").toUpperCase().split(/[\s,;]+/)) {
      if (!p) continue;
      if (!PARK_RE.test(p)) return null;
      if (!out.includes(p)) out.push(p);
    }
    return out.length > 6 ? null : out.join(",");
  }

  // ---- the queue: contacts offered and not yet saved or discarded ----
  function loadPending() {
    try { const a = JSON.parse(ls.get(PEND_KEY) || "[]"); return Array.isArray(a) ? a.filter((x) => x && x.qso && x.qso.call) : []; }
    catch (_) { return []; }
  }
  let pending = loadPending();
  const savePending = () => ls.set(PEND_KEY, pending.length ? JSON.stringify(pending.slice(-PEND_MAX)) : "");
  // what the card shows: an offered contact (pending[0]), one typed by hand (draft) or a logged one (edit)
  let cur = null;                                        // {qso, src, hand, edit}
  const offered = (c) => !!c && !c.hand && !c.edit;

  const f = (id) => $(id);
  const modeSel = f("lcMode");
  for (const m of MODES) { const o = document.createElement("option"); o.value = m[0]; o.textContent = m[0]; modeSel.appendChild(o); }
  const FIELDS = [["call", "lcCall"], ["sent", "lcSent"], ["rcvd", "lcRcvd"], ["grid", "lcGrid"], ["name", "lcName"],
                  ["state", "lcState"], ["pota", "lcPota"], ["my_pota", "lcMyPota"], ["my_state", "lcMyState"], ["note", "lcNote"]];

  function fill(c) {
    const q = c.qso;
    for (const [k, id] of FIELDS) f(id).value = q[k] || "";
    f("lcTime").value = utc(q.on);
    f("lcMhz").value = q.hz ? (q.hz / 1e6).toFixed(6) : "";
    const extra = modeSel.querySelector("option[data-extra]");
    if (extra) extra.remove();
    if (!labelOf(q)) {                                   // a mode the list doesn't have: its own entry, kept as it is
      const o = document.createElement("option");
      o.value = "="; o.textContent = q.submode || q.mode; o.setAttribute("data-extra", "");
      modeSel.appendChild(o);
    }
    modeSel.value = labelOf(q) || "=";
    const phone = /^(SSB|FM|AM|C4FM|D-STAR)$/.test(modeSel.value);
    f("lcSent").placeholder = f("lcRcvd").placeholder = /^(FT8|FT4|JS8)$/.test(modeSel.value) ? "-10" : phone ? "59" : "599";
    f("lcErr").textContent = "";
    f("lcTitle").textContent = c.edit ? "Edit contact" : "Log contact";
    f("lcSrc").textContent = c.edit ? "Already in the log" : c.hand ? "By hand" : "From " + (c.src || "the modem") + ": check it, then Save";
    discardArmed = false; renderKeys();
    filled = values();
  }
  // has anything been typed into the card since it was filled in?
  let filled = "";
  const values = () => [...form.querySelectorAll("input,select")].map((x) => x.value).join("\n");
  const dirty = () => !card.hidden && !!cur && values() !== filled;
  function draft() {
    const st = state(), now = Math.floor(Date.now() / 1000);
    const m = MODES.find((x) => x[0] === fromRadio(st.mode_name)) || MODES[0];
    const q = { call: "", on: now, off: now, hz: Math.round(+st.freq || 0), mode: m[1] };
    if (m[2]) q.submode = m[2];
    else if (m[1] === "SSB" && /^(USB|LSB)$/.test(st.mode_name || "")) q.submode = st.mode_name;
    if (st.radio) q.radio = st.radio;
    Object.assign(q, station());
    return { qso: q, src: "", hand: true };
  }
  function show(c, focus) {
    cur = c; fill(c);
    card.hidden = false;
    if (btn) btn.setAttribute("aria-expanded", "true");
    renderHead();
    if (focus) f("lcCall").focus();
  }
  function hide() {
    cur = null; card.hidden = true;
    if (btn) btn.setAttribute("aria-expanded", "false");
    renderBadge();
  }
  function next() {                                      // after a save or discard: the next waiting, or close
    if (pending.length) show({ ...pending[0], hand: false }, false);
    else hide();
  }

  // ---- the head: the source, the queue, the park being activated ----
  function todayCount(park) {
    try {
      const L = window.Logbook, ps = (L && L.parks && L.parks()) || [];
      const d = dayOf(Math.floor(Date.now() / 1000));
      const hit = ps.find((x) => x.park === park && x.day === d);
      return hit ? hit.count : 0;
    } catch (_) { return 0; }
  }
  function renderHead() {
    const waiting = pending.length - (offered(cur) ? 1 : 0);
    const w = f("lcWaiting");
    w.hidden = waiting <= 0;
    w.textContent = waiting > 0 ? waiting + " more waiting" : "";
    const park = cur && cur.edit ? "" : ls.get(PARK_KEY), chip = f("lcPark");
    chip.hidden = !park;
    if (park) {
      const first = park.split(",")[0], n = todayCount(first);
      chip.textContent = "POTA " + park.replace(/,/g, " + ") + " · " + (n >= ACTIVATION ? n + " today, activated" : n + " of " + ACTIVATION + " today");
      chip.title = "Activating " + park + ": filled into every contact until My park is cleared. An activation needs " + ACTIVATION + " contacts in one UTC day.";
    }
    renderBadge();
  }
  function renderBadge() {
    if (!btn) return;
    btn.hidden = !can("operate");
    const b = $("logBtnCount");
    const waiting = pending.length;
    if (b) { b.hidden = !waiting; b.textContent = waiting ? String(waiting) : ""; }
    btn.title = waiting ? "Log contact (" + waiting + " waiting to be checked)" : "Log a contact";
  }
  let discardArmed = false, armTimer = 0;
  function renderKeys() {
    const d = f("lcDiscard");
    d.textContent = discardArmed ? "Discard?" : cur && !offered(cur) ? "Cancel" : "Discard";
    d.title = cur && cur.edit ? "Leave the contact as it was logged" : cur && cur.hand ? "Close without logging" : discardArmed ? "Click again: this contact is not logged" : "Don't log this contact (a second click)";
  }

  // ---- Save / Discard ----
  function read() {
    const say = (t, id) => { f("lcErr").textContent = t; if (id) f(id).focus(); return null; };
    const base = cur.qso;
    const call = f("lcCall").value.trim().toUpperCase();
    if (!/^[A-Z0-9/]{3,16}$/.test(call)) return say("Type their callsign.", "lcCall");
    const mhzText = f("lcMhz").value.trim();
    const mhz = parseFloat(mhzText.replace(",", "."));
    if (!(mhz > 0.1 && mhz < 3000)) return say("Type the frequency in MHz.", "lcMhz");
    const t = f("lcTime").value;
    const on = t === utc(base.on) ? base.on : parseTime(t);  // unchanged: the exact second it was offered with
    if (on === null) return say("The time is YYYY-MM-DD HH:MM, UTC.", "lcTime");
    const m = modeSel.value === "=" ? ["=", base.mode, base.submode] : MODES.find((x) => x[0] === modeSel.value) || MODES[0];
    const hz = base.hz && mhzText === (base.hz / 1e6).toFixed(6) ? base.hz : Math.round(mhz * 1e6);
    const q = { call, on, off: on + Math.max(0, (base.off || base.on) - base.on), hz, mode: m[1] };
    if (m[2]) q.submode = m[2];
    else if (m[1] === "SSB" && base.mode === "SSB" && base.submode) q.submode = base.submode;
    for (const [k, id] of FIELDS) {
      if (k === "call") continue;
      let v = f(id).value.trim();
      if (!v) continue;
      if (k === "pota" || k === "my_pota") {
        v = parks(v);
        if (v === null) return say("A park is like US-1234 (more than one: US-1234, US-5678).", id);
        if (!v) continue;
      } else if (k !== "name" && k !== "note") v = v.toUpperCase();
      q[k] = v;
    }
    const me = cur.edit ? base.my_call : (TRo() && TRo().callsign) || "";
    if (me) q.my_call = me;
    if (base.my_grid) q.my_grid = base.my_grid;
    else if (!cur.edit) { const g = ls.get("telerig.ft8.grid"); if (/^[A-R]{2}[0-9]{2}([A-X]{2})?$/i.test(g)) q.my_grid = g; }
    if (base.pwr !== undefined) q.pwr = base.pwr;
    if (base.radio) q.radio = base.radio;
    return q;
  }
  let saving = false;
  async function save(e) {
    if (e) e.preventDefault();
    if (!cur || saving) return;
    const q = read();
    if (!q) return;
    const L = window.Logbook;
    if (!L || !L.add) { f("lcErr").textContent = "The logbook is not available on this page."; return; }
    const c = cur;                                       // the card can be closed while the answer is on its way
    saving = true; f("lcSave").disabled = true;
    try {
      if (c.edit) {
        const j = await L.update(c.qso.id, q);
        toast("Changed " + q.call + "." + (j && j.twin ? " The log has another contact with " + q.call + " on this band and mode within 10 minutes." : "")
          + (j && j.sent ? " An earlier QRZ file has the old version: correct it at QRZ too." : ""), j && (j.twin || j.sent) ? "warn" : "info");
      } else {
        const j = await L.add(q);
        ls.set(PARK_KEY, q.my_pota || "");             // the park sticks until My park is cleared
        ls.set(MYSTATE_KEY, q.my_state || "");
        if (offered(c)) { pending.shift(); savePending(); }
        toast(j && j.dup ? q.call + " was logged already (same band and mode, within 10 minutes)." : "Logged " + q.call + ".", "info");
      }
      if (cur === c) next(); else renderHead();
    } catch (err) {
      f("lcErr").textContent = (err && err.message) || (c.edit ? "Not changed." : "Not logged.");
      if (err && err.field) { const k = String(err.field).replace(/^qso\./, ""), hit = FIELDS.find((x) => x[0] === k); if (hit) f(hit[1]).focus(); }
    } finally { saving = false; f("lcSave").disabled = false; }
  }
  function discard() {
    if (!cur) return;
    if (!offered(cur)) { if (pending.length) next(); else hide(); return; }
    if (!discardArmed) {
      discardArmed = true; renderKeys(); clearTimeout(armTimer);
      armTimer = setTimeout(() => { discardArmed = false; renderKeys(); }, ARM_MS);
      return;
    }
    discardArmed = false; clearTimeout(armTimer);
    const call = cur.qso.call;
    pending.shift(); savePending();
    toast("Not logged: " + call + ".", "info");
    next();
  }
  form.addEventListener("submit", save);
  f("lcDiscard").addEventListener("click", discard);
  f("lcClose").addEventListener("click", () => {          // closing keeps what is waiting (the key's badge shows it)
    discardArmed = false;
    hide();
  });
  card.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); hide(); if (btn) btn.focus(); } });
  modeSel.addEventListener("change", () => {
    const phone = /^(SSB|FM|AM|C4FM|D-STAR)$/.test(modeSel.value);
    f("lcSent").placeholder = f("lcRcvd").placeholder = /^(FT8|FT4|JS8)$/.test(modeSel.value) ? "-10" : phone ? "59" : "599";
  });

  // ---- open / offer ----
  function open() {
    if (!can("operate")) return;
    if (!card.hidden && cur) { f("lcCall").focus(); return; }
    if (pending.length) show({ ...pending[0], hand: false }, true);
    else show(draft(), true);
  }
  /** a logged contact to correct (logbook.js); what is being typed into the card is never thrown away for it */
  function edit(q) {
    if (!q || !q.id || !can("operate")) return;
    if (saving || dirty()) {
      if (!cur.edit || cur.qso.id !== q.id) toast("Save or cancel the open contact first.", "warn");
      f("lcCall").focus();
      return;
    }
    show({ qso: { ...q }, src: "", hand: false, edit: true }, true);
  }
  /** a confirmed contact to check and save: shown now unless one is being edited (then it waits) */
  function offer(qso, source) {
    if (!qso || !qso.call) return;
    const q = { ...qso };
    const st = station();
    if (!q.my_pota && st.my_pota) q.my_pota = st.my_pota;
    if (!q.my_state && st.my_state) q.my_state = st.my_state;
    pending.push({ qso: q, src: source || "", at: Date.now() });
    if (pending.length > PEND_MAX) pending = pending.slice(-PEND_MAX);
    savePending();
    if (card.hidden || !cur) show({ ...pending[0], hand: false }, false);
    else renderHead();
  }
  function station() {
    const out = {}, p = parks(ls.get(PARK_KEY)), s = ls.get(MYSTATE_KEY);
    if (p) out.my_pota = p;
    if (/^[A-Z0-9]{1,4}$/.test(s)) out.my_state = s;
    return out;
  }
  if (btn) btn.addEventListener("click", () => { if (!card.hidden) hide(); else open(); });
  document.addEventListener("tr:log", () => { if (!card.hidden) renderHead(); });   // logbook.js: the log changed
  // the permissions arrive with the page's first state: show the key then
  setTimeout(renderBadge, 0); setTimeout(renderBadge, 1500);
  if (pending.length) setTimeout(() => { if (card.hidden && can("operate")) show({ ...pending[0], hand: false }, false); }, 1600);

  window.Logger = { open, edit, offer, station, pending: () => pending.length };
})();
