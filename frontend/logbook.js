/* TeleRig logbook (the Modem window's LOG key): this account's contacts, kept on the TeleRig computer
 * (backend/log_store.py, /api/me/log), newest first, so every device sees the same log.
 *
 * FT8 logs its own contacts (ft8-tx.js calls Logbook.add when one is done). Add logs one by hand, with
 * the radio's frequency, its mode (as a log names it: USB -> SSB, C4FM -> DIGITALVOICE / C4FM) and the
 * time filled in. A contact's X deletes it, on a second click within ARM_MS. ADIF downloads the whole log
 * (GET /api/me/log.adi) for LoTW, QRZ, Club Log or any logger. Viewers have no log (the key's pane says so).
 *
 * Nothing here parses text as HTML, and nothing here talks to the radio.
 *
 * window.Logbook = { add(qso) -> Promise<{dup, id, qso}>, refresh(), count() }
 */
(function () {
  "use strict";
  if (typeof document === "undefined") return;
  const $ = (id) => document.getElementById(id);
  const pane = $("dmPaneLog"), list = $("logList"), statusEl = $("logStatus"), countEl = $("logCount");
  const addBtn = $("logAdd"), exportBtn = $("logExport"), form = $("logForm"), errEl = $("logErr");
  if (!pane || !list || !statusEl) return;
  const API = "/api/me/log", ARM_MS = 4000, FRESH_MS = 60000;
  const TRo = () => window.TR || null;
  const can = (what) => { const t = TRo(); try { return !!(t && t.can && t.can(what)); } catch (_) { return false; } };
  const state = () => { try { return (window.RadioControl && window.RadioControl.state()) || {}; } catch (_) { return {}; } };
  const toast = (m, k) => { try { TRo().toast(m, k || "info"); } catch (_) {} };
  // the modes a log names, and how the radio's own mode names map onto them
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
  const pad = (n) => String(n).padStart(2, "0");
  const utc = (s) => { const d = new Date(s * 1000); return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + " " + pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()); };

  let qsos = [], total = 0, loaded = false, loading = false, at = 0, error = "";
  async function refresh() {
    if (loading || !can("operate")) { render(); return; }
    loading = true;
    try {
      const j = await TRo().api(API, { noRedirect: true });
      qsos = Array.isArray(j.qsos) ? j.qsos : [];
      total = +j.total || qsos.length;
      error = j.log_error ? "The log file could not be read: it is set aside when the next contact is logged." : "";
      loaded = true; at = Date.now();
    } catch (e) {
      error = (e && e.message) || "The log could not be loaded.";
    }
    loading = false;
    render();
  }
  async function add(qso) {
    const j = await TRo().api(API, { json: { qso } });
    if (j && j.qso && !j.dup) { qsos.unshift(j.qso); total++; }
    render();
    return j;
  }

  // ---- the list ----
  let armed = null, armTimer = 0;
  function cell(cls, text) { const s = document.createElement("span"); s.className = cls; s.textContent = text; return s; }
  function row(q) {
    const r = document.createElement("div");
    r.className = "log-row";
    r.setAttribute("role", "listitem");
    r.appendChild(cell("t", utc(q.on)));
    r.appendChild(cell("c", q.call));
    r.appendChild(cell("b", (q.band || "") + " " + (q.submode || q.mode)));
    r.appendChild(cell("r", (q.sent || "") + (q.rcvd ? " / " + q.rcvd : "")));
    r.appendChild(cell("g", q.grid || q.name || ""));
    const x = document.createElement("button");
    x.type = "button"; x.className = "log-del";
    x.textContent = armed === q.id ? "Delete?" : "×";
    x.title = armed === q.id ? "Click again to delete " + q.call : "Delete this contact";
    x.setAttribute("aria-label", "Delete the contact with " + q.call);
    x.addEventListener("click", () => del(q));
    r.appendChild(x);
    r.title = (q.hz / 1e6).toFixed(6) + " MHz" + (q.note ? " · " + q.note : "");
    return r;
  }
  async function del(q) {
    if (armed !== q.id) {
      armed = q.id; clearTimeout(armTimer);
      armTimer = setTimeout(() => { armed = null; render(); }, ARM_MS);
      render(); return;
    }
    armed = null; clearTimeout(armTimer);
    try {
      await TRo().api(API + "?id=" + encodeURIComponent(q.id), { method: "DELETE" });
      qsos = qsos.filter((x) => x.id !== q.id); total = Math.max(0, total - 1);
    } catch (e) { toast((e && e.message) || "The contact could not be deleted.", "error"); }
    render();
  }
  function render() {
    const op = can("operate");
    if (addBtn) addBtn.disabled = !op;
    if (exportBtn) exportBtn.disabled = !op || !total;
    if (countEl) countEl.textContent = loaded ? total + (total === 1 ? " contact" : " contacts") : "";
    while (list.firstChild) list.removeChild(list.firstChild);
    for (const q of qsos) list.appendChild(row(q));
    const t = !op ? "Viewers have no log." : error ? error : !loaded ? "Loading the log…"
            : !qsos.length ? "No contacts yet. FT8 logs its own; Add logs one by hand." : "";
    if (statusEl.textContent !== t) statusEl.textContent = t;
  }

  // ---- Add: a contact by hand ----
  const f = (id) => $(id);
  const modeSel = f("logMode");
  if (modeSel) for (const m of MODES) { const o = document.createElement("option"); o.value = m[0]; o.textContent = m[0]; modeSel.appendChild(o); }
  function openForm() {
    if (!form) return;
    const st = state(), now = Math.floor(Date.now() / 1000);
    f("logCall").value = ""; f("logSent").value = ""; f("logRcvd").value = ""; f("logGrid").value = "";
    f("logName").value = ""; f("logNote").value = "";
    f("logMhz").value = st.freq ? (st.freq / 1e6).toFixed(6) : "";
    f("logTime").value = utc(now);
    if (modeSel) modeSel.value = fromRadio(st.mode_name);
    const ssb = !modeSel || /^(SSB|FM|AM|C4FM|D-STAR)$/.test(modeSel.value);
    f("logSent").placeholder = ssb ? "59" : "599";
    f("logRcvd").placeholder = ssb ? "59" : "599";
    if (errEl) errEl.textContent = "";
    form.hidden = false;
    f("logCall").focus();
  }
  function closeForm() { if (form) form.hidden = true; }
  function parseTime(t) {
    const m = /^\s*(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?\s*$/.exec(t || "");
    if (!m) return null;
    const s = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) / 1000;
    return Number.isFinite(s) ? Math.floor(s) : null;
  }
  async function save(e) {
    if (e) e.preventDefault();
    const call = f("logCall").value.trim().toUpperCase();
    const mhz = parseFloat(String(f("logMhz").value).replace(",", "."));
    const on = parseTime(f("logTime").value);
    const say = (t) => { if (errEl) errEl.textContent = t; };
    if (!/^[A-Z0-9/]{3,16}$/.test(call)) { say("Type their callsign."); return; }
    if (!(mhz > 0.1 && mhz < 3000)) { say("Type the frequency in MHz."); return; }
    if (on === null) { say("The time is YYYY-MM-DD HH:MM, UTC."); return; }
    const m = MODES.find((x) => x[0] === (modeSel ? modeSel.value : "SSB")) || MODES[0];
    const st = state();
    const qso = { call, on, off: on, hz: Math.round(mhz * 1e6), mode: m[1] };
    if (m[2]) qso.submode = m[2];
    else if (m[1] === "SSB" && /^(USB|LSB)$/.test(st.mode_name || "") && Math.abs(st.freq - qso.hz) < 50000) qso.submode = st.mode_name;
    for (const [k, id] of [["sent", "logSent"], ["rcvd", "logRcvd"], ["grid", "logGrid"], ["name", "logName"], ["note", "logNote"]]) {
      const v = f(id).value.trim();
      if (v) qso[k] = k === "grid" || k === "sent" || k === "rcvd" ? v.toUpperCase() : v;
    }
    try { const me = window.DigitalPanel && window.DigitalPanel.call(); if (me) qso.my_call = me; } catch (_) {}
    try { const g = localStorage.getItem("telerig.ft8.grid"); if (g && /^[A-R]{2}[0-9]{2}([A-X]{2})?$/i.test(g)) qso.my_grid = g; } catch (_) {}
    if (st.radio) qso.radio = st.radio;
    try {
      const j = await add(qso);
      closeForm();
      toast(j && j.dup ? call + " was logged already (same band and mode, within 10 minutes)." : "Logged " + call + ".", "info");
    } catch (err) { say((err && err.message) || "Not logged."); }
  }
  if (addBtn) addBtn.addEventListener("click", () => { if (form && !form.hidden) closeForm(); else openForm(); });
  if (form) form.addEventListener("submit", save);
  if ($("logCancel")) $("logCancel").addEventListener("click", closeForm);
  if (exportBtn) exportBtn.addEventListener("click", () => {
    const a = document.createElement("a");
    a.href = API + ".adi"; a.download = "";
    document.body.appendChild(a); a.click(); a.remove();
  });

  // load when the LOG key shows it (and again if it is stale), and once the page knows who this is
  document.addEventListener("tr:modem", (e) => { if (e && e.detail && e.detail.mode === "log" && (!loaded || Date.now() - at > FRESH_MS)) refresh(); });
  if (window.DigitalPanel && window.DigitalPanel.mode && window.DigitalPanel.mode() === "log") refresh();
  setTimeout(() => { if (!loaded) refresh(); }, 1500);
  render();

  window.Logbook = { add, refresh, count: () => total };
})();
