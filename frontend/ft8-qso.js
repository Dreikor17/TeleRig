/* TeleRig FT8 contacts: what to send next, from what was decoded (no page, no radio: ft8-tx.js sends).
 *
 * Modelled on OpenX6X00's FT8 sequence (src/ft8/qso.cpp, Guru-RF/OpenX6X00, GPL-3.0; written here anew in
 * JavaScript, no code copied) and on WSJT-X's standard contact:
 *     they: CQ K1ABC FN42          we: K1ABC W9XYZ EN53      (Tx1, a call)
 *     they: W9XYZ K1ABC -12        we: K1ABC W9XYZ R-09      (Tx3, their report received, ours)
 *     they: W9XYZ K1ABC RR73       we: K1ABC W9XYZ 73        (Tx5)            logged at their RR73
 * or, when we call CQ:
 *     we: CQ W9XYZ EN53            they: W9XYZ K1ABC FN42
 *     we: K1ABC W9XYZ -12 (Tx2)    they: W9XYZ K1ABC R-09
 *     we: K1ABC W9XYZ RR73 (Tx4)   they: W9XYZ K1ABC 73                       logged at their R-report
 *
 * Who starts a contact (the operator's rule, 2026-12-08):
 *   - answering someone: the operator picks the station (pick()) and presses Send. Nothing here starts a
 *     contact with a station by itself, except:
 *   - our own CQ (cq()): sending a CQ is the operator's go-ahead to work whoever answers it. A station that
 *     calls us while the CQ (origin "cq") is on gets the answer; a second caller in the meantime waits as
 *     the next, answered once the current contact is over. Once the operator picks someone, origin is
 *     "call": callers are listed, never answered by themselves.
 * From the first message on, each answer of the station moves the contact on (WSJT-X's Auto Seq).
 *
 * Retries: a message goes out at most `retries` times without an answer (RR73 and 73 once), then the
 * contact is dropped. A dropped or finished contact whose report went out waits ASIDE_SLOTS slots: its
 * station's late R-report, RR73, RRR or 73 still logs it (once).
 *
 * A contact is logged once both reports are known, at the station's R-report (we called CQ), RR73, RRR or
 * 73; or by hand (logNow()).
 *
 * Ft8Qso.create({ me(), grid(), retries(), onLog(qso) }) -> {
 *   cq(), pick(msg), call(dx), stop(), rx(decodes, listen), sent(text), newSlot(), next(), setNext(i), messages(),
 *   canLog(), logNow(), view(), callers(now), parse(text) }
 */
(function (root, factory) {
  const m = factory();
  if (typeof module === "object" && module.exports) module.exports = m;
  else root.Ft8Qso = m;
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";
  const ASIDE_SLOTS = 4, ASIDE_MAX = 4, CALLER_MS = 120000, CALLERS_MAX = 6;
  const T = { CQ: "cq", GRID: "grid", RPT: "rpt", RRPT: "rrpt", RR73: "rr73", S73: "73", OTHER: "" };

  const bare = (w) => String(w || "").replace(/^<|>$/g, "");
  const isRpt = (t) => /^[+-][0-9]{1,2}$/.test(t);
  const isGrid = (t) => /^[A-R]{2}[0-9]{2}$/.test(t) && t !== "RR73";
  const isCall = (w) => /^[A-Z0-9/]{3,11}$/.test(w) && /[0-9]/.test(w) && /[A-Z]/.test(w);
  const isMod = (w) => /^[A-Z]{1,4}$/.test(w) || /^[0-9]{3}$/.test(w);          // CQ DX, CQ POTA, CQ NA, CQ 290
  const fmt = (n) => { const v = Math.max(-30, Math.min(49, Math.round(+n || 0))); return (v < 0 ? "-" : "+") + String(Math.abs(v)).padStart(2, "0"); };
  const num = (s) => parseInt(String(s).replace("+", ""), 10);
  // a callsign as the operator's own: W9XYZ matches W9XYZ/P and <W9XYZ>
  const same = (w, c) => { const b = bare(w); return !!c && (b === c || b.split("/").includes(c)); };

  /* One decoded message: {type, de (the sender), to, grid, rpt (their report of us, a number), toMe}.
   * "<...>" (a call known only by its hash) names nobody that can be answered: de stays "". */
  function parse(text, me) {
    const out = { type: T.OTHER, de: "", to: "", grid: "", rpt: null, toMe: false };
    let w = String(text || "").trim().toUpperCase().split(/\s+/).filter(Boolean);
    if (!w.length) return out;
    if (w.length >= 5 && String(text).indexOf(";") >= 0) {              // "A RR73; B <C> -05" (a DXpedition's two in one)
      if (same(w[0], me)) w = [w[0], w[3], "RR73"];
      else w = [w[2], w[3], w[4]];
    }
    if (w[0] === "CQ") {
      const ci = w.length > 2 && isMod(w[1]) && !isGrid(w[2]) ? 2 : 1;
      const de = bare(w[ci] || "");
      out.type = T.CQ;
      if (de !== "..." && isCall(de)) out.de = de;
      if (isGrid(w[ci + 1] || "")) out.grid = w[ci + 1];
      return out;
    }
    if (w.length < 2) return out;
    out.to = bare(w[0]);
    const de = bare(w[1]);
    if (de !== "..." && isCall(de)) out.de = de;
    out.toMe = !!me && same(w[0], me);
    const x = w[2] || "";
    if (x === "73") out.type = T.S73;
    else if (x === "RR73" || x === "RRR") out.type = T.RR73;
    else if (/^R[+-][0-9]{1,2}$/.test(x)) { out.type = T.RRPT; out.rpt = num(x.slice(1)); }
    else if (isRpt(x)) { out.type = T.RPT; out.rpt = num(x); }
    else if (isGrid(x)) { out.type = T.GRID; out.grid = x; }
    else if (!x) out.type = T.GRID;                                      // "W9XYZ K1ABC": a call with no grid
    if (!out.de) out.type = out.type === T.OTHER ? T.OTHER : out.type;
    return out;
  }

  function create(opts) {
    const me = () => String((opts && opts.me && opts.me()) || "").toUpperCase();
    const grid = () => String((opts && opts.grid && opts.grid()) || "");
    const retries = () => Math.max(1, Math.min(15, Math.round(+((opts && opts.retries && opts.retries()) || 6))));
    const onLog = (q) => { try { if (opts && opts.onLog) opts.onLog(q); } catch (_) {} };

    // a contact: call, grid, rcvd (their report of us), snr (ours of them, latest), sentRpt (the one made
    // last), outRpt (the one that went out), last (the type last heard from them), quiet (slots since),
    // saved, ended, on (first heard, s)
    const contact = (call) => ({ call, grid: "", rcvd: null, snr: null, sentRpt: null, outRpt: null, reportText: "",
                                 reportOut: false, last: T.CQ, quiet: 0, saved: false, ended: false,
                                 on: Math.floor(Date.now() / 1000), hz: 0 });
    let cur = null, nxt = null, aside = [];
    let origin = null;                          // "cq" | "call" | null (stopped)
    let tx = null;                              // { text, left } the message queued, the times it may still go
    let callers = [];                           // stations that called us lately, for the list: {call, text, snr, at, hz, start}

    const finished = (c) => c.last === T.RR73 || c.last === T.S73;
    const over = (c) => c.ended && c.quiet >= 2;
    const canSave = (c) => !!c && c.rcvd !== null && (c.outRpt !== null || c.sentRpt !== null) && !c.saved;
    function heard(c, type, snr, hz) {
      c.last = type; c.quiet = 0;
      if (hz) c.hz = hz;
      if (snr !== undefined && snr !== null) c.snr = snr;
      if (type === T.CQ || type === T.GRID || type === T.RPT) c.ended = false;
    }
    function save(c, late) {
      if (canSave(c)) {
        c.saved = true;
        onLog({ call: c.call, grid: c.grid, rcvd: fmt(c.rcvd), sent: fmt(c.reportOut ? c.outRpt : c.sentRpt), on: c.on,
                off: Math.floor(Date.now() / 1000), late: !!late });
      }
      if (c.saved) c.ended = true;
    }
    function putAside(c) {
      if (!c) return;
      if (!c.reportOut && !c.saved) return;     // its station never had our report: nothing to wait for
      aside = aside.filter((a) => a.call !== c.call);
      if (aside.length >= ASIDE_MAX) aside.shift();
      c.quiet = 0;
      aside.push(c);
    }
    const findAside = (call) => aside.find((a) => a.call === call) || null;
    function takeAside(call) { const a = findAside(call); if (a) aside = aside.filter((x) => x !== a); return a; }
    function contactFor(call) {
      if (nxt && nxt.call === call) { const c = nxt; nxt = null; return c; }
      return takeAside(call) || contact(call);
    }
    function takeOver(call) { const c = contactFor(call); putAside(cur); cur = c; }

    // our next message to the contact, by what it sent last (qso.cpp make_answer_text)
    function answerText(c) {
      const m = me(), g = grid();
      switch (c.last) {
        case T.CQ: return c.call + " " + m + (g ? " " + g : "");
        case T.GRID: c.sentRpt = c.snr === null ? -10 : c.snr; return (c.reportText = c.call + " " + m + " " + fmt(c.sentRpt));
        case T.RPT: c.sentRpt = c.snr === null ? -10 : c.snr; return (c.reportText = c.call + " " + m + " R" + fmt(c.sentRpt));
        case T.RRPT: return c.call + " " + m + " RR73";
        case T.RR73: return c.call + " " + m + " 73";
      }
      return "";
    }
    function answer(c, left) { tx = { text: answerText(c), left: left }; }

    // the contact a message to us moves on, when it may (qso.cpp get_candidate_to_update): the current one;
    // with our CQ on, a new caller (the current one, or the next)
    function contactToUpdate(call) {
      if (cur && cur.call === call) return cur;
      if (origin !== "cq") return null;
      if (!cur) { cur = contactFor(call); return cur; }
      if (over(cur)) { takeOver(call); return cur; }
      if (!nxt) { nxt = contactFor(call); return nxt; }
      return nxt.call === call ? nxt : null;
    }
    // a late R-report of a contact put aside, with nothing else going on: it is the current one again, for our RR73
    function takeUp(call) {
      if (!origin || !findAside(call)) return false;
      if (cur && !over(cur)) return false;
      const c = takeAside(call);
      if (cur) putAside(cur);
      cur = c;
      return true;
    }

    function one(d, listen) {
      const m = me(), p = parse(d.text, m);
      if (!p.toMe || !p.de || p.de === m) return p;
      noteCaller(p, d);
      if (!origin || listen) return p;            // stopped, or not sending: listed, never answered
      const snr = d.snr;
      if (p.type === T.GRID || p.type === T.RPT) {
        const c = contactToUpdate(p.de);
        if (!c) return p;
        heard(c, p.type, snr, d.freq);
        if (p.grid) c.grid = p.grid;
        if (p.type === T.RPT) c.rcvd = p.rpt;
        if (c === cur) answer(cur, retries());
      } else if (p.type === T.RRPT) {
        if ((cur && cur.call === p.de) || takeUp(p.de)) {
          heard(cur, T.RRPT, snr, d.freq);
          cur.rcvd = p.rpt;
          save(cur);
          answer(cur, 1);
        } else {
          const a = findAside(p.de);
          if (a) { heard(a, T.RRPT, snr, d.freq); a.rcvd = p.rpt; save(a, true); }
        }
      } else if (p.type === T.RR73) {
        if (cur && cur.call === p.de) {
          heard(cur, T.RR73, snr, d.freq);
          save(cur);
          answer(cur, 1);
        } else {
          const a = findAside(p.de);
          if (a) { heard(a, T.RR73, snr, d.freq); save(a, true); }
        }
      } else if (p.type === T.S73) {
        if (cur && cur.call === p.de) {
          heard(cur, T.S73, snr, d.freq);
          save(cur);
          if (cur.saved && tx && tx.text.indexOf(cur.call + " ") === 0) tx = null;   // nothing more for it
          putAside(cur);
          cur = null;
          if (nxt) { cur = nxt; nxt = null; answer(cur, retries()); }
        } else {
          const a = findAside(p.de);
          if (a) { heard(a, T.S73, snr, d.freq); save(a, true); }
        }
      }
      return p;
    }
    function noteCaller(p, d) {
      const now = Date.now();
      callers = callers.filter((c) => c.call !== p.de && now - c.at < CALLER_MS);
      callers.push({ call: p.de, text: String(d.text || ""), snr: d.snr, hz: d.freq, start: d.start, at: now });
      if (callers.length > CALLERS_MAX) callers.shift();
    }

    return {
      parse: (text) => parse(text, me()),
      /* our CQ: whoever answers it is worked */
      cq() {
        if (!me()) return false;
        putAside(cur); cur = null; putAside(nxt); nxt = null;
        origin = "cq";
        const g = grid();
        tx = { text: "CQ " + me() + (g ? " " + g : ""), left: Infinity };
        return true;
      },
      /* the operator picked a message (a row): its sender is the contact, the answer the one its message calls
       * for. {text, snr, freq, start} -> {dx, per} or null (nobody to answer) */
      pick(d) {
        const m = me(), p = parse(d && d.text, m);
        if (!m || !p.de || p.de === m) return null;
        if (p.toMe && p.type === T.S73) return null;
        const type = p.toMe ? p.type : T.CQ;
        if (!cur || cur.call !== p.de) takeOver(p.de);
        nxt = null;
        heard(cur, type, d.snr, d.freq);
        if (p.grid) cur.grid = p.grid;
        if (type === T.RPT || type === T.RRPT) cur.rcvd = p.rpt;
        if (!(p.toMe && origin === "cq")) origin = "call";      // a caller to our CQ picked: the CQ still stands
        answer(cur, type === T.RRPT || type === T.RR73 ? 1 : retries());
        return { dx: p.de };
      },
      /* a call typed by hand: Tx1 to it */
      call(dx) {
        const c = String(dx || "").trim().toUpperCase();
        if (!me() || !isCall(c) || c === me()) return null;
        if (!cur || cur.call !== c) takeOver(c);
        nxt = null;
        heard(cur, T.CQ);
        origin = "call";
        answer(cur, retries());
        return { dx: c };
      },
      stop() { putAside(cur); cur = null; putAside(nxt); nxt = null; origin = null; tx = null; },
      /* one slot's decodes (every message of it; the strongest first, as two callers at once go first-heard) */
      rx(decodes, listen) {
        const out = [];
        for (const d of (decodes || []).slice().sort((a, b) => b.snr - a.snr)) out.push(one(d, !!listen));
        return out;
      },
      /* a message of ours went out */
      sent(text) {
        if (tx && tx.text === text && tx.left !== Infinity) tx.left--;
        for (const c of [cur, nxt].concat(aside)) {
          if (c && c.reportText && c.reportText === text) { c.reportOut = true; c.outRpt = c.sentRpt; }
        }
        if (tx && tx.left <= 0) tx = null;
      },
      /* a slot went by (every 15 s, ours or theirs) */
      newSlot() {
        aside = aside.filter((a) => ++a.quiet <= ASIDE_SLOTS);
        if (cur) {
          const tries = cur.last === T.RRPT || finished(cur) ? 1 : retries();
          if (++cur.quiet > 2 * tries + 1) { putAside(cur); cur = null; }
        }
        if (nxt) { putAside(nxt); nxt = null; }
      },
      next: () => (tx && tx.left > 0 ? tx.text : ""),
      origin: () => origin,
      /* the six standard messages to the current contact (Tx1..Tx6), as the operator may choose one */
      messages() {
        const m = me(), g = grid(), c = cur, r = c ? fmt(c.reportOut ? c.outRpt : (c.snr === null ? -10 : c.snr)) : "";
        const dx = c ? c.call : "";
        return [dx && m ? dx + " " + m + (g ? " " + g : "") : "", dx && m ? dx + " " + m + " " + r : "",
                dx && m ? dx + " " + m + " R" + r : "", dx && m ? dx + " " + m + " RR73" : "",
                dx && m ? dx + " " + m + " 73" : "", m ? "CQ " + m + (g ? " " + g : "") : ""];
      },
      /* the operator chose Tx i (1..6) */
      setNext(i) {
        const list = this.messages(), text = list[i - 1];
        if (!text) return false;
        if (i === 6) return this.cq();
        if (cur && (i === 2 || i === 3)) { cur.sentRpt = cur.reportOut ? cur.outRpt : (cur.snr === null ? -10 : cur.snr); cur.reportText = text; }
        origin = origin || "call";
        tx = { text, left: i >= 4 ? 1 : retries() };
        return true;
      },
      canLog: () => canSave(cur),
      logNow() { if (!canSave(cur)) return false; save(cur); return true; },
      /* for the page: the contact, the next caller, the stations that called us lately */
      view() {
        return { dx: cur ? cur.call : "", grid: cur ? cur.grid : "", rcvd: cur && cur.rcvd !== null ? fmt(cur.rcvd) : "",
                 sent: cur && (cur.reportOut || cur.sentRpt !== null) ? fmt(cur.reportOut ? cur.outRpt : cur.sentRpt) : "",
                 hz: cur ? cur.hz : 0, logged: !!(cur && cur.saved), next: nxt ? nxt.call : "", origin, text: this.next() };
      },
      /* who called us lately, the stations of this contact and those done or waiting aside left out */
      callers(now) {
        const t = now || Date.now(), busy = new Set([cur, nxt].concat(aside).filter(Boolean).map((c) => c.call));
        return callers.filter((c) => t - c.at < CALLER_MS && !busy.has(c.call)).slice().reverse();
      },
    };
  }
  return { create, parse, fmt, T };
});
