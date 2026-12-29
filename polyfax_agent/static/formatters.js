"use strict";
/* The one display-formatting layer of the web UI. Its output is screen text only: it is never written into an
   input, never sent to the server and never applied to a sealed file. Use it with tabular-nums.

     count    whole numbers with thousands separators.      usd      4 decimals; caps 2 when exact.
     metric   signed quantities (progress change).          prob     beliefs in [0, 1], 2 decimals.
     percent  a ratio in [0, 1], 1 decimal.                 ms       durations.
     clock    mm:ss.                                        digest   the first 12 characters of a hash.
     clause   "C1: frame_bytes >= 80 (statement)" for a numeric clause id; any other id stands alone. */
(function (root) {
  const DASH = "\u2014";
  const NOISE = 1e-12;
  const NUMERIC = /^[-+]?(\d+(\.\d*)?|\.\d+)(e[-+]?\d+)?$/i;

  function toNumber(value) {
    if (typeof value === "number") return value;
    if (typeof value === "string" && NUMERIC.test(value.trim())) return Number(value);
    return NaN;
  }
  // Snaps binary rounding noise to zero so that "-0.0000" never appears.
  const clean = (x) => (Math.abs(x) < NOISE ? 0 : x);
  const unsignZero = (s) => (Number(s) === 0 ? s.replace(/^-/, "") : s);

  function fixed(value, places) {
    const x = toNumber(value);
    return Number.isFinite(x) ? unsignZero(clean(x).toFixed(places)) : DASH;
  }
  function count(value) {
    const x = toNumber(value);
    return Number.isFinite(x) ? String(Math.round(clean(x))).replace(/\B(?=(\d{3})+(?!\d))/g, ",") : DASH;
  }
  function usd(value, options = {}) {
    let x = toNumber(value);
    if (!Number.isFinite(x)) return DASH;
    x = clean(x);
    const size = Math.abs(x);
    const sign = x < 0 ? "-" : "";
    if (size !== 0 && size < 0.00005) return `${sign}<$0.0001`;
    const cents = options.cap && Math.abs(size - Math.round(size * 100) / 100) < 1e-9;
    return `${sign}$${size.toFixed(cents ? 2 : 4)}`;
  }
  function metric(value) {
    const x = toNumber(value);
    if (!Number.isFinite(x)) return DASH;
    const text = unsignZero(clean(x).toFixed(4));
    return x > NOISE ? `+${text}` : text;
  }
  function percent(value) {
    const x = toNumber(value);
    return Number.isFinite(x) ? `${unsignZero((clean(x) * 100).toFixed(1))}%` : DASH;
  }
  function ms(value) {
    const x = toNumber(value);
    if (!Number.isFinite(x)) return DASH;
    return x < 1000 ? `${Math.round(x)} ms` : `${(x / 1000).toFixed(1)} s`;
  }
  function clock(seconds) {
    const x = toNumber(seconds);
    if (!Number.isFinite(x) || x < 0) return "00:00";
    const total = Math.floor(x);
    return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
  }
  const digest = (value) => (typeof value === "string" && value ? value.slice(0, 12) : DASH);
  function clause(constraints, id) {
    const found = (constraints || []).find((c) => c.id === id);
    if (!found) return String(id);
    const sum = found.lhs.map((t) => (t.coeff === "1" ? t.var : `${t.coeff}*${t.var}`)).join(" + ");
    return `${id}: ${sum} ${found.op} ${found.rhs}${found.statement ? ` (${found.statement})` : ""}`;
  }

  // An intact run whose verifier core has since changed is refused like a tampered one, but never called one.
  const staleCore = (error) => String(error && error.message).startsWith("FROZEN_CORE_DRIFT");

  root.PolyfaxFormat = Object.freeze({ DASH, staleCore, count, usd, metric, prob: (v) => fixed(v, 2), percent, ms, clock, digest, clause });
})(window);
