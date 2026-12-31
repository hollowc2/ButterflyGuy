import assert from "node:assert/strict";
import test from "node:test";

import {
  HeatmapRenderer,
  bsFlyValue,
  bsOptionPrice,
  computeBatmanSummary,
  flyCurrentPnlAtPrice,
  flyCurrentValueAtPrice,
  formatRemainingTime,
  getPanelWidths,
  normCdf,
  resolveTimeToExpiryYears,
} from "../src/butterfly_guy/heatmap/static/canvas_renderer.js";

test("getPanelWidths supports standard, mirror_50, and mirror_10 without mutating input", () => {
  const widths = [10, 15, 20, 25, 30, 35, 40, 45, 50];
  const snapshot = [...widths];

  assert.deepEqual(getPanelWidths(widths, "CALL", "standard"), widths);
  assert.deepEqual(getPanelWidths(widths, "PUT", "standard"), widths);

  assert.deepEqual(getPanelWidths(widths, "CALL", "mirror_50"), widths);
  assert.deepEqual(getPanelWidths(widths, "PUT", "mirror_50"), [...widths].reverse());

  assert.deepEqual(getPanelWidths(widths, "CALL", "mirror_10"), [...widths].reverse());
  assert.deepEqual(getPanelWidths(widths, "PUT", "mirror_10"), widths);

  assert.deepEqual(widths, snapshot);
});

test("normCdf, bsOptionPrice, and bsFlyValue satisfy sanity and put-call parity", () => {
  assert.ok(Math.abs(normCdf(0) - 0.5) < 1e-6);
  assert.ok(Math.abs(normCdf(1.96) - 0.975) < 1e-3);
  assert.equal(normCdf(-10), 0);
  assert.equal(normCdf(10), 1);

  const S = 6000;
  const K = 6000;
  const T = 6.5 / (365 * 24);
  const r = 0.045;
  const sigma = 0.16;

  const call = bsOptionPrice(S, K, T, r, sigma, "CALL");
  const put = bsOptionPrice(S, K, T, r, sigma, "PUT");
  const parityDiff = Math.abs(call - put - (S - K * Math.exp(-r * T)));
  assert.ok(parityDiff < 1e-3, `put-call parity diff too large: ${parityDiff}`);

  // Call butterfly ~= Put butterfly at flat vol
  const cFly = bsFlyValue(S, 5980, 6000, 6020, T, r, sigma, "CALL");
  const pFly = bsFlyValue(S, 5980, 6000, 6020, T, r, sigma, "PUT");
  assert.ok(cFly >= 0 && cFly <= 20);
  assert.ok(Math.abs(cFly - pFly) < 1e-3, `call/put fly parity diff: ${Math.abs(cFly - pFly)}`);

  // Early-day T+0 curve is wider (higher value far from center) and flatter (lower at center)
  // than near-expiry curve.
  const tEarly = 6.0 / (365 * 24);
  const tLate = 5.0 / (365 * 24 * 60);
  const earlyAtCenter = bsFlyValue(6000, 5980, 6000, 6020, tEarly, r, sigma, "CALL");
  const lateAtCenter = bsFlyValue(6000, 5980, 6000, 6020, tLate, r, sigma, "CALL");
  const earlyOffCenter = bsFlyValue(6035, 5980, 6000, 6020, tEarly, r, sigma, "CALL");
  const lateOffCenter = bsFlyValue(6035, 5980, 6000, 6020, tLate, r, sigma, "CALL");

  assert.ok(lateAtCenter > earlyAtCenter, "near-expiry center value should exceed early-day");
  assert.ok(earlyOffCenter > lateOffCenter, "early-day curve should be wider off-center");
  assert.ok(lateAtCenter > 15, "near-expiry ATM fly should converge toward width=20");
});

test("flyCurrentValueAtPrice calibrates exactly at spot and stays clamped", () => {
  const leg = {
    side: "CALL",
    lower: 5990,
    center: 6010,
    upper: 6030,
    width: 20,
    debit: 2.0,
    entryDebit: 2.0,
    currentDebit: 3.75,
    currentIv: 18.0,
  };
  const surface = {
    spot: 6000,
    vix: 16.0,
    t_years: 4.0 / (365 * 24),
    risk_free_rate: 0.045,
  };

  const atSpot = flyCurrentValueAtPrice(leg, 6000, surface);
  assert.ok(Math.abs(atSpot - 3.75) < 1e-6, `expected 3.75 at spot, got ${atSpot}`);

  const pnlAtSpot = flyCurrentPnlAtPrice(leg, 6000, surface, 2);
  assert.ok(Math.abs(pnlAtSpot - (3.75 - 2.0) * 100 * 2) < 1e-4);

  for (const px of [5800, 5950, 6000, 6010, 6050, 6200]) {
    const val = flyCurrentValueAtPrice(leg, px, surface);
    assert.ok(val >= 0 && val <= 20, `value out of bounds at ${px}: ${val}`);
  }
});

test("resolveTimeToExpiryYears and formatRemainingTime handle fallbacks cleanly", () => {
  assert.ok(Math.abs(resolveTimeToExpiryYears({ t_years: 0.001 }) - 0.001) < 1e-9);
  const fallback = resolveTimeToExpiryYears({ dte: 0, time_et: "14:30:00" });
  const expected = (1.5 * 3600) / (365 * 86400);
  assert.ok(Math.abs(fallback - expected) < 1e-8);
  assert.equal(formatRemainingTime(3.25 / (365 * 24)), "3h 15m");
  assert.equal(formatRemainingTime(18 / (365 * 24 * 60)), "18m");
  assert.equal(formatRemainingTime((26 * 3600) / (365 * 86400)), "1d 2h");
});

test("computeBatmanSummary tracks replay P&L and keeps expired $0.00 held flies valid", () => {
  const heldCall = {
    side: "CALL",
    lower: 5990,
    center: 6010,
    upper: 6030,
    width: 20,
    debit: 2.0,
    entryDebit: 2.0,
    currentDebit: 0.0,
    currentBid: 0.0,
    is_actionable: false,
    available: true,
  };
  const heldPut = {
    side: "PUT",
    lower: 5940,
    center: 5960,
    upper: 5980,
    width: 20,
    debit: 1.5,
    entryDebit: 1.5,
    currentDebit: 5.0,
    currentBid: 4.6,
    is_actionable: true,
    available: true,
  };

  // In live mode, non-actionable leg invalidates summary
  const liveSummary = computeBatmanSummary(heldCall, heldPut, 2, { isReplay: false });
  assert.equal(liveSummary.valid, false);

  // In replay mode, held expired fly remains valid using entryDebit basis
  const replaySummary = computeBatmanSummary(heldCall, heldPut, 2, { isReplay: true });
  assert.equal(replaySummary.valid, true);
  assert.ok(Math.abs(replaySummary.netDebitPer - 3.5) < 1e-6);
  assert.ok(Math.abs(replaySummary.netDebitDollars - 700) < 1e-6);
  assert.ok(Math.abs(replaySummary.currentDebitPer - 5.0) < 1e-6);
  assert.ok(Math.abs(replaySummary.currentPnlDollars - 300) < 1e-6);
  assert.ok(Math.abs(replaySummary.currentPnlPct - ((5.0 - 3.5) / 3.5) * 100) < 1e-4);
  assert.ok(Math.abs(replaySummary.liqPnlDollars - (4.6 - 3.5) * 100 * 2) < 1e-4);
  assert.ok(Math.abs(replaySummary.maxProfit - (20 - 3.5) * 100 * 2) < 1e-4);
  assert.ok(Math.abs(replaySummary.risk - 700) < 1e-4);
});

function createMockCtx() {
  return {
    save() {},
    restore() {},
    scale() {},
    fillRect() {},
    strokeRect() {},
    beginPath() {},
    closePath() {},
    moveTo() {},
    lineTo() {},
    arc() {},
    rect() {},
    clip() {},
    fill() {},
    stroke() {},
    roundRect() {},
    fillText() {},
    setLineDash() {},
    measureText(text) {
      return { width: String(text).length * 6 };
    },
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    textAlign: "left",
    textBaseline: "alphabetic",
    globalAlpha: 1,
    shadowColor: "",
    shadowBlur: 0,
  };
}

function createMockCanvas(width = 800, height = 600) {
  const ctx = createMockCtx();
  const parent = {
    getBoundingClientRect: () => ({ width, height }),
  };
  return {
    width,
    height,
    style: {},
    parentElement: parent,
    getContext: () => ctx,
  };
}

function buildTestSurface() {
  const strikes = [5990, 6000, 6010];
  const widths = [10, 30, 50];
  const calls = {};
  const puts = {};
  for (const w of widths) {
    calls[String(w)] = {};
    puts[String(w)] = {};
    for (const k of strikes) {
      calls[String(w)][String(k)] = {
        side: "CALL",
        width: w,
        center: k,
        lower: k - w,
        upper: k + w,
        debit: 1.0,
        bid: 0.9,
        ask: 1.1,
        spread: 0.2,
        pct_width: (1.0 / w) * 100,
        rr: w - 1,
        score: 7,
        iv: 16,
        is_ten_pct_rule: true,
        is_actionable: true,
      };
      puts[String(w)][String(k)] = {
        side: "PUT",
        width: w,
        center: k,
        lower: k - w,
        upper: k + w,
        debit: 1.2,
        bid: 1.1,
        ask: 1.3,
        spread: 0.2,
        pct_width: (1.2 / w) * 100,
        rr: (w - 1.2) / 1.2,
        score: 7,
        iv: 16,
        is_ten_pct_rule: true,
        is_actionable: true,
      };
    }
  }
  return {
    spot: 6000,
    atm_strike: 6000,
    vix: 16,
    t_years: 4.0 / (365 * 24),
    risk_free_rate: 0.045,
    sigma_low: 5985,
    sigma_high: 6015,
    strikes,
    widths,
    calls,
    puts,
    butterfly_guy_overlay: { active_vix_widths: [] },
  };
}

test("HeatmapRenderer.hitTest matches aligned panel widths in horizontal and vertical views", () => {
  const prevRO = globalThis.ResizeObserver;
  const prevWindow = globalThis.window;
  globalThis.ResizeObserver = class {
    observe() {}
    disconnect() {}
  };
  globalThis.window = { devicePixelRatio: 1 };

  try {
    const renderer = new HeatmapRenderer(createMockCanvas(800, 600));
    const surface = buildTestSurface();

    // Horizontal view
    for (const [alignment, expCallFirst, expPutFirst] of [
      ["standard", 10, 10],
      ["mirror_50", 10, 50],
      ["mirror_10", 50, 10],
    ]) {
      renderer.render({ surface, side: "both", view: "horizontal", widthAlignment: alignment });
      const callPanel = renderer.layout.panels.find((p) => p.side === "CALL");
      const putPanel = renderer.layout.panels.find((p) => p.side === "PUT");
      const hitCallTop = renderer.hitTest(callPanel.x + 10, callPanel.y + 4);
      const hitPutTop = renderer.hitTest(putPanel.x + 10, putPanel.y + 4);
      assert.equal(hitCallTop.width, expCallFirst, `horizontal ${alignment} CALL top`);
      assert.equal(hitPutTop.width, expPutFirst, `horizontal ${alignment} PUT top`);
    }

    // Vertical view
    for (const [alignment, expCallLeft, expPutLeft] of [
      ["standard", 10, 10],
      ["mirror_50", 10, 50],
      ["mirror_10", 50, 10],
    ]) {
      renderer.render({ surface, side: "both", view: "vertical", widthAlignment: alignment });
      const callPanel = renderer.layout.panels.find((p) => p.side === "CALL");
      const putPanel = renderer.layout.panels.find((p) => p.side === "PUT");
      const hitCallLeft = renderer.hitTest(callPanel.x + 4, callPanel.y + 10);
      const hitPutLeft = renderer.hitTest(putPanel.x + 4, putPanel.y + 10);
      assert.equal(hitCallLeft.width, expCallLeft, `vertical ${alignment} CALL left`);
      assert.equal(hitPutLeft.width, expPutLeft, `vertical ${alignment} PUT left`);
    }

    renderer.destroy();
  } finally {
    globalThis.ResizeObserver = prevRO;
    globalThis.window = prevWindow;
  }
});
