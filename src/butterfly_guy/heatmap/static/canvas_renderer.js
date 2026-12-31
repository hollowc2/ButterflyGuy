/* HiDPI HTML5 Canvas Renderer for SPX Butterfly Fly-Surface Heatmap & Scrubber */

const MONO_FONT =
  'ui-monospace, "SF Mono", "IBM Plex Mono", "Cascadia Mono", "DejaVu Sans Mono", Menlo, monospace';
const SANS_FONT =
  '-apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", Roboto, Helvetica, Arial, sans-serif';

export const LEGEND_DEFS = {
  debit: {
    gradient:
      "linear-gradient(90deg, #dc3528 0%, #9e1f1c 12%, #08132a 24%, #132a5c 38%, #1d4ed8 64%, #3b82f6 84%, #60a5fa 100%)",
    stops: ["≤3% / cheap", "3–10%", "20%", "35%", "45%+"],
    notes: [
      { color: "#dc3528", label: "≤3% / z≤-2" },
      { color: "#132a5c", label: "10% Rule" },
      { color: "#3b82f6", label: "Higher Debit" },
    ],
  },
  pct_width: {
    gradient:
      "linear-gradient(90deg, #dc3528 0%, #10b981 18%, #0d9488 32%, #0f172a 52%, #1d4ed8 76%, #60a5fa 100%)",
    stops: ["≤0%", "3%", "10%", "18%", "35%+"],
    notes: [
      { color: "#dc3528", label: "≤0% arb" },
      { color: "#10b981", label: "3–10% rule" },
      { color: "#60a5fa", label: ">18% rich" },
    ],
  },
  rr: {
    gradient:
      "linear-gradient(90deg, #0f172a 0%, #1e3a8a 28%, #2563eb 52%, #0891b2 76%, #10b981 100%)",
    stops: ["<2x", "4x", "6x", "9x", "14x+"],
    notes: [
      { color: "#1e3a8a", label: "4–8x" },
      { color: "#10b981", label: "≥9x sweet" },
    ],
  },
  score: {
    gradient:
      "linear-gradient(90deg, #0f172a 0%, #1e3a8a 30%, #2563eb 55%, #06b6d4 75%, #f59e0b 92%, #fbbf24 100%)",
    stops: ["1", "3", "5", "7", "9–10"],
    notes: [
      { color: "#06b6d4", label: "7–8 strong" },
      { color: "#f59e0b", label: "9–10 prime" },
    ],
  },
  mispricing: {
    gradient:
      "linear-gradient(90deg, #dc3528 0%, #7f1d1d 26%, #111827 50%, #1e3a8a 74%, #3b82f6 100%)",
    stops: ["-2.5σ", "-1.5σ", "0σ", "+1.5σ", "+2.5σ"],
    notes: [
      { color: "#dc3528", label: "Cheap vs row" },
      { color: "#3b82f6", label: "Rich vs row" },
    ],
  },
  spread: {
    gradient:
      "linear-gradient(90deg, #08132a 0%, #132a5c 25%, #b45309 60%, #dc3528 100%)",
    stops: ["$0.05", "$0.10", "$0.35", "$0.60", "$0.80+"],
    notes: [
      { color: "#132a5c", label: "Tight" },
      { color: "#f59e0b", label: "Moderate" },
      { color: "#dc3528", label: "Wide" },
    ],
  },
};

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function lerp(a, b, t) {
  return a + (b - a) * t;
}

function lerpRgb(c1, c2, t) {
  const k = clamp(t, 0, 1);
  return [
    Math.round(lerp(c1[0], c2[0], k)),
    Math.round(lerp(c1[1], c2[1], k)),
    Math.round(lerp(c1[2], c2[2], k)),
  ];
}

function rgbStr(rgb) {
  return `rgb(${rgb[0]},${rgb[1]},${rgb[2]})`;
}

function luminance(rgb) {
  return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
}

function formatStrike(s) {
  if (s === null || s === undefined || Number.isNaN(Number(s))) return "";
  const n = Number(s);
  return Number.isInteger(n) ? String(n) : n.toFixed(1).replace(/\.0$/, "");
}

/**
 * Resiliently look up a cell inside surface.calls or surface.puts.
 * Handles Python float ("7415.0") or int ("7415") JSON keys.
 */
export function getCell(surface, side, width, strike) {
  if (!surface) return null;
  const sideMap = side === "CALL" ? surface.calls : surface.puts;
  if (!sideMap) return null;
  const wMap = sideMap[String(width)] || sideMap[Number(width).toFixed(1)];
  if (!wMap) return null;

  const sNum = Number(strike);
  const k1 = String(strike);
  if (wMap[k1]) return wMap[k1];
  const k2 = String(Math.round(sNum));
  if (Number.isInteger(sNum) && wMap[k2]) return wMap[k2];
  const k3 = sNum.toFixed(1);
  if (wMap[k3]) return wMap[k3];
  return null;
}

/**
 * Piecewise linear mapping from a price coordinate to a canvas axis position.
 * Cell center for strikes[i] sits at startPx + (i + 0.5) * cellSize.
 * Extrapolates cleanly at edges using the first/last adjacent strike step.
 */
export function strikeToAxisPos(price, strikes, startPx, cellSize) {
  if (price === null || price === undefined || !Array.isArray(strikes) || !strikes.length) {
    return null;
  }
  const p = Number(price);
  if (!Number.isFinite(p)) return null;
  const n = strikes.length;
  if (n === 1) return startPx + 0.5 * cellSize;

  const s0 = Number(strikes[0]);
  const s1 = Number(strikes[1]);
  if (p <= s0) {
    const firstStep = s1 - s0;
    const idxFrac = firstStep > 0 ? (p - s0) / firstStep : 0;
    return startPx + (idxFrac + 0.5) * cellSize;
  }

  const sLast = Number(strikes[n - 1]);
  const sPrev = Number(strikes[n - 2]);
  if (p >= sLast) {
    const lastStep = sLast - sPrev;
    const idxFrac = lastStep > 0 ? n - 1 + (p - sLast) / lastStep : n - 1;
    return startPx + (idxFrac + 0.5) * cellSize;
  }

  for (let i = 0; i < n - 1; i++) {
    const lo = Number(strikes[i]);
    const hi = Number(strikes[i + 1]);
    if (p >= lo && p <= hi) {
      const span = hi - lo;
      const t = span > 0 ? (p - lo) / span : 0;
      return startPx + (i + t + 0.5) * cellSize;
    }
  }
  return startPx + 0.5 * cellSize;
}

/**
 * Exact piecewise linear inverse of strikeToAxisPos.
 */
function axisPosToPrice(posPx, strikes, startPx, cellSize) {
  if (!Array.isArray(strikes) || !strikes.length) return 0;
  const n = strikes.length;
  if (n === 1) return Number(strikes[0]);
  const idxFrac = (posPx - startPx) / cellSize - 0.5;
  if (idxFrac <= 0) {
    const s0 = Number(strikes[0]);
    const firstStep = Number(strikes[1]) - s0;
    return s0 + idxFrac * firstStep;
  }
  if (idxFrac >= n - 1) {
    const sLast = Number(strikes[n - 1]);
    const lastStep = sLast - Number(strikes[n - 2]);
    return sLast + (idxFrac - (n - 1)) * lastStep;
  }
  const i = Math.floor(idxFrac);
  const t = idxFrac - i;
  const lo = Number(strikes[i]);
  const hi = Number(strikes[i + 1]);
  return lo + t * (hi - lo);
}

/**
 * Scale a Thinkorswim order string to the desired butterfly quantity.
 * Preserves contract root (e.g. SPXW) and refuses non-actionable marks.
 */
export function buildTosOrder(cell, qty = 1, underlying = "SPX") {
  if (!cell || cell.is_actionable === false || !cell.tos_order) return "";
  const q = Math.max(1, Math.round(Number(qty) || 1));
  let order = String(cell.tos_order).replace(
    /BUY\s+\+\d+\s+BUTTERFLY/i,
    `BUY +${q} BUTTERFLY`,
  );
  if (cell.root) {
    order = order.replace(/(BUY\s+\+\d+\s+BUTTERFLY\s+)\S+/i, `$1${cell.root}`);
  } else if (underlying) {
    order = order.replace(/(BUY\s+\+\d+\s+BUTTERFLY\s+)(\S+)/i, (m, pfx, sym) =>
      sym ? m : `${pfx}${underlying}`,
    );
  }
  return order;
}

const MIN_T_YEARS = 1 / (365 * 24 * 60);

/**
 * Return the ordered wing widths for a heatmap panel based on alignment mode.
 * Never mutates the input array.
 */
export function getPanelWidths(widths, side, alignment = "standard") {
  const list = Array.isArray(widths) ? [...widths] : [];
  const isPut = String(side || "").toUpperCase() === "PUT";
  if (alignment === "mirror_50") {
    return isPut ? list.reverse() : list;
  }
  if (alignment === "mirror_10") {
    return isPut ? list : list.reverse();
  }
  return list;
}

/**
 * Standard normal CDF via Abramowitz & Stegun 7.1.26 erf approximation.
 */
export function normCdf(x) {
  const v = Number(x);
  if (!Number.isFinite(v)) return v > 0 ? 1 : v < 0 ? 0 : 0.5;
  if (v < -8) return 0;
  if (v > 8) return 1;
  const sign = v < 0 ? -1 : 1;
  const z = Math.abs(v) / Math.SQRT2;
  const t = 1 / (1 + 0.3275911 * z);
  const a1 = 0.254829592;
  const a2 = -0.284496736;
  const a3 = 1.421413741;
  const a4 = -1.453152027;
  const a5 = 1.061405429;
  const erf = 1 - (((((a5 * t + a4) * t + a3) * t + a2) * t + a1) * t) * Math.exp(-z * z);
  return 0.5 * (1 + sign * erf);
}

/**
 * European Black-Scholes option price (call or put).
 */
export function bsOptionPrice(S, K, T, r, sigma, side = "CALL") {
  const s = Number(S);
  const k = Number(K);
  const t = Number(T);
  const rate = Number.isFinite(Number(r)) ? Number(r) : 0;
  const vol = Number(sigma);
  const isPut = String(side || "").toUpperCase() === "PUT";

  if (!Number.isFinite(s) || !Number.isFinite(k) || s <= 0 || k <= 0) {
    return 0;
  }
  if (!Number.isFinite(t) || t <= 0 || !Number.isFinite(vol) || vol <= 0) {
    return isPut ? Math.max(0, k - s) : Math.max(0, s - k);
  }
  const sqrtT = Math.sqrt(t);
  const volSqrtT = vol * sqrtT;
  const d1 = (Math.log(s / k) + (rate + 0.5 * vol * vol) * t) / volSqrtT;
  const d2 = d1 - volSqrtT;
  const df = Math.exp(-rate * t);
  if (isPut) {
    return Math.max(0, k * df * normCdf(-d2) - s * normCdf(-d1));
  }
  return Math.max(0, s * normCdf(d1) - k * df * normCdf(d2));
}

/**
 * Theoretical Black-Scholes value of a balanced long butterfly, clamped to [0, width].
 */
export function bsFlyValue(S, lower, center, upper, T, r, sigma, side = "CALL") {
  const l = bsOptionPrice(S, lower, T, r, sigma, side);
  const c = bsOptionPrice(S, center, T, r, sigma, side);
  const u = bsOptionPrice(S, upper, T, r, sigma, side);
  const width = Math.max(0, Number(center) - Number(lower));
  return clamp(l - 2 * c + u, 0, width);
}

/**
 * Resolve remaining time to expiration (in years) from a surface payload.
 */
export function resolveTimeToExpiryYears(surface) {
  const direct = Number(surface?.t_years);
  if (Number.isFinite(direct) && direct > 0) {
    return Math.max(MIN_T_YEARS, direct);
  }
  const dte = Math.max(0, Number(surface?.dte) || 0);
  const timeEt = typeof surface?.time_et === "string" ? surface.time_et : "";
  const m = /^(\d{1,2}):(\d{2})(?::(\d{2}))?/.exec(timeEt);
  if (m) {
    const h = parseInt(m[1], 10);
    const min = parseInt(m[2], 10);
    const sec = m[3] ? parseInt(m[3], 10) : 0;
    if (Number.isFinite(h) && Number.isFinite(min) && Number.isFinite(sec)) {
      const secOfDay = h * 3600 + min * 60 + sec;
      const closeSec = 16 * 3600;
      const remSec = dte * 86400 + (closeSec - secOfDay);
      return Math.max(MIN_T_YEARS, remSec / (365 * 86400));
    }
  }
  if (dte > 0) {
    return Math.max(MIN_T_YEARS, dte / 365);
  }
  return MIN_T_YEARS;
}

/**
 * Format time-to-expiry years as a compact human-readable label (e.g. "3h 15m").
 */
export function formatRemainingTime(tYears) {
  const t = Number(tYears);
  if (!Number.isFinite(t) || t <= 0) return "0m";
  const totalMins = Math.max(0, Math.round(t * 365 * 24 * 60));
  if (totalMins >= 1440) {
    const d = Math.floor(totalMins / 1440);
    const h = Math.floor((totalMins % 1440) / 60);
    return h > 0 ? `${d}d ${h}h` : `${d}d`;
  }
  const h = Math.floor(totalMins / 60);
  const m = totalMins % 60;
  if (h > 0) return m > 0 ? `${h}h ${m}m` : `${h}h`;
  return `${m}m`;
}

/**
 * Resolve decimal implied volatility for a butterfly leg from percent IV or VIX fallback.
 */
export function resolveLegSigma(leg, surface) {
  for (const raw of [leg?.currentIv, leg?.iv]) {
    if (raw === null || raw === undefined) continue;
    const n = Number(raw);
    if (Number.isFinite(n) && n > 0) {
      return clamp(n / 100, 0.01, 5.0);
    }
  }
  const vix = surface?.vix !== null && surface?.vix !== undefined ? Number(surface.vix) : NaN;
  if (Number.isFinite(vix) && vix > 0) {
    return clamp(vix / 100, 0.01, 5.0);
  }
  return 0.16;
}

/**
 * Spot-mark calibrated Black-Scholes estimated current (T+0) value of a butterfly.
 */
export function flyCurrentValueAtPrice(leg, price, surface) {
  if (!leg) return 0;
  const lower = Number(leg.lower);
  const center = Number(leg.center);
  const upper = Number(leg.upper);
  const width = Math.max(0, Number(leg.width ?? center - lower));
  const side = String(leg.side || "").toUpperCase() === "PUT" ? "PUT" : "CALL";
  const T = resolveTimeToExpiryYears(surface);
  const rRaw = Number(surface?.risk_free_rate);
  const r = Number.isFinite(rRaw) ? rRaw : 0.045;
  const sigma = resolveLegSigma(leg, surface);
  const raw = bsFlyValue(price, lower, center, upper, T, r, sigma, side);

  const spot = Number(surface?.spot);
  const currentMarkRaw =
    leg.currentDebit !== undefined && leg.currentDebit !== null ? leg.currentDebit : leg.debit;
  const currentMark =
    currentMarkRaw === null || currentMarkRaw === undefined ? NaN : Number(currentMarkRaw);

  if (Number.isFinite(spot) && spot > 0 && Number.isFinite(currentMark)) {
    const rawAtSpot = bsFlyValue(spot, lower, center, upper, T, r, sigma, side);
    const residual = clamp(currentMark, 0, width) - rawAtSpot;
    const calWidth = Math.max(width, spot * sigma * Math.sqrt(Math.max(T, 1e-6)));
    const dist = (Number(price) - spot) / calWidth;
    const weight = Math.exp(-0.5 * dist * dist);
    return clamp(raw + residual * weight, 0, width);
  }
  return raw;
}

/**
 * Estimated current (T+0) dollar P&L of a butterfly relative to entryDebit (or debit).
 */
export function flyCurrentPnlAtPrice(leg, price, surface, qty = 1) {
  if (!leg) return 0;
  const basis = Number(leg.entryDebit !== undefined ? leg.entryDebit : leg.debit);
  return (flyCurrentValueAtPrice(leg, price, surface) - basis) * 100 * qty;
}

/**
 * Compute butterfly expiration P&L in dollars at underlying price `price`.
 */
export function flyPnlAtPrice(cell, price, qty = 1) {
  if (!cell) return 0;
  const w = Number(cell.width);
  const c = Number(cell.center);
  const debit = Number(cell.entryDebit !== undefined ? cell.entryDebit : cell.debit);
  const intrinsic = Math.max(0, w - Math.abs(price - c));
  return (intrinsic - debit) * 100 * qty;
}

/**
 * Compute exact combined Batman summary stats (max profit, risk, net debit, current mark P&L).
 * In replay mode, held legs remain valid even when current mark drops to 0.00 (is_actionable=false).
 */
export function computeBatmanSummary(callCell, putCell, qty = 1, { isReplay = false } = {}) {
  const q = Math.max(1, Math.round(Number(qty) || 1));
  if (!callCell && !putCell) return null;

  const entryBasis = (leg) => {
    const raw = leg.entryDebit !== undefined ? leg.entryDebit : leg.debit;
    return raw === null || raw === undefined ? NaN : Number(raw);
  };
  const currentMark = (leg) => {
    const raw = leg.currentDebit !== undefined ? leg.currentDebit : leg.debit;
    return raw === null || raw === undefined ? NaN : Number(raw);
  };
  const currentBid = (leg) => {
    const raw = leg.currentBid !== undefined ? leg.currentBid : leg.bid;
    return raw === null || raw === undefined ? NaN : Number(raw);
  };

  const callEntry = callCell ? entryBasis(callCell) : 0;
  const putEntry = putCell ? entryBasis(putCell) : 0;

  const isInvalidReplayLeg = (leg, basis) =>
    Boolean(
      leg &&
        (leg.available === false ||
          !Number.isFinite(basis) ||
          basis <= 0 ||
          basis >= Number(leg.width)),
    );

  const callInvalid = isReplay
    ? isInvalidReplayLeg(callCell, callEntry)
    : Boolean(callCell && (callCell.available === false || callCell.is_actionable === false));
  const putInvalid = isReplay
    ? isInvalidReplayLeg(putCell, putEntry)
    : Boolean(putCell && (putCell.available === false || putCell.is_actionable === false));

  if (callInvalid || putInvalid) {
    return {
      qty: q,
      valid: false,
      netDebitPer: null,
      netDebitDollars: null,
      maxProfit: null,
      minPnl: null,
      risk: null,
      maxRisk: null,
      currentDebitPer: null,
      currentDebitDollars: null,
      currentPnlDollars: null,
      currentPnlPct: null,
      currentBidPer: null,
      liqPnlDollars: null,
    };
  }

  const netDebitPer = (callCell ? callEntry : 0) + (putCell ? putEntry : 0);
  const netDebitDollars = netDebitPer * 100 * q;

  // Critical prices where piecewise-linear P&L attains extrema
  const pts = [0, 1e6];
  if (callCell) {
    pts.push(Number(callCell.lower), Number(callCell.center), Number(callCell.upper));
  }
  if (putCell) {
    pts.push(Number(putCell.lower), Number(putCell.center), Number(putCell.upper));
  }

  let maxProfit = -Infinity;
  let minPnl = Infinity;
  for (const p of pts) {
    const val =
      (callCell ? flyPnlAtPrice(callCell, p, q) : 0) +
      (putCell ? flyPnlAtPrice(putCell, p, q) : 0);
    if (val > maxProfit) maxProfit = val;
    if (val < minPnl) minPnl = val;
  }

  const risk = Math.max(0, -minPnl);

  const legs = [callCell, putCell].filter(Boolean);
  const curMarks = legs.map(currentMark);
  const allMarksFinite = curMarks.every((v) => Number.isFinite(v));
  const currentDebitPer = allMarksFinite ? curMarks.reduce((a, b) => a + b, 0) : null;
  const currentDebitDollars = currentDebitPer !== null ? currentDebitPer * 100 * q : null;
  const currentPnlDollars =
    currentDebitPer !== null ? (currentDebitPer - netDebitPer) * 100 * q : null;
  const currentPnlPct =
    currentDebitPer !== null && netDebitPer > 0
      ? ((currentDebitPer - netDebitPer) / netDebitPer) * 100
      : null;

  const curBids = legs.map(currentBid);
  const allBidsFinite = curBids.every((v) => Number.isFinite(v));
  const currentBidPer = allBidsFinite ? curBids.reduce((a, b) => a + b, 0) : null;
  const liqPnlDollars =
    currentBidPer !== null ? (currentBidPer - netDebitPer) * 100 * q : null;

  return {
    qty: q,
    valid: true,
    netDebitPer,
    netDebitDollars,
    maxProfit,
    minPnl,
    risk,
    maxRisk: risk,
    currentDebitPer,
    currentDebitDollars,
    currentPnlDollars,
    currentPnlPct,
    currentBidPer,
    liqPnlDollars,
  };
}

/**
 * Return { bg, fg } FatTail-style cell colors for the given value mode.
 */
export function colorForCell(cell, mode = "debit") {
  if (!cell) return { bg: "#080b12", fg: "#475569", rgb: [8, 11, 18] };

  let rgb;
  const debit = Number(cell.debit);
  const pct = Number(cell.pct_width);
  const z = cell.mispricing_z !== null && cell.mispricing_z !== undefined ? Number(cell.mispricing_z) : null;

  switch (mode) {
    case "debit": {
      const isCheapAlert = debit <= 0 || pct <= 3.0 || (z !== null && z <= -2.0 && pct <= 12.0);
      if (isCheapAlert) {
        const t = debit <= 0 ? 0 : clamp(pct / 3.0, 0, 1);
        rgb = lerpRgb([220, 53, 40], [158, 31, 28], t);
      } else if (pct <= 10.0) {
        const t = clamp((pct - 3.0) / 7.0, 0, 1);
        rgb = lerpRgb([8, 19, 42], [19, 42, 92], t);
      } else if (pct <= 28.0) {
        const t = clamp((pct - 10.0) / 18.0, 0, 1);
        rgb = lerpRgb([29, 78, 216], [59, 130, 246], t);
      } else {
        const t = clamp((pct - 28.0) / 17.0, 0, 1);
        rgb = lerpRgb([59, 130, 246], [96, 165, 250], t);
      }
      break;
    }

    case "pct_width": {
      if (pct <= 0) {
        rgb = [220, 53, 40];
      } else if (pct < 3.0) {
        rgb = lerpRgb([200, 48, 38], [16, 185, 129], pct / 3.0);
      } else if (pct <= 10.0) {
        rgb = lerpRgb([16, 185, 129], [13, 148, 136], (pct - 3.0) / 7.0);
      } else if (pct <= 18.0) {
        rgb = lerpRgb([15, 23, 42], [30, 58, 138], (pct - 10.0) / 8.0);
      } else {
        rgb = lerpRgb([29, 78, 216], [96, 165, 250], clamp((pct - 18.0) / 22.0, 0, 1));
      }
      break;
    }

    case "rr": {
      const rr = cell.rr === null || cell.rr === undefined ? 0 : Number(cell.rr);
      if (rr <= 0) {
        rgb = [15, 20, 32];
      } else if (rr < 4.0) {
        rgb = lerpRgb([15, 23, 42], [30, 58, 138], clamp(rr / 4.0, 0, 1));
      } else if (rr < 9.0) {
        rgb = lerpRgb([29, 78, 216], [8, 145, 178], (rr - 4.0) / 5.0);
      } else {
        rgb = lerpRgb([6, 182, 212], [16, 185, 129], clamp((rr - 9.0) / 8.0, 0, 1));
      }
      break;
    }

    case "score": {
      const s = clamp(Number(cell.score) || 0, 0, 10);
      if (s <= 3) {
        rgb = lerpRgb([14, 20, 34], [26, 46, 90], s / 3);
      } else if (s <= 6) {
        rgb = lerpRgb([30, 58, 138], [37, 99, 235], (s - 3) / 3);
      } else if (s <= 8) {
        rgb = lerpRgb([14, 116, 144], [6, 182, 212], (s - 6) / 2);
      } else {
        rgb = lerpRgb([217, 119, 6], [251, 191, 36], (s - 8) / 2);
      }
      break;
    }

    case "mispricing": {
      if (z === null || Number.isNaN(z)) {
        rgb = [15, 21, 33];
      } else if (z < 0) {
        const t = clamp(Math.abs(z) / 2.2, 0, 1);
        rgb = lerpRgb([17, 24, 39], [220, 53, 40], t);
      } else {
        const t = clamp(z / 2.2, 0, 1);
        rgb = lerpRgb([17, 24, 39], [59, 130, 246], t);
      }
      break;
    }

    case "spread": {
      const sp = Math.max(0, Number(cell.spread) || 0);
      if (sp <= 0.1) {
        rgb = lerpRgb([8, 19, 42], [19, 42, 92], sp / 0.1);
      } else if (sp <= 0.35) {
        rgb = lerpRgb([19, 42, 92], [180, 83, 9], (sp - 0.1) / 0.25);
      } else {
        rgb = lerpRgb([180, 83, 9], [220, 53, 40], clamp((sp - 0.35) / 0.45, 0, 1));
      }
      break;
    }

    default:
      rgb = [19, 42, 92];
  }

  const fg = luminance(rgb) > 142 ? "#090d16" : "#f1f5f9";
  return { bg: rgbStr(rgb), fg, rgb };
}

/**
 * Format compact label drawn inside a heatmap cell.
 */
export function formatCellValue(cell, mode = "debit") {
  if (!cell) return "";
  switch (mode) {
    case "debit":
      return Number(cell.debit).toFixed(2);
    case "pct_width":
      return `${Number(cell.pct_width).toFixed(1)}`;
    case "rr":
      return cell.rr === null || cell.rr === undefined ? "—" : Number(cell.rr).toFixed(1);
    case "score":
      return String(cell.score ?? "");
    case "mispricing":
      if (cell.mispricing_z === null || cell.mispricing_z === undefined) return "—";
      return `${cell.mispricing_z > 0 ? "+" : ""}${Number(cell.mispricing_z).toFixed(1)}`;
    case "spread":
      return Number(cell.spread).toFixed(2);
    default:
      return Number(cell.debit).toFixed(2);
  }
}

/**
 * Main HiDPI Fly-Surface Heatmap Canvas Renderer.
 */
export class HeatmapRenderer {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.width = 0;
    this.height = 0;
    this.dpr = 1;
    this.layout = null;
    this.clearBtnRect = null;
    this.lastRenderArgs = null;

    this._ro = new ResizeObserver(() => {
      this._resize();
      if (this.lastRenderArgs) {
        this.render(this.lastRenderArgs);
      }
    });
    this._ro.observe(canvas.parentElement || canvas);
    this._resize();
  }

  destroy() {
    this._ro.disconnect();
  }

  _resize() {
    const parent = this.canvas.parentElement || this.canvas;
    const rect = parent.getBoundingClientRect();
    const w = Math.max(100, Math.floor(rect.width));
    const h = Math.max(100, Math.floor(rect.height));
    const dpr = clamp(window.devicePixelRatio || 1, 1, 3);

    if (w !== this.width || h !== this.height || dpr !== this.dpr) {
      this.width = w;
      this.height = h;
      this.dpr = dpr;
      this.canvas.width = Math.round(w * dpr);
      this.canvas.height = Math.round(h * dpr);
      this.canvas.style.width = `${w}px`;
      this.canvas.style.height = `${h}px`;
    }
  }

  /**
   * Render complete canvas frame.
   */
  render(state) {
    this.lastRenderArgs = state;
    const {
      surface,
      side = "both",
      view = "horizontal",
      widthAlignment = "standard",
      valueMode = "debit",
      batmanEnabled = false,
      bgOverlay = true,
      maskTenPct = false,
      showCurrentCurve = true,
      isLive = false,
      qty = 1,
      pinnedCall = null,
      pinnedPut = null,
      hovered = null,
    } = state;

    const ctx = this.ctx;
    ctx.save();
    ctx.scale(this.dpr, this.dpr);

    // Clear dark canvas background
    ctx.fillStyle = "#05070c";
    ctx.fillRect(0, 0, this.width, this.height);

    this.layout = null;
    this.clearBtnRect = null;

    if (!surface || !Array.isArray(surface.strikes) || !surface.strikes.length) {
      ctx.fillStyle = "#475569";
      ctx.font = `500 12px ${MONO_FONT}`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("No surface data loaded", this.width / 2, this.height / 2);
      ctx.restore();
      return;
    }

    const showBatmanStrip = side === "both" || batmanEnabled || Boolean(pinnedCall || pinnedPut);
    const showCalls = side === "call" || side === "both" || batmanEnabled;
    const showPuts = side === "put" || side === "both" || batmanEnabled;

    if (view === "vertical") {
      this._renderVertical(ctx, {
        surface,
        showCalls,
        showPuts,
        showBatmanStrip,
        widthAlignment,
        valueMode,
        bgOverlay,
        maskTenPct,
        showCurrentCurve,
        isLive,
        qty,
        pinnedCall,
        pinnedPut,
        hovered,
      });
    } else {
      this._renderHorizontal(ctx, {
        surface,
        showCalls,
        showPuts,
        showBatmanStrip,
        widthAlignment,
        valueMode,
        bgOverlay,
        maskTenPct,
        showCurrentCurve,
        isLive,
        qty,
        pinnedCall,
        pinnedPut,
        hovered,
      });
    }

    ctx.restore();
  }

  /**
   * Horizontal orientation: strikes across X-axis, widths on both left & right Y gutters.
   */
  _renderHorizontal(ctx, opts) {
    const {
      surface,
      showCalls,
      showPuts,
      showBatmanStrip,
      widthAlignment = "standard",
      valueMode,
      bgOverlay,
      maskTenPct,
      showCurrentCurve = true,
      isLive = false,
      qty,
      pinnedCall,
      pinnedPut,
      hovered,
    } = opts;

    const strikes = surface.strikes;
    const widths = surface.widths || [];
    const nCols = strikes.length;
    const nRows = widths.length;
    if (!nCols || !nRows) return;

    const leftGutter = 44;
    const rightGutter = 44;
    const topHeaderH = 34;
    const bottomPad = 8;
    const stripGap = 6;
    const sectionHeaderH = 17;

    const gridW = Math.max(120, this.width - leftGutter - rightGutter);
    const colW = gridW / nCols;
    const gridX = leftGutter;

    const availH = Math.max(180, this.height - topHeaderH - bottomPad);
    let callRect = null;
    let putRect = null;
    let stripRect = null;

    if (showCalls && showPuts && showBatmanStrip) {
      const stripH = clamp(Math.round(availH * 0.21), 86, 118);
      const gridTotalH = Math.max(80, availH - stripH - stripGap * 2 - sectionHeaderH * 2);
      const eachH = Math.floor(gridTotalH / 2);
      const callY = topHeaderH + sectionHeaderH;
      const stripY = callY + eachH + stripGap;
      const putY = stripY + stripH + stripGap + sectionHeaderH;
      callRect = { x: gridX, y: callY, w: gridW, h: eachH, side: "CALL", labelY: topHeaderH };
      stripRect = { x: gridX, y: stripY, w: gridW, h: stripH };
      putRect = { x: gridX, y: putY, w: gridW, h: eachH, side: "PUT", labelY: putY - sectionHeaderH };
    } else if (showCalls && showBatmanStrip) {
      const stripH = clamp(Math.round(availH * 0.22), 86, 118);
      const callH = Math.max(80, availH - stripH - stripGap - sectionHeaderH);
      callRect = { x: gridX, y: topHeaderH + sectionHeaderH, w: gridW, h: callH, side: "CALL", labelY: topHeaderH };
      stripRect = { x: gridX, y: callRect.y + callH + stripGap, w: gridW, h: stripH };
    } else if (showPuts && showBatmanStrip) {
      const stripH = clamp(Math.round(availH * 0.22), 86, 118);
      const putH = Math.max(80, availH - stripH - stripGap - sectionHeaderH);
      stripRect = { x: gridX, y: topHeaderH + 2, w: gridW, h: stripH };
      putRect = { x: gridX, y: stripRect.y + stripH + stripGap + sectionHeaderH, w: gridW, h: putH, side: "PUT", labelY: stripRect.y + stripH + stripGap };
    } else if (showCalls) {
      const callH = Math.max(80, availH - sectionHeaderH);
      callRect = { x: gridX, y: topHeaderH + sectionHeaderH, w: gridW, h: callH, side: "CALL", labelY: topHeaderH };
    } else if (showPuts) {
      const putH = Math.max(80, availH - sectionHeaderH);
      putRect = { x: gridX, y: topHeaderH + sectionHeaderH, w: gridW, h: putH, side: "PUT", labelY: topHeaderH };
    }

    const activeWidthsSet = new Set(
      bgOverlay && Array.isArray(surface.butterfly_guy_overlay?.active_vix_widths)
        ? surface.butterfly_guy_overlay.active_vix_widths.map(Number)
        : [],
    );

    const panels = [];
    if (callRect) {
      callRect.widths = getPanelWidths(widths, "CALL", widthAlignment);
      panels.push(callRect);
    }
    if (putRect) {
      putRect.widths = getPanelWidths(widths, "PUT", widthAlignment);
      panels.push(putRect);
    }

    this.layout = {
      view: "horizontal",
      strikes,
      widths,
      colW,
      gridX,
      gridW,
      panels,
      stripRect,
    };

    // Draw top X-axis strike headers
    this._drawHorizontalStrikeHeader(ctx, {
      surface,
      strikes,
      gridX,
      gridW,
      colW,
      topHeaderH,
      hovered,
    });

    // Draw sigma bounds lines across full canvas height (drawn behind headers text cleanly)
    const sigmaCols = this._computeSigmaColumns(surface, strikes, gridX, colW);

    // Render each heatmap panel
    for (const panel of panels) {
      const rowH = panel.h / nRows;
      panel.rowH = rowH;

      // Subtle section label bar ("CALL BUTTERFLIES" / "PUT BUTTERFLIES")
      const isCall = panel.side === "CALL";
      ctx.fillStyle = "#080c14";
      ctx.fillRect(0, panel.labelY, this.width, sectionHeaderH);
      ctx.fillStyle = isCall ? "#2dd4bf" : "#f59e0b";
      ctx.font = `700 9.5px ${SANS_FONT}`;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(
        isCall ? "CALL BUTTERFLIES" : "PUT BUTTERFLIES",
        leftGutter + 2,
        panel.labelY + sectionHeaderH / 2 + 0.5,
      );

      if (activeWidthsSet.size > 0 && bgOverlay) {
        const reg = surface.butterfly_guy_overlay?.vix_regime;
        const txt = `BG widths: ${[...activeWidthsSet].sort((a, b) => a - b).join("/")}${reg ? ` · ${reg}` : ""}`;
        ctx.fillStyle = "#64748b";
        ctx.font = `500 9.5px ${MONO_FONT}`;
        ctx.textAlign = "right";
        ctx.fillText(txt, this.width - rightGutter - 2, panel.labelY + sectionHeaderH / 2 + 0.5);
      }

      // Draw width labels on BOTH left and right gutters
      const panelWidths = panel.widths || widths;
      for (let r = 0; r < nRows; r++) {
        const wVal = panelWidths[r];
        const y = panel.y + r * rowH;
        const isActiveVix = activeWidthsSet.has(Number(wVal));

        if (isActiveVix) {
          ctx.fillStyle = "rgba(16, 185, 129, 0.12)";
          ctx.fillRect(0, y, leftGutter - 1, rowH);
          ctx.fillRect(this.width - rightGutter + 1, y, rightGutter - 1, rowH);
          ctx.fillStyle = "#10b981";
          ctx.fillRect(0, y + 1, 2.5, rowH - 2);
          ctx.fillRect(this.width - 2.5, y + 1, 2.5, rowH - 2);
        }

        ctx.fillStyle = isActiveVix ? "#6ee7b7" : "#94a3b8";
        ctx.font = `${isActiveVix ? "700" : "600"} ${clamp(Math.floor(rowH * 0.48), 8.5, 11)}px ${MONO_FONT}`;
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(String(wVal), leftGutter - 7, y + rowH / 2);

        ctx.textAlign = "left";
        ctx.fillText(String(wVal), this.width - rightGutter + 7, y + rowH / 2);
      }

      // Draw cells
      const drawText = colW >= 29 && rowH >= 14;
      const cellFontSize = clamp(Math.floor(Math.min(colW * 0.25, rowH * 0.46)), 7.5, 10.5);
      ctx.font = `600 ${cellFontSize}px ${MONO_FONT}`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";

      for (let r = 0; r < nRows; r++) {
        const wVal = panelWidths[r];
        const y = panel.y + r * rowH;
        for (let c = 0; c < nCols; c++) {
          const strike = strikes[c];
          const x = panel.x + c * colW;
          const cell = getCell(surface, panel.side, wVal, strike);

          if (!cell) {
            ctx.fillStyle = "#080b12";
            ctx.fillRect(x + 0.5, y + 0.5, Math.max(1, colW - 1), Math.max(1, rowH - 1));
            continue;
          }

          const { bg, fg } = colorForCell(cell, valueMode);
          const nonActionable = cell.is_actionable === false;
          const dimmed = (maskTenPct && !cell.is_ten_pct_rule) || nonActionable;

          ctx.globalAlpha = nonActionable ? 0.36 : dimmed ? 0.22 : 1.0;
          ctx.fillStyle = bg;
          ctx.fillRect(x + 0.5, y + 0.5, Math.max(1, colW - 1), Math.max(1, rowH - 1));

          if (drawText) {
            ctx.fillStyle = fg;
            ctx.fillText(formatCellValue(cell, valueMode), x + colW / 2, y + rowH / 2 + 0.5);
          }

          // Butterfly Guy pick marker
          if (bgOverlay && cell.is_bg_pick) {
            ctx.globalAlpha = 1.0;
            ctx.strokeStyle = "#10b981";
            ctx.lineWidth = 1.75;
            ctx.strokeRect(x + 1.25, y + 1.25, colW - 2.5, rowH - 2.5);

            // Top-right corner gold/emerald triangle
            const tri = clamp(Math.min(colW, rowH) * 0.34, 5, 9);
            ctx.fillStyle = "#fbbf24";
            ctx.beginPath();
            ctx.moveTo(x + colW - 0.5, y + 0.5);
            ctx.lineTo(x + colW - 0.5 - tri, y + 0.5);
            ctx.lineTo(x + colW - 0.5, y + 0.5 + tri);
            ctx.closePath();
            ctx.fill();
          }

          ctx.globalAlpha = 1.0;

          // Pinned Batman leg outline
          const isPinnedCall =
            panel.side === "CALL" &&
            pinnedCall &&
            Number(pinnedCall.width) === Number(wVal) &&
            Number(pinnedCall.center) === Number(strike);
          const isPinnedPut =
            panel.side === "PUT" &&
            pinnedPut &&
            Number(pinnedPut.width) === Number(wVal) &&
            Number(pinnedPut.center) === Number(strike);

          if (isPinnedCall || isPinnedPut) {
            const legObj = isPinnedCall ? pinnedCall : pinnedPut;
            ctx.save();
            ctx.strokeStyle = legObj.available === false ? "#f87171" : isPinnedCall ? "#22d3ee" : "#e879f9";
            ctx.lineWidth = 2.2;
            if (legObj.available === false) ctx.setLineDash([4, 3]);
            ctx.strokeRect(x + 1.2, y + 1.2, colW - 2.4, rowH - 2.4);
            ctx.restore();
          }
        }
      }

      // Panel outer border
      ctx.strokeStyle = "#1e2636";
      ctx.lineWidth = 1;
      ctx.strokeRect(panel.x + 0.5, panel.y + 0.5, panel.w - 1, panel.h - 1);

      // Subtle vertical spot line through grid
      const spotX = this._strikeToX(surface.spot, strikes, gridX, colW);
      if (spotX !== null && spotX >= gridX && spotX <= gridX + gridW) {
        ctx.save();
        ctx.strokeStyle = "rgba(245, 158, 11, 0.55)";
        ctx.lineWidth = 1.2;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(spotX, panel.y);
        ctx.lineTo(spotX, panel.y + panel.h);
        ctx.stroke();
        ctx.restore();
      }

      // ±1σ Expected Move vertical purple lines
      if (sigmaCols.lowX !== null) {
        this._drawVerticalSigmaLine(ctx, sigmaCols.lowX, panel.y, panel.y + panel.h);
      }
      if (sigmaCols.highX !== null) {
        this._drawVerticalSigmaLine(ctx, sigmaCols.highX, panel.y, panel.y + panel.h);
      }

      // Hovered column vertical frame
      if (hovered && hovered.type === "cell") {
        const hc = strikes.findIndex((s) => Number(s) === Number(hovered.center));
        if (hc >= 0) {
          const hx = panel.x + hc * colW;
          ctx.strokeStyle = "rgba(255, 255, 255, 0.45)";
          ctx.lineWidth = 1.1;
          ctx.strokeRect(hx + 0.5, panel.y + 0.5, colW - 1, panel.h - 1);

          // Exact hovered cell bright outline
          if (hovered.side === panel.side) {
            const hr = panelWidths.findIndex((w) => Number(w) === Number(hovered.width));
            if (hr >= 0) {
              const hy = panel.y + hr * rowH;
              ctx.strokeStyle = "#ffffff";
              ctx.lineWidth = 2;
              ctx.strokeRect(hx + 1, hy + 1, colW - 2, rowH - 2);
            }
          }
        }
      }
    }

    // Middle Batman payoff strip (exact X-aligned with strikes!)
    if (stripRect) {
      this._drawBatmanStrip(ctx, {
        rect: stripRect,
        surface,
        strikes,
        colW,
        pinnedCall,
        pinnedPut,
        qty,
        sigmaCols,
        showCurrentCurve,
        isLive,
      });
    }

    // Draw gutter border separators
    ctx.fillStyle = "#080c14";
    ctx.fillRect(0, 0, leftGutter - 1, topHeaderH);
    ctx.fillRect(this.width - rightGutter + 1, 0, rightGutter - 1, topHeaderH);
    ctx.fillStyle = "#64748b";
    ctx.font = `700 9px ${SANS_FONT}`;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.fillText("WIDTH", leftGutter - 7, topHeaderH / 2 + 5);
    ctx.textAlign = "left";
    ctx.fillText("WIDTH", this.width - rightGutter + 7, topHeaderH / 2 + 5);
  }

  _drawHorizontalStrikeHeader(ctx, { surface, strikes, gridX, gridW, colW, topHeaderH, hovered }) {
    ctx.fillStyle = "#0a0e17";
    ctx.fillRect(0, 0, this.width, topHeaderH);

    const atm = surface.atm_strike !== null && surface.atm_strike !== undefined
      ? Number(surface.atm_strike)
      : null;
    const hoveredCenter = hovered && hovered.type === "cell" ? Number(hovered.center) : null;

    // Decide strike label stride so labels never overlap
    const labelEvery = colW >= 34 ? 1 : colW >= 18 ? 2 : colW >= 12 ? 3 : 5;
    const fontSize = clamp(Math.floor(colW * 0.27), 8.5, 10.5);
    ctx.font = `600 ${fontSize}px ${MONO_FONT}`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    for (let c = 0; c < strikes.length; c++) {
      const s = Number(strikes[c]);
      const x = gridX + c * colW;
      const isAtm = atm !== null && s === atm;
      const isHov = hoveredCenter !== null && s === hoveredCenter;

      if (isAtm) {
        ctx.fillStyle = "#b45309";
        ctx.fillRect(x + 0.5, 3, colW - 1, topHeaderH - 5);
        ctx.strokeStyle = "#f59e0b";
        ctx.lineWidth = 1.2;
        ctx.strokeRect(x + 1, 3.5, colW - 2, topHeaderH - 6);
      } else if (isHov) {
        ctx.fillStyle = "rgba(255, 255, 255, 0.14)";
        ctx.fillRect(x + 0.5, 3, colW - 1, topHeaderH - 5);
      }

      if (isAtm || isHov || c % labelEvery === 0) {
        ctx.fillStyle = isAtm ? "#fef3c7" : isHov ? "#ffffff" : "#94a3b8";
        ctx.fillText(formatStrike(s), x + colW / 2, topHeaderH / 2 + 5);
      }
    }

    // Small "ATM" pill & "±1σ" tags along very top edge
    if (surface.sigma_low !== null && surface.sigma_high !== null) {
      const lowX = this._strikeToX(surface.sigma_low, strikes, gridX, colW);
      const highX = this._strikeToX(surface.sigma_high, strikes, gridX, colW);
      ctx.font = `700 8.5px ${MONO_FONT}`;
      ctx.fillStyle = "#c084fc";
      if (lowX !== null && lowX > gridX + 8 && lowX < gridX + gridW - 8) {
        ctx.textAlign = "center";
        ctx.fillText("-1σ", lowX, 7);
      }
      if (highX !== null && highX > gridX + 8 && highX < gridX + gridW - 8) {
        ctx.textAlign = "center";
        ctx.fillText("+1σ", highX, 7);
      }
    }

    if (atm !== null) {
      const atmIdx = strikes.findIndex((s) => Number(s) === atm);
      if (atmIdx >= 0) {
        const ax = gridX + atmIdx * colW + colW / 2;
        ctx.fillStyle = "#fbbf24";
        ctx.font = `700 8px ${SANS_FONT}`;
        ctx.textAlign = "center";
        ctx.fillText("ATM", ax, 7);
      }
    }

    ctx.strokeStyle = "#1e2636";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, topHeaderH - 0.5);
    ctx.lineTo(this.width, topHeaderH - 0.5);
    ctx.stroke();
  }

  /**
   * Vertical orientation: widths across X-axis, strikes down Y-axis.
   */
  _renderVertical(ctx, opts) {
    const {
      surface,
      showCalls,
      showPuts,
      showBatmanStrip,
      widthAlignment = "standard",
      valueMode,
      bgOverlay,
      maskTenPct,
      showCurrentCurve = true,
      isLive = false,
      qty,
      pinnedCall,
      pinnedPut,
      hovered,
    } = opts;

    const strikes = surface.strikes;
    const widths = surface.widths || [];
    const nRows = strikes.length;
    const nCols = widths.length;
    if (!nRows || !nCols) return;

    const leftGutter = 52;
    const rightPad = 12;
    const topHeaderH = 38;
    const stripGap = 8;
    const stripH = showBatmanStrip ? clamp(Math.round(this.height * 0.2), 84, 112) : 0;
    const bottomPad = 8;

    const gridTop = topHeaderH;
    const gridH = Math.max(120, this.height - gridTop - stripH - (showBatmanStrip ? stripGap : 0) - bottomPad);
    const rowH = gridH / nRows;

    const totalAvailW = Math.max(180, this.width - leftGutter - rightPad);
    const both = showCalls && showPuts;
    const panelGap = both ? 16 : 0;
    const panelW = both ? Math.floor((totalAvailW - panelGap) / 2) : totalAvailW;
    const colW = panelW / nCols;

    const activeWidthsSet = new Set(
      bgOverlay && Array.isArray(surface.butterfly_guy_overlay?.active_vix_widths)
        ? surface.butterfly_guy_overlay.active_vix_widths.map(Number)
        : [],
    );

    const panels = [];
    if (showCalls) {
      panels.push({
        x: leftGutter,
        y: gridTop,
        w: panelW,
        h: gridH,
        side: "CALL",
        colW,
        rowH,
        widths: getPanelWidths(widths, "CALL", widthAlignment),
      });
    }
    if (showPuts) {
      panels.push({
        x: both ? leftGutter + panelW + panelGap : leftGutter,
        y: gridTop,
        w: panelW,
        h: gridH,
        side: "PUT",
        colW,
        rowH,
        widths: getPanelWidths(widths, "PUT", widthAlignment),
      });
    }

    const stripRect = showBatmanStrip
      ? { x: leftGutter, y: gridTop + gridH + stripGap, w: totalAvailW, h: stripH }
      : null;

    this.layout = {
      view: "vertical",
      strikes,
      widths,
      panels,
      stripRect,
    };

    // Background header bar
    ctx.fillStyle = "#0a0e17";
    ctx.fillRect(0, 0, this.width, topHeaderH);

    // Strike labels down left Y-axis
    const atm = surface.atm_strike !== null && surface.atm_strike !== undefined ? Number(surface.atm_strike) : null;
    const labelEvery = rowH >= 12 ? 1 : rowH >= 8 ? 2 : 3;
    ctx.font = `600 ${clamp(Math.floor(rowH * 0.65), 8.5, 10.5)}px ${MONO_FONT}`;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let r = 0; r < nRows; r++) {
      const s = Number(strikes[r]);
      const y = gridTop + r * rowH;
      const isAtm = atm !== null && s === atm;
      if (isAtm) {
        ctx.fillStyle = "#b45309";
        ctx.fillRect(2, y + 0.5, leftGutter - 6, Math.max(10, rowH - 1));
      }
      if (isAtm || r % labelEvery === 0) {
        ctx.fillStyle = isAtm ? "#fef3c7" : "#94a3b8";
        ctx.fillText(formatStrike(s), leftGutter - 7, y + rowH / 2);
      }
    }

    // Draw panels
    for (const panel of panels) {
      const isCall = panel.side === "CALL";
      ctx.fillStyle = isCall ? "#2dd4bf" : "#f59e0b";
      ctx.font = `700 10px ${SANS_FONT}`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(
        isCall ? "CALL BUTTERFLIES" : "PUT BUTTERFLIES",
        panel.x + panel.w / 2,
        10,
      );

      const panelWidths = panel.widths || widths;
      for (let c = 0; c < nCols; c++) {
        const wVal = panelWidths[c];
        const x = panel.x + c * colW;
        const isActiveVix = activeWidthsSet.has(Number(wVal));
        if (isActiveVix) {
          ctx.fillStyle = "rgba(16, 185, 129, 0.16)";
          ctx.fillRect(x + 1, 18, colW - 2, 18);
        }
        ctx.fillStyle = isActiveVix ? "#6ee7b7" : "#94a3b8";
        ctx.font = `${isActiveVix ? "700" : "600"} 10px ${MONO_FONT}`;
        ctx.fillText(String(wVal), x + colW / 2, 27);
      }

      const drawText = colW >= 30 && rowH >= 12;
      const cellFontSize = clamp(Math.floor(Math.min(colW * 0.25, rowH * 0.58)), 7.5, 10);
      ctx.font = `600 ${cellFontSize}px ${MONO_FONT}`;

      for (let r = 0; r < nRows; r++) {
        const strike = strikes[r];
        const y = panel.y + r * rowH;
        for (let c = 0; c < nCols; c++) {
          const wVal = panelWidths[c];
          const x = panel.x + c * colW;
          const cell = getCell(surface, panel.side, wVal, strike);

          if (!cell) {
            ctx.fillStyle = "#080b12";
            ctx.fillRect(x + 0.5, y + 0.5, Math.max(1, colW - 1), Math.max(1, rowH - 1));
            continue;
          }

          const { bg, fg } = colorForCell(cell, valueMode);
          const nonActionable = cell.is_actionable === false;
          const dimmed = (maskTenPct && !cell.is_ten_pct_rule) || nonActionable;

          ctx.globalAlpha = nonActionable ? 0.36 : dimmed ? 0.22 : 1.0;
          ctx.fillStyle = bg;
          ctx.fillRect(x + 0.5, y + 0.5, Math.max(1, colW - 1), Math.max(1, rowH - 1));

          if (drawText) {
            ctx.fillStyle = fg;
            ctx.fillText(formatCellValue(cell, valueMode), x + colW / 2, y + rowH / 2 + 0.5);
          }

          if (bgOverlay && cell.is_bg_pick) {
            ctx.globalAlpha = 1.0;
            ctx.strokeStyle = "#10b981";
            ctx.lineWidth = 1.6;
            ctx.strokeRect(x + 1.2, y + 1.2, colW - 2.4, rowH - 2.4);
          }

          ctx.globalAlpha = 1.0;

          const isPinnedCall =
            panel.side === "CALL" &&
            pinnedCall &&
            Number(pinnedCall.width) === Number(wVal) &&
            Number(pinnedCall.center) === Number(strike);
          const isPinnedPut =
            panel.side === "PUT" &&
            pinnedPut &&
            Number(pinnedPut.width) === Number(wVal) &&
            Number(pinnedPut.center) === Number(strike);

          if (isPinnedCall || isPinnedPut) {
            const legObj = isPinnedCall ? pinnedCall : pinnedPut;
            ctx.save();
            ctx.strokeStyle = legObj.available === false ? "#f87171" : isPinnedCall ? "#22d3ee" : "#e879f9";
            ctx.lineWidth = 2;
            if (legObj.available === false) ctx.setLineDash([4, 3]);
            ctx.strokeRect(x + 1.2, y + 1.2, colW - 2.4, rowH - 2.4);
            ctx.restore();
          }

          if (
            hovered &&
            hovered.type === "cell" &&
            hovered.side === panel.side &&
            Number(hovered.width) === Number(wVal) &&
            Number(hovered.center) === Number(strike)
          ) {
            ctx.strokeStyle = "#ffffff";
            ctx.lineWidth = 2;
            ctx.strokeRect(x + 1, y + 1, colW - 2, rowH - 2);
          }
        }
      }

      // Horizontal ±1σ lines
      for (const bound of [surface.sigma_low, surface.sigma_high]) {
        const sy = this._strikeToY(bound, strikes, panel.y, rowH);
        if (sy !== null && sy >= panel.y && sy <= panel.y + panel.h) {
          ctx.save();
          ctx.strokeStyle = "rgba(168, 85, 247, 0.85)";
          ctx.lineWidth = 1.4;
          ctx.beginPath();
          ctx.moveTo(panel.x, sy);
          ctx.lineTo(panel.x + panel.w, sy);
          ctx.stroke();
          ctx.restore();
        }
      }

      // Horizontal spot line
      const spotY = this._strikeToY(surface.spot, strikes, panel.y, rowH);
      if (spotY !== null && spotY >= panel.y && spotY <= panel.y + panel.h) {
        ctx.save();
        ctx.strokeStyle = "rgba(245, 158, 11, 0.65)";
        ctx.lineWidth = 1.2;
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        ctx.moveTo(panel.x, spotY);
        ctx.lineTo(panel.x + panel.w, spotY);
        ctx.stroke();
        ctx.restore();
      }

      ctx.strokeStyle = "#1e2636";
      ctx.lineWidth = 1;
      ctx.strokeRect(panel.x + 0.5, panel.y + 0.5, panel.w - 1, panel.h - 1);
    }

    if (stripRect) {
      this._drawBatmanStrip(ctx, {
        rect: stripRect,
        surface,
        strikes,
        colW: stripRect.w / strikes.length,
        pinnedCall,
        pinnedPut,
        qty,
        sigmaCols: this._computeSigmaColumns(surface, strikes, stripRect.x, stripRect.w / strikes.length),
        showCurrentCurve,
        isLive,
      });
    }
  }

  /**
   * Draw Batman expiration payoff strip using piecewise strike interpolation
   * so price coordinates sit dead-center on cells even on sparse strike grids.
   */
  _drawBatmanStrip(
    ctx,
    {
      rect,
      surface,
      strikes,
      colW,
      pinnedCall,
      pinnedPut,
      qty,
      sigmaCols,
      showCurrentCurve = true,
      isLive = false,
    },
  ) {
    const { x, y, w, h } = rect;
    ctx.fillStyle = "#080c14";
    ctx.fillRect(x, y, w, h);
    ctx.strokeStyle = "#1e2636";
    ctx.lineWidth = 1;
    ctx.strokeRect(x + 0.5, y + 0.5, w - 1, h - 1);

    const priceAtX = (px) => axisPosToPrice(px, strikes, x, colW);
    const xAtPrice = (p) => strikeToAxisPos(p, strikes, x, colW);

    const summary = computeBatmanSummary(pinnedCall, pinnedPut, qty, { isReplay: !isLive });

    // Draw subtle σ lines
    if (sigmaCols.lowX !== null) this._drawVerticalSigmaLine(ctx, sigmaCols.lowX, y, y + h);
    if (sigmaCols.highX !== null) this._drawVerticalSigmaLine(ctx, sigmaCols.highX, y, y + h);

    // Zero baseline
    const padTop = 16;
    const padBot = 10;
    const plotH = Math.max(20, h - padTop - padBot);

    if (!summary || !summary.valid) {
      const zeroY = y + padTop + plotH * 0.65;
      ctx.strokeStyle = "rgba(100, 116, 139, 0.35)";
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(x, zeroY);
      ctx.lineTo(x + w, zeroY);
      ctx.stroke();
      ctx.setLineDash([]);

      // Spot vertical line
      const spotX = xAtPrice(surface.spot);
      if (spotX !== null && spotX >= x && spotX <= x + w) {
        ctx.strokeStyle = "rgba(245, 158, 11, 0.7)";
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(spotX, y);
        ctx.lineTo(spotX, y + h);
        ctx.stroke();
        ctx.setLineDash([]);
      }

      if (summary && !summary.valid) {
        const clearW = 42;
        const clearH = 15;
        const clearX = x + w - clearW - 6;
        const clearY = y + 3;
        this.clearBtnRect = { x: clearX, y: clearY, w: clearW, h: clearH };
        ctx.fillStyle = "rgba(239, 68, 68, 0.16)";
        ctx.strokeStyle = "rgba(239, 68, 68, 0.5)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.roundRect(clearX, clearY, clearW, clearH, 3);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = "#fca5a5";
        ctx.font = `700 9px ${SANS_FONT}`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("Clear", clearX + clearW / 2, clearY + clearH / 2 + 0.5);

        ctx.fillStyle = "#fcd34d";
        ctx.font = `600 10.5px ${SANS_FONT}`;
        ctx.textAlign = "center";
        ctx.fillText(
          "Pinned leg unavailable or non-actionable in current snapshot — Clear or re-pin",
          x + w / 2,
          y + h / 2 - 2,
        );
      } else {
        ctx.fillStyle = "#64748b";
        ctx.font = `600 10.5px ${SANS_FONT}`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(
          "Batman Payoff Strip — click a call & put fly to pin legs (One call, one put — same canvas)",
          x + w / 2,
          y + h / 2 - 2,
        );
      }
      return;
    }

    // Sample curves across pixel width plus exact piecewise vertices mapped via strikeToAxisPos
    const samples = clamp(Math.floor(w / 2), 120, 420);
    const sampleXs = [];
    for (let i = 0; i <= samples; i++) {
      sampleXs.push(x + (i / samples) * w);
    }
    for (const leg of [pinnedCall, pinnedPut]) {
      if (!leg) continue;
      for (const vertexPrice of [leg.lower, leg.center, leg.upper]) {
        const vx = xAtPrice(vertexPrice);
        if (vx !== null && vx >= x && vx <= x + w) sampleXs.push(vx);
      }
    }
    sampleXs.sort((a, b) => a - b);

    const callPts = [];
    const putPts = [];
    const netPts = [];
    const netCurrentPts = [];
    let yMin = 0;
    let yMax = 1;

    for (const px of sampleXs) {
      const p = priceAtX(px);
      const cp = pinnedCall ? flyPnlAtPrice(pinnedCall, p, qty) : 0;
      const pp = pinnedPut ? flyPnlAtPrice(pinnedPut, p, qty) : 0;
      const np = cp + pp;
      callPts.push([px, cp]);
      putPts.push([px, pp]);
      netPts.push([px, np]);
      if (np < yMin) yMin = np;
      if (np > yMax) yMax = np;
      if (cp < yMin) yMin = cp;
      if (cp > yMax) yMax = cp;
      if (pp < yMin) yMin = pp;
      if (pp > yMax) yMax = pp;
      if (showCurrentCurve) {
        const curVal =
          (pinnedCall ? flyCurrentPnlAtPrice(pinnedCall, p, surface, qty) : 0) +
          (pinnedPut ? flyCurrentPnlAtPrice(pinnedPut, p, surface, qty) : 0);
        netCurrentPts.push([px, curVal]);
        if (curVal < yMin) yMin = curVal;
        if (curVal > yMax) yMax = curVal;
      }
    }

    // Add gentle vertical headroom
    const span = Math.max(100, yMax - yMin);
    yMin -= span * 0.14;
    yMax += span * 0.12;
    const toY = (val) => y + padTop + ((yMax - val) / (yMax - yMin)) * plotH;
    const zeroY = toY(0);

    // Zero line
    ctx.strokeStyle = "rgba(148, 163, 184, 0.35)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, zeroY);
    ctx.lineTo(x + w, zeroY);
    ctx.stroke();

    // Profit fill above zero (clipped)
    ctx.save();
    ctx.beginPath();
    ctx.rect(x, y, w, Math.max(0, zeroY - y));
    ctx.clip();
    ctx.beginPath();
    ctx.moveTo(netPts[0][0], zeroY);
    for (const [px, np] of netPts) ctx.lineTo(px, toY(np));
    ctx.lineTo(netPts[netPts.length - 1][0], zeroY);
    ctx.closePath();
    ctx.fillStyle = "rgba(16, 185, 129, 0.24)";
    ctx.fill();
    ctx.restore();

    // Loss fill below zero (clipped)
    ctx.save();
    ctx.beginPath();
    ctx.rect(x, zeroY, w, Math.max(0, y + h - zeroY));
    ctx.clip();
    ctx.beginPath();
    ctx.moveTo(netPts[0][0], zeroY);
    for (const [px, np] of netPts) ctx.lineTo(px, toY(np));
    ctx.lineTo(netPts[netPts.length - 1][0], zeroY);
    ctx.closePath();
    ctx.fillStyle = "rgba(239, 68, 68, 0.24)";
    ctx.fill();
    ctx.restore();

    // Individual leg curves
    if (pinnedCall) {
      ctx.strokeStyle = "rgba(45, 212, 191, 0.85)";
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      callPts.forEach(([px, cp], idx) => (idx ? ctx.lineTo(px, toY(cp)) : ctx.moveTo(px, toY(cp))));
      ctx.stroke();
    }

    if (pinnedPut) {
      ctx.strokeStyle = "rgba(245, 158, 11, 0.85)";
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      putPts.forEach(([px, pp], idx) => (idx ? ctx.lineTo(px, toY(pp)) : ctx.moveTo(px, toY(pp))));
      ctx.stroke();
    }

    // Combined Batman net curve (at expiration)
    ctx.strokeStyle = "#f8fafc";
    ctx.lineWidth = 2;
    ctx.beginPath();
    netPts.forEach(([px, np], idx) => (idx ? ctx.lineTo(px, toY(np)) : ctx.moveTo(px, toY(np))));
    ctx.stroke();

    // Estimated current (T+0) curve
    if (showCurrentCurve && netCurrentPts.length) {
      ctx.save();
      ctx.strokeStyle = "#38bdf8";
      ctx.lineWidth = 2.1;
      ctx.shadowColor = "rgba(56, 189, 248, 0.35)";
      ctx.shadowBlur = 4;
      ctx.beginPath();
      netCurrentPts.forEach(([px, cv], idx) =>
        idx ? ctx.lineTo(px, toY(cv)) : ctx.moveTo(px, toY(cv)),
      );
      ctx.stroke();
      ctx.restore();
    }

    // Spot vertical dashed orange line
    const spotX = xAtPrice(surface.spot);
    if (spotX !== null && spotX >= x && spotX <= x + w) {
      ctx.save();
      ctx.strokeStyle = "#f59e0b";
      ctx.lineWidth = 1.4;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(spotX, y);
      ctx.lineTo(spotX, y + h);
      ctx.stroke();
      ctx.restore();

      // Current P&L marker dot & compact badge at spot
      if (showCurrentCurve && Number.isFinite(Number(surface.spot))) {
        const spotCurrentPnl =
          (pinnedCall ? flyCurrentPnlAtPrice(pinnedCall, Number(surface.spot), surface, qty) : 0) +
          (pinnedPut ? flyCurrentPnlAtPrice(pinnedPut, Number(surface.spot), surface, qty) : 0);
        const dotY = toY(spotCurrentPnl);

        ctx.save();
        ctx.fillStyle = "#38bdf8";
        ctx.strokeStyle = "#f8fafc";
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.arc(spotX, dotY, 4, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();

        const roundedPnl = Math.round(spotCurrentPnl);
        const badgeText =
          roundedPnl > 0
            ? `+$${roundedPnl.toLocaleString("en-US")}`
            : roundedPnl < 0
              ? `-$${Math.abs(roundedPnl).toLocaleString("en-US")}`
              : "$0";
        ctx.font = `700 9.5px ${MONO_FONT}`;
        const bw = ctx.measureText(badgeText).width + 8;
        const bh = 14;
        let bx = spotX + 7;
        if (bx + bw > x + w - 4) bx = spotX - bw - 7;
        bx = clamp(bx, x + 3, Math.max(x + 3, x + w - bw - 3));
        const by = clamp(dotY - bh / 2, y + padTop, Math.max(y + padTop, y + h - bh - 3));

        ctx.fillStyle = "rgba(8, 12, 20, 0.9)";
        ctx.strokeStyle = roundedPnl >= 0 ? "rgba(52, 211, 153, 0.7)" : "rgba(248, 113, 113, 0.7)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.roundRect(bx, by, bw, bh, 3);
        ctx.fill();
        ctx.stroke();

        ctx.fillStyle = roundedPnl >= 0 ? "#34d399" : "#f87171";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(badgeText, bx + bw / 2, by + bh / 2 + 0.5);
        ctx.restore();
      }
    }

    // Left mini-legend (Exp + optional T+0 remaining time)
    ctx.save();
    let lx = x + 8;
    const ly = y + 9;
    ctx.strokeStyle = "#f8fafc";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(lx, ly);
    ctx.lineTo(lx + 11, ly);
    ctx.stroke();
    lx += 14;
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    ctx.font = `700 9px ${SANS_FONT}`;
    ctx.fillStyle = "#cbd5e1";
    ctx.fillText("Exp", lx, ly + 0.5);
    lx += ctx.measureText("Exp").width + 10;

    if (showCurrentCurve) {
      const remLabel = formatRemainingTime(resolveTimeToExpiryYears(surface));
      ctx.strokeStyle = "#38bdf8";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(lx, ly);
      ctx.lineTo(lx + 11, ly);
      ctx.stroke();
      lx += 14;
      ctx.fillStyle = "#7dd3fc";
      ctx.fillText(`T+0 · ${remLabel}`, lx, ly + 0.5);
    }
    ctx.restore();

    // Right summary readout + clickable Clear pill
    const parts = [];
    if (pinnedCall) {
      parts.push(
        `C ${formatStrike(pinnedCall.lower)}/${formatStrike(pinnedCall.center)}/${formatStrike(pinnedCall.upper)} x${qty} @${Number(pinnedCall.entryDebit ?? pinnedCall.debit).toFixed(2)}`,
      );
    }
    if (pinnedPut) {
      parts.push(
        `P ${formatStrike(pinnedPut.lower)}/${formatStrike(pinnedPut.center)}/${formatStrike(pinnedPut.upper)} x${qty} @${Number(pinnedPut.entryDebit ?? pinnedPut.debit).toFixed(2)}`,
      );
    }
    if (!isLive && summary.currentPnlDollars !== null) {
      const np = Math.round(summary.currentPnlDollars);
      const npStr = np > 0 ? `+$${np}` : np < 0 ? `-$${Math.abs(np)}` : "$0";
      const pctStr =
        summary.currentPnlPct !== null
          ? ` (${summary.currentPnlPct >= 0 ? "+" : ""}${Math.round(summary.currentPnlPct)}%)`
          : "";
      parts.push(`Now ${npStr}${pctStr}`);
    }
    const riskStr = summary.risk > 0 ? `-$${Math.round(summary.risk)}` : "$0";
    parts.push(`Net $${Math.round(summary.netDebitDollars)}`);
    parts.push(`Max +$${Math.round(summary.maxProfit)}`);
    parts.push(`Risk ${riskStr}`);
    const summaryText = parts.join("  ·  ");

    const clearW = 42;
    const clearH = 15;
    const clearX = x + w - clearW - 6;
    const clearY = y + 3;
    this.clearBtnRect = { x: clearX, y: clearY, w: clearW, h: clearH };

    // Draw summary text left of Clear pill
    ctx.font = `600 9.5px ${MONO_FONT}`;
    ctx.fillStyle = "#e2e8f0";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.fillText(summaryText, clearX - 8, clearY + clearH / 2);

    // Clear pill button
    ctx.fillStyle = "rgba(239, 68, 68, 0.16)";
    ctx.strokeStyle = "rgba(239, 68, 68, 0.5)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.roundRect(clearX, clearY, clearW, clearH, 3);
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = "#fca5a5";
    ctx.font = `700 9px ${SANS_FONT}`;
    ctx.textAlign = "center";
    ctx.fillText("Clear", clearX + clearW / 2, clearY + clearH / 2 + 0.5);
  }

  _computeSigmaColumns(surface, strikes, gridX, colW) {
    return {
      lowX: surface.sigma_low !== null ? this._strikeToX(surface.sigma_low, strikes, gridX, colW) : null,
      highX: surface.sigma_high !== null ? this._strikeToX(surface.sigma_high, strikes, gridX, colW) : null,
    };
  }

  _drawVerticalSigmaLine(ctx, x, y1, y2) {
    ctx.save();
    ctx.strokeStyle = "rgba(168, 85, 247, 0.9)";
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(x, y1);
    ctx.lineTo(x, y2);
    ctx.stroke();
    ctx.restore();
  }

  _strikeToX(price, strikes, gridX, colW) {
    return strikeToAxisPos(price, strikes, gridX, colW);
  }

  _strikeToY(price, strikes, gridY, rowH) {
    return strikeToAxisPos(price, strikes, gridY, rowH);
  }

  /**
   * O(1) hit test given CSS coordinates relative to the canvas element.
   */
  hitTest(canvasX, canvasY) {
    if (this.clearBtnRect) {
      const b = this.clearBtnRect;
      if (canvasX >= b.x && canvasX <= b.x + b.w && canvasY >= b.y && canvasY <= b.y + b.h) {
        return { type: "batman_clear" };
      }
    }

    const L = this.layout;
    if (!L || !this.lastRenderArgs?.surface) return null;
    const surface = this.lastRenderArgs.surface;

    if (L.view === "horizontal") {
      for (const panel of L.panels) {
        if (
          canvasX >= panel.x &&
          canvasX < panel.x + panel.w &&
          canvasY >= panel.y &&
          canvasY < panel.y + panel.h
        ) {
          const panelWidths = panel.widths || L.widths;
          const c = Math.floor((canvasX - panel.x) / L.colW);
          const r = Math.floor((canvasY - panel.y) / panel.rowH);
          if (c < 0 || c >= L.strikes.length || r < 0 || r >= panelWidths.length) return null;
          const center = L.strikes[c];
          const width = panelWidths[r];
          const cell = getCell(surface, panel.side, width, center);
          if (!cell) return null;
          return { type: "cell", side: panel.side, width, center, cell };
        }
      }
    } else {
      for (const panel of L.panels) {
        if (
          canvasX >= panel.x &&
          canvasX < panel.x + panel.w &&
          canvasY >= panel.y &&
          canvasY < panel.y + panel.h
        ) {
          const panelWidths = panel.widths || L.widths;
          const c = Math.floor((canvasX - panel.x) / panel.colW);
          const r = Math.floor((canvasY - panel.y) / panel.rowH);
          if (c < 0 || c >= panelWidths.length || r < 0 || r >= L.strikes.length) return null;
          const width = panelWidths[c];
          const center = L.strikes[r];
          const cell = getCell(surface, panel.side, width, center);
          if (!cell) return null;
          return { type: "cell", side: panel.side, width, center, cell };
        }
      }
    }

    return null;
  }
}

/**
 * Full-width Intraday SPX Sparkline Scrubber Canvas Renderer.
 */
export class ScrubberRenderer {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.width = 0;
    this.height = 0;
    this.dpr = 1;
    this.lastArgs = null;

    this._ro = new ResizeObserver(() => {
      this._resize();
      if (this.lastArgs) this.render(this.lastArgs);
    });
    this._ro.observe(canvas.parentElement || canvas);
    this._resize();
  }

  destroy() {
    this._ro.disconnect();
  }

  _resize() {
    const parent = this.canvas.parentElement || this.canvas;
    const rect = parent.getBoundingClientRect();
    const w = Math.max(100, Math.floor(rect.width));
    const h = Math.max(24, Math.floor(rect.height));
    const dpr = clamp(window.devicePixelRatio || 1, 1, 3);
    if (w !== this.width || h !== this.height || dpr !== this.dpr) {
      this.width = w;
      this.height = h;
      this.dpr = dpr;
      this.canvas.width = Math.round(w * dpr);
      this.canvas.height = Math.round(h * dpr);
      this.canvas.style.width = `${w}px`;
      this.canvas.style.height = `${h}px`;
    }
  }

  _getSessionMinutes(frames) {
    let maxMin = 390;
    if (Array.isArray(frames)) {
      for (const f of frames) {
        const m = Number(f?.minutes_from_open);
        if (Number.isFinite(m) && m > maxMin) maxMin = m;
      }
    }
    return maxMin;
  }

  _frameMinutes(frame, idx, frameCount, sessionMinutes) {
    const m = Number(frame?.minutes_from_open);
    if (Number.isFinite(m)) return m;
    if (frameCount <= 1) return 0;
    return (idx / (frameCount - 1)) * sessionMinutes;
  }

  /**
   * Convert a CSS x coordinate on the scrubber canvas to the nearest frame index
   * using frame.minutes_from_open across [0, sessionMinutes].
   */
  xToFrameIdx(canvasX, timelineOrFrames) {
    const padX = 14;
    const usableW = Math.max(1, this.width - padX * 2);
    const frac = clamp((canvasX - padX) / usableW, 0, 1);

    if (typeof timelineOrFrames === "number") {
      if (timelineOrFrames <= 1) return 0;
      return Math.round(frac * (timelineOrFrames - 1));
    }

    const frames = Array.isArray(timelineOrFrames)
      ? timelineOrFrames
      : Array.isArray(timelineOrFrames?.frames)
        ? timelineOrFrames.frames
        : [];
    if (frames.length <= 1) return 0;

    const sessionMinutes = this._getSessionMinutes(frames);
    const targetMin = frac * sessionMinutes;

    let bestIdx = 0;
    let bestDist = Infinity;
    for (let i = 0; i < frames.length; i++) {
      const fm = this._frameMinutes(frames[i], i, frames.length, sessionMinutes);
      const dist = Math.abs(fm - targetMin);
      if (dist < bestDist) {
        bestDist = dist;
        bestIdx = i;
      }
    }
    return bestIdx;
  }

  render({ timeline, currentIdx = 0, isLive = false }) {
    this.lastArgs = { timeline, currentIdx, isLive };
    const ctx = this.ctx;
    ctx.save();
    ctx.scale(this.dpr, this.dpr);

    const w = this.width;
    const h = this.height;
    ctx.fillStyle = "#070a11";
    ctx.fillRect(0, 0, w, h);

    const padX = 14;
    const usableW = Math.max(10, w - padX * 2);
    const trackTop = 5;
    const trackBot = h - 15;
    const trackH = Math.max(10, trackBot - trackTop);

    const frames = timeline?.frames || [];
    const sessionMinutes = this._getSessionMinutes(frames);

    // Intraday session time markers (minutes from 9:30 ET open across sessionMinutes)
    const markers = [
      { min: 0, label: "9:30", align: "left" },
      { min: 30, label: "10:00", align: "center" },
      { min: 150, label: "12:00 Noon", align: "center" },
      { min: 330, label: "3:00 Final Hour", align: "center" },
      { min: 390, label: "4:00 Close", align: "right" },
    ];

    ctx.font = `600 9px ${MONO_FONT}`;
    ctx.textBaseline = "bottom";
    for (const m of markers) {
      const mx = padX + (m.min / sessionMinutes) * usableW;
      ctx.strokeStyle = "rgba(30, 38, 54, 0.9)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(mx, trackTop);
      ctx.lineTo(mx, trackBot + 2);
      ctx.stroke();

      ctx.fillStyle = "#64748b";
      ctx.textAlign = m.align;
      ctx.fillText(m.label, mx, h - 2);
    }

    if (!frames.length) {
      ctx.fillStyle = "#475569";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = `500 10px ${MONO_FONT}`;
      ctx.fillText(isLive ? "Live mode — polling current SPX chain" : "No intraday frames", w / 2, trackTop + trackH / 2);
      ctx.restore();
      return;
    }

    const openSpot = Number(timeline.open_spot ?? frames[0].spot);
    let minS = Infinity;
    let maxS = -Infinity;
    for (const f of frames) {
      const s = Number(f.spot);
      if (Number.isFinite(s)) {
        if (s < minS) minS = s;
        if (s > maxS) maxS = s;
      }
    }
    if (!Number.isFinite(minS) || !Number.isFinite(maxS)) {
      minS = openSpot - 10;
      maxS = openSpot + 10;
    }
    if (maxS - minS < 1) {
      minS -= 2;
      maxS += 2;
    }

    const toY = (s) => trackTop + ((maxS - s) / (maxS - minS)) * trackH;
    const toX = (idx) => {
      const fm = this._frameMinutes(frames[idx], idx, frames.length, sessionMinutes);
      return padX + clamp(fm / sessionMinutes, 0, 1) * usableW;
    };

    // Open price reference line
    if (Number.isFinite(openSpot)) {
      const oy = toY(openSpot);
      ctx.strokeStyle = "rgba(148, 163, 184, 0.25)";
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(padX, oy);
      ctx.lineTo(padX + usableW, oy);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    // Subtle area fill under full sparkline
    ctx.beginPath();
    ctx.moveTo(toX(0), trackBot);
    frames.forEach((f, i) => ctx.lineTo(toX(i), toY(Number(f.spot))));
    ctx.lineTo(toX(frames.length - 1), trackBot);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, trackTop, 0, trackBot);
    grad.addColorStop(0, "rgba(59, 130, 246, 0.24)");
    grad.addColorStop(1, "rgba(59, 130, 246, 0.02)");
    ctx.fillStyle = grad;
    ctx.fill();

    // Unplayed curve
    ctx.strokeStyle = "rgba(148, 163, 184, 0.5)";
    ctx.lineWidth = 1.25;
    ctx.beginPath();
    frames.forEach((f, i) => (i ? ctx.lineTo(toX(i), toY(Number(f.spot))) : ctx.moveTo(toX(i), toY(Number(f.spot)))));
    ctx.stroke();

    // Played segment up to playhead
    const clampedIdx = clamp(currentIdx, 0, frames.length - 1);
    const curSpot = Number(frames[clampedIdx].spot);
    const upColor = curSpot >= openSpot ? "#34d399" : "#f87171";
    ctx.strokeStyle = isLive ? "#10b981" : upColor;
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    for (let i = 0; i <= clampedIdx; i++) {
      const px = toX(i);
      const py = toY(Number(frames[i].spot));
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.stroke();

    // High / Low dots
    if (timeline.high_idx !== null && timeline.high_idx >= 0 && timeline.high_idx < frames.length) {
      ctx.fillStyle = "#34d399";
      ctx.beginPath();
      ctx.arc(toX(timeline.high_idx), toY(Number(frames[timeline.high_idx].spot)), 2.5, 0, Math.PI * 2);
      ctx.fill();
    }
    if (timeline.low_idx !== null && timeline.low_idx >= 0 && timeline.low_idx < frames.length) {
      ctx.fillStyle = "#f87171";
      ctx.beginPath();
      ctx.arc(toX(timeline.low_idx), toY(Number(frames[timeline.low_idx].spot)), 2.5, 0, Math.PI * 2);
      ctx.fill();
    }

    // Playhead vertical line + draggable cobalt thumb
    const px = toX(clampedIdx);
    const py = toY(curSpot);
    ctx.strokeStyle = isLive ? "#10b981" : "#3b82f6";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.moveTo(px, trackTop - 2);
    ctx.lineTo(px, trackBot + 2);
    ctx.stroke();

    ctx.fillStyle = isLive ? "#10b981" : "#3b82f6";
    ctx.strokeStyle = "#f8fafc";
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(px, py, 4.5, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    ctx.restore();
  }
}
