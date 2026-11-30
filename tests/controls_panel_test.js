/* The Controls panel's rows that come and go per radio and per mode (frontend/app.js), on the REAL tr.js +
 * app.js in a Node vm on tests/fakedom.js. The markup is built here as index.html has it (the parts this test
 * reads), /api/radios answers with profiles shaped like backend/profiles.py's to_json(), and state frames come
 * in on a fake socket. No browser, no server, no radio; nothing here transmits. Run by tests/t_c1.py (unit):
 *
 *     node tests/controls_panel_test.js   -> exit 0 and "ALL PASS", or exit 1 naming each failure
 *
 *  C1. the manual notch's width keys: an Icom's WIDE / MID / NAR; a Yaesu's WIDE and NAR (it has no MID),
 *      their row hidden until the radio has answered its IF NOTCH WIDTH item (state mnotch_w_ok) and again
 *      when it answers something else; the key lit is the radio's width; a click sends mnotch_w with that
 *      width; a radio without the manual notch: no row
 *  C2. a Yaesu's WIDTH, CONTOUR and APF rows each in the modes they work in, their group only while one of
 *      them shows (FM: none; USB: WIDTH and CONTOUR; AM: CONTOUR; CW: all three); an Icom: none of it
 *  C3. the scan / FAST row (a Yaesu's ext_ops) and the antenna tuner row (has_tuner), per radio
 *  C4. VOX: its key and its level slider go together; a radio without VOX in its TX functions (a Yaesu:
 *      TeleRig never arms VOX there) shows neither
 *  C5. SPLIT is in the Radio tab's VFO group, under A=B and SWAP (the operator looked for it there, 2026-11-30),
 *      on every radio with split (QUICK SPL and TXW with it on a Yaesu), none without; a click sends split
 *      on, and off again once the radio says it is on; the TX tab's DUP keys only where the radio has them
 *      over CAT (an Icom: its group "RIT · DUP"; a Yaesu, whose shift is the FM panel's SHIFT: "RIT")
 *  C6. TUNE with the ATAS selected (TUNER SELECT = ATAS, tuner_select 3) on a Yaesu whose CAT can't start the
 *      ATAS's tune (atas_cat_tune false: the FT-991A ignored AC002 and AC001, the operator, 2026-11-30): the
 *      click sends nothing (nothing keyed) and a note says to press TUNE on the radio or tune by hand; the key
 *      dimmed; with the internal tuner selected the click sends tune_atu as before
 */
"use strict";
const { makeEnv } = require("./fakedom");

let failures = 0, checks = 0;
function check(cond, msg) { checks++; if (!cond) { failures++; console.log("FAIL " + msg); } }
function eq(a, b, msg) { const ja = JSON.stringify(a), jb = JSON.stringify(b); check(ja === jb, msg + ": got " + ja + ", want " + jb); }

const DSP = ["nb", "nr", "anotch", "mnotch"];
const caps = (o) => Object.assign({ rx_dsp: DSP, tx_funcs: ["comp", "vox", "mon"], meters: ["S", "PO"], mnotch_widths: [0, 1, 2],
                                     ext_ops: false, tuner: false, ptt: true }, o);
const PROFILES = [
  { id: "icom", make: "Icom", name: "Icom", protocol: "civ", has_scope: true, has_tuner: true, default_step: 10,
    bands: [{ name: "20", lo: 14000000, hi: 14350000 }], modes: ["USB", "CW", "FM"], steps: [{ v: 10, label: "10 Hz" }],
    capabilities: caps({ tuner: true }) },
  { id: "yaesu", make: "Yaesu", name: "Yaesu", protocol: "yaesu", has_scope: false, has_tuner: true, default_step: 10,
    bands: [{ name: "20", lo: 14000000, hi: 14350000 }], modes: ["USB", "AM", "CW-USB", "FM"], steps: [{ v: 10, label: "10 Hz" }],
    capabilities: caps({ mnotch_widths: [0, 2], ext_ops: true, tuner: true, tx_funcs: ["comp", "mon"], duplex: false }) },
  { id: "old", make: "Icom", name: "Old", protocol: "civ", has_scope: false, has_tuner: false, default_step: 10,
    bands: [{ name: "20", lo: 14000000, hi: 14350000 }], modes: ["USB"], steps: [{ v: 10, label: "10 Hz" }],
    capabilities: caps({ rx_dsp: [], tx_funcs: [], meters: [], tuner: false, split: false, duplex: false }) },
];
const jsonResponse = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body });

async function page() {
  const sockets = [];
  function FakeWS() { this.readyState = 1; this.sent = []; this.send = (d) => this.sent.push(JSON.parse(d)); this.close = () => {}; sockets.push(this); }
  const fetch = (url) => Promise.resolve(String(url).split("?")[0] === "/api/radios"
    ? jsonResponse(200, { radios: PROFILES }) : jsonResponse(404, { ok: false, error: "not_found" }));
  const e = makeEnv({ WebSocket: FakeWS, fetch });
  for (const id of ["bandRow", "modeRow", "toasts"]) e.el("div", { id });
  e.el("select", { id: "radioSel" });
  // the DSP tab's RX DSP group: the notch keys and their width row (index.html)
  const dsp = e.el("div", { class: "grp", id: "dspGrp" });
  e.el("button", { class: "key tog", "data-act": "rxfunc", "data-fn": "mnotch", id: "mnotchBtn" }, dsp);
  e.mnwRow = e.el("div", { class: "row step-row", id: "mnwRow" }, dsp);
  e.mnw = [0, 1, 2].map((w) => e.el("button", { class: "key mnw", "data-act": "mnotch_w", "data-width": String(w) }, e.mnwRow));
  // a Yaesu's WIDTH / CONTOUR / APF group, its CW group, the VFO's scan row, the TX group's tuner row
  const shape = e.el("div", { class: "grp", id: "shapeGrp" });
  for (const id of ["widthRow", "contourRow", "apfRow"]) e.el("div", { class: "row", id }, shape);
  e.el("div", { class: "grp", id: "cwGrp" });
  e.el("div", { class: "row", id: "opsRow" });
  e.tunerRow = e.el("div", { class: "row", id: "tunerRow" });
  e.tuneBtn = e.el("button", { class: "key", "data-act": "tune_atu", id: "tuneBtn", "data-tx": "" }, e.tunerRow);
  // the VFO group's split row (SPLIT, QUICK SPL, TXW) and the TX tab's RIT group with its DUP row (index.html)
  const vfo = e.el("div", { class: "grp" });
  e.splitRow = e.el("div", { class: "row", id: "splitRow" }, vfo);
  e.splitBtn = e.el("button", { class: "key tog", "data-act": "splittog", id: "splitBtn" }, e.splitRow);
  e.qsplitBtn = e.el("button", { class: "key", "data-act": "quick_split", id: "qsplitBtn" }, e.splitRow);
  e.txwBtn = e.el("button", { class: "key tog", "data-act": "toggle", "data-fn": "txw", id: "txwBtn" }, e.splitRow);
  const rit = e.el("div", { class: "grp", id: "splitGrp" });
  e.el("div", { class: "grp-title", id: "ritGrpTitle" }, rit);
  e.el("div", { class: "row step-row", id: "dupRow" }, rit);
  // the TX group's VOX key and VOX level slider (index.html)
  e.el("button", { class: "key tog", "data-act": "rxfunc", "data-fn": "vox", id: "voxBtn", "data-tx": "" });
  const vox = e.el("label", { class: "sl", "data-tx": "" });
  e.el("input", { type: "range", id: "vox_gain", "data-target": "vox_gain" }, vox);
  e.voxLevel = vox;
  e.load("tr.js");
  e.load("waterfall.js");
  e.ctx.Scope = function () { return new Proxy({ meta: {} }, { get: (t, k) => (k in t ? t[k] : () => []) }); };
  e.load("app.js");
  const ws = sockets[sockets.length - 1];
  e.frame = (f) => ws.onmessage({ data: JSON.stringify(f) });
  e.frame({ type: "hello", v: 1, conn: 3, user: "ME", role: "operator", perms: ["view", "listen", "operate", "tx"],
            status: {}, tx: { owner: null }, hb_interval: 2 });
  for (let i = 0; i < 8; i++) await e.flush();
  e.$ = (id) => e.doc.getElementById(id);
  e.shown = (el) => el.style.display !== "none" && !el.hidden;
  e.keys = () => e.mnw.filter((b) => b.style.display !== "none").map((b) => b.textContent || ["WIDE", "MID", "NAR"][+b.dataset.width]);
  e.lit = () => e.mnw.filter((b) => b.classList.contains("active")).map((b) => +b.dataset.width);
  e.state = async (o) => {
    e.frame(Object.assign({ type: "state", connected: true, radio: "icom", freq: 14074000, mode_name: "USB", filter: 1,
      main: { freq: 14074000 }, sub: { freq: 0 }, active_band: "main", mnotch_w: 0 }, o));
    for (let i = 0; i < 4; i++) await e.flush();
  };
  e.sent = (action) => ws.sent.filter((m) => m.action === (action || "mnotch_w"));
  e.click = (el) => el.dispatchEvent(new e.Event("click", { bubbles: true }));
  return e;
}

(async function main() {
  // C1: the notch width keys
  {
    const e = await page();
    await e.state({ radio: "icom", mnotch_w: 1 });
    eq([e.keys(), e.shown(e.mnwRow), e.lit()], [["WIDE", "MID", "NAR"], true, [1]], "C1 an Icom: WIDE / MID / NAR, MID lit as the radio says");
    e.click(e.mnw[2]);
    eq(e.sent(), [{ action: "mnotch_w", width: 2 }], "C1 ... a click on NAR sends its width");
    await e.state({ radio: "yaesu", mnotch_w: 0, mnotch_w_ok: false });
    eq([e.keys(), e.shown(e.mnwRow)], [["WIDE", "NAR"], false], "C1 a Yaesu: WIDE and NAR (no MID); the row hidden until its IF NOTCH WIDTH answers");
    await e.state({ radio: "yaesu", mnotch_w: 2, mnotch_w_ok: true });
    eq([e.shown(e.mnwRow), e.lit()], [true, [2]], "C1 ... answered: the row, NAR lit");
    {
      const n = e.sent().length;
      e.click(e.mnw[0]);
      eq(e.sent().slice(n), [{ action: "mnotch_w", width: 0 }], "C1 ... a click on WIDE sends width 0");
    }
    await e.state({ radio: "yaesu", mnotch_w: 2, mnotch_w_ok: false });
    eq(e.shown(e.mnwRow), false, "C1 ... answered with something else: hidden again");
    await e.state({ radio: "old" });
    eq(e.shown(e.mnwRow), false, "C1 a radio without the manual notch: no row");
    await e.state({ radio: "icom" });
    eq([e.keys(), e.shown(e.mnwRow)], [["WIDE", "MID", "NAR"], true], "C1 back on the Icom (no mnotch_w_ok in its state): its three keys");
  }
  // C2: a Yaesu's WIDTH / CONTOUR / APF rows
  {
    const e = await page();
    const rows = () => ["widthRow", "contourRow", "apfRow"].filter((id) => e.shown(e.$(id)));
    const by = async (mode) => { await e.state({ radio: "yaesu", mode_name: mode }); return [rows(), e.shown(e.$("shapeGrp"))]; };
    eq([await by("FM"), await by("USB"), await by("AM"), await by("CW-USB")],
       [[[], false], [["widthRow", "contourRow"], true], [["contourRow"], true], [["widthRow", "contourRow", "apfRow"], true]],
       "C2 a Yaesu: FM none (the group hidden), USB WIDTH + CONTOUR, AM CONTOUR, CW all three");
    eq(e.shown(e.$("cwGrp")), true, "C2 ... its CW group in CW");
    await e.state({ radio: "icom", mode_name: "CW" });
    eq([rows(), e.shown(e.$("shapeGrp")), e.shown(e.$("cwGrp"))], [[], false, false], "C2 an Icom: none of it");
  }
  // C3: the scan / FAST row and the tuner row
  {
    const e = await page();
    await e.state({ radio: "yaesu" });
    eq([e.shown(e.$("opsRow")), e.shown(e.$("tunerRow"))], [true, true], "C3 a Yaesu: the scan row, the tuner row");
    await e.state({ radio: "icom" });
    eq([e.shown(e.$("opsRow")), e.shown(e.$("tunerRow"))], [false, true], "C3 an Icom with a tuner: no scan row, the tuner row");
    await e.state({ radio: "old" });
    eq([e.shown(e.$("opsRow")), e.shown(e.$("tunerRow"))], [false, false], "C3 a radio with neither: neither");
  }
  // C4: VOX's key and level
  {
    const e = await page();
    const both = () => [e.shown(e.$("voxBtn")), e.shown(e.voxLevel)];
    await e.state({ radio: "icom" });
    eq(both(), [true, true], "C4 an Icom: the VOX key and its level");
    await e.state({ radio: "yaesu" });
    eq(both(), [false, false], "C4 a Yaesu (no VOX in its TX functions): neither");
    await e.state({ radio: "icom" });
    eq(both(), [true, true], "C4 ... back on the Icom: both again");
  }
  // C5: SPLIT beside the VFOs; the DUP keys where the radio has them
  {
    const e = await page();
    const look = () => [e.shown(e.splitRow), e.shown(e.splitBtn), e.shown(e.qsplitBtn), e.shown(e.txwBtn),
                        e.shown(e.$("dupRow")), e.$("ritGrpTitle").textContent];
    await e.state({ radio: "yaesu", split: 0 });
    eq(look(), [true, true, true, true, false, "RIT"], "C5 a Yaesu: SPLIT, QUICK SPL and TXW beside the VFOs; no DUP keys (its shift is the FM panel's): \"RIT\"");
    e.click(e.splitBtn);
    eq(e.sent("split"), [{ action: "split", on: true }], "C5 ... a click on SPLIT sends split on");
    await e.state({ radio: "yaesu", split: 1 });
    check(e.splitBtn.classList.contains("on"), "C5 ... lit once the radio says split");
    e.click(e.splitBtn);
    eq(e.sent("split").slice(1), [{ action: "split", on: false }], "C5 ... and a click then sends it off");
    await e.state({ radio: "icom", split: 0 });
    eq(look(), [true, true, false, false, true, "RIT · DUP"], "C5 an Icom: SPLIT (no QUICK SPL / TXW); its DUP keys: \"RIT · DUP\"");
    await e.state({ radio: "old" });
    eq([e.shown(e.splitRow), e.shown(e.$("dupRow"))], [false, false], "C5 a radio without split or duplex: neither");
  }
  // C6: TUNE with the ATAS selected
  {
    const e = await page();
    const toasts = () => e.$("toasts").childNodes.map((t) => t.textContent).join(" | ");
    await e.state({ radio: "yaesu", tuner_select: 3 });
    e.click(e.tuneBtn);
    for (let i = 0; i < 4; i++) await e.flush();
    const sent = e.sent("tune_atu").length + e.sent("tx_claim").length;
    eq(sent, 0, "C6 the ATAS selected on a Yaesu: TUNE sends nothing (no tune_atu, no claim)");
    check(/tunes the ATAS only from its own TUNE key/.test(toasts()) && /by hand/.test(toasts()),
          "C6 ... and says to press TUNE on the radio, or tune by hand: " + toasts());
    check(e.tuneBtn.classList.contains("dim"), "C6 ... the key dimmed");
    await e.state({ radio: "yaesu", tuner_select: 1 });
    check(!e.tuneBtn.classList.contains("dim"), "C6 the internal tuner selected: not dimmed");
    e.click(e.tuneBtn);
    for (let i = 0; i < 4; i++) await e.flush();
    check(e.sent("tune_atu").length + e.sent("tx_claim").length > 0, "C6 ... and TUNE goes to the server as before");
  }
  console.log(failures ? `${failures} of ${checks} checks FAILED` : `ALL PASS (${checks} checks)`);
  process.exit(failures ? 1 : 0);
})().catch((err) => { console.log("FAIL (crash) " + (err && err.stack || err)); process.exit(1); });
