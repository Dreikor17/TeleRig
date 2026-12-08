/* The FT8 test signal maker for tests/ft8_test.js: the page's own encoder (frontend/ft8-encode.js: the message
 * packing, CRC, LDPC and tones ported from ft8_lib by Kārlis Goba, YL3JG, MIT licence) with a plain
 * continuous-phase FSK synthesiser and seeded noise, TeleRig's own.
 *
 *   pack(text) -> 10-byte payload (77 bits) | null;  tones(payload) -> 79 tones;
 *   add(buf, rate, tones, { f0, start, snr })  adds one signal: f0 the lowest tone (Hz), start in s from the
 *   buffer's start, snr in dB in 2500 Hz against noise(buf, rate, sigma, seed)'s level
 */
"use strict";

const { pack, packNonstd, tones, hash22 } = require("../frontend/ft8-encode.js");

// ---- signals and noise (TeleRig's own) ----
function rng(seed) {                             // mulberry32
  let a = seed >>> 0;
  return () => { a = (a + 0x6D2B79F5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}
function noise(buf, rate, sigma, seed) {         // white Gaussian noise of standard deviation sigma
  const r = rng(seed || 1);
  for (let i = 0; i < buf.length; i += 2) {
    const u = Math.max(1e-12, r()), v = r(), m = sigma * Math.sqrt(-2 * Math.log(u));
    buf[i] += m * Math.cos(2 * Math.PI * v);
    if (i + 1 < buf.length) buf[i + 1] += m * Math.sin(2 * Math.PI * v);
  }
  return buf;
}
function add(buf, rate, tn, o) {                 // continuous-phase FSK, 6.25 Hz spacing, 0.16 s symbols
  const sigma = o.sigma || 0.05, nb = (sigma * sigma * 2500) / (rate / 2);    // noise power in 2500 Hz
  const amp = Math.sqrt(2 * nb * Math.pow(10, o.snr / 10)), sym = Math.round(rate * 0.16);
  let ph = 0, i = Math.round(o.start * rate);
  for (let s = 0; s < 79; s++) {
    const w = (2 * Math.PI * (o.f0 + tn[s] * 6.25)) / rate;
    for (let k = 0; k < sym; k++, i++) { if (i >= 0 && i < buf.length) buf[i] += amp * Math.sin(ph); ph += w; }
  }
  return buf;
}

module.exports = { pack, packNonstd, tones, add, noise, hash22 };
