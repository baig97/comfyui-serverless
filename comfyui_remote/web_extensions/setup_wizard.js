/**
 * ComfyUI Remote — Native Setup Wizard & Corner Status Indicator
 *
 * Loaded automatically via `/extensions/comfyui_remote/setup_wizard.js`.
 * - Checks `/api/remote/setup/status` on startup.
 * - If all checks pass: shows NO modal, only a subtle green status pill in the
 *   bottom-right corner (`RunPod Ready`).
 * - If any step is missing/invalid: opens a guided step-by-step setup wizard
 *   with live RunPod API v2 catalog options (datacenters, volume tiers, GPUs,
 *   existing volumes/endpoints — zero hardcoded lists).
 */

import { app } from "../../scripts/app.js";

const STYLE_ID = "comfyui-remote-setup-styles";

function injectStyles() {
  if (document.getElementById(STYLE_ID)) return;
  const style = document.createElement("style");
  style.id = STYLE_ID;
  style.textContent = `
    #comfyui-remote-pill {
      position: fixed;
      right: 16px;
      bottom: 16px;
      z-index: 9990;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 7px 13px;
      border-radius: 999px;
      background: rgba(24, 24, 28, 0.92);
      border: 1px solid rgba(255, 255, 255, 0.14);
      color: #f0f2f5;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.35);
      backdrop-filter: blur(8px);
      transition: transform 0.15s ease, border-color 0.15s ease;
    }
    #comfyui-remote-pill:hover {
      transform: translateY(-1px);
      border-color: rgba(255, 255, 255, 0.3);
    }
    .cr-dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .cr-dot-ok { background: #22c55e; box-shadow: 0 0 8px rgba(34, 197, 94, 0.7); }
    .cr-dot-warn { background: #f59e0b; box-shadow: 0 0 8px rgba(245, 158, 11, 0.7); }
    .cr-dot-err { background: #ef4444; box-shadow: 0 0 8px rgba(239, 68, 68, 0.7); }

    #comfyui-remote-backdrop {
      position: fixed;
      inset: 0;
      z-index: 10000;
      background: rgba(10, 11, 14, 0.72);
      backdrop-filter: blur(4px);
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }
    #comfyui-remote-modal {
      width: 100%;
      max-width: 640px;
      max-height: 90vh;
      overflow-y: auto;
      background: #1b1d23;
      color: #f1f5f9;
      border: 1px solid rgba(255, 255, 255, 0.12);
      border-radius: 14px;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.55);
      display: flex;
      flex-direction: column;
    }
    .cr-header {
      padding: 18px 22px 14px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .cr-header h2 {
      margin: 0;
      font-size: 16px;
      font-weight: 600;
    }
    .cr-header-sub {
      font-size: 12px;
      color: #94a3b8;
      margin-top: 3px;
    }
    .cr-close {
      background: transparent;
      border: none;
      color: #94a3b8;
      font-size: 20px;
      cursor: pointer;
      padding: 2px 8px;
      border-radius: 6px;
    }
    .cr-close:hover { background: rgba(255, 255, 255, 0.08); color: #fff; }
    .cr-stepper {
      display: flex;
      gap: 6px;
      padding: 12px 22px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      flex-wrap: wrap;
    }
    .cr-step-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 10px;
      border-radius: 8px;
      font-size: 11.5px;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid rgba(255, 255, 255, 0.08);
      color: #94a3b8;
      cursor: pointer;
    }
    .cr-step-chip.active {
      background: rgba(59, 130, 246, 0.18);
      border-color: rgba(96, 165, 250, 0.65);
      color: #e0f2fe;
      font-weight: 600;
    }
    .cr-step-chip.ok { color: #86efac; border-color: rgba(34, 197, 94, 0.35); }
    .cr-step-chip.error { color: #fca5a5; border-color: rgba(239, 68, 68, 0.45); }
    .cr-step-chip.blocked { opacity: 0.55; cursor: not-allowed; }
    .cr-body {
      padding: 20px 22px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .cr-alert {
      padding: 10px 12px;
      border-radius: 8px;
      font-size: 12.5px;
      line-height: 1.45;
    }
    .cr-alert-info { background: rgba(59, 130, 246, 0.14); border: 1px solid rgba(96, 165, 250, 0.35); color: #dbeafe; }
    .cr-alert-warn { background: rgba(245, 158, 11, 0.14); border: 1px solid rgba(245, 158, 11, 0.4); color: #fef3c7; }
    .cr-alert-err { background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.45); color: #fecaca; }
    .cr-alert-ok { background: rgba(34, 197, 94, 0.14); border: 1px solid rgba(34, 197, 94, 0.4); color: #dcfce7; }

    .cr-tabs {
      display: flex;
      gap: 8px;
    }
    .cr-tab {
      flex: 1;
      padding: 8px 12px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid rgba(255, 255, 255, 0.1);
      color: #cbd5e1;
      font-size: 12.5px;
      font-weight: 500;
      cursor: pointer;
    }
    .cr-tab.active {
      background: rgba(59, 130, 246, 0.22);
      border-color: #60a5fa;
      color: #fff;
    }
    .cr-field {
      display: flex;
      flex-direction: column;
      gap: 5px;
    }
    .cr-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    .cr-field label {
      font-size: 12px;
      color: #cbd5e1;
      font-weight: 500;
    }
    .cr-field input, .cr-field select {
      background: #111318;
      border: 1px solid rgba(255, 255, 255, 0.15);
      border-radius: 8px;
      color: #f8fafc;
      padding: 8px 10px;
      font-size: 13px;
      outline: none;
    }
    .cr-field input:focus, .cr-field select:focus {
      border-color: #60a5fa;
    }
    .cr-hint {
      font-size: 11.5px;
      color: #94a3b8;
    }
    .cr-hint a { color: #60a5fa; text-decoration: none; }
    .cr-hint a:hover { text-decoration: underline; }
    .cr-footer {
      padding: 14px 22px;
      border-top: 1px solid rgba(255, 255, 255, 0.08);
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }
    .cr-btn {
      padding: 8px 16px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      border: 1px solid rgba(255, 255, 255, 0.14);
      background: rgba(255, 255, 255, 0.06);
      color: #f1f5f9;
    }
    .cr-btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.12); }
    .cr-btn:disabled { opacity: 0.5; cursor: not-allowed; }
    .cr-btn-primary {
      background: #2563eb;
      border-color: #3b82f6;
      color: #fff;
    }
    .cr-btn-primary:hover:not(:disabled) { background: #1d4ed8; }
    .cr-kv {
      display: grid;
      grid-template-columns: 140px 1fr;
      gap: 6px 12px;
      font-size: 12.5px;
      padding: 10px 12px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .cr-kv-k { color: #94a3b8; }
    .cr-kv-v { color: #f8fafc; word-break: break-all; }
    .cr-pool-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
      max-height: 230px;
      overflow-y: auto;
      padding-right: 2px;
    }
    .cr-pool-card {
      display: flex;
      align-items: flex-start;
      gap: 10px;
      padding: 8px 10px;
      border-radius: 8px;
      background: #111318;
      border: 1px solid rgba(255, 255, 255, 0.12);
      cursor: pointer;
      transition: border-color 0.12s ease, background 0.12s ease;
    }
    .cr-pool-card:hover { border-color: rgba(96, 165, 250, 0.55); }
    .cr-pool-card.selected {
      background: rgba(59, 130, 246, 0.14);
      border-color: #60a5fa;
    }
    .cr-pool-card.disabled {
      opacity: 0.48;
      cursor: not-allowed;
    }
    .cr-pool-card input[type="checkbox"] {
      margin-top: 3px;
      accent-color: #3b82f6;
      flex-shrink: 0;
    }
    .cr-pool-main { flex: 1; min-width: 0; }
    .cr-pool-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      font-size: 12.5px;
      font-weight: 600;
      color: #f8fafc;
    }
    .cr-pool-gpus {
      font-size: 11.5px;
      color: #94a3b8;
      margin-top: 2px;
      line-height: 1.35;
    }
    .cr-pool-price {
      text-align: right;
      white-space: nowrap;
      font-size: 12px;
      font-weight: 600;
      color: #e2e8f0;
    }
    .cr-pool-price small {
      display: block;
      font-weight: 400;
      font-size: 10.5px;
      color: #94a3b8;
    }
    .cr-badge {
      display: inline-block;
      padding: 1px 6px;
      border-radius: 999px;
      font-size: 10px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.03em;
    }
    .cr-badge-high { background: rgba(34, 197, 94, 0.18); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.4); }
    .cr-badge-medium { background: rgba(245, 158, 11, 0.18); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.4); }
    .cr-badge-low { background: rgba(249, 115, 22, 0.18); color: #fdba74; border: 1px solid rgba(249, 115, 22, 0.4); }
    .cr-badge-none { background: rgba(148, 163, 184, 0.14); color: #94a3b8; border: 1px solid rgba(148, 163, 184, 0.25); }
    .cr-details summary {
      font-size: 11.5px;
      color: #94a3b8;
      cursor: pointer;
      user-select: none;
      margin-top: 4px;
    }
    @keyframes cr-spin {
      to { transform: rotate(360deg); }
    }
    @keyframes cr-shimmer {
      0% { background-position: 200% 0; }
      100% { background-position: -200% 0; }
    }
    .cr-spinner {
      width: 18px;
      height: 18px;
      border-radius: 50%;
      border: 2.5px solid rgba(148, 163, 184, 0.28);
      border-top-color: #60a5fa;
      animation: cr-spin 0.75s linear infinite;
      flex-shrink: 0;
    }
    .cr-spinner-sm {
      width: 12px;
      height: 12px;
      border-width: 2px;
      display: inline-block;
      vertical-align: middle;
      margin-right: 6px;
    }
    .cr-loading-card {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 18px 16px;
      border-radius: 10px;
      background: rgba(59, 130, 246, 0.08);
      border: 1px solid rgba(96, 165, 250, 0.25);
      color: #e2e8f0;
      font-size: 13px;
    }
    .cr-loading-sub {
      font-size: 11.5px;
      color: #94a3b8;
      margin-top: 3px;
    }
    .cr-busy-banner {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 10px 12px;
      border-radius: 8px;
      background: rgba(59, 130, 246, 0.14);
      border: 1px solid rgba(96, 165, 250, 0.4);
      color: #e0f2fe;
      font-size: 12.5px;
    }
    .cr-progress-card {
      display: flex;
      flex-direction: column;
      gap: 10px;
      padding: 14px;
      border-radius: 10px;
      background: #111318;
      border: 1px solid rgba(96, 165, 250, 0.35);
    }
    .cr-progress-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      font-size: 13px;
      font-weight: 500;
      color: #f8fafc;
    }
    .cr-progress-title {
      display: flex;
      align-items: center;
      gap: 9px;
      min-width: 0;
    }
    .cr-elapsed {
      font-variant-numeric: tabular-nums;
      font-size: 12px;
      color: #94a3b8;
      white-space: nowrap;
    }
    .cr-progress-track {
      height: 7px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.08);
      overflow: hidden;
    }
    .cr-progress-fill {
      height: 100%;
      border-radius: 999px;
      background: linear-gradient(90deg, #2563eb, #60a5fa, #38bdf8, #2563eb);
      background-size: 200% 100%;
      animation: cr-shimmer 2.2s linear infinite;
      transition: width 0.45s ease;
    }
    .cr-worker-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      font-size: 11px;
    }
    .cr-wpill {
      padding: 2px 8px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid rgba(255, 255, 255, 0.1);
      color: #cbd5e1;
    }
    .cr-wpill-active {
      background: rgba(59, 130, 246, 0.16);
      border-color: rgba(96, 165, 250, 0.4);
      color: #bfdbfe;
    }
    .cr-wpill-ok {
      background: rgba(34, 197, 94, 0.15);
      border-color: rgba(34, 197, 94, 0.4);
      color: #86efac;
    }
    .cr-wpill-warn {
      background: rgba(245, 158, 11, 0.15);
      border-color: rgba(245, 158, 11, 0.4);
      color: #fde68a;
    }
    .cr-wpill-err {
      background: rgba(239, 68, 68, 0.16);
      border-color: rgba(239, 68, 68, 0.45);
      color: #fca5a5;
    }
    .cr-eta-box {
      padding: 10px 12px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.08);
      font-size: 12px;
      color: #cbd5e1;
      line-height: 1.5;
    }
    .cr-eta-box strong { color: #f8fafc; }
    .cr-eta-box ul {
      margin: 5px 0 0 16px;
      padding: 0;
    }
    .cr-eta-box li { margin-bottom: 2px; }

    #comfyui-remote-dl-hud {
      position: fixed;
      right: 16px;
      bottom: 58px;
      z-index: 9989;
      width: 360px;
      max-width: calc(100vw - 32px);
      background: rgba(24, 26, 32, 0.96);
      color: #f1f5f9;
      border: 1px solid rgba(96, 165, 250, 0.35);
      border-radius: 12px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.48);
      backdrop-filter: blur(10px);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 12px;
      overflow: hidden;
    }
    .cr-dl-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      font-weight: 600;
    }
    .cr-dl-head-left {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
    }
    .cr-dl-body {
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      max-height: 280px;
      overflow-y: auto;
    }
    .cr-dl-item {
      display: flex;
      flex-direction: column;
      gap: 4px;
      padding: 7px 9px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .cr-dl-item-top {
      display: flex;
      justify-content: space-between;
      gap: 8px;
      align-items: center;
    }
    .cr-dl-name {
      font-weight: 500;
      color: #f8fafc;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .cr-dl-meta {
      font-size: 11px;
      color: #94a3b8;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }
    .cr-section-card {
      padding: 12px 14px;
      border-radius: 10px;
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.09);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .cr-section-title {
      font-size: 12.5px;
      font-weight: 600;
      color: #e2e8f0;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .cr-preset-row {
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
      margin-top: 2px;
    }
    .cr-preset-btn {
      padding: 2px 7px;
      border-radius: 6px;
      font-size: 11px;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid rgba(255, 255, 255, 0.12);
      color: #cbd5e1;
      cursor: pointer;
    }
    .cr-preset-btn:hover {
      background: rgba(59, 130, 246, 0.2);
      border-color: #60a5fa;
      color: #fff;
    }
    .cr-drift-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }
    .cr-drift-list {
      margin: 4px 0 0 16px;
      padding: 0;
      font-size: 12px;
      line-height: 1.5;
      color: #cbd5e1;
    }
    .cr-drift-list li { margin-bottom: 3px; }
    .cr-drift-clear { color: #fde68a; }
    .cr-drift-keep { color: #86efac; }
    .cr-console-stack {
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .cr-console-op {
      border-radius: 10px;
      background: #0b0d12;
      border: 1px solid rgba(255, 255, 255, 0.12);
      overflow: hidden;
    }
    .cr-console-op.running { border-color: rgba(96, 165, 250, 0.45); }
    .cr-console-op.succeeded { border-color: rgba(34, 197, 94, 0.4); }
    .cr-console-op.failed { border-color: rgba(239, 68, 68, 0.45); }
    .cr-console-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 8px 11px;
      background: rgba(255, 255, 255, 0.04);
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      font-size: 12px;
    }
    .cr-console-title {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
      font-weight: 600;
      color: #f8fafc;
    }
    .cr-console-meta {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 11px;
      color: #94a3b8;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }
    .cr-console-sub {
      padding: 5px 11px;
      font-size: 11px;
      color: #94a3b8;
      background: rgba(255, 255, 255, 0.02);
      border-bottom: 1px solid rgba(255, 255, 255, 0.05);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .cr-console-pre {
      margin: 0;
      padding: 9px 11px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 11px;
      line-height: 1.45;
      color: #cbd5e1;
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 220px;
      overflow-y: auto;
    }
    .cr-console-empty {
      color: #64748b;
      font-style: italic;
    }
    #cr-rollout-slot:empty,
    #cr-local-ext-console-slot:empty {
      display: none;
    }
  `;
  document.head.appendChild(style);
}

async function apiJson(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  let data = {};
  try {
    data = await res.json();
  } catch {
    data = {};
  }
  if (!res.ok) {
    const err = new Error(data.error || data.message || `Request failed (HTTP ${res.status})`);
    err.data = data;
    err.status = res.status;
    throw err;
  }
  return data;
}

class RemoteSetupUI {
  constructor() {
    this.status = null;
    this.activeStep = null;
    this.modalOpen = false;
    this.pillEl = null;
    this.backdropEl = null;
    this.volumeOptions = null;
    this.endpointOptions = null;
    this.errorMsg = "";
    this.infoMsg = "";
    this.busy = false;
    this.busyMessage = "";
    this.loadingOptions = false;
    this.loadingMessage = "";
    this.volumeTab = "create";
    this.endpointTab = "create";
    this.selectedPools = new Set();
    this.editingOverviewPools = false;
    this.overviewSelectedPools = new Set();
    this.driftDismissed = false;
    this.imageUpdateDismissed = false;
    this.localExtPromptShown = false;
    this.localExtOpenedFromOverview = false;
    this.localExtensions = null;
    this.selectedLocalExts = new Set();
    this.localExtResults = null;
    this.activeRollout = null;
    this._rolloutPollTimer = null;
    this._rolloutTickTimer = null;
    this._rolloutStartLocalMs = 0;
    this._rolloutBaseElapsed = 0;
    this.localExtActiveOps = {};
    this.localExtTrackedIds = [];
    this.localExtWorkers = null;
    this._localExtSeqMap = {};
    this._localExtPollTimer = null;
    this._localExtTickTimer = null;
    this._localExtPollingInFlight = false;
    this.introspectProgress = null;
    this.introspectError = null;
    this._introspectStartMs = 0;
    this._introspectPollTimer = null;
    this._introspectTickTimer = null;
  }

  _esc(s) {
    return String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }

  _renderWorkerPills(workers, extraPills = []) {
    const pills = [];
    if (workers) {
      if (workers.initializing > 0) pills.push(`<span class="cr-wpill cr-wpill-active">Pulling Image / Initializing: ${workers.initializing}</span>`);
      if (workers.running > 0) pills.push(`<span class="cr-wpill cr-wpill-ok">Running: ${workers.running}</span>`);
      if (workers.idle > 0) pills.push(`<span class="cr-wpill cr-wpill-ok">Ready / Idle: ${workers.idle}</span>`);
      if (workers.throttled > 0) pills.push(`<span class="cr-wpill cr-wpill-warn">Waiting for GPU (Throttled): ${workers.throttled}</span>`);
      if (workers.unhealthy > 0) pills.push(`<span class="cr-wpill cr-wpill-err">Unhealthy: ${workers.unhealthy}</span>`);
    }
    for (const p of extraPills) {
      if (p) pills.push(p);
    }
    return pills.length ? `<div class="cr-worker-pills">${pills.join("")}</div>` : "";
  }

  _isRolloutActive() {
    return this.activeRollout?.status === "rolling";
  }

  _hasActiveLocalExtOps() {
    return this.localExtTrackedIds.some((id) => {
      const st = this.localExtActiveOps[id]?.status;
      return st === "pending" || st === "uploading" || st === "running";
    });
  }

  formatElapsed(seconds) {
    const total = Math.max(0, Math.floor(seconds || 0));
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    return `${mins}:${secs.toString().padStart(2, "0")}`;
  }

  async init() {
    injectStyles();
    this.createPill();
    await this.refreshStatus({ autoOpenIfIncomplete: true });
  }

  createPill() {
    if (this.pillEl) return;
    const pill = document.createElement("button");
    pill.id = "comfyui-remote-pill";
    pill.type = "button";
    pill.innerHTML = `<span class="cr-dot cr-dot-warn"></span><span>Checking RunPod…</span>`;
    pill.addEventListener("click", () => this.openModal());
    document.body.appendChild(pill);
    this.pillEl = pill;
  }

  updatePill() {
    if (!this.pillEl || !this.status) return;
    const { ready, completed_count, total_steps } = this.status;
    if (ready) {
      const pendingExt = Number(this.localExtensions?.pending_count || 0);
      const activeExtCount = Math.max(
        Number(this.localExtensions?.active_op_ids?.length || 0),
        this.localExtTrackedIds.filter((id) => {
          const st = this.localExtActiveOps[id]?.status;
          return st === "pending" || st === "uploading" || st === "running";
        }).length
      );
      const isRolling = this._isRolloutActive();
      const hasImgUpdate = this.status.image_update?.status === "update_available";
      if (isRolling || activeExtCount > 0 || hasImgUpdate || pendingExt > 0) {
        const parts = [];
        if (isRolling) parts.push("rolling update");
        if (activeExtCount > 0) parts.push(activeExtCount === 1 ? "installing ext" : `installing ${activeExtCount} exts`);
        if (hasImgUpdate && !isRolling) parts.push("image update");
        if (pendingExt > 0 && activeExtCount === 0) parts.push(pendingExt === 1 ? "1 ext update" : `${pendingExt} ext updates`);
        this.pillEl.innerHTML = `<span class="cr-dot cr-dot-warn"></span><span>RunPod Ready · ${parts.join(", ")}</span>`;
        this.pillEl.title = isRolling || activeExtCount > 0
          ? "Background RunPod operation in progress. Click to view live progress."
          : "Updates available for your RunPod deployment. Click to review.";
      } else {
        this.pillEl.innerHTML = `<span class="cr-dot cr-dot-ok"></span><span>RunPod Ready</span>`;
        this.pillEl.title = "ComfyUI Remote is ready. Click for status & settings.";
      }
    } else {
      const hasError = (this.status.steps || []).some((s) => s.status === "error");
      const dotCls = hasError ? "cr-dot-err" : "cr-dot-warn";
      this.pillEl.innerHTML = `<span class="cr-dot ${dotCls}"></span><span>RunPod Setup (${completed_count}/${total_steps})</span>`;
      this.pillEl.title = "Click to complete RunPod Serverless setup.";
    }
  }

  async refreshLocalExtensions() {
    try {
      const data = await apiJson("/api/remote/local-extensions");
      this.localExtensions = data;
      const exts = data.extensions || [];
      if (this.selectedLocalExts.size === 0) {
        exts
          .filter((e) => e.status === "not_installed" || e.status === "updated")
          .forEach((e) => this.selectedLocalExts.add(e.dir_name));
      } else {
        // Keep only names that still exist
        const present = new Set(exts.map((e) => e.dir_name));
        for (const n of Array.from(this.selectedLocalExts)) {
          if (!present.has(n)) this.selectedLocalExts.delete(n);
        }
      }
      this.updatePill();
      return data;
    } catch {
      return null;
    }
  }

  async refreshStatus({ autoOpenIfIncomplete = false } = {}) {
    try {
      this.status = await apiJson("/api/remote/setup/status");
      if (this.status.active_rollout) {
        this.activeRollout = this.status.active_rollout;
      } else if (this.activeRollout?.status === "rolling") {
        this.activeRollout = null;
      }
      if (this.status.ready) {
        await this.refreshLocalExtensions();
      }
      this.updatePill();
      if (this._isRolloutActive()) {
        this.startRolloutPolling(this.activeRollout.op_id);
      } else {
        this.stopRolloutPolling();
      }
      if (this.status.ready && Number(this.localExtensions?.active_op_ids?.length || 0) > 0) {
        await this.syncLocalExtProgressOnce();
        if (this._hasActiveLocalExtOps()) {
          this.startLocalExtPolling();
        }
      }
      const needsImgPrompt =
        !this.imageUpdateDismissed && Boolean(this.status.image_update?.needs_prompt);
      if (!this.status.ready || (!this.driftDismissed && this.status.drift?.detected) || needsImgPrompt) {
        this.activeStep =
          !this.driftDismissed && this.status.drift?.detected
            ? "__drift__"
            : !this.status.ready
              ? this.status.current_step || this.status.steps[0]?.id
              : "__image_update__";
        if (autoOpenIfIncomplete && !this.modalOpen) {
          await this.openModal();
        }
      } else if (
        this.modalOpen &&
        this.activeStep !== "__overview__" &&
        this.activeStep !== "__local_exts__" &&
        this.activeStep !== "__image_update__"
      ) {
        // Bootstrap finished cleanly! Offer optional local extensions once as a separate dialog.
        const le = await this.refreshLocalExtensions();
        if (!this.localExtPromptShown && le && Number(le.pending_count || 0) > 0) {
          this.localExtPromptShown = true;
          this.localExtOpenedFromOverview = false;
          this.activeStep = "__local_exts__";
          this.renderModal();
        } else {
          this.closeModal();
        }
      }
    } catch (err) {
      if (this.pillEl) {
        this.pillEl.innerHTML = `<span class="cr-dot cr-dot-err"></span><span>RunPod Status Error</span>`;
      }
    }
  }

  async openModal(stepOverride = null) {
    this.errorMsg = "";
    this.infoMsg = "";
    this.modalOpen = true;
    if (!this.status) {
      this.loadingOptions = true;
      this.loadingMessage = "Checking RunPod configuration & backend readiness…";
      this.renderModal();
      await this.refreshStatus({ autoOpenIfIncomplete: false });
      this.loadingOptions = false;
      this.loadingMessage = "";
    }
    if (stepOverride) {
      this.activeStep = stepOverride;
    } else if (!this.driftDismissed && this.status?.drift?.detected) {
      this.activeStep = "__drift__";
    } else if (this.status?.ready && !this.imageUpdateDismissed && this.status?.image_update?.needs_prompt) {
      this.activeStep = "__image_update__";
    } else if (this.status?.ready) {
      this.activeStep = "__overview__";
      await this.refreshLocalExtensions();
    } else {
      this.activeStep = this.status?.current_step || "runpod_api_key";
    }
    await this.loadStepOptionsWithSpinner(this.activeStep);
    this.renderModal();
  }

  closeModal() {
    this.stopIntrospectPolling();
    this.stopLocalExtPolling();
    if (!this._isRolloutActive()) {
      this.stopRolloutPolling();
    }
    this.modalOpen = false;
    if (this.backdropEl) {
      this.backdropEl.remove();
      this.backdropEl = null;
    }
  }

  async loadStepOptionsWithSpinner(stepId) {
    if (stepId === "__local_exts__") {
      await this.syncLocalExtProgressOnce({ initial: true });
      if (this._hasActiveLocalExtOps()) {
        this.startLocalExtPolling();
      }
      return;
    }
    if (stepId !== "network_volume" && stepId !== "serverless_endpoint") {
      return;
    }
    this.loadingOptions = true;
    this.loadingMessage =
      stepId === "network_volume"
        ? "Loading live RunPod datacenters & existing Network Volumes…"
        : "Loading compatible Serverless GPU pools & live stock from RunPod…";
    this.renderModal();
    try {
      await this.ensureStepOptions(stepId);
    } finally {
      this.loadingOptions = false;
      this.loadingMessage = "";
    }
  }

  async ensureStepOptions(stepId) {
    this.errorMsg = "";
    if (stepId === "network_volume") {
      try {
        this.volumeOptions = await apiJson("/api/remote/setup/options/volumes");
        const step = this.findStep("network_volume");
        const hasSuggested = Boolean(step?.details?.suggested_volume);
        const hasExisting = (this.volumeOptions.existing_volumes || []).length > 0;
        const missingNamed = Boolean(step?.details?.requested_name);
        this.volumeTab = hasSuggested ? "select" : missingNamed || !hasExisting ? "create" : "select";
      } catch (err) {
        this.volumeOptions = null;
        this.errorMsg = err.message;
      }
    } else if (stepId === "serverless_endpoint") {
      try {
        this.endpointOptions = await apiJson("/api/remote/setup/options/endpoints");
        const existingEps = this.endpointOptions.existing_endpoints || [];
        const volId = this.endpointOptions.volume_id || "";
        const hasVolumeMatchedEp = volId && existingEps.some((ep) => ep.network_volume_id === volId);
        this.endpointTab = hasVolumeMatchedEp ? "select" : "create";
        // Pre-select recommended multi-pool fallback set (e.g. ADA_24 + AMPERE_24 + ADA_32_PRO)
        // available in the volume's datacenter so single-pool capacity dips automatically spill over.
        const compatible = (this.endpointOptions.gpu_pools || []).filter((p) => p.available_in_volume_dc);
        if (this.selectedPools.size === 0 && compatible.length > 0) {
          const defaultPools = this.endpointOptions.defaults?.gpu_pools || [];
          const compatIds = new Set(compatible.map((p) => p.pool));
          const initial = defaultPools.filter((pid) => compatIds.has(pid));
          if (initial.length > 0) {
            initial.forEach((pid) => this.selectedPools.add(pid));
          } else {
            const preferred =
              compatible.find((p) => p.pool === "ADA_24" && p.volume_dc_availability === "HIGH") ||
              compatible.find((p) => p.volume_dc_availability === "HIGH") ||
              compatible[0];
            this.selectedPools.add(preferred.pool);
          }
        }
      } catch (err) {
        this.endpointOptions = null;
        this.errorMsg = err.message;
      }
    }
  }

  findStep(id) {
    return (this.status?.steps || []).find((s) => s.id === id) || null;
  }

  renderModal() {
    if (!this.modalOpen) return;
    if (!this.backdropEl) {
      this.backdropEl = document.createElement("div");
      this.backdropEl.id = "comfyui-remote-backdrop";
      document.body.appendChild(this.backdropEl);
    }

    const ready = Boolean(this.status?.ready);
    const isStandaloneExt = this.activeStep === "__local_exts__";
    const title =
      this.activeStep === "__overview__"
        ? "ComfyUI Remote Status"
        : this.activeStep === "__image_update__"
          ? "Worker Image Update"
          : isStandaloneExt
            ? "Optional: Local Extensions"
            : this.activeStep === "__drift__"
              ? "Deployment Mismatch Detected"
              : "ComfyUI Remote Setup";
    const subtitle =
      this.activeStep === "__drift__"
        ? "Your local cache or deployment IDs don't match what is currently on RunPod."
        : this.activeStep === "__image_update__"
          ? "A newer GHCR worker image is available (or your endpoint is not yet pinned to a digest)."
          : isStandaloneExt
            ? "Initial setup is complete. Install local packs onto your RunPod volume now, or skip for later."
            : ready
              ? "All RunPod Serverless checks passed — ready to execute workflows."
              : `Step ${Math.min((this.status?.completed_count || 0) + 1, this.status?.total_steps || 5)} of ${this.status?.total_steps || 5} — configure your RunPod backend.`;

    const chipsHtml = (this.status?.steps || [])
      .map((s) => {
        const isActive = this.activeStep === s.id;
        const icon = s.status === "ok" ? "✓" : s.status === "error" ? "!" : s.level;
        const cls = ["cr-step-chip", s.status, isActive ? "active" : ""].filter(Boolean).join(" ");
        const disabled = s.status === "blocked" || this.busy || this.loadingOptions;
        return `<button type="button" class="${cls}" data-step="${s.id}" ${disabled ? "disabled" : ""}><span>${icon}</span><span>${s.title}</span></button>`;
      })
      .join("");
    const stepperHtml = isStandaloneExt ? "" : `<div class="cr-stepper">${chipsHtml}</div>`;

    this.backdropEl.innerHTML = `
      <div id="comfyui-remote-modal" role="dialog" aria-modal="true">
        <div class="cr-header">
          <div>
            <h2>${title}</h2>
            <div class="cr-header-sub">${subtitle}</div>
          </div>
          <button type="button" class="cr-close" id="cr-close-btn" title="Close">&times;</button>
        </div>
        ${stepperHtml}
        <div class="cr-body" id="cr-body"></div>
        <div class="cr-footer" id="cr-footer"></div>
      </div>
    `;

    this.backdropEl.querySelector("#cr-close-btn")?.addEventListener("click", () => this.closeModal());
    this.backdropEl.querySelectorAll(".cr-step-chip").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.getAttribute("data-step");
        if (!id || btn.disabled || this.busy || this.loadingOptions) return;
        this.errorMsg = "";
        this.infoMsg = "";
        this.activeStep = id;
        await this.loadStepOptionsWithSpinner(id);
        this.renderModal();
      });
    });

    const body = this.backdropEl.querySelector("#cr-body");
    const footer = this.backdropEl.querySelector("#cr-footer");
    if (this.loadingOptions) {
      body.innerHTML = `
        <div class="cr-loading-card">
          <div class="cr-spinner"></div>
          <div>
            <div>${this.loadingMessage || "Loading RunPod options…"}</div>
            <div class="cr-loading-sub">Querying live RunPod API v2 catalog & account state…</div>
          </div>
        </div>
      `;
      footer.innerHTML = `<span class="cr-hint">Please wait…</span><span></span>`;
      return;
    }

    if (this.activeStep === "__drift__") {
      this.renderDriftDialog(body, footer);
    } else if (this.activeStep === "__image_update__") {
      this.renderImageUpdateStep(body, footer);
    } else if (this.activeStep === "__local_exts__") {
      this.renderLocalExtensionsStep(body, footer);
    } else if (this.activeStep === "__overview__") {
      this.renderOverview(body, footer);
    } else if (this.activeStep === "runpod_api_key") {
      this.renderApiKeyStep(body, footer);
    } else if (this.activeStep === "network_volume") {
      this.renderVolumeStep(body, footer);
    } else if (this.activeStep === "s3_credentials") {
      this.renderS3Step(body, footer);
    } else if (this.activeStep === "serverless_endpoint") {
      this.renderEndpointStep(body, footer);
    } else if (this.activeStep === "metadata_sync") {
      this.renderMetadataStep(body, footer);
    }
  }

  renderDriftDialog(body, footer) {
    const drift = this.status?.drift || { items: [], flags: {}, clears: [], preserves: [] };
    const esc = (s) =>
      String(s ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;");

    const mismatchItems = (drift.items || [])
      .map((item) => `<li>${esc(item.label)}</li>`)
      .join("");
    const clearItems = (drift.clears || [])
      .map((item) => `<li>${esc(item)}</li>`)
      .join("");
    const preserveItems = (drift.preserves || [])
      .map((item) => `<li>${esc(item)}</li>`)
      .join("");

    body.innerHTML = `
      <div class="cr-alert cr-alert-warn">
        Local deployment state doesn't match your RunPod account. Clear only the stale deployment config and cache to start fresh?
      </div>
      <div class="cr-section-card">
        <div class="cr-section-title"><span>What changed on RunPod</span></div>
        <ul class="cr-drift-list">${mismatchItems}</ul>
      </div>
      <div class="cr-drift-grid">
        <div class="cr-section-card">
          <div class="cr-section-title"><span class="cr-drift-clear">Will be cleared</span></div>
          <ul class="cr-drift-list">${clearItems || "<li>Nothing to clear</li>"}</ul>
        </div>
        <div class="cr-section-card">
          <div class="cr-section-title"><span class="cr-drift-keep">Will be kept</span></div>
          <ul class="cr-drift-list">${preserveItems}</ul>
        </div>
      </div>
    `;
    this.renderErrorBanner(body);

    footer.innerHTML = `
      <button type="button" class="cr-btn" id="cr-drift-keep" ${this.busy ? "disabled" : ""}>
        Keep & Fix Manually
      </button>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-drift-reset" ${this.busy ? "disabled" : ""}>
        ${this.busy ? `<span class="cr-spinner cr-spinner-sm"></span>Clearing…` : "Clear Stale Config & Start Fresh"}
      </button>
    `;

    footer.querySelector("#cr-drift-keep")?.addEventListener("click", async () => {
      this.driftDismissed = true;
      this.errorMsg = "";
      this.infoMsg = "";
      this.activeStep = this.status?.current_step || "network_volume";
      await this.loadStepOptionsWithSpinner(this.activeStep);
      this.renderModal();
    });

    footer.querySelector("#cr-drift-reset")?.addEventListener("click", async () => {
      this.driftDismissed = true;
      await this.submitStep(
        "/api/remote/setup/reset-deployment",
        drift.flags || {},
        "Clearing stale deployment config & local metadata cache…"
      );
    });
  }

  renderImageUpdateStep(body, footer) {
    const imgUpd = this.status?.image_update || {};
    const isUnpinned = imgUpd.status === "unpinned";
    const esc = (s) =>
      String(s ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;");

    const bannerText = isUnpinned
      ? "Your existing endpoint uses a mutable tag (e.g. :latest) without a pinned digest. Trigger a rolling update to pin the latest GHCR image so future updates are detected automatically."
      : "A newer worker image has been published to GHCR. Run a rolling update to upgrade your existing endpoint in place.";

    body.innerHTML = `
      <div class="cr-alert cr-alert-warn">${bannerText}</div>
      <div class="cr-kv">
        <div class="cr-kv-k">Endpoint</div><div class="cr-kv-v">${esc(imgUpd.endpoint_id || this.status?.config?.endpoint_id || "—")}</div>
        <div class="cr-kv-k">Repository</div><div class="cr-kv-v">${esc(imgUpd.repository || "—")}:${esc(imgUpd.tag || "latest")}</div>
        <div class="cr-kv-k">Current</div><div class="cr-kv-v">${esc(imgUpd.deployed_short || `mutable :${imgUpd.tag || "latest"} (unpinned)`)}</div>
        <div class="cr-kv-k">Latest on GHCR</div><div class="cr-kv-v"><strong>${esc(imgUpd.latest_short || "—")}</strong></div>
      </div>
      <div class="cr-hint">A rolling update keeps your exact endpoint ID, attached Network Volume, GPU pools, timers, models, and runtime custom nodes intact — no disk cleanup needed. Re-run Introspection afterward only if the new image updated ComfyUI or baked-in nodes.</div>
    `;
    this.renderErrorBanner(body);

    const proceedAfter = async () => {
      this.imageUpdateDismissed = true;
      const le = await this.refreshLocalExtensions();
      if (!this.localExtPromptShown && le && Number(le.pending_count || 0) > 0) {
        this.localExtPromptShown = true;
        this.localExtOpenedFromOverview = false;
        this.activeStep = "__local_exts__";
        this.renderModal();
      } else {
        this.closeModal();
      }
    };

    footer.innerHTML = `
      <button type="button" class="cr-btn" id="cr-img-skip" ${this.busy ? "disabled" : ""}>Skip for now</button>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-img-roll" ${this.busy ? "disabled" : ""}>
        ${this.busy ? `<span class="cr-spinner cr-spinner-sm"></span>Updating…` : "Update Endpoint (Rolling)"}
      </button>
    `;

    footer.querySelector("#cr-img-skip")?.addEventListener("click", proceedAfter);
    footer.querySelector("#cr-img-roll")?.addEventListener("click", async () => {
      this.busy = true;
      this.busyMessage = "Triggering RunPod Serverless rolling update to latest GHCR digest…";
      this.errorMsg = "";
      this.infoMsg = "";
      this.renderModal();
      try {
        const res = await apiJson("/api/remote/setup/endpoint/update-image", {
          method: "POST",
          body: JSON.stringify({}),
        });
        this.status = res;
        this.imageUpdateDismissed = true;
        this.activeRollout = res.rollout || res.active_rollout || null;
        this.updatePill();
        this.infoMsg = `Rolling update triggered — endpoint pinned to ${res.short_digest || "latest digest"}.`;
        this.busy = false;
        this.busyMessage = "";
        this.activeStep = "__overview__";
        if (this._isRolloutActive()) {
          this.startRolloutPolling(this.activeRollout.op_id);
        }
        await this.refreshLocalExtensions();
        this.renderModal();
      } catch (err) {
        this.errorMsg = err.message;
        this.busy = false;
        this.busyMessage = "";
        this.renderModal();
      }
    });
  }

  _phaseLabel(phase, status) {
    if (status === "succeeded") return "Installed";
    if (status === "failed") return "Failed";
    const map = {
      queued_local: "Queued",
      uploading: "Uploading zip",
      dispatching: "Dispatching",
      queued: "Waiting for GPU",
      extracting: "Extracting",
      installing_deps: "Installing deps",
      running_install_py: "Running install.py",
      restarting: "Restarting worker",
      introspecting: "Snapshotting nodes",
      resuming: "Resuming stream",
      running: "Running",
      completed: "Installed",
    };
    return map[phase] || status || "Working";
  }

  _mergeLocalExtOps(ops, { reset = false } = {}) {
    if (!Array.isArray(ops)) return false;
    let addedLogs = false;
    if (reset) {
      this.localExtActiveOps = {};
      this.localExtTrackedIds = [];
      this._localExtSeqMap = {};
    }
    for (const incoming of ops) {
      if (!incoming || !incoming.op_id) continue;
      const id = incoming.op_id;
      const existing = this.localExtActiveOps[id];
      const mergedLogs = existing && Array.isArray(existing.logs) ? [...existing.logs] : [];
      const seenSeq = new Set(mergedLogs.map((l) => Number(l.seq || 0)));
      if (Array.isArray(incoming.logs)) {
        for (const entry of incoming.logs) {
          const seq = Number(entry?.seq || 0);
          if (seq > 0 && seenSeq.has(seq)) continue;
          if (seq > 0) seenSeq.add(seq);
          mergedLogs.push(entry);
          addedLogs = true;
        }
      }
      if (mergedLogs.length > 250) {
        mergedLogs.splice(0, mergedLogs.length - 250);
      }
      const lastSeq = Math.max(
        Number(this._localExtSeqMap[id] || 0),
        Number(incoming.log_seq || 0),
        mergedLogs.length ? Number(mergedLogs[mergedLogs.length - 1].seq || 0) : 0
      );
      this._localExtSeqMap[id] = lastSeq;
      this.localExtActiveOps[id] = {
        ...(existing || {}),
        ...incoming,
        logs: mergedLogs,
        _syncedAtMs: Date.now(),
        _baseElapsed: Number(incoming.elapsed_seconds || 0),
      };
      if (!this.localExtTrackedIds.includes(id)) {
        this.localExtTrackedIds.push(id);
      }
    }
    return addedLogs;
  }

  async syncLocalExtProgressOnce({ opIds = null, initial = false } = {}) {
    if (this._localExtPollingInFlight) return;
    this._localExtPollingInFlight = true;
    try {
      const ids = Array.isArray(opIds) && opIds.length ? opIds : this.localExtTrackedIds;
      let anyNewLogs = false;
      if (!ids.length || initial) {
        const res = await apiJson("/api/remote/local-extensions/progress");
        if (res.workers !== undefined) this.localExtWorkers = res.workers;
        if (Array.isArray(res.ops) && res.ops.length > 0) {
          anyNewLogs = this._mergeLocalExtOps(res.ops, { reset: initial });
        }
      } else {
        for (const id of ids) {
          const after = Number(this._localExtSeqMap[id] || 0);
          const res = await apiJson(
            `/api/remote/local-extensions/progress?op_id=${encodeURIComponent(id)}&after=${after}`
          );
          if (res.workers !== undefined) this.localExtWorkers = res.workers;
          if (Array.isArray(res.ops) && res.ops.length > 0) {
            if (this._mergeLocalExtOps(res.ops)) anyNewLogs = true;
          }
        }
      }
      this._updateLocalExtConsoleDom(anyNewLogs);
      this.updatePill();
    } catch {
      // Ignore transient poll errors while server/worker is busy
    } finally {
      this._localExtPollingInFlight = false;
    }
  }

  _updateLocalExtConsoleDom(scrollToBottom = false) {
    if (!this.modalOpen || this.activeStep !== "__local_exts__") return;
    const slot = this.backdropEl?.querySelector("#cr-local-ext-console-slot");
    if (!slot) return;

    // Remember which consoles are pinned near bottom so manual scrolling isn't hijacked
    const stickyIds = new Set();
    slot.querySelectorAll(".cr-console-pre").forEach((pre) => {
      const dist = pre.scrollHeight - pre.scrollTop - pre.clientHeight;
      if (dist < 40) stickyIds.add(pre.getAttribute("data-op-id"));
    });
    const scrollPositions = {};
    slot.querySelectorAll(".cr-console-pre").forEach((pre) => {
      scrollPositions[pre.getAttribute("data-op-id")] = pre.scrollTop;
    });

    slot.innerHTML = this.buildLocalExtConsoleHtml();

    slot.querySelectorAll(".cr-console-pre").forEach((pre) => {
      const id = pre.getAttribute("data-op-id");
      if (scrollToBottom || stickyIds.has(id) || scrollPositions[id] == null) {
        pre.scrollTop = pre.scrollHeight;
      } else {
        pre.scrollTop = scrollPositions[id];
      }
    });
  }

  startLocalExtPolling() {
    this.stopLocalExtPolling();
    const tick = () => {
      if (!this.modalOpen || this.activeStep !== "__local_exts__") return;
      for (const id of this.localExtTrackedIds) {
        const op = this.localExtActiveOps[id];
        if (!op || !["pending", "uploading", "running"].includes(op.status)) continue;
        const el = this.backdropEl?.querySelector(`[data-ext-elapsed="${id}"]`);
        if (el) {
          const sec = (op._baseElapsed || 0) + (Date.now() - (op._syncedAtMs || Date.now())) / 1000;
          el.textContent = this.formatElapsed(sec);
        }
      }
    };
    this._localExtTickTimer = window.setInterval(tick, 1000);

    const poll = async () => {
      await this.syncLocalExtProgressOnce();
      if (!this._hasActiveLocalExtOps()) {
        this.stopLocalExtPolling();
        const allOk =
          this.localExtTrackedIds.length > 0 &&
          this.localExtTrackedIds.every((id) => this.localExtActiveOps[id]?.status === "succeeded");
        if (this.localExtTrackedIds.length > 0) {
          if (allOk) {
            this.infoMsg = "Local extension(s) installed and synced to your browser.";
            this.errorMsg = "";
          } else {
            this.errorMsg = "One or more extensions failed to install. Check the live log below.";
            this.infoMsg = "";
          }
        }
        await this.refreshLocalExtensions();
        this.selectedLocalExts.clear();
        (this.localExtensions?.extensions || [])
          .filter((e) => e.status === "not_installed" || e.status === "updated")
          .forEach((e) => this.selectedLocalExts.add(e.dir_name));
        this.updatePill();
        if (this.modalOpen && this.activeStep === "__local_exts__") {
          this.renderModal();
        }
      }
    };
    this._localExtPollTimer = window.setInterval(poll, 1000);
    window.setTimeout(poll, 350);
  }

  stopLocalExtPolling() {
    if (this._localExtPollTimer) {
      window.clearInterval(this._localExtPollTimer);
      this._localExtPollTimer = null;
    }
    if (this._localExtTickTimer) {
      window.clearInterval(this._localExtTickTimer);
      this._localExtTickTimer = null;
    }
  }

  buildLocalExtConsoleHtml() {
    const ids = this.localExtTrackedIds.filter((id) => this.localExtActiveOps[id]);
    if (!ids.length) return "";
    const anyActive = this._hasActiveLocalExtOps();
    const workersHtml = anyActive ? this._renderWorkerPills(this.localExtWorkers) : "";

    const blocks = ids
      .map((id) => {
        const op = this.localExtActiveOps[id];
        const isActive = ["pending", "uploading", "running"].includes(op.status);
        const cls = isActive ? "running" : op.status === "succeeded" ? "succeeded" : "failed";
        const badgeCls = isActive
          ? "cr-badge cr-badge-medium"
          : op.status === "succeeded"
            ? "cr-badge cr-badge-high"
            : "cr-badge cr-badge-none";
        const badgeStyle =
          op.status === "failed"
            ? ' style="background:rgba(239,68,68,0.2);color:#fca5a5;border-color:rgba(239,68,68,0.45);"'
            : "";
        const elapsedSec = isActive
          ? (op._baseElapsed || 0) + (Date.now() - (op._syncedAtMs || Date.now())) / 1000
          : Number(op.elapsed_seconds || op._baseElapsed || 0);
        const logs = Array.isArray(op.logs) ? op.logs : [];
        const logText = logs.length
          ? logs.map((e) => this._esc(typeof e === "string" ? e : e?.line || "")).join("\n")
          : `<span class="cr-console-empty">Waiting for worker output…</span>`;
        const jobTag = op.rp_job_id ? `<span title="RunPod Job ID">${this._esc(op.rp_job_id)}</span>` : "";

        return `
          <div class="cr-console-op ${cls}">
            <div class="cr-console-head">
              <div class="cr-console-title">
                ${isActive ? `<span class="cr-spinner cr-spinner-sm" style="margin-right:0;"></span>` : ""}
                <span>${this._esc(op.pack_name || id)}</span>
                <span class="${badgeCls}"${badgeStyle}>${this._esc(this._phaseLabel(op.phase, op.status))}</span>
              </div>
              <div class="cr-console-meta">
                ${jobTag}
                <span data-ext-elapsed="${this._esc(id)}">${this.formatElapsed(elapsedSec)}</span>
              </div>
            </div>
            ${op.message ? `<div class="cr-console-sub">${this._esc(op.message)}</div>` : ""}
            <pre class="cr-console-pre" data-op-id="${this._esc(id)}">${logText}</pre>
          </div>
        `;
      })
      .join("");

    return `
      <div class="cr-section-card">
        <div class="cr-section-title">
          <span>${anyActive ? "Live Install Console (scoped to this install)" : "Recent Install Console"}</span>
          <span class="cr-hint" style="font-weight:400;">Isolated stream · survives refresh</span>
        </div>
        ${workersHtml}
        <div class="cr-console-stack">${blocks}</div>
      </div>
    `;
  }

  buildRolloutCardHtml() {
    const r = this.activeRollout;
    if (!r) return "";
    const isRolling = r.status === "rolling";
    const isFailed = r.status === "failed";
    const elapsedSec = isRolling
      ? this._rolloutBaseElapsed + (this._rolloutStartLocalMs ? (Date.now() - this._rolloutStartLocalMs) / 1000 : 0)
      : Number(r.elapsed_seconds || this._rolloutBaseElapsed || 0);

    const fromTag = r.from_short ? this._esc(r.from_short) : "unpinned";
    const toTag = this._esc(r.target_short || "latest");
    const extraPills = [];
    if (Number(r.pre_rollout_running || 0) > 0) {
      extraPills.push(`<span class="cr-wpill cr-wpill-warn">Draining old: ${r.pre_rollout_running}</span>`);
    }
    if (Number(r.post_rollout_ready || 0) > 0) {
      extraPills.push(`<span class="cr-wpill cr-wpill-ok">New ready: ${r.post_rollout_ready}</span>`);
    }
    const pillsHtml = this._renderWorkerPills(r.workers, extraPills);
    const borderColor = isRolling
      ? "rgba(96,165,250,0.45)"
      : isFailed
        ? "rgba(239,68,68,0.45)"
        : "rgba(34,197,94,0.4)";

    return `
      <div class="cr-progress-card" style="border-color:${borderColor};">
        <div class="cr-progress-top">
          <div class="cr-progress-title">
            ${isRolling ? `<span class="cr-spinner"></span>` : `<span class="cr-dot ${isFailed ? "cr-dot-err" : "cr-dot-ok"}"></span>`}
            <span>Rolling Update: <code>${fromTag}</code> → <code>${toTag}</code></span>
          </div>
          <span class="cr-elapsed" id="cr-rollout-elapsed">${this.formatElapsed(elapsedSec)} elapsed</span>
        </div>
        <div class="cr-hint" style="color:${isFailed ? "#fca5a5" : "#e2e8f0"};">${this._esc(r.message || (isRolling ? "Updating RunPod workers…" : "Rollout complete."))}</div>
        ${pillsHtml}
      </div>
    `;
  }

  startRolloutPolling(opId = null) {
    this.stopRolloutPolling();
    const targetId = opId || this.activeRollout?.op_id || null;
    this._rolloutBaseElapsed = Number(this.activeRollout?.elapsed_seconds || 0);
    this._rolloutStartLocalMs = Date.now();

    this._rolloutTickTimer = window.setInterval(() => {
      const el = this.backdropEl?.querySelector("#cr-rollout-elapsed");
      if (el && this._isRolloutActive()) {
        const sec = this._rolloutBaseElapsed + (Date.now() - this._rolloutStartLocalMs) / 1000;
        el.textContent = `${this.formatElapsed(sec)} elapsed`;
      }
    }, 1000);

    const pollOnce = async () => {
      try {
        const q = targetId ? `?op_id=${encodeURIComponent(targetId)}` : "";
        const res = await apiJson(`/api/remote/setup/endpoint/rollout-status${q}`);
        const rollout = res.rollout || null;
        if (!rollout) {
          this.stopRolloutPolling();
          return;
        }
        this.activeRollout = rollout;
        this._rolloutBaseElapsed = Number(rollout.elapsed_seconds || 0);
        this._rolloutStartLocalMs = Date.now();
        this.updatePill();

        const slot = this.backdropEl?.querySelector("#cr-rollout-slot");
        if (slot) slot.innerHTML = this.buildRolloutCardHtml();

        if (rollout.status !== "rolling") {
          this.stopRolloutPolling();
          this.status = await apiJson("/api/remote/setup/status");
          this.updatePill();
          if (this.modalOpen && (this.activeStep === "__overview__" || this.activeStep === "__local_exts__")) {
            this.renderModal();
          }
        }
      } catch {
        // Ignore transient poll errors
      }
    };

    this._rolloutPollTimer = window.setInterval(pollOnce, 2000);
    window.setTimeout(pollOnce, 600);
  }

  stopRolloutPolling() {
    if (this._rolloutPollTimer) {
      window.clearInterval(this._rolloutPollTimer);
      this._rolloutPollTimer = null;
    }
    if (this._rolloutTickTimer) {
      window.clearInterval(this._rolloutTickTimer);
      this._rolloutTickTimer = null;
    }
  }

  renderLocalExtensionsStep(body, footer) {
    const data = this.localExtensions || { dirs: [], extensions: [] };
    const exts = data.extensions || [];
    const esc = (s) => this._esc(s);
    const extBusy = this.busy || this._hasActiveLocalExtOps();

    const statusBadge = (st) => {
      if (st === "up_to_date") return `<span class="cr-badge cr-badge-high">Up to date</span>`;
      if (st === "updated") return `<span class="cr-badge cr-badge-medium">Updated locally</span>`;
      if (st === "override") return `<span class="cr-badge cr-badge-low">Local override</span>`;
      return `<span class="cr-badge cr-badge-none">Not installed</span>`;
    };

    const cardsHtml = exts.length
      ? exts
          .map((e) => {
            const checked = this.selectedLocalExts.has(e.dir_name);
            const parts = [];
            if (e.version && e.version !== "dev") parts.push(`v${e.version}`);
            if (e.short_hash) parts.push(`#${e.short_hash}`);
            if (e.has_requirements) parts.push("requirements.txt");
            if (e.has_install_py) parts.push("install.py");
            if (e.has_web) parts.push("web/");
            return `
              <label class="cr-pool-card ${checked ? "selected" : ""}" data-ext="${esc(e.dir_name)}">
                <input type="checkbox" value="${esc(e.dir_name)}" ${checked ? "checked" : ""} ${extBusy ? "disabled" : ""} />
                <div class="cr-pool-main">
                  <div class="cr-pool-top">
                    <span>${esc(e.dir_name)}</span>
                    ${statusBadge(e.status)}
                  </div>
                  <div class="cr-pool-gpus">${esc(parts.join(" · ") || `${e.file_count} files`)}</div>
                </div>
                <div class="cr-pool-price"><small>${Math.max(1, Math.round((e.zip_size || 0) / 1024))} KB</small></div>
              </label>
            `;
          })
          .join("")
      : `<div class="cr-alert cr-alert-info">No local extensions found in <code>${esc((data.dirs || ["./local_extensions"]).join(", "))}</code>.</div>`;

    const rolloutWarnHtml = this._isRolloutActive()
      ? `<div class="cr-alert cr-alert-warn"><strong>Rolling update in progress</strong> (${esc(this.activeRollout?.from_short || "unpinned")} → ${esc(this.activeRollout?.target_short || "latest")}). Previous workers may still be draining — installing now could hit an older worker until the rollout settles.</div>`
      : "";

    const postSetupOkHtml = this.localExtOpenedFromOverview
      ? ""
      : `<div class="cr-alert cr-alert-ok">RunPod setup is complete. Installing local extensions is completely optional.</div>`;

    body.innerHTML = `
      ${postSetupOkHtml}
      ${rolloutWarnHtml}
      <div class="cr-hint">
        Selected extensions are zipped deterministically, uploaded to your RunPod Network Volume via S3, and installed with ComfyUI's standard process (<code>requirements.txt</code>, <code>install.py</code>, hot-restart, and JS sync).
      </div>
      <div class="cr-pool-list" id="cr-local-ext-list">${cardsHtml}</div>
      <div id="cr-local-ext-console-slot">${this.buildLocalExtConsoleHtml()}</div>
    `;
    this.renderErrorBanner(body);
    body.querySelectorAll(".cr-console-pre").forEach((pre) => {
      pre.scrollTop = pre.scrollHeight;
    });

    body.querySelectorAll('#cr-local-ext-list input[type="checkbox"]').forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) this.selectedLocalExts.add(cb.value);
        else this.selectedLocalExts.delete(cb.value);
        cb.closest(".cr-pool-card")?.classList.toggle("selected", cb.checked);
        const installBtn = footer.querySelector("#cr-local-ext-install");
        if (installBtn && !extBusy) {
          installBtn.textContent = `Install Selected (${this.selectedLocalExts.size})`;
          installBtn.disabled = this.selectedLocalExts.size === 0;
        }
      });
    });

    const dismissLabel = this.localExtOpenedFromOverview ? "Back to Status" : "Skip for now";
    footer.innerHTML = `
      <div style="display:flex; gap:8px;">
        <button type="button" class="cr-btn" id="cr-local-ext-refresh" ${extBusy ? "disabled" : ""}>Refresh</button>
        <button type="button" class="cr-btn" id="cr-local-ext-skip">${extBusy ? "Run in Background" : dismissLabel}</button>
      </div>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-local-ext-install" ${extBusy || this.selectedLocalExts.size === 0 ? "disabled" : ""}>
        ${extBusy ? `<span class="cr-spinner cr-spinner-sm"></span>Installing…` : `Install Selected (${this.selectedLocalExts.size})`}
      </button>
    `;

    footer.querySelector("#cr-local-ext-refresh")?.addEventListener("click", async () => {
      this.errorMsg = "";
      this.infoMsg = "";
      await this.refreshLocalExtensions();
      await this.syncLocalExtProgressOnce({ initial: true });
      this.renderModal();
    });
    footer.querySelector("#cr-local-ext-skip")?.addEventListener("click", () => {
      if (this.localExtOpenedFromOverview) {
        this.localExtOpenedFromOverview = false;
        this.errorMsg = "";
        this.infoMsg = "";
        this.activeStep = "__overview__";
        this.renderModal();
      } else {
        this.closeModal();
      }
    });
    footer.querySelector("#cr-local-ext-install")?.addEventListener("click", async () => {
      const names = Array.from(this.selectedLocalExts);
      if (!names.length) return;
      this.busy = true;
      this.busyMessage = `Starting upload & install for ${names.length} local extension(s)…`;
      this.errorMsg = "";
      this.infoMsg = "";
      this.localExtResults = null;
      this.renderModal();
      try {
        const res = await apiJson("/api/remote/local-extensions/install", {
          method: "POST",
          body: JSON.stringify({ names, async: true }),
        });
        this._mergeLocalExtOps(res.ops || [], { reset: true });
        this.busy = false;
        this.busyMessage = "";
        this.updatePill();
        this.renderModal();
        this.startLocalExtPolling();
      } catch (err) {
        this.errorMsg = err.message;
        this.busy = false;
        this.busyMessage = "";
        this.renderModal();
      }
    });
  }

  renderErrorBanner(container) {
    if (this.busy && this.busyMessage && this.activeStep !== "metadata_sync") {
      const busyDiv = document.createElement("div");
      busyDiv.className = "cr-busy-banner";
      busyDiv.innerHTML = `<span class="cr-spinner"></span><span>${this.busyMessage}</span>`;
      container.prepend(busyDiv);
    }
    if (this.infoMsg) {
      const infoDiv = document.createElement("div");
      infoDiv.className = "cr-alert cr-alert-ok";
      infoDiv.textContent = this.infoMsg;
      container.prepend(infoDiv);
    }
    if (!this.errorMsg) return;
    const div = document.createElement("div");
    div.className = "cr-alert cr-alert-err";
    div.textContent = this.errorMsg;
    container.prepend(div);
  }

  buildPoolChecklistHtml(pools, selectedSet, volDc, listId = "cr-pool-list") {
    const compatiblePools = (pools || []).filter((p) => p.available_in_volume_dc);
    const unavailablePools = (pools || []).filter((p) => !p.available_in_volume_dc);

    const badgeCls = (avail) => {
      const a = String(avail || "NONE").toUpperCase();
      if (a === "HIGH") return "cr-badge cr-badge-high";
      if (a === "MEDIUM") return "cr-badge cr-badge-medium";
      if (a === "LOW") return "cr-badge cr-badge-low";
      return "cr-badge cr-badge-none";
    };

    const formatPrice = (p) => {
      if (p.price_per_hr == null) return "<span>—</span>";
      const hr = `$${Number(p.price_per_hr).toFixed(2)}/hr`;
      const sec = p.price_per_sec != null ? `<small>~$${Number(p.price_per_sec).toFixed(5)}/s</small>` : "";
      return `${hr}${sec}`;
    };

    const compatibleCards = compatiblePools.length
      ? compatiblePools
          .map((p) => {
            const checked = selectedSet.has(p.pool);
            const gpuList = (p.compatible_gpus || [])
              .map((g) => `${g.name} (${g.availability})`)
              .join(", ");
            return `
              <label class="cr-pool-card ${checked ? "selected" : ""}" data-pool="${p.pool}">
                <input type="checkbox" value="${p.pool}" ${checked ? "checked" : ""} />
                <div class="cr-pool-main">
                  <div class="cr-pool-top">
                    <span>${p.memory_gb} GB VRAM · ${p.pool}</span>
                    <span class="${badgeCls(p.volume_dc_availability)}">${p.volume_dc_availability}</span>
                  </div>
                  <div class="cr-pool-gpus">${gpuList || p.all_gpus.join(", ")}</div>
                </div>
                <div class="cr-pool-price">${formatPrice(p)}</div>
              </label>
            `;
          })
          .join("")
      : `<div class="cr-alert cr-alert-warn">No Serverless GPU pools reported available in ${volDc || "your volume datacenter"}.</div>`;

    const unavailableHtml = unavailablePools.length
      ? `
        <details class="cr-details">
          <summary>Unavailable in ${volDc || "volume datacenter"} (${unavailablePools.length} pools — requires a volume in another datacenter)</summary>
          <div class="cr-pool-list" style="margin-top:6px;">
            ${unavailablePools
              .map(
                (p) => `
                <div class="cr-pool-card disabled">
                  <div class="cr-pool-main">
                    <div class="cr-pool-top">
                      <span>${p.memory_gb} GB VRAM · ${p.pool}</span>
                      <span class="cr-badge cr-badge-none">Not in ${volDc}</span>
                    </div>
                    <div class="cr-pool-gpus">${(p.all_gpus || []).join(", ")}</div>
                  </div>
                  <div class="cr-pool-price">${formatPrice(p)}</div>
                </div>
              `
              )
              .join("")}
          </div>
        </details>
      `
      : "";

    return {
      listHtml: `<div class="cr-pool-list" id="${listId}">${compatibleCards}</div>`,
      unavailableHtml,
    };
  }

  renderOverview(body, footer) {
    const cfg = this.status?.config || {};
    const epStep = this.findStep("serverless_endpoint");
    const epInfo = epStep?.details?.endpoint || null;
    const currentIdle = epInfo?.idle_timeout ?? 120;
    const currentExec = cfg.job_timeout_seconds ?? epInfo?.execution_timeout ?? 1200;
    const currentPools = epInfo?.gpu_pools || [];
    const gpuPoolsStr = currentPools.length ? currentPools.join(", ") : "—";

    let poolsEditorHtml = "";
    if (cfg.endpoint_id && this.editingOverviewPools && this.endpointOptions) {
      const volDc = this.endpointOptions.volume_data_center || (cfg.volume_region || "").toUpperCase();
      const { listHtml, unavailableHtml } = this.buildPoolChecklistHtml(
        this.endpointOptions.gpu_pools || [],
        this.overviewSelectedPools,
        volDc,
        "cr-ov-pool-list"
      );
      poolsEditorHtml = `
      <div class="cr-section-card">
        <div class="cr-section-title">
          <span>Serverless GPU Pools (${this.overviewSelectedPools.size} selected)</span>
          <div style="display:flex; gap:6px;">
            <button type="button" class="cr-btn" id="cr-cancel-pools" style="padding:5px 10px; font-size:12px;">Cancel</button>
            <button type="button" class="cr-btn cr-btn-primary" id="cr-save-pools" style="padding:5px 12px; font-size:12px;">Save GPU Pools</button>
          </div>
        </div>
        ${listHtml}
        <div class="cr-hint">Select multiple pools in <strong>${volDc || "your region"}</strong> so RunPod can automatically spill over when one GPU type is busy.</div>
        ${unavailableHtml}
      </div>
      `;
    }

    const timersCardHtml = cfg.endpoint_id
      ? `
      <div class="cr-section-card">
        <div class="cr-section-title">
          <span>Serverless Timers</span>
          <button type="button" class="cr-btn cr-btn-primary" id="cr-save-timers" style="padding:5px 12px; font-size:12px;">
            Save Timers
          </button>
        </div>
        <div class="cr-row">
          <div class="cr-field">
            <label for="cr-ov-idle">Idle GPU Timer (seconds)</label>
            <input id="cr-ov-idle" type="number" min="1" max="3600" value="${currentIdle}" />
            <div class="cr-preset-row">
              <button type="button" class="cr-preset-btn" data-target="cr-ov-idle" data-val="30">30s</button>
              <button type="button" class="cr-preset-btn" data-target="cr-ov-idle" data-val="120">2m</button>
              <button type="button" class="cr-preset-btn" data-target="cr-ov-idle" data-val="300">5m</button>
              <button type="button" class="cr-preset-btn" data-target="cr-ov-idle" data-val="600">10m</button>
            </div>
            <div class="cr-hint">Time an idle GPU stays warm before sleeping to $0.</div>
          </div>
          <div class="cr-field">
            <label for="cr-ov-exec">Request Timeout (seconds)</label>
            <input id="cr-ov-exec" type="number" min="60" max="7200" value="${currentExec}" />
            <div class="cr-preset-row">
              <button type="button" class="cr-preset-btn" data-target="cr-ov-exec" data-val="600">10m</button>
              <button type="button" class="cr-preset-btn" data-target="cr-ov-exec" data-val="1200">20m</button>
              <button type="button" class="cr-preset-btn" data-target="cr-ov-exec" data-val="1800">30m</button>
              <button type="button" class="cr-preset-btn" data-target="cr-ov-exec" data-val="3600">60m</button>
            </div>
            <div class="cr-hint">Max active workflow runtime (excludes cold-start wait).</div>
          </div>
        </div>
      </div>
      `
      : "";

    const imgUpd = this.status?.image_update || null;
    let imgRowText = "—";
    let imgActionHtml = "";
    if (imgUpd?.status === "up_to_date") {
      imgRowText = `Up to date (${imgUpd.latest_short})`;
      imgActionHtml = `<button type="button" class="cr-preset-btn" id="cr-check-img">Check</button>`;
    } else if (imgUpd?.status === "update_available") {
      imgRowText = `Update available (${imgUpd.deployed_short} → ${imgUpd.latest_short})`;
      imgActionHtml = `<button type="button" class="cr-preset-btn" id="cr-open-img-upd" style="color:#fde68a; border-color:rgba(245,158,11,0.5);">Update</button>`;
    } else if (imgUpd?.status === "unpinned") {
      imgRowText = `Unpinned (:${imgUpd.tag || "latest"} · latest ${imgUpd.latest_short})`;
      imgActionHtml = `<button type="button" class="cr-preset-btn" id="cr-open-img-upd">Pin & Roll</button>`;
    } else if (imgUpd?.current_image) {
      imgRowText = imgUpd.current_image;
    }

    const localExts = this.localExtensions?.extensions || [];
    const localPending = Number(this.localExtensions?.pending_count || 0);
    const localActiveCount = Number(this.localExtensions?.active_op_ids?.length || 0);
    const localExtCardHtml = localExts.length
      ? `
      <div class="cr-section-card">
        <div class="cr-section-title">
          <span>Local Extensions (${localExts.length} found${localActiveCount > 0 ? ` · ${localActiveCount} installing` : localPending > 0 ? ` · ${localPending} pending` : ""})</span>
          <button type="button" class="cr-btn ${localPending > 0 || localActiveCount > 0 ? "cr-btn-primary" : ""}" id="cr-open-local-exts" style="padding:5px 12px; font-size:12px;">
            ${localActiveCount > 0 ? "View Live Log" : localPending > 0 ? "Review & Sync" : "Manage"}
          </button>
        </div>
        <div class="cr-hint">Deterministic zip hashes compared against your RunPod Network Volume.</div>
      </div>
      `
      : "";

    body.innerHTML = `
      <div class="cr-alert cr-alert-ok">ComfyUI Remote is connected and ready to run workflows on RunPod Serverless.</div>
      <div id="cr-rollout-slot">${this.buildRolloutCardHtml()}</div>
      <div class="cr-kv">
        <div class="cr-kv-k">API Key</div><div class="cr-kv-v">${cfg.api_key_masked || "Configured"}</div>
        <div class="cr-kv-k">Network Volume</div><div class="cr-kv-v">${cfg.volume_name || cfg.volume_id || "Local"} (${cfg.volume_region || "local"})</div>
        <div class="cr-kv-k">S3 Endpoint</div><div class="cr-kv-v">${cfg.local_volume_mode ? "Local volume mode" : cfg.s3_endpoint_url || "—"}</div>
        <div class="cr-kv-k">Serverless Endpoint</div><div class="cr-kv-v">${epInfo?.name ? `${epInfo.name} (${cfg.endpoint_id})` : cfg.endpoint_id || "—"}</div>
        <div class="cr-kv-k">Worker Image</div>
        <div class="cr-kv-v" style="display:flex; align-items:center; justify-content:space-between; gap:8px;">
          <span>${imgRowText}</span>
          ${imgActionHtml}
        </div>
        <div class="cr-kv-k">GPU Pool(s)</div>
        <div class="cr-kv-v" style="display:flex; align-items:center; justify-content:space-between; gap:8px;">
          <span>${gpuPoolsStr}</span>
          ${cfg.endpoint_id && !this.editingOverviewPools ? `<button type="button" class="cr-preset-btn" id="cr-edit-pools">Edit GPUs</button>` : ""}
        </div>
        <div class="cr-kv-k">Config File</div><div class="cr-kv-v">${cfg.env_file || ".env"}</div>
      </div>
      ${localExtCardHtml}
      ${poolsEditorHtml}
      ${timersCardHtml}
    `;
    this.renderErrorBanner(body);

    body.querySelector("#cr-open-img-upd")?.addEventListener("click", () => {
      this.errorMsg = "";
      this.infoMsg = "";
      this.activeStep = "__image_update__";
      this.renderModal();
    });
    body.querySelector("#cr-check-img")?.addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      e.currentTarget.textContent = "Checking…";
      try {
        this.status = await apiJson("/api/remote/setup/status?check_image=1");
        this.updatePill();
        if (this.status.image_update?.status === "update_available") {
          this.activeStep = "__image_update__";
        } else {
          this.infoMsg = "Worker image matches the latest GHCR digest.";
        }
      } catch (err) {
        this.errorMsg = err.message;
      }
      this.renderModal();
    });

    body.querySelector("#cr-open-local-exts")?.addEventListener("click", async () => {
      this.errorMsg = "";
      this.infoMsg = "";
      this.localExtResults = null;
      this.localExtOpenedFromOverview = true;
      await this.refreshLocalExtensions();
      await this.syncLocalExtProgressOnce({ initial: true });
      this.activeStep = "__local_exts__";
      this.renderModal();
      if (this._hasActiveLocalExtOps()) {
        this.startLocalExtPolling();
      }
    });

    body.querySelector("#cr-edit-pools")?.addEventListener("click", async () => {
      this.errorMsg = "";
      this.infoMsg = "";
      this.overviewSelectedPools = new Set(currentPools);
      if (!this.endpointOptions) {
        this.loadingOptions = true;
        this.loadingMessage = "Loading live Serverless GPU pools from RunPod…";
        this.renderModal();
        try {
          this.endpointOptions = await apiJson("/api/remote/setup/options/endpoints");
        } catch (err) {
          this.errorMsg = err.message;
        } finally {
          this.loadingOptions = false;
          this.loadingMessage = "";
        }
      }
      this.editingOverviewPools = Boolean(this.endpointOptions);
      this.renderModal();
    });

    body.querySelector("#cr-cancel-pools")?.addEventListener("click", () => {
      this.editingOverviewPools = false;
      this.renderModal();
    });

    body.querySelectorAll('#cr-ov-pool-list input[type="checkbox"]').forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) {
          this.overviewSelectedPools.add(cb.value);
        } else {
          this.overviewSelectedPools.delete(cb.value);
        }
        const card = cb.closest(".cr-pool-card");
        if (card) card.classList.toggle("selected", cb.checked);
        const titleSpan = body.querySelector("#cr-ov-pool-list")?.closest(".cr-section-card")?.querySelector(".cr-section-title span");
        if (titleSpan) titleSpan.textContent = `Serverless GPU Pools (${this.overviewSelectedPools.size} selected)`;
      });
    });

    body.querySelector("#cr-save-pools")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const pools = Array.from(this.overviewSelectedPools);
      if (pools.length === 0) {
        this.errorMsg = "Select at least one GPU pool.";
        this.renderModal();
        return;
      }
      btn.disabled = true;
      btn.innerHTML = `<span class="cr-spinner cr-spinner-sm"></span>Saving…`;
      this.errorMsg = "";
      this.infoMsg = "";
      try {
        const updated = await apiJson("/api/remote/setup/endpoint/settings", {
          method: "PATCH",
          body: JSON.stringify({ gpu_pools: pools }),
        });
        this.status = updated;
        this.editingOverviewPools = false;
        this.updatePill();
        this.infoMsg = `GPU pools updated live: ${pools.join(", ")}.`;
        this.renderModal();
      } catch (err) {
        this.errorMsg = err.message;
        this.renderModal();
      }
    });

    body.querySelectorAll(".cr-preset-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const targetId = btn.getAttribute("data-target");
        const val = btn.getAttribute("data-val");
        const inp = targetId ? body.querySelector(`#${targetId}`) : null;
        if (inp && val) inp.value = val;
      });
    });

    body.querySelector("#cr-save-timers")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const idleVal = Number(body.querySelector("#cr-ov-idle")?.value);
      const execVal = Number(body.querySelector("#cr-ov-exec")?.value);
      btn.disabled = true;
      btn.innerHTML = `<span class="cr-spinner cr-spinner-sm"></span>Saving…`;
      this.errorMsg = "";
      this.infoMsg = "";
      try {
        const updated = await apiJson("/api/remote/setup/endpoint/settings", {
          method: "PATCH",
          body: JSON.stringify({
            idle_timeout: idleVal,
            execution_timeout: execVal,
          }),
        });
        this.status = updated;
        this.updatePill();
        this.infoMsg = `Timers saved live: Idle GPU ${idleVal}s · Request Timeout ${execVal}s.`;
        this.renderModal();
      } catch (err) {
        this.errorMsg = err.message;
        this.renderModal();
      }
    });

    footer.innerHTML = `
      <div style="display:flex; gap:8px;">
        <button type="button" class="cr-btn" id="cr-btn-sync">Sync Volume (0 GPU)</button>
        <button type="button" class="cr-btn" id="cr-btn-recheck">Re-check All</button>
      </div>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-btn-done">Close</button>
    `;
    footer.querySelector("#cr-btn-done").addEventListener("click", () => this.closeModal());
    footer.querySelector("#cr-btn-recheck").addEventListener("click", async (e) => {
      e.target.disabled = true;
      e.target.innerHTML = `<span class="cr-spinner cr-spinner-sm"></span>Checking…`;
      try {
        await this.refreshStatus({ autoOpenIfIncomplete: false });
        this.renderModal();
      } catch (err) {
        this.errorMsg = err.message;
        this.renderModal();
      }
    });
    footer.querySelector("#cr-btn-sync").addEventListener("click", async (e) => {
      e.target.disabled = true;
      e.target.innerHTML = `<span class="cr-spinner cr-spinner-sm"></span>Syncing…`;
      try {
        await apiJson("/api/remote/sync", { method: "POST" });
        await this.refreshStatus({ autoOpenIfIncomplete: false });
        this.renderModal();
      } catch (err) {
        this.errorMsg = err.message;
        this.renderModal();
      }
    });
  }

  renderApiKeyStep(body, footer) {
    const step = this.findStep("runpod_api_key");
    const cfg = this.status?.config || {};
    body.innerHTML = `
      <div class="cr-alert ${step?.status === "error" ? "cr-alert-err" : "cr-alert-info"}">
        ${step?.message || "Enter your RunPod API key to connect and discover your volumes and GPUs."}
      </div>
      <div class="cr-field">
        <label for="cr-api-key">RunPod API Key</label>
        <input id="cr-api-key" type="password" placeholder="${cfg.has_api_key ? cfg.api_key_masked + " (enter new key to replace)" : "rpa_..."}" autocomplete="off" />
        <div class="cr-hint">Create a key in <a href="https://www.runpod.io/console/user/settings" target="_blank" rel="noreferrer">RunPod Console → Settings → API Keys</a>. Saved locally with 0600 permissions.</div>
      </div>
    `;
    this.renderErrorBanner(body);
    footer.innerHTML = `
      <span class="cr-hint">Saved to ${cfg.env_file || ".env"}</span>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-save-key" ${this.busy ? "disabled" : ""}>
        ${this.busy ? `<span class="cr-spinner cr-spinner-sm"></span>Verifying…` : "Verify & Continue"}
      </button>
    `;
    footer.querySelector("#cr-save-key").addEventListener("click", async () => {
      const val = body.querySelector("#cr-api-key").value.trim();
      await this.submitStep("/api/remote/setup/step/api_key", { api_key: val }, "Verifying RunPod API key & checking account access…");
    });
  }

  renderVolumeStep(body, footer) {
    const step = this.findStep("network_volume");
    const opts = this.volumeOptions || { datacenters: [], existing_volumes: [], suggested_name: "comfyui-models", default_size_gb: 50 };
    const dcs = opts.datacenters || [];
    const vols = opts.existing_volumes || [];

    const tabsHtml = `
      <div class="cr-tabs">
        <button type="button" class="cr-tab ${this.volumeTab === "create" ? "active" : ""}" data-tab="create">Create New Network Volume</button>
        <button type="button" class="cr-tab ${this.volumeTab === "select" ? "active" : ""}" data-tab="select">Select Existing (${vols.length})</button>
      </div>
    `;

    let formHtml = "";
    if (this.volumeTab === "select") {
      const suggestedId = step?.details?.suggested_volume?.id || this.status?.config?.volume_id || "";
      const volOpts = vols.length
        ? vols
            .map(
              (v) =>
                `<option value="${v.id}" ${v.id === suggestedId ? "selected" : ""}>${v.name} — ${v.size} GB (${v.data_center}, ${v.type}) [${v.id}]</option>`
            )
            .join("")
        : `<option value="">No existing network volumes found</option>`;
      formHtml = `
        <div class="cr-field">
          <label for="cr-vol-select">Existing Network Volume</label>
          <select id="cr-vol-select">${volOpts}</select>
        </div>
      `;
    } else {
      const defaultDc = (opts.default_data_center || "EU-RO-1").toUpperCase();
      const dcOpts = dcs.length
        ? dcs
            .map((dc) => {
              const stdPrice = dc.network_volume_price?.standard_per_gb_month;
              const priceStr = stdPrice != null ? ` · $${stdPrice}/GB/mo` : "";
              const gpuStr = dc.available_gpu_count ? ` · ${dc.available_gpu_count} GPUs` : "";
              const regionStr = dc.region ? ` (${dc.region})` : "";
              const isDefault = String(dc.id || "").toUpperCase() === defaultDc;
              const defTag = isDefault ? " · Default" : "";
              return `<option value="${dc.id}" ${isDefault ? "selected" : ""}>${dc.id}${regionStr}${priceStr}${gpuStr}${defTag}</option>`;
            })
            .join("")
        : `<option value="">No datacenters returned by RunPod API</option>`;

      formHtml = `
        <div class="cr-row">
          <div class="cr-field">
            <label for="cr-vol-name">Volume Name</label>
            <input id="cr-vol-name" type="text" value="${step?.details?.requested_name || opts.suggested_name || "comfyui-models"}" />
          </div>
          <div class="cr-field">
            <label for="cr-vol-size">Size (GB)</label>
            <input id="cr-vol-size" type="number" min="${opts.min_size_gb || 10}" max="${opts.max_size_gb || 4000}" value="${opts.default_size_gb || 50}" />
          </div>
        </div>
        <div class="cr-row">
          <div class="cr-field">
            <label for="cr-vol-dc">Datacenter (live from RunPod API)</label>
            <select id="cr-vol-dc">${dcOpts}</select>
          </div>
          <div class="cr-field">
            <label for="cr-vol-type">Storage Tier</label>
            <select id="cr-vol-type"></select>
          </div>
        </div>
      `;
    }

    body.innerHTML = `
      <div class="cr-alert cr-alert-warn">${step?.message || "Configure your persistent RunPod Network Volume."}</div>
      ${tabsHtml}
      ${formHtml}
    `;
    this.renderErrorBanner(body);

    body.querySelectorAll(".cr-tab").forEach((t) => {
      t.addEventListener("click", () => {
        this.volumeTab = t.getAttribute("data-tab");
        this.renderModal();
      });
    });

    // Dynamically populate storage tiers based on the selected datacenter's API-reported types
    const dcSel = body.querySelector("#cr-vol-dc");
    const typeSel = body.querySelector("#cr-vol-type");
    const syncTierOptions = () => {
      if (!dcSel || !typeSel) return;
      const chosen = dcs.find((d) => d.id === dcSel.value);
      const tiers = chosen?.network_volume_types?.length ? chosen.network_volume_types : ["STANDARD"];
      typeSel.innerHTML = tiers.map((t) => `<option value="${t}">${t}</option>`).join("");
    };
    if (dcSel && typeSel) {
      syncTierOptions();
      dcSel.addEventListener("change", syncTierOptions);
    }

    footer.innerHTML = `
      <span class="cr-hint">Options populated live from RunPod Catalog API</span>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-save-vol" ${this.busy ? "disabled" : ""}>
        ${this.busy ? `<span class="cr-spinner cr-spinner-sm"></span>Working…` : this.volumeTab === "create" ? "Create Volume & Continue" : "Attach Volume & Continue"}
      </button>
    `;
    footer.querySelector("#cr-save-vol").addEventListener("click", async () => {
      if (this.volumeTab === "create") {
        await this.submitStep(
          "/api/remote/setup/step/volume",
          {
            action: "create",
            name: body.querySelector("#cr-vol-name").value.trim(),
            size: Number(body.querySelector("#cr-vol-size").value),
            data_center: body.querySelector("#cr-vol-dc").value,
            type: body.querySelector("#cr-vol-type").value,
          },
          "Provisioning persistent Network Volume on RunPod…"
        );
      } else {
        await this.submitStep(
          "/api/remote/setup/step/volume",
          {
            action: "select",
            volume_id: body.querySelector("#cr-vol-select").value,
          },
          "Attaching selected Network Volume…"
        );
      }
    });
  }

  renderS3Step(body, footer) {
    const step = this.findStep("s3_credentials");
    const cfg = this.status?.config || {};
    body.innerHTML = `
      <div class="cr-alert ${step?.status === "error" ? "cr-alert-err" : "cr-alert-info"}">
        ${step?.message || "Enter your RunPod S3 API credentials to access your Network Volume without waking a GPU."}
      </div>
      <div class="cr-field">
        <label for="cr-s3-access">RunPod S3 Access Key</label>
        <input id="cr-s3-access" type="text" placeholder="${cfg.has_s3_keys ? cfg.s3_access_key_masked : "user_..."}" autocomplete="off" />
      </div>
      <div class="cr-field">
        <label for="cr-s3-secret">RunPod S3 Secret Key</label>
        <input id="cr-s3-secret" type="password" placeholder="rps_..." autocomplete="off" />
        <div class="cr-hint">RunPod requires generating S3 keys in the Console: <a href="https://www.runpod.io/console/user/settings" target="_blank" rel="noreferrer">Settings → S3 API Keys</a>. Target endpoint: <code>${cfg.s3_endpoint_url}/${cfg.volume_id}</code></div>
      </div>
    `;
    this.renderErrorBanner(body);
    footer.innerHTML = `
      <span class="cr-hint">Verified live via S3 list_objects_v2</span>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-save-s3" ${this.busy ? "disabled" : ""}>
        ${this.busy ? `<span class="cr-spinner cr-spinner-sm"></span>Testing S3…` : "Verify S3 & Continue"}
      </button>
    `;
    footer.querySelector("#cr-save-s3").addEventListener("click", async () => {
      await this.submitStep(
        "/api/remote/setup/step/s3_keys",
        {
          access_key: body.querySelector("#cr-s3-access").value.trim(),
          secret_key: body.querySelector("#cr-s3-secret").value.trim(),
        },
        "Testing RunPod S3 credentials against your Network Volume…"
      );
    });
  }

  renderEndpointStep(body, footer) {
    const step = this.findStep("serverless_endpoint");
    const opts = this.endpointOptions || { gpu_pools: [], existing_endpoints: [], defaults: {} };
    const eps = opts.existing_endpoints || [];
    const pools = opts.gpu_pools || [];
    const defs = opts.defaults || {};
    const volDc = opts.volume_data_center || "";

    const tabsHtml = `
      <div class="cr-tabs">
        <button type="button" class="cr-tab ${this.endpointTab === "create" ? "active" : ""}" data-tab="create">Create New Endpoint</button>
        <button type="button" class="cr-tab ${this.endpointTab === "select" ? "active" : ""}" data-tab="select">Select Existing (${eps.length})</button>
      </div>
    `;

    let formHtml = "";
    if (this.endpointTab === "select") {
      const currentEp = this.status?.config?.endpoint_id || "";
      const epOpts = eps.length
        ? eps
            .map(
              (ep) =>
                `<option value="${ep.id}" ${ep.id === currentEp ? "selected" : ""}>${ep.name} [${ep.id}]${ep.network_volume_id ? ` (vol: ${ep.network_volume_id})` : ""}</option>`
            )
            .join("")
        : `<option value="">No existing Serverless endpoints found</option>`;
      formHtml = `
        <div class="cr-field">
          <label for="cr-ep-select">Existing Serverless Endpoint</label>
          <select id="cr-ep-select">${epOpts}</select>
        </div>
        <div class="cr-field">
          <label for="cr-ep-manual">Or enter Endpoint ID manually</label>
          <input id="cr-ep-manual" type="text" placeholder="Optional manual endpoint ID" value="${currentEp}" />
        </div>
      `;
    } else {
      const { listHtml, unavailableHtml } = this.buildPoolChecklistHtml(
        pools,
        this.selectedPools,
        volDc,
        "cr-pool-list"
      );

      formHtml = `
        <div class="cr-row">
          <div class="cr-field">
            <label for="cr-ep-name">Endpoint Name</label>
            <input id="cr-ep-name" type="text" value="${defs.name || "comfyui-remote-worker"}" />
          </div>
          <div class="cr-field">
            <label for="cr-ep-image">Worker Docker Image</label>
            <input id="cr-ep-image" type="text" placeholder="ghcr.io/baig97/comfyui-remote-worker:latest" value="${opts.default_worker_image || "ghcr.io/baig97/comfyui-remote-worker:latest"}" />
          </div>
        </div>
        <div class="cr-field">
          <label id="cr-pool-label">Compatible Serverless GPU Pools in ${volDc || "RunPod"} (${this.selectedPools.size} selected — pick multiple for failover)</label>
          ${listHtml}
          <div class="cr-hint">Your Network Volume (${opts.volume_id || "—"}) is in <strong>${volDc || "—"}</strong>. Selecting multiple 24–32 GB pools prevents throttling when one GPU type is busy. You are billed per active second at the hourly rate shown.</div>
          ${unavailableHtml}
        </div>
        <div class="cr-row">
          <div class="cr-field">
            <label for="cr-ep-maxw">Max Workers (Min = 0 for $0 idle)</label>
            <input id="cr-ep-maxw" type="number" min="1" max="20" value="${defs.max_workers || 1}" />
          </div>
          <div class="cr-field">
            <label for="cr-ep-idle">Idle GPU Timer (seconds)</label>
            <input id="cr-ep-idle" type="number" min="1" max="3600" value="${defs.idle_timeout || 120}" />
          </div>
        </div>
        <div class="cr-field">
          <label for="cr-ep-exec">Request Timeout (seconds)</label>
          <input id="cr-ep-exec" type="number" min="60" max="7200" value="${defs.execution_timeout || 1200}" />
          <div class="cr-hint">Max active workflow runtime (20m default for heavy 3D/video workflows; cold-start wait is tracked separately).</div>
        </div>
      `;
    }

    body.innerHTML = `
      <div class="cr-alert ${step?.status === "error" ? "cr-alert-err" : "cr-alert-info"}">
        ${step?.message || "Select or create your RunPod Serverless GPU endpoint."}
      </div>
      ${tabsHtml}
      ${formHtml}
    `;
    this.renderErrorBanner(body);

    body.querySelectorAll(".cr-tab").forEach((t) => {
      t.addEventListener("click", () => {
        this.endpointTab = t.getAttribute("data-tab");
        this.renderModal();
      });
    });

    body.querySelectorAll('#cr-pool-list input[type="checkbox"]').forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) {
          this.selectedPools.add(cb.value);
        } else {
          this.selectedPools.delete(cb.value);
        }
        const card = cb.closest(".cr-pool-card");
        if (card) card.classList.toggle("selected", cb.checked);
        const lbl = body.querySelector("#cr-pool-label");
        if (lbl) {
          lbl.textContent = `Compatible Serverless GPU Pools in ${volDc || "RunPod"} (${this.selectedPools.size} selected — pick multiple for failover)`;
        }
      });
    });

    footer.innerHTML = `
      <span class="cr-hint">Mounts volume ${opts.volume_id || "—"} (${volDc || "—"})</span>
      <button type="button" class="cr-btn cr-btn-primary" id="cr-save-ep" ${this.busy ? "disabled" : ""}>
        ${this.busy ? `<span class="cr-spinner cr-spinner-sm"></span>Provisioning…` : this.endpointTab === "create" ? "Create Endpoint & Continue" : "Save Endpoint & Continue"}
      </button>
    `;
    footer.querySelector("#cr-save-ep").addEventListener("click", async () => {
      if (this.endpointTab === "create") {
        await this.submitStep(
          "/api/remote/setup/step/endpoint",
          {
            action: "create",
            name: body.querySelector("#cr-ep-name").value.trim(),
            image: body.querySelector("#cr-ep-image").value.trim(),
            gpu_pools: Array.from(this.selectedPools),
            min_workers: 0,
            max_workers: Number(body.querySelector("#cr-ep-maxw").value),
            idle_timeout: Number(body.querySelector("#cr-ep-idle").value),
            execution_timeout: Number(body.querySelector("#cr-ep-exec").value),
          },
          "Provisioning RunPod Serverless GPU endpoint (with FlashBoot enabled)…"
        );
      } else {
        const manual = body.querySelector("#cr-ep-manual").value.trim();
        const selected = body.querySelector("#cr-ep-select").value;
        await this.submitStep(
          "/api/remote/setup/step/endpoint",
          {
            action: "select",
            endpoint_id: manual || selected,
          },
          "Verifying & attaching Serverless endpoint…"
        );
      }
    });
  }

  buildProgressHtml() {
    const p = this.introspectProgress || {};
    const pct = Math.max(5, Math.min(100, Number(p.percent || 10)));
    const elapsedSec = this._introspectStartMs
      ? (Date.now() - this._introspectStartMs) / 1000
      : Number(p.elapsed_seconds || 0);
    const workers = p.workers || null;
    let pillsHtml = "";
    if (workers) {
      const pills = [];
      if (workers.initializing > 0) pills.push(`<span class="cr-wpill cr-wpill-active">Pulling Image / Initializing: ${workers.initializing}</span>`);
      if (workers.running > 0) pills.push(`<span class="cr-wpill cr-wpill-ok">Running: ${workers.running}</span>`);
      if (workers.idle > 0) pills.push(`<span class="cr-wpill cr-wpill-ok">Ready / Idle: ${workers.idle}</span>`);
      if (workers.throttled > 0) pills.push(`<span class="cr-wpill cr-wpill-warn">Waiting for GPU (Throttled): ${workers.throttled}</span>`);
      if (workers.unhealthy > 0) pills.push(`<span class="cr-wpill cr-wpill-err">Unhealthy: ${workers.unhealthy}</span>`);
      if (p.job_status) pills.push(`<span class="cr-wpill">Job: ${p.job_status}</span>`);
      if (pills.length) {
        pillsHtml = `<div class="cr-worker-pills">${pills.join("")}</div>`;
      }
    } else if (p.job_status) {
      pillsHtml = `<div class="cr-worker-pills"><span class="cr-wpill">Job: ${p.job_status}</span></div>`;
    }

    const warnHtml = p.warning
      ? `<div class="cr-alert cr-alert-warn" style="margin-top:2px;">${p.warning}</div>`
      : "";

    return `
      <div class="cr-progress-card" id="cr-introspect-progress-card">
        <div class="cr-progress-top">
          <div class="cr-progress-title">
            <span class="cr-spinner"></span>
            <span id="cr-prog-msg">${p.message || this.busyMessage || "Bootstrapping RunPod worker…"}</span>
          </div>
          <span class="cr-elapsed" id="cr-prog-elapsed">${this.formatElapsed(elapsedSec)} elapsed</span>
        </div>
        <div class="cr-progress-track">
          <div class="cr-progress-fill" id="cr-prog-fill" style="width:${pct}%"></div>
        </div>
        ${p.detail ? `<div class="cr-hint" id="cr-prog-detail">${p.detail}</div>` : ""}
        ${pillsHtml}
        ${warnHtml}
      </div>
    `;
  }

  startIntrospectPolling(action) {
    this.stopIntrospectPolling();
    this._introspectStartMs = Date.now();
    this.introspectProgress = {
      active: true,
      action,
      phase: action === "introspect" ? "submitting" : "syncing",
      percent: action === "introspect" ? 10 : 35,
      message:
        action === "introspect"
          ? "Submitting introspection job to RunPod Serverless…"
          : "Syncing node metadata & models from Network Volume via S3…",
      detail:
        action === "introspect"
          ? "Polling RunPod worker status every 2 seconds…"
          : "Zero GPU cost — reading directly from your volume.",
      warning: null,
      job_status: action === "introspect" ? "SUBMITTING" : null,
      workers: null,
    };

    // Smooth 1-second local elapsed timer
    this._introspectTickTimer = window.setInterval(() => {
      const el = this.backdropEl?.querySelector("#cr-prog-elapsed");
      if (el && this._introspectStartMs) {
        el.textContent = `${this.formatElapsed((Date.now() - this._introspectStartMs) / 1000)} elapsed`;
      }
    }, 1000);

    // Live RunPod worker/job poll every 2 seconds
    if (action === "introspect") {
      const pollOnce = async () => {
        if (!this.busy || this.activeStep !== "metadata_sync") return;
        try {
          const data = await apiJson("/api/remote/setup/step/introspect/progress");
          if (this.busy && this.activeStep === "metadata_sync") {
            this.introspectProgress = data;
            const slot = this.backdropEl?.querySelector("#cr-introspect-progress-slot");
            if (slot) {
              slot.innerHTML = this.buildProgressHtml();
            }
          }
        } catch {
          // Ignore transient poll glitches while main POST is in flight
        }
      };
      this._introspectPollTimer = window.setInterval(pollOnce, 2000);
      window.setTimeout(pollOnce, 800);
    }
  }

  stopIntrospectPolling() {
    if (this._introspectPollTimer) {
      window.clearInterval(this._introspectPollTimer);
      this._introspectPollTimer = null;
    }
    if (this._introspectTickTimer) {
      window.clearInterval(this._introspectTickTimer);
      this._introspectTickTimer = null;
    }
    this._introspectStartMs = 0;
  }

  renderMetadataStep(body, footer) {
    const step = this.findStep("metadata_sync");
    const volumeHasMeta = Boolean(step?.details?.volume_has_meta);
    const showProgress = this.busy && this.activeStep === "metadata_sync";
    const errInfo = !this.busy ? this.introspectError : null;
    const errKind = errInfo?.error_kind || null;
    const isStillRunning = errKind === "still_running";
    const isQueuedTimeout = errKind === "queued_timeout";

    let recoveryHtml = "";
    if (errInfo) {
      const esc = (s) =>
        String(s ?? "")
          .replaceAll("&", "&amp;")
          .replaceAll("<", "&lt;")
          .replaceAll(">", "&gt;");
      const det = errInfo.error_details || {};
      const techLines = [];
      if (det.job_id) techLines.push(`Job ID: ${det.job_id}`);
      if (det.status) techLines.push(`Status: ${det.status}`);
      if (det.worker_id) techLines.push(`Worker: ${det.worker_id}`);
      if (det.delay_seconds != null) techLines.push(`Cold-start wait: ${det.delay_seconds}s`);
      const techHtml = techLines.length
        ? `<details class="cr-details" style="margin-top:6px;"><summary>Technical details</summary><div class="cr-hint" style="margin-top:4px; font-family:monospace;">${esc(techLines.join(" · "))}</div></details>`
        : "";

      if (isStillRunning) {
        recoveryHtml = `
          <div class="cr-alert cr-alert-warn">
            <strong>Your worker started and is likely finishing up</strong>
            <div style="margin-top:4px;">${esc(errInfo.message)}</div>
            <div style="margin-top:6px; font-size:12px;">Do <strong>not</strong> purge the queue yet. If Sync says nothing is on the volume yet, wait another 15s and click Sync again.</div>
            ${techHtml}
          </div>
        `;
      } else if (isQueuedTimeout) {
        recoveryHtml = `
          <div class="cr-alert cr-alert-warn">
            <strong>Still waiting for a GPU or image pull</strong>
            <div style="margin-top:4px;">${esc(errInfo.message)}</div>
            <ul class="cr-drift-list" style="margin-top:6px;">
              <li><strong>Retry Introspection</strong> if the image was nearly done pulling.</li>
              <li><strong>Sync from Volume (0 GPU)</strong> if a previous run already finished writing metadata.</li>
              <li><strong>Purge Queue</strong> if jobs look stuck waiting on RunPod.</li>
            </ul>
            ${techHtml}
          </div>
        `;
      } else {
        recoveryHtml = `
          <div class="cr-alert cr-alert-err">
            <strong>Introspection didn't complete</strong>
            <div style="margin-top:4px;">${esc(errInfo.message)}</div>
            <div style="margin-top:6px; font-size:12px;">Try clicking <strong>Purge Queue</strong> and retrying, or check your endpoint logs in the RunPod Console.</div>
            ${techHtml}
          </div>
        `;
      }
    }

    body.innerHTML = `
      <div class="cr-alert cr-alert-info">
        ${step?.message || "Sync node definitions and custom node UI extensions from your RunPod worker."}
      </div>
      <div id="cr-introspect-progress-slot">${showProgress ? this.buildProgressHtml() : ""}</div>
      ${recoveryHtml}
      <div class="cr-eta-box">
        <strong>What to expect (typical bootstrap timing):</strong>
        <ul>
          <li><strong>First-ever cold start (uncached image):</strong> ~2–6 min while RunPod pulls & unpacks the worker image onto a GPU host (we wait up to <strong>10 min</strong>), then ~10–25s to snapshot <code>/object_info</code>.</li>
          <li><strong>Subsequent cold starts (cached / FlashBoot):</strong> ~10–30 sec.</li>
          <li><strong>Future local startups:</strong> ~1–2 sec via S3 at <strong>$0 GPU cost</strong>.</li>
        </ul>
      </div>
    `;
    // Only render the generic error banner when we aren't showing the structured recovery card
    if (!errInfo) {
      this.renderErrorBanner(body);
    } else if (this.infoMsg) {
      const infoDiv = document.createElement("div");
      infoDiv.className = "cr-alert cr-alert-ok";
      infoDiv.textContent = this.infoMsg;
      body.prepend(infoDiv);
    }

    const showPurge = Boolean(this.errorMsg || errInfo) && !this.busy && !isStillRunning;
    const purgeBtnHtml = showPurge
      ? `<button type="button" class="cr-btn" id="cr-meta-purge" title="Clear stuck queued jobs on RunPod">Purge Queue</button>`
      : "";

    const syncPrimary = isStillRunning || volumeHasMeta;
    const syncCls = syncPrimary ? "cr-btn cr-btn-primary" : "cr-btn";
    const introCls = syncPrimary ? "cr-btn" : "cr-btn cr-btn-primary";
    const introLabel = this.busy
      ? `<span class="cr-spinner cr-spinner-sm"></span>Syncing…`
      : errInfo
        ? "Retry Introspection (GPU)"
        : volumeHasMeta
          ? "Re-run Introspection (GPU)"
          : "Run Initial Introspection (GPU)";

    footer.innerHTML = `
      <div style="display:flex; gap:8px;">
        <button type="button" class="${syncCls}" id="cr-meta-sync" ${this.busy ? "disabled" : ""}>
          Sync from Volume (0 GPU)
        </button>
        ${purgeBtnHtml}
      </div>
      <button type="button" class="${introCls}" id="cr-meta-intro" ${this.busy ? "disabled" : ""}>
        ${introLabel}
      </button>
    `;
    footer.querySelector("#cr-meta-sync").addEventListener("click", async () => {
      this.introspectError = null;
      this.startIntrospectPolling("sync");
      await this.submitStep("/api/remote/setup/step/introspect", { action: "sync" }, "Syncing from Network Volume via S3…");
    });
    footer.querySelector("#cr-meta-intro").addEventListener("click", async () => {
      this.introspectError = null;
      this.startIntrospectPolling("introspect");
      await this.submitStep("/api/remote/setup/step/introspect", { action: "introspect" }, "Running initial RunPod introspection…");
    });
    footer.querySelector("#cr-meta-purge")?.addEventListener("click", async (e) => {
      e.target.disabled = true;
      e.target.innerHTML = `<span class="cr-spinner cr-spinner-sm"></span>Purging…`;
      try {
        await apiJson("/api/remote/setup/step/introspect/purge", { method: "POST" });
        this.errorMsg = "";
        this.introspectError = null;
        this.infoMsg = "RunPod queue purged. You can retry introspection whenever ready.";
        this.renderModal();
      } catch (err) {
        this.errorMsg = err.message;
        this.renderModal();
      }
    });
  }

  async submitStep(url, payload, busyMessage = "Working…") {
    this.busy = true;
    this.busyMessage = busyMessage;
    this.errorMsg = "";
    this.infoMsg = "";
    this.renderModal();
    try {
      const updated = await apiJson(url, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      this.stopIntrospectPolling();
      this.introspectProgress = null;
      this.introspectError = null;
      this.status = updated;
      this.updatePill();
      if (this.status.ready) {
        const le = await this.refreshLocalExtensions();
        if (
          this.activeStep === "metadata_sync" &&
          !this.localExtPromptShown &&
          le &&
          Number(le.pending_count || 0) > 0
        ) {
          this.localExtPromptShown = true;
          this.localExtOpenedFromOverview = false;
          this.activeStep = "__local_exts__";
          this.busy = false;
          this.busyMessage = "";
          this.renderModal();
        } else {
          this.closeModal();
        }
      } else {
        const nextStep = this.status.current_step || this.activeStep;
        this.activeStep = nextStep;
        this.busy = false;
        this.busyMessage = "";
        await this.loadStepOptionsWithSpinner(nextStep);
        this.renderModal();
      }
    } catch (err) {
      this.stopIntrospectPolling();
      this.errorMsg = err.message;
      if (this.activeStep === "metadata_sync") {
        this.introspectError = {
          message: err.message,
          error_kind: err.data?.error_kind || "generic",
          error_details: err.data?.error_details || null,
        };
      }
      this.renderModal();
    } finally {
      this.stopIntrospectPolling();
      this.busy = false;
      this.busyMessage = "";
      if (this.modalOpen && !this.loadingOptions) this.renderModal();
    }
  }
}

class RemoteDownloadHUD {
  constructor() {
    this.el = null;
    this.collapsed = false;
    this.summary = null;
    this._pollTimer = null;
    this._hideTimer = null;
  }

  init() {
    const bridge = window.__comfyDesktop2;
    if (bridge && typeof bridge.onDownloadProgress === "function") {
      bridge.onDownloadProgress((evt) => {
        if (!evt) return;
        if (["pending", "downloading", "paused"].includes(evt.status)) {
          this.clearHideTimer();
          this.ensurePolling();
        }
        this.pollOnce();
      });
    }
    // Check on startup in case downloads are already in flight across page refresh
    this.pollOnce();
  }

  formatBytes(bytes) {
    if (bytes == null || !Number.isFinite(bytes)) return "";
    if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
    if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
    if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${bytes} B`;
  }

  formatDuration(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return m > 0 ? `${m}m ${r.toString().padStart(2, "0")}s` : `${r}s`;
  }

  clearHideTimer() {
    if (this._hideTimer) {
      window.clearTimeout(this._hideTimer);
      this._hideTimer = null;
    }
  }

  ensurePolling() {
    if (this._pollTimer) return;
    this._pollTimer = window.setInterval(() => this.pollOnce(), 2500);
  }

  stopPolling() {
    if (this._pollTimer) {
      window.clearInterval(this._pollTimer);
      this._pollTimer = null;
    }
  }

  async pollOnce() {
    try {
      const data = await apiJson("/api/remote/models/status");
      this.summary = data;
      const hasHeld = (data.active_count || 0) + (data.paused_count || 0) > 0;
      if (hasHeld) {
        this.clearHideTimer();
        this.ensurePolling();
        this.render();
      } else {
        this.stopPolling();
        if (this.el) {
          // Show brief completion summary then auto-hide
          if ((data.completed_count || 0) > 0 || (data.error_count || 0) > 0) {
            this.render();
            if (!this._hideTimer) {
              this._hideTimer = window.setTimeout(() => this.remove(), 5000);
            }
          } else {
            this.remove();
          }
        }
      }
    } catch {
      // Ignore transient poll errors
    }
  }

  remove() {
    this.clearHideTimer();
    if (this.el) {
      this.el.remove();
      this.el = null;
    }
  }

  render() {
    const d = this.summary;
    if (!d) return;
    if (!this.el) {
      this.el = document.createElement("div");
      this.el.id = "comfyui-remote-dl-hud";
      document.body.appendChild(this.el);
    }

    const active = (d.active_count || 0) + (d.paused_count || 0);
    const title =
      active > 0
        ? `RunPod Model Downloads (${active} active)`
        : d.error_count > 0
          ? `Model Downloads (${d.error_count} failed)`
          : `All ${d.completed_count} model(s) ready on volume`;

    const workers = d.workers || null;
    let pillsHtml = "";
    if (workers && d.active_count > 0) {
      const pills = [];
      if (workers.initializing > 0) pills.push(`<span class="cr-wpill cr-wpill-active">Cold-starting: ${workers.initializing}</span>`);
      if (workers.running > 0) pills.push(`<span class="cr-wpill cr-wpill-ok">Running: ${workers.running}</span>`);
      if (workers.idle > 0) pills.push(`<span class="cr-wpill cr-wpill-ok">Ready: ${workers.idle}</span>`);
      if (workers.throttled > 0) pills.push(`<span class="cr-wpill cr-wpill-warn">Throttled: ${workers.throttled}</span>`);
      if (workers.unhealthy > 0) pills.push(`<span class="cr-wpill cr-wpill-err">Unhealthy: ${workers.unhealthy}</span>`);
      if (d.pending_count > 0) pills.push(`<span class="cr-wpill">Queued: ${d.pending_count}</span>`);
      if (pills.length) pillsHtml = `<div class="cr-worker-pills">${pills.join("")}</div>`;
    }

    const items = (d.downloads || []).filter((x) =>
      ["pending", "downloading", "paused", "error"].includes(x.status)
    );
    const visibleItems = items.slice(0, 6);
    const itemsHtml = visibleItems
      .map((item) => {
        const pct = item.progress != null ? Math.round(item.progress * 100) : null;
        let meta = item.status === "pending" ? "Queued" : item.status;
        if (item.status === "downloading") {
          const rec = this.formatBytes(item.receivedBytes);
          const tot = item.totalBytes ? ` / ${this.formatBytes(item.totalBytes)}` : "";
          const spd = item.speedBytesPerSec ? ` · ${this.formatBytes(item.speedBytesPerSec)}/s` : "";
          const eta = item.etaSeconds != null ? ` · ~${this.formatDuration(item.etaSeconds)}` : "";
          meta = `${rec}${tot}${spd}${eta}`;
        } else if (item.status === "error") {
          meta = "Failed";
        }
        const barWidth = item.status === "downloading" ? Math.max(4, pct ?? 15) : item.status === "pending" ? 18 : 0;
        const barHtml =
          barWidth > 0
            ? `<div class="cr-progress-track" style="height:4px;"><div class="cr-progress-fill" style="width:${barWidth}%"></div></div>`
            : "";
        const errHtml =
          item.status === "error" && item.error
            ? `<div class="cr-hint" style="color:#fca5a5;">${item.error}</div>`
            : "";
        return `
          <div class="cr-dl-item">
            <div class="cr-dl-item-top">
              <span class="cr-dl-name" title="${item.directory}/${item.filename}">${item.filename}</span>
              <span class="cr-dl-meta">${meta}</span>
            </div>
            ${barHtml}
            ${errHtml}
          </div>
        `;
      })
      .join("");

    const extraCount = items.length - visibleItems.length;
    const moreHtml = extraCount > 0 ? `<div class="cr-hint">+ ${extraCount} more queued…</div>` : "";
    const warnHtml = d.warning ? `<div class="cr-alert cr-alert-warn" style="padding:7px 9px;">${d.warning}</div>` : "";

    const bodyHtml = this.collapsed
      ? ""
      : `
      <div class="cr-dl-body">
        ${
          d.phase_message
            ? `<div>
                 <div style="font-weight:500; color:#e0f2fe;">${d.phase_message}</div>
                 ${d.phase_detail ? `<div class="cr-hint" style="margin-top:2px;">${d.phase_detail}</div>` : ""}
               </div>`
            : ""
        }
        ${pillsHtml}
        ${warnHtml}
        ${itemsHtml}
        ${moreHtml}
      </div>
    `;

    this.el.innerHTML = `
      <div class="cr-dl-head">
        <div class="cr-dl-head-left">
          ${active > 0 ? `<span class="cr-spinner cr-spinner-sm" style="margin-right:0;"></span>` : `<span class="cr-dot cr-dot-ok"></span>`}
          <span>${title}</span>
        </div>
        <div style="display:flex; align-items:center; gap:8px;">
          ${active > 0 ? `<span class="cr-elapsed">${this.formatDuration(d.elapsed_seconds)}</span>` : ""}
          <button type="button" class="cr-close" id="cr-dl-toggle" style="font-size:14px; padding:1px 6px;" title="${this.collapsed ? "Expand" : "Minimize"}">${this.collapsed ? "▲" : "▼"}</button>
        </div>
      </div>
      ${bodyHtml}
    `;

    this.el.querySelector("#cr-dl-toggle")?.addEventListener("click", () => {
      this.collapsed = !this.collapsed;
      this.render();
    });
  }
}

app.registerExtension({
  name: "comfyui_remote.setup",
  async setup() {
    const ui = new RemoteSetupUI();
    await ui.init();
    const dlHud = new RemoteDownloadHUD();
    dlHud.init();
  },
});
