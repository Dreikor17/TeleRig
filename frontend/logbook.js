/* TeleRig logbook (the Modem window's LOG key): this account's contacts, kept on the TeleRig computer
 * (backend/log_store.py, /api/me/log), newest first, so every device sees the same log.
 *
 * Contacts come in through the Log contact card (logger.js): opened by hand (the top bar's key, or Add here),
 * or offered by FT8 when a contact is confirmed. Clicking a contact's callsign opens it in the same card to
 * correct (Logger.edit). A contact's X deletes it, on a second click within ARM_MS.
 *
 * The search field asks the server, which looks through the whole log (?q=, every word must match); the list
 * otherwise shows the newest 1,000.
 *
 * Export downloads ADIF files (GET /api/me/log.adi?for=...):
 *   All contacts   the whole log, for LoTW (through TQSL), Club Log or any logger
 *   QRZ.com        New: only the contacts after the last QRZ file (the server's mark moves once the file
 *                  is saved here, POST /api/me/log/mark), or All; for the QRZ logbook's ADIF import
 *   POTA           one file per park and UTC day, named as POTA asks (CALL@PARK-YYYYMMDD.adi), with the
 *                  day's count against the 10 an activation needs
 * TeleRig uploads nothing itself: the operator takes the file to QRZ or pota.app.
 * Viewers have no log (the key's pane says so).
 *
 * Nothing here parses text as HTML, and nothing here talks to the radio.
 *
 * window.Logbook = { add(qso) -> Promise<{dup, id, qso}>, update(id, qso) -> Promise<{twin, sent, qso}>, refresh(), count(), parks() }
 * Fires "tr:log" on document when the log changes.
 */
(function () {
  "use strict";
  if (typeof document === "undefined") return;
  const $ = (id) => document.getElementById(id);
  const pane = $("dmPaneLog"), list = $("logList"), statusEl = $("logStatus"), countEl = $("logCount");
  const addBtn = $("logAdd"), exportBtn = $("logExport"), xPane = $("logExportPane");
  if (!pane || !list || !statusEl) return;
  const API = "/api/me/log", ARM_MS = 4000, FRESH_MS = 60000, ACTIVATION = 10;
  const TRo = () => window.TR || null;
  const can = (what) => { const t = TRo(); try { return !!(t && t.can && t.can(what)); } catch (_) { return false; } };
  const toast = (m, k) => { try { TRo().toast(m, k || "info"); } catch (_) {} };
  const pad = (n) => String(n).padStart(2, "0");
  const utc = (s) => { const d = new Date(s * 1000); return d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + " " + pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()); };
  const ymd = (d) => d.slice(0, 4) + "-" + d.slice(4, 6) + "-" + d.slice(6, 8);
  const changed = () => { try { document.dispatchEvent(new CustomEvent("tr:log")); } catch (_) {} };

  const searchEl = $("logSearch"), SEARCH_MS = 250;
  let query = "", shownQuery = "", found = 0, asked = 0, searchTimer = 0;   // shownQuery: what `qsos` answers
  let qsos = [], total = 0, loaded = false, at = 0, error = "", qrzNew = 0, parkDays = [];
  async function refresh() {
    if (!can("operate")) { render(); return; }
    const n = ++asked, q = query;                        // only the newest question's answer is shown
    try {
      const j = await TRo().api(API + (q ? "?q=" + encodeURIComponent(q) : ""), { noRedirect: true });
      if (n !== asked) return;
      shownQuery = q;
      qsos = Array.isArray(j.qsos) ? j.qsos : [];
      total = +j.total || 0;
      found = +j.found || 0;
      qrzNew = +j.qrz_new || 0;
      parkDays = Array.isArray(j.parks) ? j.parks : [];
      error = j.log_error ? "The log file could not be read: it is set aside when the next contact is logged." : "";
      loaded = true; at = Date.now();
    } catch (e) {
      if (n !== asked) return;
      error = (e && e.message) || "The log could not be loaded.";
    }
    render();
    changed();
  }
  async function add(qso) {
    const j = await TRo().api(API, { json: { qso } });
    if (j && j.qso && !j.dup) {
      if (!shownQuery) { qsos.unshift(j.qso); found++; }   // while searching, the server says if it matches
      total++; qrzNew++;
      refresh();                                         // the park counts and the QRZ count come from the server
    }
    render();
    return j;
  }

  async function update(id, qso) {
    const j = await TRo().api(API + "?id=" + encodeURIComponent(id), { method: "PUT", json: { qso } });
    if (j && j.qso) qsos = qsos.map((x) => (x.id === id ? j.qso : x)).sort((a, b) => b.on - a.on || b.id - a.id);
    render();
    refresh();                                           // the park counts come from the server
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
    const c = document.createElement("button");
    c.type = "button"; c.className = "c log-edit"; c.textContent = q.call;
    c.title = "Edit this contact";
    c.setAttribute("aria-label", "Edit the contact with " + q.call);
    c.addEventListener("click", () => { if (window.Logger) window.Logger.edit(q); });
    r.appendChild(c);
    r.appendChild(cell("b", (q.band || "") + " " + (q.submode || q.mode)));
    r.appendChild(cell("r", (q.sent || "") + (q.rcvd ? " / " + q.rcvd : "")));
    r.appendChild(cell("g", q.pota ? "P2P " + q.pota.split(",")[0] : q.grid || q.name || ""));
    const x = document.createElement("button");
    x.type = "button"; x.className = "log-del";
    x.textContent = armed === q.id ? "Delete?" : "×";
    x.title = armed === q.id ? "Click again to delete " + q.call : "Delete this contact";
    x.setAttribute("aria-label", "Delete the contact with " + q.call);
    x.addEventListener("click", () => del(q));
    r.appendChild(x);
    r.title = (q.hz / 1e6).toFixed(6) + " MHz" + (q.my_pota ? " · from " + q.my_pota : "") + (q.pota ? " · park to park " + q.pota : "")
            + (q.note ? " · " + q.note : "");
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
      qsos = qsos.filter((x) => x.id !== q.id); total = Math.max(0, total - 1); found = Math.max(0, found - 1);
      refresh();
    } catch (e) { toast((e && e.message) || "The contact could not be deleted.", "error"); }
    render();
  }

  // ---- the exports ----
  const xAll = $("lxAll"), xQrzNew = $("lxQrzNew"), xQrzAll = $("lxQrzAll"), xQrzNote = $("lxQrzNote"), xPota = $("lxPota");
  /** fetch an export and save it as the file the server names; resolves to the response's headers */
  async function download(query) {
    let r;
    try { r = await fetch(API + ".adi?" + query, { credentials: "same-origin", cache: "no-store" }); }
    catch (_) { throw new Error("Can't reach the server — check the connection."); }
    if (!r.ok) {
      let j = null; try { j = await r.json(); } catch (_) {}
      if (r.status === 401) { try { TRo().goLogin("expired"); } catch (_) {} }
      throw new Error((j && j.message) || "HTTP " + r.status);
    }
    const name = (/filename="([^"]+)"/.exec(r.headers.get("content-disposition") || "") || [])[1] || "telerig-log.adi";
    const url = URL.createObjectURL(await r.blob());
    const a = document.createElement("a");
    a.href = url; a.download = name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    return { name, headers: r.headers };
  }
  async function run(btnEl, fn) {
    if (btnEl.disabled) return;
    btnEl.disabled = true;
    try { await fn(); } catch (e) { toast((e && e.message) || "The file could not be made.", "error"); }
    finally { btnEl.disabled = false; renderExport(); }
  }
  if (xAll) xAll.addEventListener("click", () => run(xAll, async () => { const d = await download("for=all"); toast("Saved " + d.name + ".", "info"); }));
  if (xQrzAll) xQrzAll.addEventListener("click", () => run(xQrzAll, async () => {
    const d = await download("for=qrz");
    toast("Saved " + d.name + ": import it in your QRZ logbook (Settings, Import).", "info");
  }));
  if (xQrzNew) xQrzNew.addEventListener("click", () => run(xQrzNew, async () => {
    const d = await download("for=qrz&new=1");
    const upto = parseInt(d.headers.get("x-telerig-upto") || "", 10);
    if (upto > 0) {
      try { await TRo().api(API + "/mark", { json: { qrz: upto } }); }
      catch (e) { toast("Saved, but the next New file may repeat these: " + ((e && e.message) || "the mark was not kept") + ".", "warn"); }
    }
    toast("Saved " + d.name + ": import it in your QRZ logbook (Settings, Import).", "info");
    await refresh();
  }));
  function renderExport() {
    if (!xPane) return;
    const any = total > 0;
    if (xAll) xAll.disabled = !any;
    if (xQrzAll) xQrzAll.disabled = !any;
    if (xQrzNew) xQrzNew.disabled = !qrzNew;
    if (xQrzNote) xQrzNote.textContent = !any ? "For your QRZ logbook's ADIF import"
      : qrzNew ? qrzNew + (qrzNew === 1 ? " contact" : " contacts") + " not in a QRZ file yet" : "Every contact is in a QRZ file already";
    if (!xPota) return;
    while (xPota.firstChild) xPota.removeChild(xPota.firstChild);
    if (!parkDays.length) {
      const p = document.createElement("p");
      p.className = "lx-none";
      p.textContent = "No park contacts yet: fill in My park in the Log contact card while you activate one.";
      xPota.appendChild(p);
      return;
    }
    for (const pd of parkDays) {
      const r = document.createElement("div");
      r.className = "lx-row lx-park"; r.setAttribute("role", "listitem");
      const w = document.createElement("span"); w.className = "lx-what";
      const b = document.createElement("b"); b.textContent = pd.park + "  " + ymd(pd.day);
      const s = document.createElement("span");
      s.textContent = pd.count + (pd.count === 1 ? " contact" : " contacts") + (pd.count >= ACTIVATION ? ": an activation" : ": " + (ACTIVATION - pd.count) + " short of an activation");
      if (pd.count >= ACTIVATION) s.className = "lx-ok";
      w.append(b, s);
      const k = document.createElement("button");
      k.type = "button"; k.className = "key sm"; k.textContent = "Download";
      k.setAttribute("aria-label", "Download the POTA file for " + pd.park + " on " + ymd(pd.day));
      k.addEventListener("click", () => run(k, async () => {
        const d = await download("for=pota&park=" + encodeURIComponent(pd.park) + "&day=" + encodeURIComponent(pd.day));
        toast("Saved " + d.name + ": upload it at pota.app (My Logs).", "info");
      }));
      r.append(w, k);
      xPota.appendChild(r);
    }
  }

  function render() {
    const op = can("operate");
    if (addBtn) addBtn.disabled = !op;
    if (exportBtn) { exportBtn.disabled = !op || !total; if (exportBtn.disabled && xPane) { xPane.hidden = true; exportBtn.setAttribute("aria-pressed", "false"); } }
    if (countEl) countEl.textContent = !loaded ? "" : (shownQuery ? found + " of " : "") + total + (total === 1 ? " contact" : " contacts");
    if (searchEl) searchEl.hidden = !op || (!total && !query);
    while (list.firstChild) list.removeChild(list.firstChild);
    for (const q of qsos) list.appendChild(row(q));
    const t = !op ? "Viewers have no log." : error ? error : !loaded ? "Loading the log…"
            : qsos.length ? (found > qsos.length ? "The newest " + qsos.length + " are shown: search to find older ones." : "")
            : shownQuery && total ? "No contact matches \u201c" + shownQuery + "\u201d."
            : !total ? "No contacts yet. Log contact (top bar) logs one by hand; FT8 offers each one it finishes." : "";
    if (statusEl.textContent !== t) statusEl.textContent = t;
    if (xPane && !xPane.hidden) renderExport();
  }

  if (addBtn) addBtn.addEventListener("click", () => { if (window.Logger) window.Logger.open(); });
  if (searchEl) searchEl.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      const v = searchEl.value.trim().replace(/\s+/g, " ");
      if (v === query) return;
      query = v; refresh();
    }, SEARCH_MS);
  });
  if (exportBtn && xPane) exportBtn.addEventListener("click", () => {
    xPane.hidden = !xPane.hidden;
    exportBtn.setAttribute("aria-pressed", String(!xPane.hidden));
    if (!xPane.hidden) { renderExport(); if (Date.now() - at > 5000) refresh(); }
  });

  // load when the LOG key shows it (and again if it is stale), and once the page knows who this is
  document.addEventListener("tr:modem", (e) => { if (e && e.detail && e.detail.mode === "log" && (!loaded || Date.now() - at > FRESH_MS)) refresh(); });
  if (window.DigitalPanel && window.DigitalPanel.mode && window.DigitalPanel.mode() === "log") refresh();
  setTimeout(() => { if (!loaded) refresh(); }, 1500);
  render();

  window.Logbook = { add, update, refresh, count: () => total, parks: () => parkDays };
})();
