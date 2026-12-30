/* SPX Butterfly Fly-Surface Heatmap Frontend Controller (Zero-build ES Module) */

import {
  HeatmapRenderer,
  LEGEND_DEFS,
  ScrubberRenderer,
  buildTosOrder,
  computeBatmanSummary,
  flyPnlAtPrice,
  getCell,
} from "./canvas_renderer.js";

const DEFAULT_WIDTHS = "10,15,20,25,30,35,40,45,50";
const VALUE_MODE_KEYS = ["debit", "pct_width", "rr", "score", "mispricing", "spread"];
const MODE_META = {
  debit: {
    label: "Long/Debit",
    description: "Butterfly mark debit. Red highlights ≤3% width or mispriced cheap flies.",
  },
  pct_width: {
    label: "% of Width",
    description: "Debit as a percentage of wing width. Ernie's 10% rule targets 3%–10%.",
  },
  rr: {
    label: "Reward / Risk",
    description: "Expiration max profit divided by debit ((width − debit) / debit).",
  },
  score: {
    label: "Convexity Score",
    description: "Composite 1–10 score combining 10% rule, R:R, spread liquidity, and geometry.",
  },
  mispricing: {
    label: "Surface Mispricing",
    description: "Robust z-score vs. adjacent strikes in the same width row (negative = cheap).",
  },
  spread: {
    label: "Bid-Ask Spread",
    description: "Composite butterfly bid-ask spread (fly_ask − fly_bid).",
  },
};

const TEMPLATES = {
  default: {
    side: "both",
    view: "horizontal",
    valueMode: "debit",
    batmanEnabled: false,
    bgOverlay: true,
    maskTenPct: false,
    strikeRange: 150,
  },
  ernie10: {
    side: "both",
    view: "horizontal",
    valueMode: "pct_width",
    batmanEnabled: false,
    bgOverlay: true,
    maskTenPct: true,
    strikeRange: 150,
  },
  bg_vix: {
    side: "both",
    view: "horizontal",
    valueMode: "score",
    batmanEnabled: false,
    bgOverlay: true,
    maskTenPct: false,
    strikeRange: 125,
  },
  batman: {
    side: "both",
    view: "horizontal",
    valueMode: "debit",
    batmanEnabled: true,
    bgOverlay: true,
    maskTenPct: false,
    strikeRange: 150,
  },
};

const state = {
  sources: [],
  source: "",
  sessions: [],
  sessionDate: "",
  replayExpiration: "",
  liveExpiration: "",
  timeline: null,
  surface: null,
  frameIdx: 0,
  isLive: false,
  playing: false,
  speed: 5,
  requestGen: 0,

  // View & control settings
  template: "default",
  side: "both",
  view: "horizontal",
  batmanEnabled: false,
  qty: 1,
  bgOverlay: true,
  maskTenPct: false,
  valueMode: "debit",
  strikeRange: 150,

  // Contract-bound pinned Batman legs:
  // { source, expiration, root, side, width, center, lower, upper,
  //   lower_symbol, center_symbol, upper_symbol, debit, tos_order, is_actionable, available }
  pinnedCall: null,
  pinnedPut: null,
  hovered: null,
  hoverClientX: 0,
  hoverClientY: 0,
};

let surfaceAbort = null;
let timelineAbort = null;
let sessionsAbort = null;
let playTimer = null;
let liveTimer = null;
let isScrubbing = false;

// DOM refs
const el = {
  tickerSpx: document.getElementById("ticker-spx"),
  tickerSpxChg: document.getElementById("ticker-spx-chg"),
  tickerXsp: document.getElementById("ticker-xsp"),
  tickerVix: document.getElementById("ticker-vix"),
  sourcePill: document.getElementById("topbar-source-pill"),
  modeBadge: document.getElementById("mode-badge"),
  modeBadgeText: document.getElementById("mode-badge-text"),

  playPauseBtn: document.getElementById("play-pause-btn"),
  playIcon: document.getElementById("play-icon"),
  pauseIcon: document.getElementById("pause-icon"),
  clockDisplay: document.getElementById("clock-display"),
  sessionSubtitle: document.getElementById("session-subtitle"),
  vixRegimePill: document.getElementById("vix-regime-pill"),
  headerSpot: document.getElementById("header-spot"),
  headerSpotChange: document.getElementById("header-spot-change"),
  replayModeBtn: document.getElementById("replay-mode-btn"),
  backToLiveBtn: document.getElementById("back-to-live-btn"),

  scrubberCanvas: document.getElementById("scrubber-canvas"),
  surfaceCanvas: document.getElementById("surface-canvas"),
  stageOverlay: document.getElementById("stage-overlay"),
  stageOverlayText: document.getElementById("stage-overlay-text"),

  sourceSelect: document.getElementById("source-select"),
  dateSelect: document.getElementById("date-select"),
  speedSelect: document.getElementById("speed-select"),
  jumpHighBtn: document.getElementById("jump-high-btn"),
  jumpLowBtn: document.getElementById("jump-low-btn"),
  stepPrevBtn: document.getElementById("step-prev-btn"),
  stepNextBtn: document.getElementById("step-next-btn"),
  frameCounter: document.getElementById("frame-counter"),
  expirationSelect: document.getElementById("expiration-select"),
  toolbarEm: document.getElementById("toolbar-em-readout"),
  toolbarAtm: document.getElementById("toolbar-atm-readout"),
  infoBtn: document.getElementById("info-btn"),

  templateSelect: document.getElementById("template-select"),
  sideControl: document.getElementById("side-control"),
  viewControl: document.getElementById("view-control"),
  batmanToggle: document.getElementById("batman-toggle"),
  qtySelect: document.getElementById("qty-select"),
  bgOverlayToggle: document.getElementById("bg-overlay-toggle"),
  tenPctMaskToggle: document.getElementById("ten-pct-mask-toggle"),
  valueModeSelect: document.getElementById("value-mode-select"),
  valueModeDesc: document.getElementById("value-mode-desc"),
  strikeRangeSlider: document.getElementById("strike-range-slider"),
  strikeRangeVal: document.getElementById("strike-range-val"),
  legendBox: document.getElementById("legend-box"),

  batmanQtyTag: document.getElementById("batman-qty-tag"),
  batmanCallDesc: document.getElementById("batman-call-desc"),
  batmanPutDesc: document.getElementById("batman-put-desc"),
  batmanStats: document.getElementById("batman-stats"),
  bmNet: document.getElementById("bm-net"),
  bmMax: document.getElementById("bm-max"),
  bmRisk: document.getElementById("bm-risk"),
  bmUnavailNote: document.getElementById("bm-unavail-note"),
  bmCopyBtn: document.getElementById("bm-copy-btn"),
  bmClearBtn: document.getElementById("bm-clear-btn"),

  hoverCard: document.getElementById("hover-card"),
  toastContainer: document.getElementById("toast-container"),
  infoModal: document.getElementById("info-modal"),
  infoCloseBtn: document.getElementById("info-close-btn"),
};

const heatmap = new HeatmapRenderer(el.surfaceCanvas);
const scrubber = new ScrubberRenderer(el.scrubberCanvas);

/* ---------- Helpers ---------- */

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtPrice(v, digits = 2) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "—";
  return Number(v).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtSigned(v, digits = 2) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "";
  const n = Number(v);
  return `${n >= 0 ? "+" : ""}${n.toFixed(digits)}`;
}

function fmtStrike(s) {
  if (s === null || s === undefined || !Number.isFinite(Number(s))) return "";
  const n = Number(s);
  return Number.isInteger(n) ? String(n) : n.toFixed(1).replace(/\.0$/, "");
}

function formatClock12(timeEt) {
  if (!timeEt || typeof timeEt !== "string") return "--:--:-- ET";
  const parts = timeEt.split(":");
  if (parts.length < 2) return `${timeEt} ET`;
  const h24 = parseInt(parts[0], 10);
  const mm = parts[1].padStart(2, "0");
  const ss = (parts[2] || "00").slice(0, 2).padStart(2, "0");
  if (!Number.isFinite(h24)) return `${timeEt} ET`;
  const ampm = h24 >= 12 ? "PM" : "AM";
  const h12 = h24 % 12 === 0 ? 12 : h24 % 12;
  return `${h12}:${mm}:${ss} ${ampm} ET`;
}

function formatNiceDate(isoDate) {
  if (!isoDate) return "";
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoDate);
  if (!m) return isoDate;
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  return d.toLocaleDateString("en-US", {
    weekday: "short",
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

function showOverlay(text) {
  if (!text) {
    el.stageOverlay.hidden = true;
    return;
  }
  el.stageOverlayText.textContent = text;
  el.stageOverlay.hidden = false;
}

function showToast(message, kind = "info") {
  const node = document.createElement("div");
  node.className = `toast ${kind === "success" ? "toast-success" : kind === "warn" ? "toast-warn" : ""}`;
  node.textContent = message;
  // Keep toast area clean (at most 2 visible)
  while (el.toastContainer.children.length >= 2) {
    el.toastContainer.removeChild(el.toastContainer.firstChild);
  }
  el.toastContainer.appendChild(node);
  setTimeout(() => {
    if (node.parentNode) node.parentNode.removeChild(node);
  }, 2800);
}

async function copyText(text) {
  if (!text) return false;
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to legacy textarea fallback
    }
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.top = "-9999px";
  ta.style.left = "-9999px";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  document.body.removeChild(ta);
  return ok;
}

async function fetchJson(url, signal) {
  const resp = await fetch(url, { signal, cache: "no-store" });
  if (!resp.ok) {
    let detail = `${resp.status} ${resp.statusText}`;
    try {
      const body = await resp.json();
      if (body?.error) detail = body.error;
    } catch {
      // ignore non-json error body
    }
    throw new Error(detail);
  }
  return resp.json();
}

function getSourceObj(name) {
  return state.sources.find((s) => s.name === name) || null;
}

function getLiveSource() {
  const cur = getSourceObj(state.source);
  if (cur?.supports_live) return cur;
  return state.sources.find((s) => s.supports_live) || null;
}

function nextRequestGen() {
  state.requestGen += 1;
  return state.requestGen;
}

function formatAge(seconds) {
  if (seconds === null || seconds === undefined) return "";
  const s = Number(seconds);
  if (!Number.isFinite(s) || s < 0) return "";
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) {
    const m = Math.floor(s / 60);
    const rem = Math.round(s % 60);
    return `${m}m ${rem}s ago`;
  }
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return `${h}h ${m}m ago`;
}

function formatSuppressedReason(reason) {
  if (!reason) return "";
  if (reason === "stale_chain") return "stale chain";
  if (reason === "stale_vix") return "stale VIX";
  if (reason === "missing_vix") return "missing VIX";
  return String(reason).replaceAll("_", " ");
}

function getFreshnessMeta(surface) {
  if (!surface) {
    if (state.isLive) {
      return {
        status: "delayed",
        text: "DELAYED",
        cls: "mode-delayed",
        label: "Connecting",
        ageText: "",
      };
    }
    return {
      status: "replay",
      text: "REPLAY",
      cls: "mode-replay",
      label: "Replay",
      ageText: "",
    };
  }

  const status = surface.freshness_status || (state.isLive ? "delayed" : "replay");
  const ageText = formatAge(surface.chain_age_seconds);
  switch (status) {
    case "live":
      return { status, text: "LIVE", cls: "mode-live", label: "Live", ageText };
    case "delayed":
      return { status, text: "DELAYED", cls: "mode-delayed", label: "Delayed", ageText };
    case "stale":
      return { status, text: "STALE", cls: "mode-stale", label: "Stale", ageText };
    case "closed":
      return {
        status,
        text: "CLOSED",
        cls: "mode-closed",
        label: "Market closed · last session",
        ageText,
      };
    case "replay":
    default:
      return { status: "replay", text: "REPLAY", cls: "mode-replay", label: "Replay", ageText: "" };
  }
}

function createPinFromCell(cell, surface) {
  return {
    source: surface?.source || state.source,
    expiration: surface?.expiration || (state.isLive ? state.liveExpiration : state.replayExpiration),
    root: cell.root || surface?.underlying || "SPX",
    side: cell.side,
    width: Number(cell.width),
    center: Number(cell.center),
    lower: Number(cell.lower),
    upper: Number(cell.upper),
    lower_symbol: cell.lower_symbol || "",
    center_symbol: cell.center_symbol || "",
    upper_symbol: cell.upper_symbol || "",
    debit: Number(cell.debit),
    tos_order: cell.tos_order || "",
    is_actionable: cell.is_actionable !== false,
    available: true,
  };
}

function symbolChanged(a, b) {
  return Boolean(a && b && a !== b);
}

function reconcilePinsWithSurface(surface) {
  if (!surface) return;
  let clearedCount = 0;

  const reconcileOne = (pin, side) => {
    if (!pin) return null;
    if (pin.source !== surface.source || pin.expiration !== surface.expiration) {
      clearedCount += 1;
      return null;
    }
    const cell = getCell(surface, side, pin.width, pin.center);
    const unavailable =
      !cell ||
      symbolChanged(pin.lower_symbol, cell.lower_symbol) ||
      symbolChanged(pin.center_symbol, cell.center_symbol) ||
      symbolChanged(pin.upper_symbol, cell.upper_symbol) ||
      cell.is_actionable === false;
    if (unavailable) {
      return {
        ...pin,
        is_actionable: cell ? cell.is_actionable !== false : pin.is_actionable,
        available: false,
      };
    }
    return {
      ...pin,
      root: cell.root || pin.root,
      lower_symbol: cell.lower_symbol || pin.lower_symbol,
      center_symbol: cell.center_symbol || pin.center_symbol,
      upper_symbol: cell.upper_symbol || pin.upper_symbol,
      debit: Number(cell.debit),
      tos_order: cell.tos_order || "",
      is_actionable: true,
      available: true,
    };
  };

  state.pinnedCall = reconcileOne(state.pinnedCall, "CALL");
  state.pinnedPut = reconcileOne(state.pinnedPut, "PUT");

  if (clearedCount > 0) {
    showToast("Cleared pinned leg(s) after source or expiration change.");
  }
}

function syncLiveExpirationSelect(surface) {
  if (!surface?.expiration) return;
  const expVal = surface.expiration;
  const expLabel = surface.expiration_label || expVal;
  let found = false;
  for (const opt of el.expirationSelect.options) {
    if (opt.value === expVal) {
      found = true;
      break;
    }
  }
  if (!found) {
    const opt = document.createElement("option");
    opt.value = expVal;
    opt.textContent = expLabel;
    el.expirationSelect.appendChild(opt);
  }
  el.expirationSelect.value = expVal;
}

/* ---------- Rendering ---------- */

function renderLegend() {
  const def = LEGEND_DEFS[state.valueMode] || LEGEND_DEFS.debit;
  const stopsHtml = def.stops.map((s) => `<span>${escapeHtml(s)}</span>`).join("");
  const notesHtml = def.notes
    .map(
      (n) =>
        `<span class="legend-chip"><span class="legend-swatch" style="background:${n.color}"></span>${escapeHtml(n.label)}</span>`,
    )
    .join("");
  el.legendBox.innerHTML = `
    <div class="legend-gradient" style="background:${def.gradient}"></div>
    <div class="legend-stops">${stopsHtml}</div>
    <div class="legend-notes">${notesHtml}</div>
  `;
  const meta = MODE_META[state.valueMode];
  if (meta) {
    el.valueModeDesc.textContent = meta.description;
  }
}

function renderBatmanSidebar() {
  el.batmanQtyTag.textContent = `x${state.qty}`;
  if (state.pinnedCall) {
    const unavail = state.pinnedCall.available === false || state.pinnedCall.is_actionable === false;
    el.batmanCallDesc.textContent = `${fmtStrike(state.pinnedCall.lower)}/${fmtStrike(state.pinnedCall.center)}/${fmtStrike(state.pinnedCall.upper)} @${Number(state.pinnedCall.debit).toFixed(2)}${unavail ? " (N/A)" : ""}`;
    el.batmanCallDesc.classList.toggle("leg-unavailable", unavail);
  } else {
    el.batmanCallDesc.textContent = "Click a call fly";
    el.batmanCallDesc.classList.remove("leg-unavailable");
  }
  if (state.pinnedPut) {
    const unavail = state.pinnedPut.available === false || state.pinnedPut.is_actionable === false;
    el.batmanPutDesc.textContent = `${fmtStrike(state.pinnedPut.lower)}/${fmtStrike(state.pinnedPut.center)}/${fmtStrike(state.pinnedPut.upper)} @${Number(state.pinnedPut.debit).toFixed(2)}${unavail ? " (N/A)" : ""}`;
    el.batmanPutDesc.classList.toggle("leg-unavailable", unavail);
  } else {
    el.batmanPutDesc.textContent = "Click a put fly";
    el.batmanPutDesc.classList.remove("leg-unavailable");
  }

  const hasPins = Boolean(state.pinnedCall || state.pinnedPut);
  const summary = computeBatmanSummary(state.pinnedCall, state.pinnedPut, state.qty);
  const callCanCopy =
    !state.pinnedCall ||
    (state.pinnedCall.available !== false &&
      state.pinnedCall.is_actionable !== false &&
      Boolean(buildTosOrder(state.pinnedCall, state.qty, state.pinnedCall.root)));
  const putCanCopy =
    !state.pinnedPut ||
    (state.pinnedPut.available !== false &&
      state.pinnedPut.is_actionable !== false &&
      Boolean(buildTosOrder(state.pinnedPut, state.qty, state.pinnedPut.root)));

  if (summary && summary.valid) {
    el.batmanStats.hidden = false;
    el.bmUnavailNote.hidden = true;
    el.bmNet.textContent = `$${Math.round(summary.netDebitDollars).toLocaleString("en-US")}`;
    el.bmMax.textContent = `+$${Math.round(summary.maxProfit).toLocaleString("en-US")}`;
    el.bmRisk.textContent =
      summary.risk > 0 ? `-$${Math.round(summary.risk).toLocaleString("en-US")}` : "$0";
    el.bmCopyBtn.disabled = !(callCanCopy && putCanCopy);
    el.bmClearBtn.disabled = false;
  } else if (hasPins) {
    el.batmanStats.hidden = true;
    el.bmUnavailNote.hidden = false;
    el.bmUnavailNote.textContent =
      "Pinned leg unavailable or non-economic in this snapshot. Combined P&L and copy disabled.";
    el.bmCopyBtn.disabled = true;
    el.bmClearBtn.disabled = false;
  } else {
    el.batmanStats.hidden = true;
    el.bmUnavailNote.hidden = true;
    el.bmCopyBtn.disabled = true;
    el.bmClearBtn.disabled = true;
  }
}

function renderHeader() {
  const s = state.surface;
  const srcObj = getSourceObj(state.source);
  const fresh = getFreshnessMeta(s);

  el.sourcePill.textContent = `Source: ${srcObj?.label || state.source || "—"}`;
  el.modeBadge.className = `mode-badge ${fresh.cls}`;
  el.modeBadgeText.textContent = fresh.text;

  el.replayModeBtn.classList.toggle("is-active", !state.isLive);
  el.backToLiveBtn.classList.toggle("is-live", state.isLive);
  el.backToLiveBtn.textContent = state.isLive ? "Live Active" : "Back to live";

  el.playPauseBtn.classList.toggle("playing", state.playing);
  el.playIcon.hidden = state.playing;
  el.pauseIcon.hidden = !state.playing;

  if (s) {
    const spot = Number(s.spot);
    const chg = s.spot_change !== null && s.spot_change !== undefined ? Number(s.spot_change) : null;
    const chgCls = chg === null ? "" : chg >= 0 ? "txt-green" : "txt-red";

    el.tickerSpx.textContent = fmtPrice(spot, 2);
    el.tickerSpxChg.textContent = chg === null ? "" : fmtSigned(chg, 2);
    el.tickerSpxChg.className = `ticker-chg ${chgCls}`;

    el.tickerXsp.textContent = s.xsp_approx !== null && s.xsp_approx !== undefined ? fmtPrice(s.xsp_approx, 2) : fmtPrice(spot / 10, 2);
    el.tickerVix.textContent = s.vix !== null && s.vix !== undefined ? fmtPrice(s.vix, 2) : "—";

    el.clockDisplay.textContent = formatClock12(s.time_et);
    const niceDate = formatNiceDate(s.session_date);
    const suppressedRaw = s.butterfly_guy_overlay?.suppressed_reason;
    const suppressedLabel = suppressedRaw ? formatSuppressedReason(suppressedRaw) : "";
    const agePart = fresh.ageText ? ` · ${fresh.ageText}` : "";
    const expPart = s.expiration_label ? ` · ${s.expiration_label}` : "";
    const pausedPart = suppressedLabel ? ` · BG pick paused: ${suppressedLabel}` : "";
    el.sessionSubtitle.textContent =
      fresh.status === "closed"
        ? `${fresh.label} · ${niceDate}${expPart}${pausedPart}`
        : `${fresh.label}${agePart} · ${niceDate}${expPart}${pausedPart}`;

    el.headerSpot.textContent = fmtPrice(spot, 2);
    el.headerSpotChange.textContent = chg === null ? "" : `${fmtSigned(chg, 2)} from open`;
    el.headerSpotChange.className = `spot-change ${chgCls}`;

    const regime = s.butterfly_guy_overlay?.vix_regime;
    if (suppressedLabel && state.bgOverlay) {
      el.vixRegimePill.hidden = false;
      el.vixRegimePill.classList.add("is-suppressed");
      el.vixRegimePill.textContent = `BG pick paused: ${suppressedLabel}`;
    } else if (regime && state.bgOverlay) {
      el.vixRegimePill.hidden = false;
      el.vixRegimePill.classList.remove("is-suppressed");
      el.vixRegimePill.textContent = `VIX: ${regime}`;
    } else {
      el.vixRegimePill.hidden = true;
      el.vixRegimePill.classList.remove("is-suppressed");
    }

    el.toolbarEm.textContent =
      s.expected_move_1s !== null && s.expected_move_1s !== undefined
        ? `1σ ±${Number(s.expected_move_1s).toFixed(1)}`
        : "1σ —";
    el.toolbarAtm.textContent =
      s.atm_strike !== null && s.atm_strike !== undefined ? `ATM ${fmtStrike(s.atm_strike)}` : "ATM —";
  } else {
    el.clockDisplay.textContent = "--:--:-- ET";
    el.sessionSubtitle.textContent = state.sessionDate ? formatNiceDate(state.sessionDate) : "No session selected";
    el.headerSpot.textContent = "—";
    el.headerSpotChange.textContent = "";
    el.vixRegimePill.hidden = true;
    el.vixRegimePill.classList.remove("is-suppressed");
    el.toolbarEm.textContent = "1σ —";
    el.toolbarAtm.textContent = "ATM —";
  }

  const totalFrames = state.timeline?.frames?.length || 0;
  el.frameCounter.textContent = state.isLive
    ? "LIVE"
    : totalFrames > 0
      ? `${Math.min(state.frameIdx + 1, totalFrames)} / ${totalFrames}`
      : "— / —";

  el.stepPrevBtn.disabled = state.isLive || state.frameIdx <= 0;
  el.stepNextBtn.disabled = state.isLive || !totalFrames || state.frameIdx >= totalFrames - 1;
  el.jumpHighBtn.disabled = state.isLive || state.timeline?.high_idx === null || state.timeline?.high_idx === undefined;
  el.jumpLowBtn.disabled = state.isLive || state.timeline?.low_idx === null || state.timeline?.low_idx === undefined;
}

function renderAll() {
  renderHeader();
  renderBatmanSidebar();
  scrubber.render({
    timeline: state.timeline,
    currentIdx: state.frameIdx,
    isLive: state.isLive,
  });
  heatmap.render({
    surface: state.surface,
    side: state.side,
    view: state.view,
    valueMode: state.valueMode,
    batmanEnabled: state.batmanEnabled,
    bgOverlay: state.bgOverlay,
    maskTenPct: state.maskTenPct,
    qty: state.qty,
    pinnedCall: state.pinnedCall,
    pinnedPut: state.pinnedPut,
    hovered: state.hovered,
  });
  if (state.hovered?.type === "cell") {
    updateHoverCard(state.hovered, state.hoverClientX, state.hoverClientY);
  }
}

/* ---------- Floating Hover Inspector Card ---------- */

function buildPayoffSvg(cell, spot) {
  const W = 236;
  const H = 58;
  const padX = 8;
  const padY = 6;
  const plotW = W - padX * 2;
  const plotH = H - padY * 2;

  const w = Number(cell.width);
  const c = Number(cell.center);
  const lo = Number(cell.lower) - w * 0.45;
  const hi = Number(cell.upper) + w * 0.45;
  const xSpan = Math.max(1, hi - lo);
  const toX = (p) => padX + ((p - lo) / xSpan) * plotW;

  const samples = [lo, Number(cell.lower), c, Number(cell.upper), hi];
  const pnls = samples.map((p) => flyPnlAtPrice(cell, p, 1));
  const minY = Math.min(0, ...pnls);
  const maxY = Math.max(10, ...pnls);
  const ySpan = Math.max(10, maxY - minY);
  const toY = (v) => padY + ((maxY - v) / ySpan) * plotH;
  const zeroY = toY(0);

  const pts = samples.map((p, i) => `${toX(p).toFixed(1)},${toY(pnls[i]).toFixed(1)}`).join(" ");
  const polyPts = `${toX(lo).toFixed(1)},${zeroY.toFixed(1)} ${pts} ${toX(hi).toFixed(1)},${zeroY.toFixed(1)}`;
  const spotX = spot !== null && spot !== undefined ? toX(Number(spot)) : null;
  const spotLine =
    spotX !== null && spotX >= padX && spotX <= W - padX
      ? `<line x1="${spotX.toFixed(1)}" y1="${padY}" x2="${spotX.toFixed(1)}" y2="${H - padY}" stroke="#f59e0b" stroke-width="1.2" stroke-dasharray="3 2"/>`
      : "";

  const uid = `hc-${Math.round(c)}-${w}-${cell.side}`;
  return `
    <svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <clipPath id="${uid}-pos"><rect x="0" y="0" width="${W}" height="${zeroY.toFixed(1)}"/></clipPath>
        <clipPath id="${uid}-neg"><rect x="0" y="${zeroY.toFixed(1)}" width="${W}" height="${(H - zeroY).toFixed(1)}"/></clipPath>
      </defs>
      <polygon points="${polyPts}" fill="rgba(45, 212, 191, 0.34)" clip-path="url(#${uid}-pos)"/>
      <polygon points="${polyPts}" fill="rgba(239, 68, 68, 0.32)" clip-path="url(#${uid}-neg)"/>
      <line x1="${padX}" y1="${zeroY.toFixed(1)}" x2="${W - padX}" y2="${zeroY.toFixed(1)}" stroke="rgba(148,163,184,0.45)" stroke-width="1"/>
      <polyline points="${pts}" fill="none" stroke="#e2e8f0" stroke-width="1.4" stroke-linejoin="round"/>
      ${spotLine}
    </svg>
  `;
}

function getHeroValue(cell, mode) {
  switch (mode) {
    case "debit":
      return { label: "Debit", val: `$${Number(cell.debit).toFixed(2)}` };
    case "pct_width":
      return { label: "% Width", val: `${Number(cell.pct_width).toFixed(1)}%` };
    case "rr":
      return { label: "R:R", val: cell.rr === null ? "—" : `${Number(cell.rr).toFixed(2)}x` };
    case "score":
      return { label: "Score", val: `${cell.score}/10` };
    case "mispricing":
      return {
        label: "Z-Score",
        val: cell.mispricing_z === null ? "—" : `${cell.mispricing_z > 0 ? "+" : ""}${Number(cell.mispricing_z).toFixed(2)}σ`,
      };
    case "spread":
      return { label: "Spread", val: `$${Number(cell.spread).toFixed(2)}` };
    default:
      return { label: "Debit", val: `$${Number(cell.debit).toFixed(2)}` };
  }
}

function updateHoverCard(hit, clientX, clientY) {
  if (!hit || hit.type !== "cell" || !hit.cell) {
    el.hoverCard.hidden = true;
    return;
  }

  const c = hit.cell;
  const modeInfo = MODE_META[state.valueMode] || MODE_META.debit;
  const score = Number(c.score) || 0;
  const scoreCls = score >= 8 ? "hc-score-hi" : score >= 5 ? "hc-score-mid" : "hc-score-lo";
  const hero = getHeroValue(c, state.valueMode);
  const bgPill = c.is_bg_pick ? `<span class="hc-bg-pill">Butterfly Guy Pick</span>` : "";
  const ivStr = c.iv !== null && c.iv !== undefined ? `${Number(c.iv).toFixed(1)}%` : "—";
  const rrStr = c.rr !== null && c.rr !== undefined ? `${Number(c.rr).toFixed(2)}x` : "—";
  const zStr =
    c.mispricing_z !== null && c.mispricing_z !== undefined
      ? `${c.mispricing_z > 0 ? "+" : ""}${Number(c.mispricing_z).toFixed(2)}σ`
      : "—";
  const loBeStr = c.lower_be == null ? "—" : fmtStrike(c.lower_be);
  const hiBeStr = c.upper_be == null ? "—" : fmtStrike(c.upper_be);
  const nonEconomic = c.is_actionable === false || !c.tos_order;

  el.hoverCard.innerHTML = `
    <div class="hc-top">
      <div>
        <div class="hc-mode">${escapeHtml(modeInfo.label)}</div>
        <div class="hc-sub">Butterfly (advanced) · ${c.width}-wide · ${fmtStrike(c.center)} · ${c.side}</div>
      </div>
      <span class="hc-score ${scoreCls}">SCORE ${score}/10</span>
    </div>
    <div class="hc-strikes-row">
      <span class="hc-strikes">${fmtStrike(c.lower)} / ${fmtStrike(c.center)} / ${fmtStrike(c.upper)}</span>
      ${bgPill}
    </div>
    <div class="hc-svg-wrap">${buildPayoffSvg(c, state.surface?.spot)}</div>
    <div class="hc-greeks">
      <span>Δ ${Number(c.delta ?? 0).toFixed(3)}</span>
      <span>Γ ${Number(c.gamma ?? 0).toFixed(4)}</span>
      <span>Θ ${Number(c.theta ?? 0).toFixed(3)}</span>
      <span>ν ${Number(c.vega ?? 0).toFixed(3)}</span>
      <span>IV ${ivStr}</span>
    </div>
    <div class="hc-stats">
      <div class="hc-stat-row"><span>Max</span><strong class="txt-green">+$${Math.round(c.max_profit)}</strong></div>
      <div class="hc-stat-row"><span>Risk</span><strong class="txt-red">-$${Math.round(c.risk)}</strong></div>
      <div class="hc-stat-row"><span>R:R</span><strong>${rrStr}</strong></div>
      <div class="hc-stat-row"><span>% Width</span><strong>${Number(c.pct_width).toFixed(2)}%</strong></div>
      <div class="hc-stat-row"><span>Spread</span><strong>$${Number(c.spread).toFixed(2)}</strong></div>
      <div class="hc-stat-row"><span>Z-Score</span><strong>${zStr}</strong></div>
      <div class="hc-stat-row"><span>Lower BE</span><strong>${loBeStr}</strong></div>
      <div class="hc-stat-row"><span>Upper BE</span><strong>${hiBeStr}</strong></div>
    </div>
    <div class="hc-value-row">
      <span class="hc-value-label">${escapeHtml(hero.label)}</span>
      <span class="hc-value-num">${escapeHtml(hero.val)}</span>
    </div>
    <div class="hc-footer">
      ${
        nonEconomic
          ? '<span class="hc-footer-warn">Non-economic mark (copy disabled)</span>'
          : "<span>Click copies ToS &amp; pins leg</span><span>Shift+Click unpins</span>"
      }
    </div>
  `;

  el.hoverCard.hidden = false;

  // Smart viewport edge clamping so inspector never clips
  const pad = 14;
  const rect = el.hoverCard.getBoundingClientRect();
  let left = clientX + 18;
  let top = clientY + 14;
  if (left + rect.width + pad > window.innerWidth) {
    left = clientX - rect.width - 18;
  }
  if (top + rect.height + pad > window.innerHeight) {
    top = clientY - rect.height - 14;
  }
  left = Math.max(pad, Math.min(window.innerWidth - rect.width - pad, left));
  top = Math.max(pad, Math.min(window.innerHeight - rect.height - pad, top));

  el.hoverCard.style.left = `${left}px`;
  el.hoverCard.style.top = `${top}px`;
}

/* ---------- Data Loading ---------- */

async function loadSources() {
  const gen = nextRequestGen();
  try {
    const data = await fetchJson("./api/sources");
    if (gen !== state.requestGen) return;

    state.sources = Array.isArray(data.sources) ? data.sources : [];
    el.sourceSelect.innerHTML = "";
    for (const s of state.sources) {
      const opt = document.createElement("option");
      opt.value = s.name;
      opt.textContent = s.label || s.name;
      el.sourceSelect.appendChild(opt);
    }
    const defaultSrc = data.default_source || state.sources[0]?.name || "";
    state.source = defaultSrc;
    el.sourceSelect.value = defaultSrc;
    const wantLive =
      Boolean(data.auto_live) ||
      new URLSearchParams(window.location.search).get("live") === "1";
    if (wantLive && getLiveSource()) {
      enterLiveMode();
    } else if (defaultSrc) {
      await loadSessions(defaultSrc);
    } else {
      showOverlay("No data sources available.");
    }
  } catch (err) {
    if (gen !== state.requestGen) return;
    showOverlay(`Failed to load sources: ${err.message}`);
  }
}

function populateSessionDropdown(sessions, selectedDate = "") {
  el.dateSelect.innerHTML = "";
  for (const s of sessions) {
    const opt = document.createElement("option");
    opt.value = s.session_date;
    const framesSuffix = s.frame_count ? ` (${s.frame_count})` : "";
    opt.textContent = `${s.session_date}${framesSuffix}`;
    el.dateSelect.appendChild(opt);
  }
  if (selectedDate && sessions.some((s) => s.session_date === selectedDate)) {
    el.dateSelect.value = selectedDate;
  }
}

async function preloadReplayCatalog(sourceName, activeDate, gen) {
  if (!sourceName || sourceName === "live_gateway") return;
  try {
    const data = await fetchJson(
      `./api/sessions?source=${encodeURIComponent(sourceName)}&underlying=SPX`,
    );
    if (gen !== state.requestGen || state.source !== sourceName) return;

    const sessions = Array.isArray(data.sessions) ? data.sessions : [];
    state.sessions = sessions;
    const preferredDate =
      (activeDate && sessions.some((s) => s.session_date === activeDate) && activeDate) ||
      (sessions.length
        ? sessions.reduce((best, cur) => (cur.session_date > best.session_date ? cur : best))
            .session_date
        : "");
    populateSessionDropdown(sessions, preferredDate);

    if (preferredDate && state.timeline?.session_date !== preferredDate) {
      const tl = await fetchJson(
        `./api/session/${encodeURIComponent(preferredDate)}/timeline?source=${encodeURIComponent(sourceName)}&underlying=SPX`,
      );
      if (gen !== state.requestGen || state.source !== sourceName) return;
      state.timeline = tl;
      state.sessionDate = tl.session_date || preferredDate;
      const count = tl.frames?.length || 0;
      state.frameIdx = count > 0 ? count - 1 : 0;
      scrubber.render({
        timeline: state.timeline,
        currentIdx: state.frameIdx,
        isLive: state.isLive,
      });
    }
  } catch {
    // Background replay preload is best-effort; live polling remains unaffected.
  }
}

async function loadSessions(sourceName, { autoPlay = false } = {}) {
  const gen = nextRequestGen();
  if (sessionsAbort) sessionsAbort.abort();
  sessionsAbort = new AbortController();
  const signal = sessionsAbort.signal;

  stopPlayback();
  stopLivePolling();
  state.isLive = false;
  showOverlay("Loading sessions…");
  renderHeader();

  try {
    const data = await fetchJson(
      `./api/sessions?source=${encodeURIComponent(sourceName)}&underlying=SPX`,
      signal,
    );
    if (gen !== state.requestGen) return;

    state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
    populateSessionDropdown(state.sessions);

    if (!state.sessions.length) {
      state.sessionDate = "";
      state.replayExpiration = "";
      state.timeline = null;
      state.surface = null;
      renderAll();
      const srcObj = getSourceObj(sourceName);
      if (srcObj?.supports_live) {
        if (autoPlay) {
          showToast("Replay requires a historical source with recorded sessions.", "warn");
        }
        enterLiveMode();
      } else {
        showOverlay("No recorded sessions found for this source.");
      }
      return;
    }

    // Default to latest session date regardless of backend sort order
    const latest = state.sessions.reduce((best, cur) =>
      cur.session_date > best.session_date ? cur : best,
    );
    state.sessionDate = latest.session_date;
    state.replayExpiration = "";
    el.dateSelect.value = latest.session_date;
    await loadTimeline(latest.session_date, "", { autoPlay, gen });
  } catch (err) {
    if (err.name === "AbortError" || gen !== state.requestGen) return;
    showOverlay(`Failed to load sessions: ${err.message}`);
  }
}

async function loadTimeline(sessionDate, expiration = "", { autoPlay = false, gen = null } = {}) {
  const reqGen = gen ?? nextRequestGen();
  if (timelineAbort) timelineAbort.abort();
  timelineAbort = new AbortController();
  const signal = timelineAbort.signal;

  stopPlayback();
  stopLivePolling();
  state.isLive = false;
  showOverlay("Loading session timeline…");

  const params = new URLSearchParams({
    source: state.source,
    underlying: "SPX",
  });
  if (expiration) params.set("expiration", expiration);

  const isNewDate = sessionDate !== state.sessionDate;
  if (isNewDate) state.frameIdx = 0;
  try {
    const tl = await fetchJson(
      `./api/session/${encodeURIComponent(sessionDate)}/timeline?${params.toString()}`,
      signal,
    );
    if (reqGen !== state.requestGen) return;

    state.timeline = tl;
    state.sessionDate = tl.session_date || sessionDate;
    state.replayExpiration = tl.expiration || expiration;

    // Populate expiration selector
    el.expirationSelect.innerHTML = "";
    const exps = Array.isArray(tl.expirations) ? tl.expirations : [];
    for (const e of exps) {
      const opt = document.createElement("option");
      opt.value = e.expiration;
      opt.textContent = e.label || e.expiration;
      el.expirationSelect.appendChild(opt);
    }
    if (state.replayExpiration) el.expirationSelect.value = state.replayExpiration;

    const count = tl.frames?.length || 0;
    state.frameIdx = isNewDate ? 0 : count > 0 ? Math.min(state.frameIdx, count - 1) : 0;
    const loaded = await loadSurface(state.frameIdx, { gen: reqGen });
    if (reqGen !== state.requestGen) return;
    if (autoPlay && loaded && count > 1) {
      if (state.frameIdx >= count - 1) state.frameIdx = 0;
      state.playing = true;
      renderHeader();
      scheduleNextFrame();
    }
  } catch (err) {
    if (err.name === "AbortError" || reqGen !== state.requestGen) return;
    showOverlay(`Failed to load timeline: ${err.message}`);
  }
}

async function loadSurface(idx, { quiet = false, gen = null, isPlayback = false } = {}) {
  if (state.isLive) {
    return loadLiveSurface({ quiet, gen });
  }
  if (!state.sessionDate || !state.source) return false;

  const reqGen = gen ?? state.requestGen;
  if (!isPlayback) {
    if (surfaceAbort) surfaceAbort.abort();
    surfaceAbort = new AbortController();
  }
  const signal = !isPlayback && surfaceAbort ? surfaceAbort.signal : undefined;

  if (!quiet && !state.surface) showOverlay("Computing fly surface…");

  const params = new URLSearchParams({
    source: state.source,
    date: state.sessionDate,
    idx: String(idx),
    underlying: "SPX",
    widths: DEFAULT_WIDTHS,
    strike_range: String(state.strikeRange),
    include_bg_overlay: "1",
  });
  if (state.replayExpiration) params.set("expiration", state.replayExpiration);

  try {
    const payload = await fetchJson(`./api/surface?${params.toString()}`, signal);
    if (reqGen !== state.requestGen) return false;
    state.surface = payload;
    state.frameIdx = idx;
    reconcilePinsWithSurface(payload);
    showOverlay(null);
    renderAll();
    return true;
  } catch (err) {
    if (err.name === "AbortError" || reqGen !== state.requestGen) return false;
    showOverlay(`Surface error: ${err.message}`);
    return false;
  }
}

async function loadLiveSurface({ quiet = false, gen = null } = {}) {
  const reqGen = gen ?? state.requestGen;
  if (surfaceAbort) surfaceAbort.abort();
  surfaceAbort = new AbortController();
  const signal = surfaceAbort.signal;

  const liveSrc = getLiveSource();
  if (!liveSrc) {
    showOverlay("No live source available.");
    return false;
  }

  if (!quiet && !state.surface) showOverlay("Fetching live SPX chain…");

  const params = new URLSearchParams({
    source: liveSrc.name,
    underlying: "SPX",
    widths: DEFAULT_WIDTHS,
    strike_range: String(state.strikeRange),
    include_bg_overlay: "1",
  });
  if (state.liveExpiration) params.set("expiration", state.liveExpiration);

  try {
    const payload = await fetchJson(`./api/live/surface?${params.toString()}`, signal);
    if (reqGen !== state.requestGen) return false;
    state.surface = payload;
    syncLiveExpirationSelect(payload);
    reconcilePinsWithSurface(payload);
    showOverlay(null);
    renderAll();
    return true;
  } catch (err) {
    if (err.name === "AbortError" || reqGen !== state.requestGen) return false;
    showToast(`Live fetch error: ${err.message}`, "warn");
    if (!state.surface) showOverlay(`Live fetch error: ${err.message}`);
    return false;
  }
}

/* ---------- Live Polling & Replay Playback ---------- */

function enterLiveMode() {
  const liveSrc = getLiveSource();
  if (!liveSrc) {
    showToast("Live polling requires a live-capable data source (none configured).", "warn");
    return;
  }
  const gen = nextRequestGen();
  if (sessionsAbort) sessionsAbort.abort();
  if (timelineAbort) timelineAbort.abort();
  stopPlayback();

  if (state.source !== liveSrc.name) {
    state.source = liveSrc.name;
    el.sourceSelect.value = liveSrc.name;
  }
  state.isLive = true;
  state.liveExpiration = "";
  renderHeader();
  loadLiveSurface({ gen }).then((ok) => {
    if (gen === state.requestGen && state.isLive) {
      const activeDate = ok ? state.surface?.session_date || "" : "";
      preloadReplayCatalog(liveSrc.name, activeDate, gen);
    }
  });
  stopLivePolling();
  liveTimer = setInterval(() => {
    if (state.isLive && !document.hidden) {
      loadLiveSurface({ quiet: true, gen: state.requestGen });
    }
  }, 5000);
}

async function enterReplayMode() {
  if (state.source === "live_gateway") {
    showToast("Replay requires a historical source.", "warn");
    return;
  }
  stopPlayback();
  stopLivePolling();
  nextRequestGen();
  state.isLive = false;
  if (state.timeline?.frames?.length) {
    renderHeader();
    loadSurface(state.frameIdx, { quiet: true });
    return;
  }
  await loadSessions(state.source);
}

function stopLivePolling() {
  if (liveTimer) {
    clearInterval(liveTimer);
    liveTimer = null;
  }
}

async function togglePlayback() {
  if (state.isLive) {
    const total = state.timeline?.frames?.length || 0;
    if (!total) {
      if (state.source === "live_gateway") {
        showToast(
          "Replay requires a historical source (switch Source away from Live Gateway).",
          "warn",
        );
        return;
      }
      await loadSessions(state.source, { autoPlay: true });
      return;
    }
    nextRequestGen();
    state.isLive = false;
    stopLivePolling();
    if (state.frameIdx >= total - 1) state.frameIdx = 0;
    state.playing = true;
    renderHeader();
    loadSurface(state.frameIdx, { quiet: true });
    scheduleNextFrame();
    return;
  }

  const total = state.timeline?.frames?.length || 0;
  if (!total) {
    if (state.source === "live_gateway") {
      showToast(
        "Replay requires a historical source (switch Source away from Live Gateway).",
        "warn",
      );
      return;
    }
    await loadSessions(state.source, { autoPlay: true });
    return;
  }

  if (state.playing) {
    stopPlayback();
  } else {
    if (state.frameIdx >= total - 1) state.frameIdx = 0;
    state.playing = true;
    scheduleNextFrame();
  }
  renderHeader();
}

function scheduleNextFrame() {
  stopPlayTimer();
  if (!state.playing || state.isLive) return;
  const intervalMs = Math.max(80, Math.round(1000 / Math.max(1, state.speed)));
  const gen = state.requestGen;
  playTimer = setTimeout(async () => {
    playTimer = null;
    if (!state.playing || state.isLive || gen !== state.requestGen) return;
    const total = state.timeline?.frames?.length || 0;
    if (!total || state.frameIdx >= total - 1) {
      stopPlayback();
      renderHeader();
      return;
    }
    const step = state.speed >= 25 ? 2 : 1;
    const nextIdx = Math.min(total - 1, state.frameIdx + step);
    await loadSurface(nextIdx, { quiet: true, gen, isPlayback: true });
    if (!state.playing || state.isLive || gen !== state.requestGen) return;
    if (state.frameIdx >= total - 1) {
      stopPlayback();
      renderHeader();
      return;
    }
    scheduleNextFrame();
  }, intervalMs);
}

function stopPlayTimer() {
  if (playTimer) {
    clearTimeout(playTimer);
    playTimer = null;
  }
}

function stopPlayback() {
  state.playing = false;
  stopPlayTimer();
}

function seekToFrame(idx) {
  const total = state.timeline?.frames?.length || 0;
  if (!total) return;
  if (state.isLive) {
    nextRequestGen();
    state.isLive = false;
    stopLivePolling();
  }
  const clamped = Math.max(0, Math.min(total - 1, Math.round(idx)));
  state.frameIdx = clamped;
  scrubber.render({ timeline: state.timeline, currentIdx: clamped, isLive: false });
  loadSurface(clamped, { quiet: true });
}

/* ---------- Controls & Actions ---------- */

function syncControlUi() {
  el.templateSelect.value = state.template;
  for (const btn of el.sideControl.querySelectorAll(".seg-btn")) {
    btn.classList.toggle("active", btn.dataset.side === state.side);
  }
  for (const btn of el.viewControl.querySelectorAll(".seg-btn")) {
    btn.classList.toggle("active", btn.dataset.view === state.view);
  }
  el.batmanToggle.checked = state.batmanEnabled;
  el.qtySelect.value = String(state.qty);
  el.bgOverlayToggle.checked = state.bgOverlay;
  el.tenPctMaskToggle.checked = state.maskTenPct;
  el.valueModeSelect.value = state.valueMode;
  el.strikeRangeSlider.value = String(state.strikeRange);
  el.strikeRangeVal.textContent = `±${state.strikeRange}`;
  renderLegend();
}

function applyTemplate(templateId) {
  const cfg = TEMPLATES[templateId];
  if (!cfg) return;
  const rangeChanged = cfg.strikeRange !== state.strikeRange;
  state.template = templateId;
  Object.assign(state, cfg);
  syncControlUi();
  if (rangeChanged) {
    loadSurface(state.frameIdx, { quiet: true });
  } else {
    renderAll();
  }
}

function clearBatman() {
  state.pinnedCall = null;
  state.pinnedPut = null;
  renderAll();
  showToast("Cleared pinned Batman legs.");
}

async function copyBatmanCombined() {
  const lines = [];
  for (const pin of [state.pinnedCall, state.pinnedPut]) {
    if (!pin) continue;
    if (pin.available === false || pin.is_actionable === false) {
      showToast("Non-economic or unavailable leg — order copy disabled", "warn");
      return;
    }
    const tos = buildTosOrder(pin, state.qty, pin.root || state.surface?.underlying || "SPX");
    if (!tos) {
      showToast("Non-economic mark — order copy disabled", "warn");
      return;
    }
    lines.push(tos);
  }
  if (!lines.length) return;
  const text = lines.join("\n");
  const ok = await copyText(text);
  showToast(
    ok ? `Copied ${lines.length} Batman ToS order${lines.length > 1 ? "s" : ""} (x${state.qty})` : "Clipboard copy failed",
    ok ? "success" : "warn",
  );
}

/* ---------- Event Listeners ---------- */

function bindEvents() {
  // Populate Qty select (x1..x20)
  for (let i = 1; i <= 20; i++) {
    const opt = document.createElement("option");
    opt.value = String(i);
    opt.textContent = `x${i}`;
    el.qtySelect.appendChild(opt);
  }
  el.qtySelect.value = "1";

  el.playPauseBtn.addEventListener("click", togglePlayback);
  el.replayModeBtn.addEventListener("click", enterReplayMode);
  el.backToLiveBtn.addEventListener("click", enterLiveMode);

  el.sourceSelect.addEventListener("change", () => {
    state.source = el.sourceSelect.value;
    state.replayExpiration = "";
    state.liveExpiration = "";
    state.pinnedCall = null;
    state.pinnedPut = null;
    loadSessions(state.source);
  });

  el.dateSelect.addEventListener("change", () => {
    if (state.isLive) {
      state.isLive = false;
      stopLivePolling();
    }
    state.sessionDate = el.dateSelect.value;
    state.replayExpiration = "";
    state.frameIdx = 0;
    state.pinnedCall = null;
    state.pinnedPut = null;
    loadTimeline(state.sessionDate);
  });

  el.expirationSelect.addEventListener("change", () => {
    const selectedExp = el.expirationSelect.value;
    if (state.isLive) {
      const gen = nextRequestGen();
      state.liveExpiration = selectedExp;
      loadLiveSurface({ gen });
    } else {
      state.replayExpiration = selectedExp;
      loadTimeline(state.sessionDate, state.replayExpiration);
    }
  });

  el.speedSelect.addEventListener("change", () => {
    state.speed = Number(el.speedSelect.value) || 5;
    if (state.playing) scheduleNextFrame();
  });

  el.jumpHighBtn.addEventListener("click", () => {
    if (state.timeline?.high_idx !== null && state.timeline?.high_idx !== undefined) {
      stopPlayback();
      seekToFrame(state.timeline.high_idx);
    }
  });

  el.jumpLowBtn.addEventListener("click", () => {
    if (state.timeline?.low_idx !== null && state.timeline?.low_idx !== undefined) {
      stopPlayback();
      seekToFrame(state.timeline.low_idx);
    }
  });

  el.stepPrevBtn.addEventListener("click", () => {
    stopPlayback();
    seekToFrame(state.frameIdx - 1);
  });

  el.stepNextBtn.addEventListener("click", () => {
    stopPlayback();
    seekToFrame(state.frameIdx + 1);
  });

  // Scrubber mouse drag & click seeking (timestamp-based via minutes_from_open)
  const scrubAtEvent = (ev) => {
    const total = state.timeline?.frames?.length || 0;
    if (!total) return;
    const rect = el.scrubberCanvas.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const idx = scrubber.xToFrameIdx(x, state.timeline);
    seekToFrame(idx);
  };

  el.scrubberCanvas.addEventListener("pointerdown", (ev) => {
    isScrubbing = true;
    stopPlayback();
    el.scrubberCanvas.setPointerCapture(ev.pointerId);
    scrubAtEvent(ev);
  });

  el.scrubberCanvas.addEventListener("pointermove", (ev) => {
    if (!isScrubbing) return;
    scrubAtEvent(ev);
  });

  const endScrub = (ev) => {
    if (!isScrubbing) return;
    isScrubbing = false;
    try {
      el.scrubberCanvas.releasePointerCapture(ev.pointerId);
    } catch {
      // ignore if already released
    }
  };
  el.scrubberCanvas.addEventListener("pointerup", endScrub);
  el.scrubberCanvas.addEventListener("pointercancel", endScrub);

  // Surface canvas hover & click
  el.surfaceCanvas.addEventListener("mousemove", (ev) => {
    const rect = el.surfaceCanvas.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    const hit = heatmap.hitTest(x, y);

    if (hit?.type === "batman_clear") {
      el.surfaceCanvas.style.cursor = "pointer";
      state.hovered = null;
      el.hoverCard.hidden = true;
      heatmap.render({
        surface: state.surface,
        side: state.side,
        view: state.view,
        valueMode: state.valueMode,
        batmanEnabled: state.batmanEnabled,
        bgOverlay: state.bgOverlay,
        maskTenPct: state.maskTenPct,
        qty: state.qty,
        pinnedCall: state.pinnedCall,
        pinnedPut: state.pinnedPut,
        hovered: null,
      });
      return;
    }

    el.surfaceCanvas.style.cursor = hit ? "crosshair" : "default";
    const changed =
      state.hovered?.side !== hit?.side ||
      state.hovered?.width !== hit?.width ||
      state.hovered?.center !== hit?.center;

    state.hovered = hit;
    state.hoverClientX = ev.clientX;
    state.hoverClientY = ev.clientY;

    if (hit?.type === "cell") {
      updateHoverCard(hit, ev.clientX, ev.clientY);
    } else {
      el.hoverCard.hidden = true;
    }

    if (changed) {
      heatmap.render({
        surface: state.surface,
        side: state.side,
        view: state.view,
        valueMode: state.valueMode,
        batmanEnabled: state.batmanEnabled,
        bgOverlay: state.bgOverlay,
        maskTenPct: state.maskTenPct,
        qty: state.qty,
        pinnedCall: state.pinnedCall,
        pinnedPut: state.pinnedPut,
        hovered: state.hovered,
      });
    }
  });

  el.surfaceCanvas.addEventListener("mouseleave", () => {
    state.hovered = null;
    el.hoverCard.hidden = true;
    heatmap.render({
      surface: state.surface,
      side: state.side,
      view: state.view,
      valueMode: state.valueMode,
      batmanEnabled: state.batmanEnabled,
      bgOverlay: state.bgOverlay,
      maskTenPct: state.maskTenPct,
      qty: state.qty,
      pinnedCall: state.pinnedCall,
      pinnedPut: state.pinnedPut,
      hovered: null,
    });
  });

  el.surfaceCanvas.addEventListener("click", async (ev) => {
    const rect = el.surfaceCanvas.getBoundingClientRect();
    const hit = heatmap.hitTest(ev.clientX - rect.left, ev.clientY - rect.top);
    if (!hit) return;

    if (hit.type === "batman_clear") {
      clearBatman();
      return;
    }

    if (hit.type === "cell" && hit.cell) {
      const c = hit.cell;
      if (ev.shiftKey) {
        if (c.side === "CALL" && state.pinnedCall?.center === c.center && state.pinnedCall?.width === c.width) {
          state.pinnedCall = null;
        } else if (c.side === "PUT" && state.pinnedPut?.center === c.center && state.pinnedPut?.width === c.width) {
          state.pinnedPut = null;
        }
        renderAll();
        showToast(`Unpinned ${c.side} ${fmtStrike(c.lower)}/${fmtStrike(c.center)}/${fmtStrike(c.upper)}`);
        return;
      }

      if (c.is_actionable === false || !c.tos_order) {
        showToast("Non-economic mark — order copy disabled", "warn");
        return;
      }

      // Pin contract-bound leg for Batman builder
      const pin = createPinFromCell(c, state.surface);
      if (c.side === "CALL") {
        state.pinnedCall = pin;
      } else {
        state.pinnedPut = pin;
      }
      renderAll();

      const tos = buildTosOrder(c, state.qty, c.root || state.surface?.underlying || "SPX");
      if (!tos) {
        showToast("Non-economic mark — order copy disabled", "warn");
        return;
      }
      const ok = await copyText(tos);
      showToast(ok ? `Copied: ${tos}` : tos, ok ? "success" : "warn");
    }
  });

  // Sidebar controls
  el.templateSelect.addEventListener("change", () => applyTemplate(el.templateSelect.value));

  el.sideControl.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn");
    if (!btn) return;
    state.side = btn.dataset.side;
    syncControlUi();
    renderAll();
  });

  el.viewControl.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn");
    if (!btn) return;
    state.view = btn.dataset.view;
    syncControlUi();
    renderAll();
  });

  el.batmanToggle.addEventListener("change", () => {
    state.batmanEnabled = el.batmanToggle.checked;
    renderAll();
  });

  el.qtySelect.addEventListener("change", () => {
    state.qty = Math.max(1, parseInt(el.qtySelect.value, 10) || 1);
    renderAll();
  });

  el.bgOverlayToggle.addEventListener("change", () => {
    state.bgOverlay = el.bgOverlayToggle.checked;
    renderAll();
  });

  el.tenPctMaskToggle.addEventListener("change", () => {
    state.maskTenPct = el.tenPctMaskToggle.checked;
    renderAll();
  });

  el.valueModeSelect.addEventListener("change", () => {
    state.valueMode = el.valueModeSelect.value;
    renderLegend();
    renderAll();
  });

  let rangeTimer = null;
  el.strikeRangeSlider.addEventListener("input", () => {
    state.strikeRange = Number(el.strikeRangeSlider.value) || 150;
    el.strikeRangeVal.textContent = `±${state.strikeRange}`;
    clearTimeout(rangeTimer);
    rangeTimer = setTimeout(() => {
      loadSurface(state.frameIdx, { quiet: true });
    }, 120);
  });

  el.bmCopyBtn.addEventListener("click", copyBatmanCombined);
  el.bmClearBtn.addEventListener("click", clearBatman);

  // Info modal
  el.infoBtn.addEventListener("click", () => {
    el.infoModal.hidden = false;
  });
  el.infoCloseBtn.addEventListener("click", () => {
    el.infoModal.hidden = true;
  });
  el.infoModal.addEventListener("click", (ev) => {
    if (ev.target === el.infoModal) el.infoModal.hidden = true;
  });

  // Keyboard shortcuts
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      if (!el.infoModal.hidden) {
        el.infoModal.hidden = true;
        return;
      }
    }
    const tag = (ev.target?.tagName || "").toLowerCase();
    if (tag === "input" || tag === "select" || tag === "textarea") return;

    if (ev.key === " ") {
      ev.preventDefault();
      togglePlayback();
    } else if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      stopPlayback();
      seekToFrame(state.frameIdx - (ev.shiftKey ? 10 : 1));
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      stopPlayback();
      seekToFrame(state.frameIdx + (ev.shiftKey ? 10 : 1));
    } else if (ev.key === "b" || ev.key === "B") {
      state.batmanEnabled = !state.batmanEnabled;
      syncControlUi();
      renderAll();
    } else if (ev.key === "v" || ev.key === "V") {
      state.view = state.view === "horizontal" ? "vertical" : "horizontal";
      syncControlUi();
      renderAll();
    } else if (ev.key === "h" || ev.key === "H") {
      if (state.timeline?.high_idx !== null && state.timeline?.high_idx !== undefined) {
        stopPlayback();
        seekToFrame(state.timeline.high_idx);
      }
    } else if (ev.key === "l" || ev.key === "L") {
      if (state.timeline?.low_idx !== null && state.timeline?.low_idx !== undefined) {
        stopPlayback();
        seekToFrame(state.timeline.low_idx);
      }
    } else if (ev.key >= "1" && ev.key <= "6") {
      const idx = parseInt(ev.key, 10) - 1;
      const mode = VALUE_MODE_KEYS[idx];
      if (mode) {
        state.valueMode = mode;
        syncControlUi();
        renderAll();
      }
    }
  });
}

/* ---------- Boot ---------- */

bindEvents();
syncControlUi();
loadSources();
