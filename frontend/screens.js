/* TeleRig — the radio's own screen in the VFO tile (profile.screen).
 *
 * A radio with a `screen` in its profile has its VFO tile drawn the way its own display looks (the operator,
 * 2026-11-30: "a custom display for each radio model to match what the physical radio looks like"). The VFO
 * tile's elements stay what they are (the digits you click to type a frequency and scroll to tune, the meter
 * and its keys, the step keys: app.js), so nothing about operating it changes; style.css lays them out as the
 * radio does (.scr-<id> on the tile), and this file fills in what only the radio's screen shows: its clock,
 * its icons (TUNER / ATAS, ATT, SPLIT, the shift, the preamp, the tone), HI-SWR, VFO-B (while split) or the
 * clarifier offset under the digits, its mode names, and its meter scales.
 *
 * FT-991A: the layout of Operating Manual p.24 ("About the Display"), its colors from the operator's photos of
 * the radio (2026-11-30). Its meter scales are read off that screen: S 1-9 and +20/+40/+60 dB over one bar, PO
 * 0-150 W and SWR 1.0-infinity under it, at the places the radio prints them (SWR 3.0 under S9). They put the
 * radio's reading (RM, 0..255) where the radio itself draws it, if RM spans the bar as its S-meter does (not
 * checked against a known power or load). Its ALC / COMP / ID / VDD scales aren't known: the label alone.
 *
 * Nothing here sends anything to the radio: it only draws.
 */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);

  const SCREENS = {
    ft991a: {
      // its own mode names, where they differ from TeleRig's (D-L / D-U on the operator's screen; the rest by
      // the same pattern, not seen on the radio)
      modes: { "DATA-LSB": "D-L", "DATA-USB": "D-U", "DATA-FM": "D-FM", "CW-USB": "CW-U", "CW-LSB": "CW-L",
               "RTTY-LSB": "RTTY-L", "RTTY-USB": "RTTY-U" },
      vfo: "VFO-A",
      sScale: ["1", "3", "5", "7", "9", "+20", "+40", "+60dB"],
      // the TX meter under the bar: its name and, where it is known, the radio's own scale (place on the bar, %)
      tx: {
        PO:   { label: "PO", marks: [["0", 0], ["10", 24], ["50", 51.7], ["100", 73.4], ["150W", 96]] },
        SWR:  { label: "SWR", marks: [["1.0", 5], ["1.5", 20], ["2.0", 30.7], ["3.0", 47.7], ["5.0", 63.5], ["∞", 79]] },
        ALC:  { label: "ALC" }, COMP: { label: "COMP" }, Id: { label: "ID" }, Vd: { label: "VDD" },
      },
      sub: true,          // VFO-B while split, else the clarifier offset, under the digits
    },
  };
  const DEFAULT_S = ["S1", "3", "5", "7", "9", "+20", "+40", "+60"];

  let cur = null, curId = "", clockTimer = 0;

  function fit() { const b = $("bands"); return b ? b.parentElement : null; }

  // the radio's frequency style: MHz.kHz, then the 100 Hz and 10 Hz digits small (no 1 Hz digit)
  function freqParts(hz) {
    hz = Math.max(0, Math.round(+hz || 0));
    const mhz = Math.floor(hz / 1e6), khz = Math.floor(hz / 1000) % 1000, lo = Math.floor(hz / 10) % 100;
    return [mhz + "." + String(khz).padStart(3, "0"), String(lo).padStart(2, "0")];
  }
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  // the profile picked (app.js renderRadio): this radio's screen, or TeleRig's own layout
  function apply(p) {
    const id = (p && p.screen && SCREENS[p.screen]) ? p.screen : "";
    const f = fit();
    cur = id ? SCREENS[id] : null;
    if (f) {
      if (curId) f.classList.remove("scr", "scr-" + curId);
      if (id) f.classList.add("scr", "scr-" + id);
    }
    const blk = $("meterBlock");
    if (blk) {
      if (curId) blk.classList.remove("scr-m");
      if (id) blk.classList.add("scr-m");
    }
    curId = id;
    const sc = document.querySelector("#meterBlock .meter-scale");
    if (sc) {
      const words = cur ? cur.sScale : DEFAULT_S;
      sc.querySelectorAll("span").forEach((sp, i) => { if (words[i] !== undefined) sp.textContent = words[i]; });
    }
    const v = $("mainVfo");
    if (v) v.textContent = cur ? cur.vfo : "VFO A";
    clearInterval(clockTimer);
    clockTimer = 0;
    if (cur) { tick(); clockTimer = setInterval(tick, 15000); }
  }
  function tick() {                                  // the radio's clock: UTC, as it shows it (12:34Z)
    const c = $("scrClock"); if (!c) return;
    const d = new Date();
    c.textContent = String(d.getUTCHours()).padStart(2, "0") + ":" + String(d.getUTCMinutes()).padStart(2, "0") + "Z";
  }

  // each state frame (app.js updateState, after the digits): the icons, HI-SWR, VFO-B / CLAR, the mode name
  function render(s, p) {
    if (!cur || !s) return;
    const on = !!s.connected;
    const m = $("mainMode");
    if (m && s.mode_name) m.textContent = cur.modes[s.mode_name] || s.mode_name;
    const hs = $("scrHiSwr");
    if (hs) hs.hidden = !(on && s.hi_swr);
    renderIcons(s, p, on);
    renderSub(s, on);
  }
  function renderIcons(s, p, on) {
    const box = $("scrIcons"); if (!box) return;
    const fm = /FM/.test(s.mode_name || "");
    const pre = (p && p.preamp_labels) || [];
    const l1 = [], l2 = [];
    if (on) {
      if (s.tuner_select === 3) l1.push(["ATAS", "badge" + (s.tuning ? " blink" : "")]);
      else if ((s.tuner || 0) > 0) l1.push(["TUNER", "badge" + (s.tuning ? " blink" : "")]);
      if ((s.att || 0) > 0) l1.push(["ATT", ""]);
      if ((s.split || 0) > 0) l1.push(["SPLIT", ""]);
      if (fm && s.rpt_shift === 1) l1.push(["[+]", ""]);
      if (fm && s.rpt_shift === 2) l1.push(["[-]", ""]);
      if (pre.length && pre[s.preamp || 0]) l2.push([pre[s.preamp || 0], ""]);
      const tm = s.tone_mode || 0;
      if (fm && tm === 1) { l2.push(["ENC", ""]); l2.push(["DEC", ""]); }
      else if (fm && tm === 2) l2.push(["ENC", ""]);
      else if (fm && tm >= 3) l2.push(["DCS", ""]);
      if (s.lock) l2.push(["LOCK", ""]);
    }
    const key = JSON.stringify([l1, l2]);
    if (box._key === key) return;
    box._key = key;
    box.textContent = "";
    for (const line of [l1, l2]) {
      const row = el("span", "scr-iline");
      for (const [t, c] of line) row.appendChild(el("b", "scr-ico" + (c ? " " + c : ""), t));
      box.appendChild(row);
    }
  }
  function renderSub(s, on) {
    const box = $("scrSub"); if (!box) return;
    const split = on && (s.split || 0) > 0 && (s.freq_b || 0) > 0;
    let key;
    if (!on) key = "off";
    else if (split) key = "b|" + s.freq_b + "|" + (s.mode_b || "");
    else key = "c|" + (s.rit_freq || 0);
    if (box._key === key) return;
    box._key = key;
    box.textContent = "";
    box.classList.toggle("vfob", split);
    if (!on) return;
    if (split) {
      const lab = el("span", "scr-sublab");
      lab.appendChild(el("i", "scr-vfob", "VFO-B"));
      if (s.mode_b) lab.appendChild(el("b", "scr-mode", cur.modes[s.mode_b] || s.mode_b));
      box.appendChild(lab);
      const [hi, lo] = freqParts(s.freq_b);
      const f = el("span", "scr-subfreq");
      f.appendChild(el("span", "", hi));
      f.appendChild(el("small", "", lo));
      f.title = "VFO-B: " + hi + lo + " (where the split transmits)";
      box.appendChild(f);
    } else {
      const hz = +s.rit_freq || 0;
      box.appendChild(el("i", "scr-clar", "CLAR"));
      box.appendChild(el("span", "scr-clarhz", (hz > 0 ? "+" : hz < 0 ? "−" : "") + Math.abs(hz) + "Hz"));
    }
  }
  // the TX scale under the meter's bar on this screen (app.js renderTxScale): { label, marks } or null
  function txScale(key) {
    if (!cur) return null;
    return cur.tx[key] || { label: key };
  }

  window.RadioScreen = { apply, render, txScale, active: () => !!cur, id: () => curId, freqParts };
})();
