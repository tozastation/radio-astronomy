#!/usr/bin/env python3
"""
🛰️ Satellite Observation Viewer (Garage S3 Dashboard)
Ultra-lightweight web dashboard for mobile and desktop browsing.
"""

import os
import re
import json
import html
import urllib.parse
import threading
import asyncio
import time
import tarfile
import gzip
import concurrent.futures
from typing import Dict, Any, Optional, List
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import boto3
from botocore.client import Config
from temporalio.client import Client

from orbit_calculator import (
    OrbitCalculator,
    load_tle_for_satellite,
    DEFAULT_TARGET_TLES,
    compute_pass_telemetry_metrics,
    lookup_satellite_catalog,
    compute_galactic_pointing,
    compute_galactic_24h_drift_curve,
)

S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL", "http://garage-s3.storage.svc.cluster.local:3900")
S3_BUCKET = os.environ.get("S3_BUCKET", "satellite-recordings")
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "")
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
PORT = int(os.environ.get("PORT", "8080"))
TEMPORAL_HOST = os.environ.get("TEMPORAL_HOST", "temporal-server.temporal.svc.cluster.local:7233")
TASK_QUEUE = "satellite-analysis"
ENABLE_AUTO_DISPATCH = os.environ.get("ENABLE_AUTO_DISPATCH", "true").lower() in ["true", "1", "yes"]

triggered_passes = set()

INPAINT_PREFIX = "ml_inpainted/"
INPAINT_META_FILE = "ml_inpainted/metadata.json"


def is_inpainted_file(fname: str) -> bool:
    """AI 補完成果物ディレクトリ配下のファイルか判定する。"""
    return str(fname or "").startswith(INPAINT_PREFIX)


def has_inpainted_images(p: dict) -> bool:
    """パスに AI 補完済み画像が存在するか判定する。"""
    files = p.get("files") or {}
    file_keys = files.keys() if isinstance(files, dict) else files
    return any(
        is_inpainted_file(fname)
        and any(fname.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg"))
        for fname in file_keys
    )

s3_client = boto3.client(
    "s3",
    endpoint_url=S3_ENDPOINT_URL,
    aws_access_key_id=AWS_ACCESS_KEY_ID,
    aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
    region_name="garage",
    config=Config(s3={"addressing_style": "path"})
)


def compress_body_if_supported(accept_encoding: str, body: bytes) -> tuple[bytes, bool]:
    """
    Accept-Encoding に gzip が含まれ、かつボディが 1KB を超える場合に gzip 圧縮して返す。
    """
    if "gzip" in (accept_encoding or "").lower() and len(body) > 1024:
        return gzip.compress(body, compresslevel=6), True
    return body, False

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  <title>VERANDA OBSERVATORY // 衛星電波観測コンソール</title>
  <style>
    :root {
      --bg-canvas: #141413;
      --bg-surface: #1C1C1A;
      --bg-inset: #0E0E0D;
      --bg-elevated: #252522;
      --text-primary: #EAE8E1;
      --text-secondary: #9E9B93;
      --text-muted: #6B6963;
      --border-hairline: rgba(234, 232, 225, 0.12);
      --border-strong: rgba(234, 232, 225, 0.24);
      --accent: #E07A38;
      --status-ok: #4E9F76;
      --status-warn: #D4A039;
      --status-err: #C9534B;

      /* Legacy token aliases mapped to Dark Instrument Palette */
      --bg: var(--bg-canvas);
      --card-bg: var(--bg-surface);
      --border: var(--border-hairline);
      --text: var(--text-primary);
      --success: var(--status-ok);
      --warning: var(--status-warn);
      --code-bg: var(--bg-inset);

      --font-serif: "Shippori Mincho", "Yu Mincho", "Hiragino Mincho ProN", Georgia, serif;
      --font-sans: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Noto Sans JP", "Segoe UI", Roboto, sans-serif;
      --font-mono: "JetBrains Mono", "SF Mono", "Cascadia Code", ui-monospace, SFMono-Regular, Menlo, monospace;
      --ease-instrument: cubic-bezier(0.22, 1, 0.36, 1);
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background-color: var(--bg-canvas);
      color: var(--text-primary);
      font-family: var(--font-sans);
      line-height: 1.6;
      padding: 0;
      padding-top: env(safe-area-inset-top, 0px);
      padding-bottom: max(48px, env(safe-area-inset-bottom, 48px));
      padding-left: env(safe-area-inset-left, 0px);
      padding-right: env(safe-area-inset-right, 0px);
      -webkit-font-smoothing: antialiased;
    }
    .mono-num {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
    }
    .btn-label-long { display: inline; }
    .btn-label-short { display: none; }
    .modal-title-long { display: inline; }
    .modal-title-short { display: none; }

    /* Global Telemetry Topbar & Workspace Navigation */
    header {
      position: sticky;
      top: 0;
      z-index: 40;
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border-hairline);
      padding: 12px 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }
    .header-title-block {
      display: flex;
      align-items: baseline;
      gap: 8px;
      flex-wrap: wrap;
    }
    h1 {
      font-family: var(--font-serif);
      font-size: 1.15rem;
      font-weight: 600;
      letter-spacing: 0;
      color: var(--text-primary);
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .station-meta {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.72rem;
      color: var(--text-muted);
      letter-spacing: 0.02em;
    }
    @media (max-width: 1500px) {
      .station-meta { display: none; }
    }
    .badge-bucket {
      background: var(--bg-inset);
      color: var(--text-secondary);
      border: 1px solid var(--border-hairline);
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 2px 8px;
      border-radius: 2px;
      font-weight: 500;
    }
    .workspace-nav {
      display: flex;
      align-items: center;
      gap: 2px;
      border: 1px solid var(--border-hairline);
      background: var(--bg-inset);
      padding: 2px;
      border-radius: 2px;
      overflow-x: auto;
      max-width: 100%;
    }
    .ws-tab-btn {
      background: transparent;
      color: var(--text-secondary);
      border: none;
      border-bottom: 2px solid transparent;
      padding: 6px 8px;
      min-height: 32px;
      font-family: var(--font-mono);
      font-size: 0.72rem;
      font-weight: 500;
      letter-spacing: 0.01em;
      cursor: pointer;
      white-space: nowrap;
      transition: color 160ms var(--ease-instrument), background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument);
    }
    .ws-tab-btn:hover {
      color: var(--text-primary);
      background: var(--bg-elevated);
    }
    .ws-tab-btn.active {
      color: var(--text-primary);
      background: var(--bg-surface);
      border-bottom-color: var(--accent);
      font-weight: 600;
    }
    .header-actions {
      display: flex;
      gap: 8px;
      align-items: center;
    }
    .btn-refresh {
      background: var(--bg-inset);
      color: var(--text-primary);
      border: 1px solid var(--border-hairline);
      padding: 6px 12px;
      min-height: 32px;
      border-radius: 2px;
      font-family: var(--font-mono);
      font-size: 0.75rem;
      font-weight: 500;
      letter-spacing: 0.02em;
      cursor: pointer;
      white-space: nowrap;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument);
      touch-action: manipulation;
    }
    .btn-refresh:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
    }
    .btn-refresh:active { background: var(--bg-surface); }
    .btn-backup {
      background: var(--bg-inset);
      color: var(--status-ok);
      border-color: var(--border-hairline);
    }
    .btn-passes {
      background: var(--bg-inset);
      color: var(--text-primary);
      border-color: var(--border-hairline);
    }
    .btn-passes.active {
      border-color: var(--accent);
      color: var(--accent);
    }
    .btn-orbit {
      background: var(--bg-inset);
      color: var(--text-primary);
      border-color: var(--border-hairline);
    }
    .workspace-shell {
      max-width: 1440px;
      margin: 0 auto;
      padding: 16px 24px;
    }
    #wsConsole {
      padding-right: 16px;
    }
    .workspace-pane {
      display: none;
    }
    .workspace-pane.active {
      display: block;
    }
    .workspace-panel {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 20px;
      margin-bottom: 16px;
    }
    .workspace-panel-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
      padding-bottom: 12px;
      margin-bottom: 16px;
      border-bottom: 1px solid var(--border-hairline);
    }
    .workspace-panel-title {
      font-family: var(--font-serif);
      font-size: 1.08rem;
      font-weight: 600;
      color: var(--text-primary);
      letter-spacing: 0;
    }
    .workspace-panel-code {
      font-family: var(--font-mono);
      font-size: 0.72rem;
      color: var(--accent);
      letter-spacing: 0.04em;
      margin-right: 8px;
    }
    .future-passes-dock {
      display: none;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      border-radius: 2px;
      padding: 14px 16px;
      margin-bottom: 16px;
    }
    .future-passes-dock.active {
      display: block;
    }
    .modal-box-extra-large {
      max-width: 1200px;
      width: 96vw;
      max-height: 92vh;
    }
    .orbit-tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      border-bottom: 1px solid var(--border-hairline);
      margin-bottom: 14px;
      padding-bottom: 8px;
    }
    .orbit-tab-btn {
      background: transparent;
      border: 1px solid transparent;
      border-bottom: 2px solid transparent;
      color: var(--text-secondary);
      padding: 6px 14px;
      border-radius: 2px;
      cursor: pointer;
      font-family: var(--font-mono);
      font-size: 0.8rem;
      font-weight: 600;
      transition: color 0.18s var(--ease-instrument), background-color 0.18s var(--ease-instrument);
    }
    .orbit-tab-btn:hover {
      color: var(--text-primary);
      background: var(--bg-elevated);
    }
    .orbit-tab-btn.active {
      background: var(--bg-inset);
      border-color: var(--border-hairline);
      border-bottom-color: var(--accent);
      color: var(--accent);
    }
    .calendar-container {
      display: grid;
      grid-template-columns: 1fr;
      gap: 16px;
    }
    @media (min-width: 860px) {
      .calendar-container {
        grid-template-columns: 3fr 2fr;
      }
    }
    .calendar-nav {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 10px;
    }
    .calendar-grid {
      display: grid;
      grid-template-columns: repeat(7, 1fr);
      gap: 6px;
    }
    .calendar-header-day {
      text-align: center;
      font-size: 0.75rem;
      color: var(--text-muted);
      font-weight: 600;
      padding: 4px 0;
    }
    .calendar-cell {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      min-height: 60px;
      padding: 6px;
      cursor: pointer;
      transition: border-color 0.15s var(--ease-instrument), background-color 0.15s var(--ease-instrument);
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }
    .calendar-cell:hover {
      border-color: var(--border-strong);
      background: var(--bg-elevated);
    }
    .calendar-cell.active {
      border-color: var(--accent);
      background: var(--bg-elevated);
    }
    .calendar-cell.is-today {
      border-color: var(--text-secondary);
    }
    .calendar-cell.has-golden {
      border-color: var(--status-ok);
      background: rgba(78, 159, 118, 0.08);
    }
    .calendar-cell.is-other-month {
      opacity: 0.25;
      cursor: default;
    }
    .calendar-day-num {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.8rem;
      font-weight: 700;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .calendar-day-golden-star {
      color: var(--status-warn);
      font-family: var(--font-mono);
      font-size: 0.72rem;
    }
    .calendar-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 3px;
      margin-top: 4px;
    }
    .cal-pill {
      width: 6px;
      height: 6px;
      border-radius: 1px;
      display: inline-block;
    }
    .calendar-details-panel {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 12px;
      max-height: 480px;
      overflow-y: auto;
    }
    .cal-pass-card {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 10px;
      margin-bottom: 8px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .cal-pass-card:hover {
      border-color: var(--border-strong);
    }
    .btn-observe-pass {
      background: var(--bg-inset);
      color: var(--accent);
      border: 1px solid var(--accent);
      padding: 4px 10px;
      border-radius: 2px;
      font-family: var(--font-mono);
      font-size: 0.74rem;
      font-weight: 600;
      cursor: pointer;
      align-self: flex-start;
      margin-top: 4px;
      transition: background-color 0.15s var(--ease-instrument), color 0.15s var(--ease-instrument);
    }
    .btn-observe-pass:hover {
      background: var(--accent);
      color: var(--bg-inset);
    }
    .btn-reload {
      background: var(--bg-inset);
      color: var(--text-primary);
      border-color: var(--border-hairline);
    }
    .card {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      overflow: visible;
      margin-bottom: 14px;
      transition: border-color 0.18s var(--ease-instrument);
    }
    .card:hover {
      border-color: var(--border-strong);
    }
    .card-header {
      padding: 12px 16px;
      background: var(--bg-inset);
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      border-bottom: 1px solid var(--border-hairline);
      gap: 12px;
    }
    .sat-header-left {
      display: flex;
      flex-direction: column;
      gap: 4px;
      min-width: 0;
      flex: 1 1 auto;
    }
    .sat-name {
      font-family: var(--font-serif);
      font-weight: 600;
      font-size: 1.08rem;
      letter-spacing: 0;
      color: var(--text-primary);
      word-break: break-word;
    }
    .sat-code-tag {
      font-family: var(--font-mono);
      font-size: 0.76rem;
      font-weight: 500;
      color: var(--accent);
      margin-right: 4px;
    }
    .sat-badges { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 4px; }
    .pass-id {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.72rem;
      color: var(--text-muted);
      word-break: break-all;
      margin-top: 4px;
    }
    .sat-header-right {
      display: flex;
      gap: 8px;
      align-items: center;
      flex-shrink: 0;
    }
    .btn-replay {
      background: var(--bg-surface);
      color: var(--text-primary);
      border: 1px solid var(--border-strong);
      font-family: var(--font-mono);
      font-weight: 500;
      padding: 6px 12px;
      min-height: 32px;
      border-radius: 2px;
      cursor: pointer;
      font-size: 0.74rem;
      white-space: nowrap;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 4px;
      touch-action: manipulation;
      transition: border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument), background-color 160ms var(--ease-instrument);
    }
    .btn-replay:hover {
      border-color: var(--accent);
      color: var(--accent);
      background: var(--bg-elevated);
    }
    .btn-grafana {
      background: var(--bg-surface);
      color: var(--text-secondary);
      border: 1px solid var(--border-hairline);
      font-family: var(--font-mono);
      font-weight: 500;
      padding: 6px 12px;
      min-height: 32px;
      border-radius: 2px;
      cursor: pointer;
      font-size: 0.74rem;
      white-space: nowrap;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 4px;
      touch-action: manipulation;
      transition: border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument), background-color 160ms var(--ease-instrument);
    }
    .btn-grafana:hover {
      border-color: var(--border-strong);
      color: var(--text-primary);
      background: var(--bg-elevated);
    }
    .badge-tag {
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 2px 6px;
      border-radius: 2px;
      font-weight: 600;
      border: 1px solid var(--border-hairline);
      background: var(--bg-surface);
      color: var(--text-secondary);
    }
    .badge-spacestation { color: var(--text-primary); border-color: var(--border-strong); }
    .badge-weathersatellite { color: var(--status-ok); border-color: rgba(78, 159, 118, 0.35); }
    .badge-cubesat { color: var(--accent); border-color: rgba(224, 122, 56, 0.35); }
    .badge-genericsatellite { color: var(--text-secondary); }
    .badge-freq { color: var(--text-primary); font-variant-numeric: tabular-nums; }
    .badge-signal { color: var(--text-muted); }
    .summary-box {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      padding: 8px 12px;
      border-radius: 2px;
      font-size: 0.82rem;
      color: var(--text-primary);
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .badge-status {
      font-family: var(--font-mono);
      font-size: 0.7rem;
      padding: 2px 8px;
      border-radius: 2px;
      font-weight: 600;
      letter-spacing: 0.03em;
    }
    .badge-status-success {
      background: rgba(78, 159, 118, 0.12);
      color: var(--status-ok);
      border: 1px solid rgba(78, 159, 118, 0.35);
    }
    .badge-status-failure {
      background: var(--bg-surface);
      color: var(--text-muted);
      border: 1px solid var(--border-hairline);
    }
    .summary-box-muted {
      background: var(--bg-inset) !important;
      border-color: var(--border-hairline) !important;
      color: var(--text-muted) !important;
    }
    .card-body { padding: 16px; display: flex; flex-direction: column; gap: 14px; }
    .spectrogram-container {
      position: relative;
      border-radius: 2px;
      overflow: hidden;
      border: 1px solid var(--border-hairline);
      background: var(--bg-inset);
      text-align: center;
    }
    .spectrogram-img {
      width: 100%;
      height: auto;
      max-height: 280px;
      object-fit: contain;
      display: block;
      cursor: pointer;
    }
    .spectrogram-hint {
      position: absolute;
      bottom: 6px;
      right: 8px;
      background: rgba(14, 14, 13, 0.85);
      border: 1px solid var(--border-hairline);
      color: var(--text-secondary);
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 2px 6px;
      border-radius: 2px;
      pointer-events: none;
    }
    .meta-grid {
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 8px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      padding: 10px;
      border-radius: 2px;
      font-size: 0.85rem;
    }
    .meta-item { display: flex; flex-direction: column; }
    .meta-label { color: var(--text-muted); font-size: 0.7rem; }
    .meta-val { font-weight: 600; margin-top: 2px; }

    /* HUD 風 地上局テレメトリグリッド & ギーク解説ツールチップ */
    .telemetry-panel {
      display: flex;
      flex-direction: column;
      gap: 8px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      border-radius: 2px;
      padding: 12px;
    }
    .telemetry-panel-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px 8px;
      font-family: var(--font-mono);
      font-size: 0.74rem;
      font-weight: 600;
      color: var(--accent);
      letter-spacing: 0.02em;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border-hairline);
    }
    .telemetry-panel-hint {
      color: var(--text-secondary);
      font-family: var(--font-sans);
      font-size: 0.72rem;
      font-weight: 400;
    }
    .telemetry-panel .telemetry-grid,
    .telemetry-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px 12px;
    }
    @media (max-width: 680px) {
      .telemetry-panel .telemetry-grid,
      .telemetry-grid {
        grid-template-columns: 1fr;
        gap: 8px;
      }
    }
    .telemetry-item {
      display: flex;
      flex-direction: column;
      position: relative;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 8px;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument);
    }
    .telemetry-item:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
    }
    .telemetry-label-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 4px;
    }
    .telemetry-label {
      color: var(--text-secondary);
      font-size: 0.75rem;
      font-family: var(--font-sans);
      display: inline-flex;
      align-items: center;
      gap: 4px;
      cursor: help;
      border-bottom: 1px dotted var(--border-strong);
      user-select: none;
      touch-action: manipulation;
    }
    .telemetry-label:hover {
      color: var(--accent);
    }
    .telemetry-info-badge {
      font-family: var(--font-mono);
      font-size: 0.72rem;
      color: var(--accent);
      opacity: 0.85;
    }
    .telemetry-val {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.86rem;
      font-weight: 600;
      color: var(--text-primary);
      margin-top: 4px;
      line-height: 1.25;
      word-break: break-all;
    }
    .telemetry-subval {
      font-size: 0.72rem;
      font-weight: 400;
      color: var(--text-secondary);
      margin-left: 4px;
    }

    /* ギーク解説ツールチップ (HUD Popover) */
    .geek-tooltip {
      display: none;
      position: absolute;
      bottom: calc(100% + 8px);
      width: 296px;
      max-width: 86vw;
      background: var(--bg-surface);
      border: 1px solid var(--accent);
      border-radius: 2px;
      padding: 12px;
      z-index: 1000;
      text-align: left;
      line-height: 1.45;
      color: var(--text-primary);
      pointer-events: auto;
    }
    .geek-tooltip::after {
      content: "";
      position: absolute;
      top: 100%;
      border-width: 6px;
      border-style: solid;
      border-color: var(--accent) transparent transparent transparent;
    }
    /* 列ごとの見切れ防止位置調整 */
    .telemetry-col-left .geek-tooltip {
      left: 0;
      transform: none;
    }
    .telemetry-col-left .geek-tooltip::after {
      left: 20px;
    }
    .telemetry-col-center .geek-tooltip {
      left: 50%;
      transform: translateX(-50%);
    }
    .telemetry-col-center .geek-tooltip::after {
      left: 50%;
      margin-left: -6px;
    }
    .telemetry-col-right .geek-tooltip {
      right: 0;
      left: auto;
      transform: none;
    }
    .telemetry-col-right .geek-tooltip::after {
      left: auto;
      right: 20px;
    }
    .geek-tooltip-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      border-bottom: 1px solid var(--border-hairline);
      padding-bottom: 8px;
      margin-bottom: 8px;
    }
    .geek-tooltip-header .geek-tooltip-title {
      border-bottom: none;
      padding-bottom: 0;
      margin-bottom: 0;
    }
    .geek-tooltip-close {
      background: transparent;
      border: 1px solid var(--border-hairline);
      color: var(--text-muted);
      border-radius: 2px;
      min-width: 32px;
      min-height: 32px;
      font-size: 16px;
      line-height: 1;
      cursor: pointer;
      display: none;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }
    @media (max-width: 680px) {
      .geek-tooltip,
      .telemetry-col-left .geek-tooltip,
      .telemetry-col-center .geek-tooltip,
      .telemetry-col-right .geek-tooltip {
        position: fixed !important;
        left: 0 !important;
        right: 0 !important;
        bottom: 0 !important;
        top: auto !important;
        transform: none !important;
        width: 100% !important;
        max-width: 100% !important;
        max-height: 75vh;
        max-height: 75dvh;
        overflow-y: auto;
        -webkit-overflow-scrolling: touch;
        padding: 16px 16px calc(20px + env(safe-area-inset-bottom)) 16px !important;
        border-radius: 2px 2px 0 0;
        border-top: 1px solid var(--accent);
        z-index: 3000;
        box-sizing: border-box !important;
      }
      .geek-tooltip::after {
        display: none !important;
        left: 24px !important;
        right: auto !important;
      }
      .geek-tooltip-close {
        display: inline-flex;
      }
    }
    /* ホバー（ポインタデバイス）またはクリック（モバイル）で表示 */
    @media (hover: hover) and (pointer: fine) {
      .telemetry-item:hover .geek-tooltip {
        display: block;
        animation: tooltipFadeIn 160ms var(--ease-instrument);
      }
    }
    .geek-tooltip.is-open {
      display: block;
      animation: tooltipFadeIn 160ms var(--ease-instrument);
    }
    @keyframes tooltipFadeIn {
      from { opacity: 0; transform: translateY(4px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .geek-tooltip-title {
      font-size: 0.8rem;
      font-weight: 600;
      color: var(--accent);
      margin-bottom: 8px;
      padding-bottom: 4px;
      border-bottom: 1px solid var(--border-hairline);
    }
    .geek-tooltip-section {
      margin-top: 8px;
    }
    .geek-tooltip-tag {
      font-family: var(--font-mono);
      font-size: 0.72rem;
      font-weight: 500;
      color: var(--status-warn);
      margin-bottom: 4px;
      display: flex;
      align-items: center;
      gap: 4px;
    }
    .geek-tooltip-formula {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.72rem;
      color: var(--status-ok);
      background: var(--bg-inset);
      padding: 4px 8px;
      border-radius: 2px;
      border: 1px solid var(--border-hairline);
      margin-bottom: 4px;
      word-break: break-all;
    }
    .geek-tooltip-body {
      font-size: 0.74rem;
      color: var(--text-secondary);
      line-height: 1.45;
    }

    /* 最新パケット・インラインプレビュー */
    .packet-preview-container {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--status-ok);
      border-radius: 2px;
      padding: 12px;
    }
    .packet-preview-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px 8px;
      font-family: var(--font-mono);
      font-size: 0.72rem;
      font-weight: 600;
      color: var(--status-ok);
      margin-bottom: 8px;
      border-bottom: 1px solid var(--border-hairline);
      padding-bottom: 4px;
    }
    .packet-preview-line {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.76rem;
      color: var(--text-primary);
      white-space: pre-wrap;
      word-break: break-all;
      line-height: 1.45;
    }
    .packet-preview-src {
      color: var(--accent);
      font-weight: 600;
    }
    .packet-preview-dst {
      color: var(--text-secondary);
    }

    /* CubeSat 宇宙機生体テレメトリ HUD グリッド */
    .cubesat-telemetry-hud {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px 12px;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 8px 12px;
      margin-bottom: 8px;
    }
    @media (max-width: 680px) {
      .cubesat-telemetry-hud {
        grid-template-columns: repeat(2, 1fr);
        gap: 8px;
      }
    }
    .hud-stat-item {
      display: flex;
      flex-direction: column;
    }
    .hud-stat-label {
      font-size: 0.72rem;
      color: var(--text-secondary);
      letter-spacing: 0.01em;
    }
    .hud-stat-val {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.84rem;
      font-weight: 600;
      color: var(--accent);
      line-height: 1.3;
    }
    .hud-stat-val.status-good {
      color: var(--status-ok);
    }
    .hud-stat-val.status-warn {
      color: var(--status-warn);
    }

    /* JSON Details & Code View */
    details.data-accordion {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      overflow: hidden;
    }
    details.data-accordion summary {
      padding: 12px;
      font-family: var(--font-mono);
      font-size: 0.8rem;
      font-weight: 500;
      cursor: pointer;
      color: var(--text-primary);
      display: flex;
      justify-content: space-between;
      align-items: center;
      user-select: none;
      transition: background-color 160ms var(--ease-instrument);
    }
    details.data-accordion summary:hover {
      background: var(--bg-elevated);
    }
    .accordion-content {
      padding: 12px;
      background: var(--bg-inset);
      border-top: 1px solid var(--border-hairline);
    }
    pre.code-block {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.75rem;
      color: var(--text-primary);
      overflow-x: auto;
      white-space: pre-wrap;
      word-break: break-all;
      max-height: 250px;
      padding: 4px 0;
    }

    /* File Actions & Accordion */
    details.files-accordion summary {
      background: var(--bg-inset);
    }
    .files-section {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .files-title {
      font-size: 0.8rem;
      font-weight: 500;
      color: var(--text-muted);
    }
    .files-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 8px;
    }
    @media (min-width: 640px) {
      .files-grid { grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); }
    }
    .file-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      padding: 8px 12px;
      border-radius: 2px;
      font-size: 0.8rem;
      gap: 8px;
      min-width: 0;
      box-sizing: border-box;
      overflow: hidden;
    }
    .file-info {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
      flex: 1 1 auto;
      overflow: hidden;
    }
    .file-icon {
      flex-shrink: 0;
      color: var(--text-muted);
    }
    .file-name {
      font-family: var(--font-mono);
      font-weight: 500;
      color: var(--text-primary);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      min-width: 0;
      flex: 1 1 auto;
    }
    .file-actions {
      display: flex;
      gap: 8px;
      flex-shrink: 0;
    }
    .action-btn {
      padding: 4px 10px;
      min-height: 28px;
      border-radius: 2px;
      font-family: var(--font-mono);
      font-size: 0.74rem;
      font-weight: 500;
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      border: 1px solid var(--border-hairline);
      white-space: nowrap;
      touch-action: manipulation;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument);
    }
    .btn-view {
      background: var(--accent);
      border-color: var(--accent);
      color: var(--bg-inset);
      font-weight: 600;
    }
    .btn-view:hover { filter: brightness(1.06); }
    .btn-download {
      background: var(--bg-inset);
      color: var(--text-primary);
    }
    .btn-download:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
    }

    /* Modals */
    .modal {
      display: none;
      position: fixed;
      top: 0; left: 0; width: 100%; height: 100%;
      background: rgba(0,0,0,0.85);
      z-index: 9999;
      justify-content: center;
      align-items: center;
      padding: 16px;
    }
    .modal.active { display: flex; }
    .modal-box {
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 2px;
      width: 100%;
      max-width: 650px;
      max-height: 85vh;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .modal-header {
      padding: 12px 16px;
      border-bottom: 1px solid var(--border-hairline);
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .modal-title {
      font-size: 0.95rem;
      font-weight: 600;
      color: var(--accent);
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      min-width: 0;
      flex: 1 1 auto;
      overflow-wrap: anywhere;
    }
    .modal-close {
      background: transparent;
      border: none;
      color: var(--text-muted);
      font-size: 24px;
      cursor: pointer;
      line-height: 1;
      min-width: 44px;
      min-height: 44px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 4px;
      flex-shrink: 0;
    }
    .modal-body {
      padding: 16px;
      overflow-y: auto;
      flex: 1;
    }
    .modal-img {
      max-width: 100%;
      max-height: 75vh;
      object-fit: contain;
      display: block;
      margin: 0 auto;
    }
    .modal-footer {
      padding: 10px 16px;
      border-top: 1px solid var(--border);
      display: flex;
      justify-content: flex-end;
      gap: 8px;
    }
    .copy-btn {
      background: var(--border-hairline);
      color: white;
      border: 1px solid var(--border);
      padding: 6px 12px;
      border-radius: 2px;
      font-size: 0.8rem;
      cursor: pointer;
    }
    .empty-state {
      text-align: center;
      padding: 40px 20px;
      color: var(--text-muted);
    }
    .no-match-state {
      text-align: center;
      padding: 40px 20px;
      color: var(--text-muted);
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 2px;
      margin-bottom: 20px;
      display: none;
    }

    /* Toolbar & Filter Styles */
    .toolbar-section {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 16px;
      margin-bottom: 20px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .filter-chips {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .chip {
      background: var(--bg-inset);
      color: var(--text-secondary);
      border: 1px solid var(--border-hairline);
      padding: 6px 12px;
      min-height: 32px;
      border-radius: 2px;
      font-family: var(--font-mono);
      font-size: 0.78rem;
      font-weight: 500;
      cursor: pointer;
      transition: color 160ms var(--ease-instrument), background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument);
      user-select: none;
      touch-action: manipulation;
    }
    .chip:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
      color: var(--text-primary);
    }
    .chip.active {
      background: var(--accent);
      color: var(--bg-inset);
      border-color: var(--accent);
      font-weight: 600;
    }
    .chip.chip-toggle {
      border-color: rgba(78, 159, 118, 0.35);
      color: var(--status-ok);
      background: rgba(78, 159, 118, 0.08);
      margin-left: auto;
    }
    .chip.chip-toggle:hover {
      background: rgba(78, 159, 118, 0.16);
      color: var(--text-primary);
    }
    .chip.chip-toggle.active {
      background: var(--status-ok);
      color: var(--bg-inset);
      border-color: var(--status-ok);
    }
    .chip-group-toggles {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-left: auto;
    }
    .chip-group-toggles .chip.chip-toggle {
      margin-left: 0;
    }
    .filter-controls {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .filter-search-wrap {
      position: relative;
      flex: 1 1 220px;
      min-width: 180px;
      display: flex;
      align-items: center;
    }
    .filter-search-input {
      width: 100%;
      min-height: 36px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      color: var(--text-primary);
      padding: 8px 32px 8px 28px;
      font-size: 0.84rem;
      outline: none;
      transition: border-color 160ms var(--ease-instrument);
    }
    .filter-search-input:focus {
      border-color: var(--accent);
    }
    .filter-search-icon {
      position: absolute;
      left: 10px;
      font-size: 0.82rem;
      color: var(--text-muted);
      pointer-events: none;
    }
    .filter-search-clear {
      position: absolute;
      right: 4px;
      background: transparent;
      border: none;
      color: var(--text-muted);
      cursor: pointer;
      font-size: 1rem;
      line-height: 1;
      padding: 4px 6px;
      display: none;
    }
    .filter-search-clear.visible {
      display: inline-block;
    }
    .filter-select {
      min-height: 36px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      color: var(--text-primary);
      padding: 8px 12px;
      font-size: 0.82rem;
      outline: none;
      cursor: pointer;
    }
    .filter-select:focus {
      border-color: var(--accent);
    }
    .filter-reset-btn {
      min-height: 36px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      color: var(--text-secondary);
      padding: 8px 12px;
      font-family: var(--font-mono);
      font-size: 0.78rem;
      font-weight: 500;
      cursor: pointer;
      transition: color 160ms var(--ease-instrument), background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument);
      white-space: nowrap;
    }
    .filter-reset-btn:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
      color: var(--text-primary);
    }
    .filter-reset-btn.has-active {
      border-color: var(--status-warn);
      color: var(--status-warn);
      background: rgba(212, 160, 57, 0.1);
    }
    .filter-active-summary {
      font-size: 0.78rem;
      color: var(--text-muted);
    }

    /* Stats Minibar */
    .stats-minibar {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 12px 16px;
      margin-bottom: 16px;
    }
    .stats-summary-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    .stats-kpis {
      display: flex;
      align-items: center;
      gap: 16px;
      flex-wrap: wrap;
    }
    .stats-kpi-item {
      display: inline-flex;
      align-items: baseline;
      gap: 4px;
      font-size: 0.82rem;
      color: var(--text-secondary);
    }
    .stats-kpi-item strong {
      color: var(--text-primary);
      font-size: 0.95rem;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
    }
    .stats-kpi-item .kpi-accent {
      color: var(--status-ok);
    }
    .stats-toggle-btn {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      color: var(--accent);
      border-radius: 2px;
      padding: 6px 12px;
      min-height: 32px;
      font-family: var(--font-mono);
      font-size: 0.76rem;
      font-weight: 500;
      cursor: pointer;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument);
      white-space: nowrap;
    }
    .stats-toggle-btn:hover {
      background: var(--bg-elevated);
      border-color: var(--accent);
    }
    .stats-details-panel {
      display: none;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--border-hairline);
      grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr) minmax(0, 1fr);
      gap: 12px;
    }
    @media (max-width: 1024px) {
      .stats-details-panel.open {
        grid-template-columns: minmax(0, 1fr);
      }
    }
    .stats-details-panel.open {
      display: grid;
    }
    .stats-detail-box {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 12px;
      min-width: 0;
      max-width: 100%;
      overflow: hidden;
    }
    .stats-detail-title {
      font-size: 0.78rem;
      font-weight: 600;
      color: var(--accent);
      margin-bottom: 8px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px 8px;
    }
    .stats-sat-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.76rem;
      font-variant-numeric: tabular-nums;
    }
    .stats-sat-table th, .stats-sat-table td {
      padding: 4px;
      text-align: left;
      border-bottom: 1px solid var(--border-hairline);
    }
    .stats-sat-table th {
      color: var(--text-muted);
      font-weight: 500;
    }
    .stats-sat-row {
      cursor: pointer;
      transition: background-color 160ms var(--ease-instrument);
    }
    .stats-sat-row:hover {
      background: var(--bg-elevated);
    }
    .stats-best-pass-btn {
      display: inline-flex;
      flex-direction: column;
      align-items: flex-start;
      gap: 2px;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      color: var(--text-primary);
      border-radius: 2px;
      padding: 4px 8px;
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.72rem;
      line-height: 1.25;
      cursor: pointer;
      text-align: left;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument);
    }
    .stats-best-pass-btn:hover {
      background: var(--bg-elevated);
      border-color: var(--accent);
    }
    .stats-best-pass-btn.is-golden {
      background: rgba(212, 160, 57, 0.12);
      border-color: rgba(212, 160, 57, 0.45);
    }
    .stats-best-pass-sub {
      font-size: 0.72rem;
      color: var(--text-muted);
    }
    .timeline-jump-banner {
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin: 0 0 12px 0;
      padding: 8px 16px;
      border-radius: 2px;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      font-size: 0.82rem;
      color: var(--text-primary);
    }
    .timeline-jump-banner.visible {
      display: flex;
    }
    .timeline-jump-reset-btn {
      background: var(--bg-inset);
      border: 1px solid var(--border-strong);
      color: var(--accent);
      border-radius: 2px;
      padding: 4px 12px;
      font-family: var(--font-mono);
      font-size: 0.76rem;
      font-weight: 500;
      cursor: pointer;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument);
    }
    .timeline-jump-reset-btn:hover {
      background: var(--bg-elevated);
      border-color: var(--accent);
    }
    .timeline-scrubber {
      position: fixed;
      right: 8px;
      top: 76px;
      bottom: 24px;
      width: 24px;
      z-index: 35;
      display: none;
      align-items: stretch;
      justify-content: center;
      user-select: none;
      touch-action: none;
      cursor: ns-resize;
    }
    .timeline-scrubber.active {
      display: flex;
    }
    .timeline-track {
      position: relative;
      width: 4px;
      height: 100%;
      background: var(--border-hairline);
      border-radius: 2px;
      transition: background-color 160ms var(--ease-instrument);
    }
    .timeline-scrubber:hover .timeline-track,
    .timeline-scrubber.is-dragging .timeline-track {
      background: var(--border-strong);
    }
    .timeline-thumb {
      position: absolute;
      left: 50%;
      top: 0%;
      transform: translate(-50%, -50%);
      width: 12px;
      height: 20px;
      border-radius: 2px;
      background: var(--accent);
      pointer-events: none;
      transition: opacity 160ms var(--ease-instrument), background-color 160ms var(--ease-instrument);
    }
    .timeline-scrubber.is-dragging .timeline-thumb {
      background: var(--text-primary);
    }
    .timeline-tick {
      position: absolute;
      right: 20px;
      transform: translateY(-50%);
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.72rem;
      color: var(--text-secondary);
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      padding: 2px 6px;
      border-radius: 2px;
      white-space: nowrap;
      pointer-events: none;
      opacity: 0;
      transition: opacity 160ms var(--ease-instrument);
    }
    .timeline-scrubber:hover .timeline-tick,
    .timeline-scrubber.is-dragging .timeline-tick {
      opacity: 1;
      color: var(--text-primary);
    }
    .timeline-floating-pill {
      position: absolute;
      right: 32px;
      top: 0%;
      transform: translateY(-50%);
      background: var(--bg-surface);
      border: 1px solid var(--accent);
      color: var(--text-primary);
      padding: 4px 10px;
      border-radius: 2px;
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.78rem;
      font-weight: 600;
      white-space: nowrap;
      pointer-events: none;
      opacity: 0;
      transition: opacity 160ms var(--ease-instrument);
    }
    .timeline-floating-pill.visible {
      opacity: 1;
    }
    @media (max-width: 768px) {
      .workspace-shell {
        padding: 12px;
      }
      #wsConsole {
        padding-right: 16px;
      }
      .timeline-scrubber {
        right: 2px;
        width: 24px;
      }
      .timeline-tick {
        display: none;
      }
    }
    .stats-band-row {
      margin-bottom: 8px;
      font-size: 0.76rem;
    }
    .stats-band-header {
      display: flex;
      justify-content: space-between;
      margin-bottom: 4px;
      color: var(--text-primary);
      font-variant-numeric: tabular-nums;
    }
    .stats-bar-track {
      height: 6px;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      overflow: hidden;
    }
    .stats-bar-fill {
      height: 100%;
      background: var(--accent);
      border-radius: 0;
    }
    .stats-trend-bars {
      display: flex;
      align-items: flex-end;
      gap: 8px;
      height: 84px;
      padding-top: 8px;
    }
    .stats-trend-col {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      align-items: center;
      height: 100%;
      justify-content: flex-end;
      gap: 4px;
    }
    .stats-trend-bar-wrap {
      width: 100%;
      max-width: 24px;
      flex: 1;
      display: flex;
      align-items: flex-end;
      position: relative;
      background: var(--bg-surface);
      border-radius: 2px;
      overflow: hidden;
    }
    .stats-trend-bar-total {
      width: 100%;
      background: rgba(224, 122, 56, 0.35);
      border-radius: 2px 2px 0 0;
      position: relative;
    }
    .stats-trend-bar-success {
      position: absolute;
      bottom: 0;
      left: 0;
      right: 0;
      background: var(--status-ok);
      border-radius: 2px 2px 0 0;
    }
    .stats-trend-label {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.72rem;
      color: var(--text-muted);
      white-space: nowrap;
    }
    .filter-options {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 0.84rem;
      padding-top: 8px;
      border-top: 1px solid var(--border-hairline);
    }
    .toggle-label {
      display: flex;
      align-items: center;
      gap: 8px;
      cursor: pointer;
      color: var(--text);
      user-select: none;
      font-weight: 500;
    }
    .toggle-label input[type="checkbox"] {
      width: 17px;
      height: 17px;
      accent-color: var(--accent);
      cursor: pointer;
    }
    .matched-count {
      color: var(--text-muted);
      font-size: 0.8rem;
      font-family: var(--font-mono); font-variant-numeric: tabular-nums;
    }
    .scroll-loader {
      text-align: center;
      padding: 24px;
      color: var(--accent);
      font-size: 0.9rem;
      display: none;
      align-items: center;
      justify-content: center;
      gap: 10px;
    }
    .scroll-loader.active {
      display: flex;
    }
    .spinner {
      width: 20px;
      height: 20px;
      border: 3px solid rgba(224, 122, 56, 0.2);
      border-top-color: var(--accent);
      border-radius: 50%;
      animation: spin 0.8s linear infinite;
    }
    @keyframes spin {
      to { transform: rotate(360deg); }
    }

    /* Replay Modal & Radar Styles */
    .modal-box-large {
      max-width: 980px;
      width: 95vw;
    }
    .replay-layout {
      display: grid;
      grid-template-columns: 440px minmax(0, 1fr);
      gap: 20px;
    }
    .replay-layout > * {
      min-width: 0;
      max-width: 100%;
    }
    @media (max-width: 860px) {
      .replay-layout,
      .galactic-viz-grid {
        grid-template-columns: minmax(0, 1fr);
      }
    }
    .galactic-viz-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(min(100%, 420px), 1fr));
      gap: 16px;
      margin-bottom: 16px;
    }
    .galactic-viz-grid > * {
      min-width: 0;
    }
    .radar-wrapper {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 12px;
    }
    .radar-canvas {
      width: 100%;
      max-width: 440px;
      aspect-ratio: 1 / 1;
      background: var(--bg-inset);
      border-radius: 2px;
      border: 1px solid var(--border-hairline);
      display: block;
      margin: 0 auto;
    }
    .radar-legend {
      display: flex;
      flex-wrap: wrap;
      gap: 8px 12px;
      font-size: 0.76rem;
      color: var(--text-secondary);
      justify-content: center;
    }
    .legend-item {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .legend-color {
      width: 12px;
      height: 12px;
      border-radius: 2px;
    }
    .telemetry-card {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 12px;
      margin-bottom: 12px;
    }
    .replay-telemetry-header {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 8px;
    }
    .window-status-badge {
      padding: 2px 8px;
      border-radius: 2px;
      font-family: var(--font-mono);
      font-size: 0.74rem;
      font-weight: 500;
      white-space: nowrap;
      flex-shrink: 0;
      background: var(--bg-surface);
      color: var(--text-secondary);
      border: 1px solid var(--border-hairline);
    }
    .window-status-badge.is-open {
      background: rgba(78, 159, 118, 0.14);
      color: var(--status-ok);
      border-color: rgba(78, 159, 118, 0.45);
    }
    .window-status-badge.is-blocked {
      background: var(--bg-surface);
      color: var(--text-secondary);
      border-color: var(--border-hairline);
    }
    .decoded-preview-box {
      display: none;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      border-radius: 2px;
      padding: 8px 12px;
      margin-bottom: 12px;
    }
    .replay-telemetry-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
      font-size: 0.85rem;
    }
    .replay-telemetry-grid .telemetry-item {
      display: flex;
      flex-direction: column;
      min-width: 0;
    }
    .replay-telemetry-grid .telemetry-label {
      font-size: 0.72rem;
      color: var(--text-muted);
    }
    .replay-telemetry-grid .telemetry-val {
      font-weight: 600;
      color: var(--text-primary);
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.95rem;
    }
    .spectrogram-wrapper {
      position: relative;
      cursor: crosshair;
      border-radius: 2px;
      overflow: hidden;
      border: 1px solid var(--border-hairline);
      background: var(--bg-inset);
    }
    .spectrogram-wrapper img {
      width: 100%;
      display: block;
      height: auto;
    }
    .spectrogram-cursor {
      position: absolute;
      top: 0;
      bottom: 0;
      width: 2px;
      background: var(--status-err);
      pointer-events: none;
      left: 0%;
      transition: left 50ms linear;
    }
    .clipper-card {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      border-radius: 2px;
      padding: 12px;
      margin-top: 12px;
    }
    .clipper-title {
      font-family: var(--font-mono);
      font-size: 0.8rem;
      font-weight: 600;
      color: var(--accent);
      margin-bottom: 8px;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .clipper-controls {
      display: flex;
      flex-direction: column;
      gap: 8px;
      margin-bottom: 8px;
    }
    .clipper-inputs-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }
    .clipper-input-group {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 0.82rem;
      background: var(--bg-surface);
      padding: 4px 8px;
      border-radius: 2px;
      border: 1px solid var(--border-hairline);
    }
    .clipper-input-group input[type="number"] {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      color: var(--text-primary);
      padding: 4px 8px;
      border-radius: 2px;
      width: 56px;
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      flex: 1;
    }
    .btn-auto-window {
      background: var(--bg-surface);
      color: var(--text-primary);
      font-family: var(--font-mono);
      font-weight: 500;
      width: 100%;
      min-height: 36px;
      padding: 8px 12px;
      border-radius: 2px;
      border: 1px solid var(--border-strong);
      font-size: 0.78rem;
      cursor: pointer;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument);
    }
    .btn-auto-window:hover {
      background: var(--bg-elevated);
      border-color: var(--accent);
      color: var(--accent);
    }
    .btn-generate-gif {
      background: var(--status-ok);
      color: var(--bg-inset);
      font-family: var(--font-mono);
      font-weight: 600;
      width: 100%;
      min-height: 36px;
      padding: 8px 12px;
      border-radius: 2px;
      font-size: 0.84rem;
      cursor: pointer;
      border: 1px solid var(--status-ok);
      transition: opacity 160ms var(--ease-instrument);
    }
    .btn-generate-gif:hover { opacity: 0.92; }
    .btn-generate-gif:active { opacity: 0.85; }
    .btn-sm {
      background: var(--bg-surface);
      color: var(--text-secondary);
      border: 1px solid var(--border-hairline);
      padding: 4px 8px;
      min-height: 28px;
      border-radius: 2px;
      font-family: var(--font-mono);
      font-size: 0.74rem;
      font-weight: 500;
      cursor: pointer;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument);
    }
    .btn-sm:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
      color: var(--text-primary);
    }
    .btn-primary-instrument {
      background: var(--accent);
      color: var(--bg-inset);
      border-color: var(--accent);
      font-weight: 600;
    }
    .btn-primary-instrument:hover {
      background: var(--accent);
      color: var(--bg-inset);
      opacity: 0.92;
    }
    .progress-bar-container {
      margin-top: 8px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      overflow: hidden;
      height: 8px;
      display: none;
    }
    .progress-bar-fill {
      height: 100%;
      background: var(--status-ok);
      width: 0%;
    }

    /* Backup & Restore Layout */
    .backup-stats-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 12px;
      font-size: 0.84rem;
      color: var(--text-secondary);
    }
    .archive-actions-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 20px;
      padding-top: 4px;
    }
    @media (max-width: 760px) {
      .archive-actions-grid {
        grid-template-columns: minmax(0, 1fr);
      }
    }
    .archive-action-box {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 12px;
      min-width: 0;
      max-width: 100%;
      overflow: hidden;
    }
    .restore-input-row {
      display: flex;
      gap: 8px;
      align-items: center;
      margin-bottom: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }
    #restoreFileInput {
      width: 100%;
      min-width: 0;
      max-width: 100%;
    }
    .calendar-main,
    .calendar-details-panel,
    .calendar-cell {
      min-width: 0;
    }
    .stats-span-2 {
      grid-column: span 2;
    }

    /* Responsive Mobile Optimizations (< 640px) */
    @media (max-width: 640px) {
      body {
        padding: 0;
        padding-top: env(safe-area-inset-top, 0px);
        padding-bottom: max(60px, env(safe-area-inset-bottom, 60px));
        padding-left: env(safe-area-inset-left, 0px);
        padding-right: env(safe-area-inset-right, 0px);
      }
      .btn-label-long { display: none; }
      .btn-label-short { display: inline; }
      .modal-title-long { display: none; }
      .modal-title-short { display: inline; }
      header {
        position: static;
        flex-direction: column;
        align-items: stretch;
        gap: 8px;
        padding: 12px;
        padding-top: max(12px, env(safe-area-inset-top));
      }
      .header-title-block {
        justify-content: space-between;
        gap: 4px 8px;
        min-width: 0;
      }
      h1 {
        font-size: 1.08rem;
      }
      .header-actions {
        display: grid;
        grid-template-columns: 1fr 1fr;
        gap: 8px;
        width: 100%;
      }
      .header-actions .btn-refresh {
        padding: 8px 12px;
        font-size: 0.78rem;
        font-weight: 600;
        text-align: center;
        white-space: nowrap;
        min-height: 38px;
        display: flex;
        align-items: center;
        justify-content: center;
      }
      .header-actions .btn-reload {
        border-color: var(--accent);
      }
      .workspace-shell {
        padding: 12px;
      }
      #wsConsole {
        padding-right: 18px;
      }
      .workspace-panel {
        padding: 12px;
        min-width: 0;
        max-width: 100%;
        overflow: hidden;
      }
      .toolbar-section {
        padding: 12px;
        gap: 10px;
        margin-bottom: 16px;
        min-width: 0;
        max-width: 100%;
      }
      .filter-chips, .filter-chips-mobile {
        display: flex;
        gap: 6px;
        overflow-x: auto;
        flex-wrap: nowrap;
        padding-bottom: 4px;
        -webkit-overflow-scrolling: touch;
        scrollbar-width: none;
      }
      .filter-chips::-webkit-scrollbar, .filter-chips-mobile::-webkit-scrollbar {
        display: none;
      }
      .chip {
        padding: 6px 12px;
        font-size: 0.78rem;
        white-space: nowrap;
        flex-shrink: 0;
      }
      .chip.chip-toggle {
        margin-left: 0;
      }
      .chip-group-toggles {
        margin-left: 0;
        flex-wrap: nowrap;
        flex-shrink: 0;
      }
      .filter-controls {
        flex-direction: column;
        align-items: stretch;
      }
      .filter-search-wrap,
      .filter-select,
      .filter-reset-btn {
        width: 100%;
        max-width: 100%;
        min-width: 0;
      }
      .stats-minibar {
        padding: 12px;
        min-width: 0;
        max-width: 100%;
        overflow: hidden;
      }
      .stats-kpis {
        gap: 6px 12px;
      }
      .stats-details-panel.open {
        grid-template-columns: minmax(0, 1fr);
      }
      .stats-trend-bars {
        gap: 4px;
      }
      .filter-options {
        flex-direction: column;
        align-items: flex-start;
        gap: 6px;
      }
      .filter-active-summary {
        overflow-wrap: anywhere;
      }
      .matched-count {
        font-size: 0.75rem;
      }
      .card-header {
        flex-direction: column;
        align-items: stretch;
        gap: 10px;
        padding: 12px;
      }
      .sat-name {
        font-size: 1.02rem;
      }
      .sat-header-right {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 8px;
        width: 100%;
        padding-top: 8px;
        border-top: 1px dashed var(--border-hairline);
      }
      .sat-header-right .badge-status {
        order: -1;
        margin-left: auto;
        font-size: 0.72rem;
      }
      .sat-header-right .btn-replay,
      .sat-header-right .btn-grafana {
        flex: 1 1 calc(50% - 4px);
        min-width: 120px;
        padding: 8px 8px;
        font-size: 0.78rem;
        min-height: 38px;
      }
      .card-body {
        padding: 12px;
        gap: 12px;
      }
      .telemetry-panel .telemetry-grid {
        grid-template-columns: minmax(0, 1fr);
        gap: 8px;
      }
      .telemetry-item {
        flex-direction: row;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 6px;
        padding: 8px 10px;
      }
      .telemetry-label-row {
        flex-shrink: 0;
      }
      .telemetry-val {
        margin-top: 0;
        text-align: right;
        font-size: 0.85rem;
        word-break: normal;
        overflow-wrap: anywhere;
        min-width: 0;
      }
      .file-row, .file-row-mobile {
        flex-direction: column;
        align-items: stretch;
        gap: 8px;
        padding: 10px;
      }
      .file-info {
        width: 100%;
        align-items: flex-start;
      }
      .file-row .file-name {
        white-space: normal;
        word-break: break-all;
        overflow-wrap: anywhere;
        font-size: 0.78rem;
        line-height: 1.35;
        width: 100%;
      }
      .file-row .file-actions {
        display: flex;
        justify-content: flex-end;
        gap: 8px;
        width: 100%;
        flex-wrap: wrap;
      }
      .file-row .action-btn {
        flex: 1 1 auto;
        min-width: 90px;
        max-width: 140px;
        justify-content: center;
        padding: 7px 10px;
        font-size: 0.78rem;
        min-height: 36px;
      }
      .modal {
        padding: 8px;
      }
      .modal-box {
        max-height: 94vh;
        border-radius: 2px;
      }
      .modal-header {
        padding: 10px 12px;
      }
      .modal-title {
        font-size: 0.88rem;
      }
      .modal-body {
        padding: 10px;
      }
      .modal-footer {
        padding: 10px 14px;
      }
      .modal-footer .copy-btn {
        width: 100%;
        min-height: 42px;
        font-size: 0.88rem;
        font-weight: 600;
        padding: 10px;
        display: flex;
        align-items: center;
        justify-content: center;
      }
      .radar-canvas {
        max-width: 280px;
      }
      .radar-wrapper {
        gap: 8px;
      }
      .radar-legend {
        font-size: 0.72rem;
        gap: 6px;
      }
      .replay-telemetry-grid {
        gap: 6px;
        font-size: 0.8rem;
      }
      .clipper-inputs-grid {
        grid-template-columns: 1fr;
        gap: 6px;
      }
      .clipper-input-group {
        padding: 6px 8px;
      }
      .clipper-input-group input[type="number"] {
        padding: 6px;
        font-size: 0.9rem;
        min-width: 0;
        width: 0;
        flex: 1 1 40px;
      }
      .galactic-viz-grid {
        grid-template-columns: minmax(0, 1fr);
      }
      .galactic-panel-card {
        padding: 12px;
        min-width: 0;
        max-width: 100%;
        overflow: hidden;
      }
    }
    html, body {
      overflow-x: clip;
      max-width: 100%;
    }
    .timeline-scrubber {
      touch-action: none;
    }
    .accordion-content pre.code-block,
    .modal-body pre.code-block {
      max-width: 100%;
      overflow-x: auto;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }
    .packet-preview-line {
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .orbit-map-stage {
      position: relative;
      width: 100%;
    }
    .orbit-map-canvas-frame {
      position: relative;
      width: 100%;
      aspect-ratio: 2 / 1;
      height: auto;
      max-height: 60vh;
      background: var(--bg-inset);
      border-radius: 2px;
      overflow: hidden;
      border: 1px solid var(--border-hairline);
    }
    .orbit-map-overlay-telemetry {
      position: absolute;
      top: 12px;
      left: 12px;
      pointer-events: none;
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.75rem;
      color: var(--text-secondary);
      background: rgba(20, 20, 19, 0.9);
      padding: 8px 12px;
      border-radius: 2px;
      border: 1px solid var(--border-hairline);
    }
    .orbit-map-overlay-legend {
      position: absolute;
      bottom: 12px;
      left: 12px;
      pointer-events: none;
      font-family: var(--font-mono);
      font-size: 0.72rem;
      color: var(--text-primary);
      background: rgba(20, 20, 19, 0.9);
      padding: 8px 12px;
      border-radius: 2px;
      border: 1px solid var(--border-hairline);
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
    }
    .cal-quality-badge {
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 2px 8px;
      border-radius: 2px;
      font-weight: 500;
      border: 1px solid var(--border-hairline);
      background: var(--bg-inset);
      color: var(--text-secondary);
    }
    .cal-quality-badge.is-excellent {
      color: var(--status-ok);
      border-color: rgba(78, 159, 118, 0.45);
      background: rgba(78, 159, 118, 0.12);
    }
    .cal-quality-badge.is-good {
      color: var(--accent);
      border-color: rgba(224, 122, 56, 0.45);
      background: rgba(224, 122, 56, 0.12);
    }
    .galactic-panel-card {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 16px;
      display: flex;
      flex-direction: column;
    }
    .galactic-subbox {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 12px;
    }
    .galactic-insight-card {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      border-radius: 2px;
      padding: 12px 16px;
      margin-bottom: 16px;
    }
    .galactic-error-banner {
      display: none;
      background: rgba(201, 83, 75, 0.12);
      border: 1px solid var(--status-err);
      border-radius: 2px;
      padding: 12px 16px;
      margin-bottom: 16px;
      color: var(--text-primary);
      font-size: 0.84rem;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
    }
    .galactic-scale-row {
      display: flex;
      align-items: flex-start;
      gap: 8px;
    }
    .galactic-scale-label {
      font-family: var(--font-mono);
      font-weight: 500;
      white-space: nowrap;
    }
    @media (max-width: 900px) {
      .calendar-container {
        grid-template-columns: minmax(0, 1fr) !important;
      }
    }
    @media (max-width: 900px) and (max-height: 520px) {
      header {
        position: static !important;
        padding: 8px 12px !important;
      }
      .orbit-map-canvas-frame {
        max-height: none;
      }
    }
    @media (max-width: 640px) {
      header {
        padding: 8px 12px;
        padding-top: max(8px, env(safe-area-inset-top));
        gap: 8px;
      }
      .workspace-nav {
        display: flex !important;
        flex-wrap: nowrap !important;
        overflow-x: auto !important;
        -webkit-overflow-scrolling: touch;
        scrollbar-width: none;
        gap: 6px !important;
        width: 100%;
        padding-bottom: 2px;
      }
      .workspace-nav::-webkit-scrollbar {
        display: none;
      }
      .ws-tab-btn {
        flex: 0 0 auto !important;
        white-space: nowrap;
        min-height: 36px;
        padding: 6px 10px !important;
        font-size: 0.72rem !important;
      }
      .stats-summary-row {
        flex-wrap: wrap;
        gap: 8px;
      }
      .stats-kpis {
        display: flex;
        flex-wrap: wrap;
        gap: 6px 12px;
      }
      .stats-details-panel {
        grid-template-columns: minmax(0, 1fr) !important;
      }
      .stats-sat-table,
      .stats-sat-table thead,
      .stats-sat-table tbody,
      .stats-sat-table tr,
      .stats-sat-table td {
        display: block;
      }
      .stats-sat-table {
        min-width: 0;
        width: 100%;
        font-size: 0.74rem;
      }
      .stats-sat-table thead {
        display: none;
      }
      .stats-sat-table tbody {
        display: flex;
        flex-direction: column;
        gap: 8px;
      }
      .stats-sat-table tr.stats-sat-row {
        display: grid;
        grid-template-columns: minmax(0, 1fr) auto;
        grid-template-areas:
          "sat next"
          "rate next"
          "out next"
          "el next";
        gap: 2px 8px;
        padding: 8px;
        background: var(--bg-surface);
        border: 1px solid var(--border-hairline);
        border-radius: 2px;
        align-items: center;
      }
      .stats-sat-table td {
        padding: 0;
        border-bottom: none;
        white-space: normal;
        min-width: 0;
      }
      .stats-sat-table td:nth-child(1) { grid-area: sat; font-size: 0.8rem; overflow-wrap: anywhere; }
      .stats-sat-table td:nth-child(2) { grid-area: rate; color: var(--text-secondary); font-size: 0.74rem; }
      .stats-sat-table td:nth-child(3) { grid-area: out; color: var(--text-muted); font-size: 0.72rem; }
      .stats-sat-table td:nth-child(4) { grid-area: el; color: var(--text-muted); font-size: 0.72rem; }
      .stats-sat-table td:nth-child(4)::before { content: "平均仰角 "; }
      .stats-sat-table td:nth-child(5) { grid-area: next; align-self: center; }
      .filter-chips,
      .filter-chips-mobile {
        gap: 6px;
      }
      .filter-chips .chip,
      .chip-group-toggles {
        flex-shrink: 0;
      }
      .filter-chips .chip {
        min-height: 36px;
        display: inline-flex;
        align-items: center;
      }
      .filter-search-wrap {
        flex: 1 1 100%;
        width: 100%;
      }
      .filter-search-input,
      .filter-select,
      .filter-reset-btn {
        min-height: 40px;
        font-size: 16px;
      }
      .timeline-scrubber {
        width: 24px !important;
        right: max(2px, env(safe-area-inset-right)) !important;
        top: 148px !important;
        bottom: max(76px, calc(64px + env(safe-area-inset-bottom))) !important;
      }
      .timeline-floating-pill {
        right: 32px !important;
        max-width: calc(100vw - 44px);
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }
      .sat-header-right {
        justify-content: flex-start;
        gap: 6px;
      }
      .btn-replay,
      .btn-grafana {
        min-height: 38px;
        padding: 6px 12px;
      }
      .cubesat-telemetry-hud {
        grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
        gap: 8px !important;
      }
      .orbit-tab-btn {
        flex: 1 1 140px;
        min-height: 40px;
        font-size: 0.74rem;
      }
      .calendar-grid {
        grid-template-columns: repeat(7, minmax(0, 1fr)) !important;
        gap: 3px !important;
      }
      .calendar-cell {
        min-height: 48px !important;
        padding: 4px 2px !important;
      }
      .orbit-map-stage {
        display: flex;
        flex-direction: column;
        gap: 6px;
      }
      .orbit-map-canvas-frame {
        max-height: none;
        aspect-ratio: 16 / 10;
      }
      .orbit-map-overlay-telemetry,
      .orbit-map-overlay-legend {
        position: static !important;
        width: 100%;
        box-sizing: border-box;
        pointer-events: auto;
      }
      .orbit-map-overlay-legend {
        gap: 6px 10px !important;
      }
      .orbit-controller-actions .btn-refresh {
        min-height: 38px;
      }
      .galactic-toggle-btn {
        min-height: 34px !important;
        padding: 4px 10px !important;
      }
      .galactic-spectrum-stage {
        aspect-ratio: 16 / 10 !important;
        min-height: 220px !important;
      }
      .galactic-drift-stage {
        aspect-ratio: 16 / 9 !important;
        min-height: 190px !important;
      }
      .galactic-scale-row {
        flex-direction: column;
        gap: 2px;
      }
      .galactic-scale-label {
        white-space: normal;
      }
      .modal {
        padding: 8px !important;
      }
      .modal-box,
      .modal-box-large {
        width: 100% !important;
        max-width: 100% !important;
        max-height: 92vh;
        max-height: 92dvh;
        display: flex;
        flex-direction: column;
        overflow: hidden;
      }
      .modal-body {
        overflow-y: auto;
        -webkit-overflow-scrolling: touch;
        flex: 1 1 auto;
        min-height: 0;
        padding: 12px;
      }
      .modal-header,
      .modal-footer {
        flex-shrink: 0;
        padding: 10px 12px;
      }
      .radar-canvas {
        max-width: min(100%, 360px) !important;
        width: 100%;
        height: auto;
        aspect-ratio: 1 / 1;
      }
      .clipper-inputs-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
        gap: 8px;
      }
      .clipper-input-group input {
        font-size: 16px;
        min-height: 38px;
      }
      .clipper-card .btn-sm,
      .speed-chip,
      .btn-auto-window,
      .btn-generate-gif,
      #btnPlayPause {
        min-height: 40px;
      }
      #backupModal .action-btn {
        min-height: 42px;
        display: inline-flex;
        align-items: center;
        justify-content: center;
      }
    }
    @media (max-width: 420px) {
      .galactic-mini-grid {
        grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)) !important;
      }
      .clipper-inputs-grid {
        grid-template-columns: 1fr !important;
      }
    }
    /* AI 欠損補完リコンストラクションパネル */
    .badge-inpainted {
      color: var(--status-ok);
      border-color: rgba(78, 159, 118, 0.45);
      background: rgba(78, 159, 118, 0.12);
    }
    .inpaint-panel {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--status-ok);
      border-radius: 2px;
      overflow: hidden;
      margin-top: 4px;
    }
    .inpaint-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      padding: 8px 10px;
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border-hairline);
    }
    .inpaint-title-group {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      min-width: 0;
    }
    .inpaint-title {
      font-family: var(--font-mono);
      font-size: 0.74rem;
      font-weight: 600;
      color: var(--status-ok);
      letter-spacing: 0.02em;
    }
    .inpaint-model-tag {
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 1px 6px;
      border-radius: 2px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      color: var(--text-secondary);
    }
    .inpaint-tier-tag {
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 1px 6px;
      border-radius: 2px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      color: var(--accent);
      font-weight: 600;
    }
    .inpaint-tabs {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px;
    }
    .inpaint-tab-btn {
      background: var(--bg-inset);
      color: var(--text-secondary);
      border: 1px solid var(--border-hairline);
      border-radius: 2px;
      padding: 3px 8px;
      min-height: 28px;
      font-family: var(--font-mono);
      font-size: 0.72rem;
      font-weight: 500;
      cursor: pointer;
      transition: background-color 160ms var(--ease-instrument), border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument);
    }
    .inpaint-tab-btn:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
      color: var(--text-primary);
    }
    .inpaint-tab-btn.active {
      background: var(--accent);
      border-color: var(--accent);
      color: var(--bg-inset);
      font-weight: 600;
    }
    .inpaint-zoom-btn {
      background: var(--bg-inset);
      color: var(--text-primary);
      border: 1px solid var(--border-strong);
      border-radius: 2px;
      padding: 3px 8px;
      min-height: 28px;
      font-family: var(--font-mono);
      font-size: 0.72rem;
      font-weight: 500;
      cursor: pointer;
      transition: border-color 160ms var(--ease-instrument), color 160ms var(--ease-instrument), background-color 160ms var(--ease-instrument);
    }
    .inpaint-zoom-btn:hover {
      border-color: var(--accent);
      color: var(--accent);
      background: var(--bg-elevated);
    }
    .inpaint-stage {
      background: var(--bg-inset);
    }
    .inpaint-compare-inner {
      position: relative;
      width: 100%;
      overflow: hidden;
      background: var(--bg-inset);
    }
    .inpaint-img-base {
      display: block;
      width: 100%;
      height: auto;
      max-height: 420px;
      object-fit: contain;
    }
    .inpaint-img-before {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: contain;
      clip-path: inset(0 50% 0 0);
      pointer-events: none;
    }
    .inpaint-divider {
      position: absolute;
      top: 0;
      bottom: 0;
      left: 50%;
      width: 2px;
      background: var(--accent);
      pointer-events: none;
    }
    .inpaint-corner-label {
      position: absolute;
      top: 6px;
      background: rgba(14, 14, 13, 0.85);
      border: 1px solid var(--border-hairline);
      color: var(--text-primary);
      font-family: var(--font-mono);
      font-size: 0.72rem;
      padding: 2px 6px;
      border-radius: 2px;
      pointer-events: none;
    }
    .inpaint-corner-left {
      left: 8px;
      color: var(--text-secondary);
    }
    .inpaint-corner-right {
      right: 8px;
      color: var(--status-ok);
    }
    .inpaint-slider-bar {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 8px 10px;
      background: var(--bg-surface);
      border-top: 1px solid var(--border-hairline);
      border-bottom: 1px solid var(--border-hairline);
      font-family: var(--font-mono);
      font-size: 0.72rem;
      color: var(--text-secondary);
    }
    .inpaint-slider-bar > span {
      white-space: nowrap;
      flex-shrink: 0;
    }
    .inpaint-slider-range {
      flex: 1;
      min-width: 0;
      accent-color: var(--accent);
      cursor: ew-resize;
      height: 20px;
    }
    .inpaint-slider-val {
      min-width: 40px;
      text-align: right;
      color: var(--accent);
      font-variant-numeric: tabular-nums;
    }
    .inpaint-single-wrap {
      position: relative;
      text-align: center;
      background: var(--bg-inset);
    }
    .inpaint-single-img {
      width: 100%;
      height: auto;
      max-height: 420px;
      object-fit: contain;
      display: block;
      cursor: pointer;
    }
    .inpaint-meta-strip {
      display: flex;
      flex-wrap: wrap;
      gap: 6px 14px;
      padding: 6px 10px;
      background: var(--bg-surface);
      border-top: 1px solid var(--border-hairline);
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
      font-size: 0.72rem;
      color: var(--text-secondary);
    }
    .inpaint-meta-cell strong {
      color: var(--text-primary);
      font-weight: 600;
    }
    .inpaint-note {
      padding: 5px 10px;
      font-size: 0.74rem;
      color: var(--text-muted);
      background: var(--bg-inset);
      border-top: 1px solid var(--border-hairline);
    }
    @media (max-width: 640px) {
      .inpaint-header {
        flex-direction: column;
        align-items: flex-start;
      }
      .inpaint-tab-btn,
      .inpaint-zoom-btn {
        min-height: 34px;
        padding: 4px 8px;
      }
    }
    /* 05 / ANALYTICS Workspace */
    /* 07 / ONTOLOGY Workspace */
    .ont-kpi-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 14px;
    }
    @media (max-width: 820px) {
      .ont-kpi-grid { grid-template-columns: 1fr; }
    }
    .ont-kpi-card {
      background: rgba(255, 255, 255, 0.025);
      border: 1px solid var(--border-subtle, rgba(255,255,255,0.1));
      border-radius: 10px;
      padding: 12px 14px;
    }
    .ont-kpi-label {
      font-size: 0.72rem;
      color: var(--text-muted);
      letter-spacing: 0.04em;
      text-transform: uppercase;
      margin-bottom: 6px;
    }
    .ont-kpi-value {
      font-size: 1.15rem;
      font-weight: 700;
      color: var(--text-primary);
    }
    .ont-kpi-sub {
      font-size: 0.75rem;
      color: var(--text-secondary);
      margin-top: 4px;
    }
    .ont-badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 700;
      letter-spacing: 0.04em;
    }
    .ont-badge-pass { background: rgba(74, 222, 128, 0.16); color: #4ade80; border: 1px solid rgba(74, 222, 128, 0.4); }
    .ont-badge-fail { background: rgba(248, 113, 113, 0.16); color: #f87171; border: 1px solid rgba(248, 113, 113, 0.45); }
    .ont-badge-nodata { background: rgba(148, 163, 184, 0.16); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.35); }
    .ont-vv-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }
    @media (max-width: 900px) {
      .ont-vv-grid { grid-template-columns: 1fr; }
    }
    .ont-vv-card {
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid var(--border-subtle, rgba(255,255,255,0.1));
      border-radius: 10px;
      padding: 12px 14px;
    }
    .ont-vv-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 6px;
    }
    .ont-vv-meta {
      font-size: 0.76rem;
      color: var(--text-secondary);
      margin-bottom: 6px;
      line-height: 1.45;
    }
    .ont-vv-action {
      font-size: 0.74rem;
      color: #5c9ead;
      margin-top: 6px;
    }
    .ont-graph-wrap {
      overflow-x: auto;
      background: rgba(18, 20, 24, 0.72);
      border: 1px solid var(--border-subtle, rgba(255,255,255,0.08));
      border-radius: 10px;
      padding: 8px;
    }
    .ont-node-inspector {
      margin-top: 10px;
      padding: 10px 12px;
      background: rgba(255, 255, 255, 0.025);
      border: 1px solid var(--border-subtle, rgba(255,255,255,0.1));
      border-radius: 8px;
      font-size: 0.78rem;
      color: var(--text-secondary);
      line-height: 1.5;
    }
    .analytics-status-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      padding: 10px 14px;
      margin-bottom: 14px;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      font-family: var(--font-mono);
      font-size: 0.78rem;
      color: var(--text-secondary);
    }
    .analytics-grid-2 {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px;
      margin-bottom: 14px;
    }
    .analytics-card {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      padding: 12px 14px;
      min-width: 0;
      max-width: 100%;
    }
    .analytics-card-title {
      font-family: var(--font-mono);
      font-size: 0.8rem;
      font-weight: 600;
      color: var(--text-primary);
      margin-bottom: 10px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px 8px;
    }
    .analytics-card-sub {
      font-size: 0.7rem;
      color: var(--text-muted);
      font-weight: 400;
    }
    .analytics-canvas {
      width: 100%;
      height: auto;
      aspect-ratio: 520 / 240;
      max-height: 240px;
      display: block;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
    }
    .analytics-signal-row {
      display: flex;
      align-items: flex-start;
      flex-wrap: wrap;
      gap: 8px 10px;
      padding: 8px 10px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      margin-bottom: 8px;
      font-size: 0.8rem;
    }
    .analytics-signal-row > div {
      min-width: 0;
      flex: 1 1 200px;
      overflow-wrap: anywhere;
    }
    .analytics-badge-high {
      background: rgba(217, 83, 79, 0.16);
      color: var(--status-err);
      border: 1px solid var(--status-err);
      padding: 2px 6px;
      font-family: var(--font-mono);
      font-size: 0.68rem;
      font-weight: 700;
      white-space: nowrap;
    }
    .analytics-badge-medium {
      background: rgba(212, 160, 57, 0.16);
      color: var(--accent);
      border: 1px solid var(--accent);
      padding: 2px 6px;
      font-family: var(--font-mono);
      font-size: 0.68rem;
      font-weight: 700;
      white-space: nowrap;
    }
    .analytics-table {
      width: 100%;
      border-collapse: collapse;
      font-family: var(--font-mono);
      font-size: 0.74rem;
    }
    .analytics-table th,
    .analytics-table td {
      padding: 6px 8px;
      border-bottom: 1px solid var(--border-hairline);
      text-align: left;
    }
    .analytics-table th {
      color: var(--text-muted);
      font-weight: 600;
    }
    .analytics-lineage-legend {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-bottom: 8px;
      font-family: var(--font-mono);
      font-size: 0.7rem;
      color: var(--text-secondary);
    }
    .analytics-lineage-legend-item {
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }
    .analytics-lineage-dot {
      width: 9px;
      height: 9px;
      border-radius: 2px;
      display: inline-block;
    }
    .analytics-lineage-detail {
      padding: 8px 10px;
      margin-bottom: 8px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      font-family: var(--font-mono);
      font-size: 0.74rem;
      color: var(--text-secondary);
      line-height: 1.45;
    }
    .analytics-lineage-wrap {
      overflow-x: auto;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
    }
    .analytics-lineage-node {
      cursor: pointer;
      transition: opacity 0.15s ease;
    }
    .analytics-lineage-edge {
      fill: none;
      transition: opacity 0.15s ease, stroke 0.15s ease;
    }
    @media (max-width: 900px) {
      .analytics-grid-2 {
        grid-template-columns: minmax(0, 1fr);
      }
    }
    @media (max-width: 640px) {
      .analytics-status-bar {
        padding: 8px 10px;
        font-size: 0.74rem;
      }
      .analytics-card {
        padding: 10px 12px;
      }
      .analytics-table th,
      .analytics-table td {
        white-space: nowrap;
        padding: 5px 6px;
      }
    }
    /* 06 / Meteor HRO Monitor (Single-Viewport Instrument Workbench) */
    .meteor-kpi-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 12px;
    }
    .meteor-kpi-card {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 12px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 4px;
      min-width: 0;
      overflow: hidden;
    }
    .meteor-kpi-label {
      font-size: 0.7rem;
      color: var(--text-secondary);
      line-height: 1.25;
    }
    .meteor-kpi-value {
      font-size: 1.25rem;
      font-weight: 500;
      line-height: 1.15;
      color: var(--text-primary);
      white-space: nowrap;
    }
    .meteor-kpi-sub {
      font-size: 0.7rem;
      color: var(--text-muted);
      line-height: 1.3;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .meteor-stage-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1.12fr);
      gap: 12px;
      margin-bottom: 12px;
      align-items: stretch;
    }
    .meteor-grid-2 {
      display: grid;
      grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr);
      gap: 16px;
      margin-bottom: 16px;
      align-items: stretch;
    }
    .meteor-workbench-grid {
      display: grid;
      grid-template-columns: minmax(292px, 316px) minmax(0, 1fr);
      gap: 12px;
      margin-bottom: 16px;
      align-items: stretch;
    }
    .meteor-event-sidebar {
      display: flex;
      flex-direction: column;
      max-height: 644px;
    }
    .meteor-replay-bar {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 8px 12px;
      margin-bottom: 8px;
    }
    .meteor-replay-btn {
      background: var(--bg-elevated);
      color: var(--text-primary);
      border: 1px solid var(--border-strong);
      border-radius: 4px;
      height: 28px;
      padding: 0 12px;
      font-size: 0.73rem;
      font-weight: 500;
      cursor: pointer;
      white-space: nowrap;
      transition: border-color 150ms var(--ease-instrument), color 150ms var(--ease-instrument), background-color 150ms var(--ease-instrument);
    }
    .meteor-replay-btn:hover {
      border-color: var(--accent);
      color: var(--accent);
    }
    .meteor-replay-btn.primary {
      background: var(--accent);
      color: #141413;
      border-color: var(--accent);
      font-weight: 600;
    }
    .meteor-replay-btn.primary:hover {
      color: #141413;
      opacity: 0.9;
    }
    .meteor-replay-btn.active {
      border-color: var(--accent);
      color: var(--accent);
    }
    .meteor-replay-btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }
    .meteor-detail-charts-grid {
      display: grid;
      grid-template-columns: minmax(0, 1.12fr) minmax(0, 1fr);
      gap: 12px;
    }
    .meteor-card {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 12px;
      display: flex;
      flex-direction: column;
      min-width: 0;
      max-width: 100%;
    }
    .meteor-workbench-grid > *,
    .meteor-stage-grid > *,
    .meteor-grid-2 > *,
    .meteor-detail-charts-grid > *,
    .meteor-event-insight > *,
    .meteor-bg-grid > *,
    .meteor-station-guide > *,
    .meteor-trivia-grid > * {
      min-width: 0;
    }
    .meteor-card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      min-height: 28px;
      margin-bottom: 8px;
    }
    .meteor-card-title {
      font-size: 0.875rem;
      font-weight: 500;
      color: var(--text-primary);
      white-space: nowrap;
    }
    .meteor-stage-controls {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
    }
    .meteor-live-status {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 0.75rem;
      color: var(--text-secondary);
      white-space: nowrap;
    }
    .meteor-live-dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--status-ok);
      flex-shrink: 0;
    }
    .meteor-live-status.alert {
      color: var(--accent);
    }
    .meteor-live-status.alert .meteor-live-dot {
      background: var(--accent);
    }
    .meteor-legend-row {
      display: inline-flex;
      align-items: center;
      gap: 12px;
      font-size: 0.75rem;
      color: var(--text-secondary);
      white-space: nowrap;
    }
    .meteor-legend-item {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .meteor-legend-dot {
      width: 8px;
      height: 8px;
      border-radius: 2px;
      flex-shrink: 0;
    }
    .meteor-station-tabs {
      display: inline-flex;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 2px;
      gap: 2px;
      flex-shrink: 0;
      max-width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
    }
    .meteor-station-btn {
      background: transparent;
      color: var(--text-secondary);
      border: 1px solid transparent;
      border-radius: 2px;
      padding: 4px 8px;
      font-size: 0.75rem;
      line-height: 1.2;
      cursor: pointer;
      white-space: nowrap;
      transition: background-color 150ms var(--ease-instrument), color 150ms var(--ease-instrument), border-color 150ms var(--ease-instrument);
    }
    .meteor-station-btn:hover {
      color: var(--text-primary);
    }
    .meteor-station-btn.active {
      background: var(--bg-elevated);
      color: var(--text-primary);
      border-color: var(--border-strong);
      box-shadow: inset 0 -2px 0 var(--accent);
    }
    .meteor-canvas-wrap {
      width: 100%;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      overflow: hidden;
    }
    .meteor-canvas-wrap canvas {
      display: block;
      width: 100%;
    }
    .meteor-stage-canvas {
      height: 204px;
    }
    .meteor-chart-canvas {
      height: 208px;
    }
    .meteor-wf-canvas {
      height: 148px;
    }
    .meteor-env-canvas {
      height: 148px;
    }
    .meteor-stage-note {
      font-size: 0.72rem;
      color: var(--text-muted);
      margin-top: 4px;
      line-height: 1.35;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .meteor-event-list {
      flex: 1;
      min-height: 0;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 8px;
      padding-right: 4px;
    }
    .meteor-event-item {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid transparent;
      border-radius: 4px;
      padding: 8px 12px;
      cursor: pointer;
      transition: border-color 150ms var(--ease-instrument), background-color 150ms var(--ease-instrument);
    }
    .meteor-event-item:hover {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
    }
    .meteor-event-item.active {
      background: var(--bg-elevated);
      border-color: var(--border-strong);
      border-left-color: var(--accent);
    }
    .meteor-event-check {
      accent-color: var(--accent);
      width: 14px;
      height: 14px;
      cursor: pointer;
      flex-shrink: 0;
    }
    .meteor-gif-footer {
      margin-top: 8px;
      padding-top: 8px;
      border-top: 1px solid var(--border-hairline);
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .meteor-gif-actions {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    .meteor-gif-mini-btn {
      background: var(--bg-inset);
      color: var(--text-secondary);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      height: 24px;
      padding: 0 8px;
      font-size: 0.72rem;
      cursor: pointer;
      white-space: nowrap;
      transition: border-color 150ms var(--ease-instrument), color 150ms var(--ease-instrument);
    }
    .meteor-gif-mini-btn:hover {
      border-color: var(--border-strong);
      color: var(--text-primary);
    }
    .meteor-gif-export-btn {
      width: 100%;
      background: var(--bg-elevated);
      color: var(--text-primary);
      border: 1px solid var(--accent);
      border-radius: 4px;
      height: 32px;
      padding: 0 12px;
      font-size: 0.75rem;
      font-weight: 500;
      cursor: pointer;
      transition: background-color 150ms var(--ease-instrument), color 150ms var(--ease-instrument);
    }
    .meteor-gif-export-btn:hover {
      background: var(--accent);
      color: #141413;
    }
    .meteor-gif-export-btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }
    .meteor-gif-progress {
      display: none;
      flex-direction: column;
      gap: 4px;
    }
    .meteor-gif-bar-bg {
      width: 100%;
      height: 4px;
      background: var(--bg-inset);
      border-radius: 2px;
      overflow: hidden;
    }
    .meteor-gif-bar-fill {
      height: 100%;
      width: 0%;
      background: var(--accent);
    }
    .meteor-gif-quality-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    .meteor-time-bar {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 6px;
      padding: 10px 12px;
      margin-bottom: 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .meteor-time-controls {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .meteor-time-label {
      font-size: 0.74rem;
      color: var(--text-secondary);
      white-space: nowrap;
    }
    .meteor-rec-row {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .meteor-rec-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: var(--bg-inset);
      color: var(--text-primary);
      border: 1px solid var(--border-hairline);
      border-radius: 999px;
      padding: 4px 10px;
      font-size: 0.72rem;
      cursor: pointer;
      transition: border-color 150ms var(--ease-instrument), background-color 150ms var(--ease-instrument);
    }
    .meteor-rec-chip:hover {
      border-color: var(--accent);
      background: var(--bg-elevated);
    }
    .meteor-rec-chip.active {
      border-color: var(--accent);
      background: rgba(224, 122, 56, 0.16);
    }
    .meteor-rec-tag {
      color: var(--accent);
      font-weight: 600;
    }
    .meteor-badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 2px 8px;
      border-radius: 4px;
      font-size: 0.72rem;
      font-weight: 500;
      background: var(--bg-canvas);
      border: 1px solid var(--border-hairline);
      color: var(--text-secondary);
      white-space: nowrap;
    }
    .meteor-badge::before {
      content: "";
      width: 6px;
      height: 6px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .meteor-badge-short::before {
      background: #5c9ead;
    }
    .meteor-badge-long::before {
      background: var(--status-warn);
    }
    .meteor-badge-head::before {
      background: var(--status-err);
    }
    .meteor-detail-meta {
      font-size: 0.72rem;
      color: var(--text-secondary);
      margin-bottom: 8px;
      line-height: 1.4;
    }
    .meteor-audio-bar {
      display: flex;
      align-items: center;
      gap: 12px;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 8px 12px;
      margin-bottom: 6px;
    }
    .meteor-audio-guide {
      font-size: 0.7rem;
      color: var(--text-muted);
      line-height: 1.35;
      margin-bottom: 8px;
    }
    .meteor-audio-play-btn {
      background: var(--bg-elevated);
      color: var(--text-primary);
      border: 1px solid var(--border-strong);
      border-radius: 4px;
      height: 32px;
      padding: 0 12px;
      font-size: 0.75rem;
      font-weight: 500;
      cursor: pointer;
      white-space: nowrap;
      transition: border-color 150ms var(--ease-instrument), color 150ms var(--ease-instrument);
    }
    .meteor-audio-play-btn:hover {
      border-color: var(--accent);
      color: var(--accent);
    }
    .meteor-audio-play-btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }
    .meteor-audio-seek {
      flex: 1;
      height: 4px;
      background: var(--bg-elevated);
      border-radius: 2px;
      cursor: pointer;
      position: relative;
      overflow: hidden;
    }
    .meteor-audio-seek-fill {
      height: 100%;
      width: 0%;
      background: var(--accent);
    }
    .meteor-audio-time {
      font-size: 0.75rem;
      color: var(--text-secondary);
      white-space: nowrap;
      min-width: 76px;
      text-align: right;
    }
    .meteor-audio-dl {
      font-size: 0.75rem;
      color: var(--text-muted);
      text-decoration: none;
      padding: 4px 8px;
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      white-space: nowrap;
    }
    .meteor-audio-dl:hover {
      color: var(--text-primary);
      border-color: var(--border-strong);
    }
    .meteor-sub-label {
      font-size: 0.72rem;
      color: var(--text-secondary);
      margin-bottom: 4px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 2px 8px;
    }
    .meteor-select {
      background: var(--bg-inset);
      color: var(--text-primary);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      height: 28px;
      padding: 0 8px;
      font-size: 0.75rem;
    }
    .meteor-insight-strip {
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-left: 2px solid var(--accent);
      border-radius: 4px;
      padding: 12px 16px;
      margin-bottom: 16px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .meteor-insight-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }
    .meteor-insight-tag {
      font-size: 0.72rem;
      color: var(--accent);
      font-weight: 500;
    }
    .meteor-insight-body {
      font-size: 0.8rem;
      color: var(--text-primary);
      line-height: 1.55;
    }
    .meteor-event-insight {
      margin-top: 8px;
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
    }
    .meteor-event-insight-row {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 8px 12px;
      display: flex;
      flex-direction: column;
      gap: 4px;
      font-size: 0.72rem;
      line-height: 1.4;
    }
    .meteor-event-insight-key {
      color: var(--accent);
      font-size: 0.72rem;
      white-space: nowrap;
    }
    .meteor-event-insight-val {
      color: var(--text-secondary);
    }
    .meteor-trivia-section {
      margin-top: 16px;
      background: var(--bg-surface);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 16px;
      min-width: 0;
      max-width: 100%;
    }
    .meteor-seq-wrap {
      width: 100%;
      overflow-x: auto;
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 12px;
    }
    .meteor-bg-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 12px;
    }
    .meteor-bg-card {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 12px 16px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .meteor-bg-label {
      font-size: 0.7rem;
      color: var(--accent);
    }
    .meteor-bg-title {
      font-size: 0.82rem;
      font-weight: 500;
      color: var(--text-primary);
    }
    .meteor-bg-text {
      font-size: 0.76rem;
      color: var(--text-secondary);
      line-height: 1.55;
    }
    .meteor-seq-svg {
      display: block;
      width: 100%;
      min-width: 860px;
      height: auto;
    }
    .meteor-station-guide {
      margin-top: 12px;
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
    }
    .meteor-station-guide-item {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 8px 12px;
      font-size: 0.74rem;
      line-height: 1.45;
    }
    .meteor-station-guide-title {
      color: var(--text-primary);
      font-weight: 500;
      margin-bottom: 2px;
      display: flex;
      justify-content: space-between;
      gap: 8px;
    }
    .meteor-station-guide-desc {
      color: var(--text-secondary);
      font-size: 0.72rem;
    }
    .meteor-trivia-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
    }
    .meteor-visual-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 12px;
    }
    .meteor-visual-card {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 12px;
      min-width: 0;
    }
    .meteor-visual-title {
      font-size: 0.78rem;
      font-weight: 500;
      color: var(--text-primary);
      margin-bottom: 6px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .meteor-visual-svg {
      display: block;
      width: 100%;
      height: auto;
    }
    .meteor-visual-caption {
      font-size: 0.74rem;
      color: var(--text-secondary);
      line-height: 1.55;
      margin-top: 8px;
    }
    .meteor-trivia-card {
      background: var(--bg-inset);
      border: 1px solid var(--border-hairline);
      border-radius: 4px;
      padding: 12px 16px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .meteor-trivia-num {
      font-size: 0.7rem;
      color: var(--accent);
    }
    .meteor-trivia-title {
      font-size: 0.82rem;
      font-weight: 500;
      color: var(--text-primary);
      line-height: 1.35;
    }
    .meteor-trivia-text {
      font-size: 0.76rem;
      color: var(--text-secondary);
      line-height: 1.55;
    }
    @media (max-width: 1120px) {
      .meteor-workbench-grid { grid-template-columns: minmax(0, 1fr); }
      .meteor-event-sidebar { max-height: 260px; }
    }
    @media (max-width: 960px) {
      .meteor-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .meteor-stage-grid, .meteor-grid-2, .meteor-detail-charts-grid, .meteor-event-insight, .meteor-trivia-grid, .meteor-station-guide, .meteor-bg-grid { grid-template-columns: minmax(0, 1fr); }
      .meteor-visual-grid { grid-template-columns: minmax(0, 1fr); }
      .meteor-card-header { flex-wrap: wrap; }
    }
    @media (max-width: 640px) {
      .meteor-kpi-card { padding: 10px; }
      .meteor-kpi-value { font-size: 1.05rem; overflow: hidden; text-overflow: ellipsis; }
      .meteor-card { padding: 10px; }
      .meteor-card-header { gap: 6px 8px; }
      .meteor-card-title { white-space: normal; line-height: 1.35; overflow-wrap: anywhere; }
      .meteor-stage-note { white-space: normal; overflow: visible; text-overflow: clip; overflow-wrap: anywhere; }
      .meteor-replay-bar { padding: 8px; gap: 6px; }
      .meteor-replay-btn { min-height: 34px; padding: 0 10px; }
      .meteor-audio-seek { flex: 1 1 100%; order: 10; height: 8px; margin-top: 2px; }
      .meteor-audio-time { order: 11; min-width: auto; margin-left: auto; }
      .meteor-audio-dl { order: 12; }
      .meteor-gif-actions { flex-wrap: wrap; }
      .meteor-trivia-section { padding: 12px; }
      .meteor-station-guide-title { flex-wrap: wrap; }
      .meteor-stage-canvas { height: 184px; }
      .meteor-chart-canvas { height: 188px; }
    }
  </style>
</head>
<body>
  <header>
    <div class="header-title-block">
      <h1>ベランダ電波観測所</h1>
      <span class="station-meta">35.6895N 139.6917E // AZ 270–090°</span>
      <span class="badge-bucket">S3: __BUCKET__</span>
    </div>
    <nav class="workspace-nav" aria-label="ワークスペース切り替え">
      <button type="button" id="wsTabConsole" class="ws-tab-btn active" onclick="switchWorkspace('console')">01 / 観測一覧</button>
      <button type="button" id="wsTabOrbit" class="ws-tab-btn" onclick="switchWorkspace('orbit')">02 / 軌道・地図</button>
      <button type="button" id="wsTabGalactic" class="ws-tab-btn" onclick="switchWorkspace('galactic')">03 / 銀河 21cm</button>
      <button type="button" id="wsTabArchive" class="ws-tab-btn" onclick="switchWorkspace('archive')">04 / バックアップ</button>
      <button type="button" id="wsTabAnalytics" class="ws-tab-btn" onclick="switchWorkspace('analytics')">05 / 分析・診断</button>
      <button type="button" id="wsTabMeteor" class="ws-tab-btn" onclick="switchWorkspace('meteor')">06 / 流星 HRO</button>
      <button type="button" id="wsTabOntology" class="ws-tab-btn" onclick="switchWorkspace('ontology')">07 / オントロジー</button>
    </nav>
    <div class="header-actions">
      <button type="button" id="btnFuturePassesToggle" class="btn-refresh btn-passes" onclick="openFuturePassesModal()">
        <span class="btn-label-long">24時間予定</span>
        <span class="btn-label-short">24h予定</span>
      </button>
      <button type="button" class="btn-refresh btn-reload" onclick="refreshAllDashboardData()">
        <span class="btn-label-long">更新</span>
        <span class="btn-label-short">更新</span>
      </button>
    </div>
  </header>

  <div class="workspace-shell">
    <!-- 01 / CONSOLE Workspace -->
    <div id="wsConsole" class="workspace-pane active">
      <!-- Inline 24h Future Passes Dock -->
      <section id="futurePassesModal" class="future-passes-dock" aria-label="24時間通過予測">
        <div class="workspace-panel-header">
          <div>
            <span class="workspace-panel-code">24時間予定</span>
            <span class="workspace-panel-title">
              <span class="modal-title-long">北向きベランダ通過予測（今後 24 時間）</span>
              <span class="modal-title-short">通過予測 (24h)</span>
            </span>
          </div>
          <button type="button" class="btn-refresh" onclick="closeFuturePassesModal()">閉じる</button>
        </div>
        <div style="background:var(--bg-inset); border:1px solid var(--border-hairline); border-left:2px solid var(--accent); padding:8px 12px; font-size:0.8rem; margin-bottom:12px; color:var(--text-secondary);">
          <strong style="color:var(--text-primary);">開口窓 (WINDOW):</strong> 方位角 250°–110°（西〜北〜東）、仰角 25°–60°（手すり下限〜上階庇上限）。南側遮蔽を避けた開口窓通過を SGP4 で予測。
        </div>
        <div id="futurePassesList">
          <div style="text-align:center; color:var(--text-secondary); padding:16px;">SGP4 軌道伝搬を計算中...</div>
        </div>
      </section>

      <!-- Observation Stats Minibar -->
      <section id="statsMinibar" class="stats-minibar" aria-label="観測統計サマリー">
        <div class="stats-summary-row">
          <div class="stats-kpis mono-num">
            <span class="stats-kpi-item">観測数: <strong id="statTotalPasses">-</strong></span>
            <span class="stats-kpi-item">復調成功: <strong id="statSuccessRate" class="kpi-accent">-</strong>% (<span id="statSuccessCount">-</span>)</span>
            <span class="stats-kpi-item">パケット: <strong id="statTotalPackets">-</strong></span>
            <span class="stats-kpi-item">画像: <strong id="statTotalImages">-</strong></span>
            <span class="stats-kpi-item">受信時間: <strong id="statTotalHours">-</strong> h</span>
          </div>
          <button type="button" id="statsToggleBtn" class="stats-toggle-btn" onclick="statsToggleDetails()">詳細 +</button>
        </div>
        <div id="statsDetailsPanel" class="stats-details-panel">
          <div class="stats-detail-box">
            <div class="stats-detail-title">
              <span>衛星別実績 (クリックで絞込)</span>
              <span id="statDateRange" class="mono-num" style="color:var(--text-muted); font-weight:normal;"></span>
            </div>
            <div id="statsBySatelliteBody" style="max-height:220px; overflow-x:auto; overflow-y:auto; -webkit-overflow-scrolling:touch;">読み込み中...</div>
          </div>
          <div class="stats-detail-box">
            <div class="stats-detail-title"><span>仰角帯別の復調成功率</span></div>
            <div id="statsByElevationBody">読み込み中...</div>
          </div>
          <div class="stats-detail-box">
            <div class="stats-detail-title">
              <span>直近7日間の推移 (JST)</span>
              <span style="color:var(--text-muted); font-weight:normal; font-size:0.7rem;">成功 / 総数</span>
            </div>
            <div id="statsDailyTrendBody">読み込み中...</div>
          </div>
        </div>
      </section>

      <!-- Filter & Search Toolbar -->
      <div class="toolbar-section">
        <div class="filter-chips">
          <button class="chip active" data-category="all" onclick="setCategoryFilter('all', this)">すべて (<span id="count-all" class="mono-num">0</span>)</button>
          <button class="chip" data-category="SpaceStation" onclick="setCategoryFilter('SpaceStation', this)">ISS (<span id="count-spacestation" class="mono-num">0</span>)</button>
          <button class="chip" data-category="WeatherSatellite" onclick="setCategoryFilter('WeatherSatellite', this)">METEOR (<span id="count-weathersatellite" class="mono-num">0</span>)</button>
          <button class="chip" data-category="CubeSat" onclick="setCategoryFilter('CubeSat', this)">FUNCUBE (<span id="count-cubesat" class="mono-num">0</span>)</button>
          <button class="chip" data-category="GenericSatellite" onclick="setCategoryFilter('GenericSatellite', this)">その他 (<span id="count-genericsatellite" class="mono-num">0</span>)</button>
          <div class="chip-group-toggles">
            <button class="chip chip-toggle" id="btnDemodOnly" onclick="toggleDemodFilter(this)">
              復調成功のみ (<span id="count-demod-success" class="mono-num">0</span>)
            </button>
            <button class="chip chip-toggle" id="btnHasImage" onclick="toggleHasImageFilter(this)">
              画像あり (<span id="count-has-image" class="mono-num">0</span>)
            </button>
            <button class="chip chip-toggle" id="btnInpaintedOnly" onclick="inpaintToggleFilter(this)">
              AI補完済み (<span id="count-inpainted" class="mono-num">0</span>)
            </button>
            <button class="chip chip-toggle" id="btnHighEl" onclick="toggleHighElFilter(this)">
              仰角 30°+
            </button>
          </div>
        </div>
        <div class="filter-controls">
          <div class="filter-search-wrap">
            <span class="filter-search-icon mono-num">/</span>
            <input type="text" id="filterSearchInput" class="filter-search-input" placeholder="衛星名・パスID・パケット内容で検索" oninput="onFilterSearchInput(this.value)">
            <button type="button" id="filterSearchClear" class="filter-search-clear" title="検索をクリア" onclick="clearFilterSearch()">&times;</button>
          </div>
          <select id="filterSatellite" class="filter-select" onchange="onFilterSelectChange()" aria-label="衛星で絞り込み">
            <option value="all">すべての衛星</option>
          </select>
          <select id="filterPeriod" class="filter-select" onchange="onFilterSelectChange()" aria-label="期間で絞り込み">
            <option value="all">全期間</option>
            <option value="24h">直近 24時間</option>
            <option value="7d">直近 7日間</option>
            <option value="30d">直近 30日間</option>
          </select>
          <select id="filterSort" class="filter-select" onchange="onFilterSelectChange()" aria-label="並び替え">
            <option value="newest">新しい順</option>
            <option value="oldest">古い順</option>
            <option value="max_el_desc">最大仰角が高い順</option>
            <option value="packets_desc">パケット数が多い順</option>
          </select>
          <button type="button" id="filterResetBtn" class="filter-reset-btn" onclick="resetAllFilters()">リセット</button>
        </div>
        <div class="filter-options">
          <span class="matched-count mono-num" id="matchedCount">読み込み中...</span>
          <span class="filter-active-summary" id="filterActiveSummary"></span>
        </div>
      </div>

      <div id="noMatchState" class="no-match-state">条件に一致する観測データがありません。</div>

      <div id="timelineJumpBanner" class="timeline-jump-banner" aria-live="polite">
        <span id="timelineJumpLabel" class="mono-num">タイムライン移動</span>
        <button type="button" class="timeline-jump-reset-btn" onclick="timelineResetToTop()">先頭へ</button>
      </div>

      <main id="cardsContainer"></main>
      <div id="scrollSentinel" style="height: 20px; margin: 12px 0;"></div>
      <div id="scrollLoader" class="scroll-loader">
        <div class="spinner"></div>
        <span>観測データを読み込み中</span>
      </div>

      <!-- Timeline Scrubber -->
      <div id="timelineScrubber" class="timeline-scrubber" aria-label="期間タイムラインジャンプ">
        <div id="timelineTrack" class="timeline-track">
          <div id="timelineTicks"></div>
          <div id="timelineThumb" class="timeline-thumb"></div>
        </div>
        <div id="timelineFloatingPill" class="timeline-floating-pill"></div>
      </div>
    </div><!-- /#wsConsole -->

  <!-- Image Modal -->
  <div id="imageModal" class="modal" onclick="closeImageModal(event)">
    <div class="modal-box" style="background:transparent; border:none; box-shadow:none; max-width:95vw;">
      <div style="text-align:right; margin-bottom:8px;">
        <button class="modal-close" style="color:white; font-size:32px;" onclick="document.getElementById('imageModal').classList.remove('active')">&times;</button>
      </div>
      <img id="modalImg" class="modal-img" src="" alt="Spectrogram Full">
    </div>
  </div>

  <!-- Text / JSON Modal -->
  <div id="textModal" class="modal" onclick="closeTextModal(event)">
    <div class="modal-box" onclick="event.stopPropagation()">
      <div class="modal-header">
        <span id="textModalTitle" class="modal-title">ファイル内容</span>
        <button class="modal-close" onclick="closeTextModal()">&times;</button>
      </div>
      <div class="modal-body">
        <pre class="code-block"><code id="textModalContent">読み込み中...</code></pre>
      </div>
      <div class="modal-footer">
        <button class="copy-btn" onclick="copyModalContent()">コピー</button>
        <button class="copy-btn" onclick="closeTextModal()">閉じる</button>
      </div>
    </div>
  </div>

  <!-- 02 / ORBIT & MAP Workspace -->
  <div id="wsOrbit" class="workspace-pane">
    <div id="orbitCalendarModal" class="workspace-panel">
      <div class="workspace-panel-header">
        <div>
          <span class="workspace-panel-code">02 / 軌道</span>
          <span class="workspace-panel-title">
            <span class="modal-title-long">月間軌道予測カレンダー ＆ 複数衛星電波伝搬アニメーション</span>
            <span class="modal-title-short">軌道予測・電波アニメ</span>
          </span>
        </div>
        <button type="button" class="btn-refresh" onclick="closeOrbitCalendarModal()">観測一覧</button>
      </div>
      <div>
        <div class="orbit-tabs">
          <button id="tabBtnCalendar" class="orbit-tab-btn active" onclick="switchOrbitTab('calendar')">月間カレンダー</button>
          <button id="tabBtnAnimation" class="orbit-tab-btn" onclick="switchOrbitTab('animation')">世界地図・電波伝搬</button>
        </div>

        <!-- Tab 1: Calendar View -->
        <div id="orbitCalendarTabContent">
          <div class="calendar-container">
            <div class="calendar-main">
              <div class="calendar-nav">
                <button class="btn-refresh" onclick="prevCalendarMonth()">&lt; 前月</button>
                <h3 id="calendarMonthTitle" class="mono-num" style="color:var(--accent); font-size:1rem; font-weight:600;">2026年 10月</h3>
                <button class="btn-refresh" onclick="nextCalendarMonth()">次月 &gt;</button>
              </div>
              <div class="calendar-grid">
                <div class="calendar-header-day">日</div>
                <div class="calendar-header-day">月</div>
                <div class="calendar-header-day">火</div>
                <div class="calendar-header-day">水</div>
                <div class="calendar-header-day">木</div>
                <div class="calendar-header-day">金</div>
                <div class="calendar-header-day">土</div>
              </div>
              <div id="calendarGrid" class="calendar-grid" style="margin-top:8px;">
                <!-- Days will be rendered by renderMonthlyCalendar -->
              </div>
            </div>

            <div class="calendar-details-panel">
              <h4 id="calendarSelectedDateTitle" style="color:var(--text-primary); margin-bottom:12px; font-size:0.95rem; font-weight:600; display:flex; justify-content:space-between; align-items:center;">
                <span>パス詳細</span>
                <span id="calendarSelectedPassCount" class="mono-num" style="color:var(--text-muted); font-size:0.8rem; font-weight:400;">0 件</span>
              </h4>
              <div id="calendarDayDetails">
                <div style="color:var(--text-muted); text-align:center; padding:32px 12px; font-size:0.84rem;">
                  日付を選択すると、その日の通過予定とスカイウィンドウ詳細が表示されます。
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- Tab 2: Animation View (Canvas & Time Controller) -->
        <div id="orbitAnimationTabContent" style="display:none;">
          <div class="orbit-map-stage">
            <div class="orbit-map-canvas-frame">
              <canvas id="orbitWorldCanvas" width="960" height="480" style="width:100%; height:100%; display:block;"></canvas>
            </div>
            <div id="canvasOverlayTelemetries" class="orbit-map-overlay-telemetry">
              <div id="overlaySimTime" style="color:var(--text-primary); font-weight:600; margin-bottom:4px;">UTC: 2026-10-28 12:00:00</div>
              <div id="overlayRadioStatus" style="color:var(--accent);">ビーム: 待機中</div>
            </div>
            <div id="canvasLegend" class="orbit-map-overlay-legend">
              <span><span style="color:var(--accent);">●</span> METEOR-M2 3</span>
              <span><span style="color:#6CA8C4;">●</span> METEOR-M2 4</span>
              <span><span style="color:var(--status-err);">●</span> ISS</span>
              <span><span style="color:var(--status-warn);">●</span> AO-73</span>
              <span><span style="color:var(--status-ok);">▲</span> 東京観測所 (Az 250–110°)</span>
            </div>
          </div>
          <!-- Time Controller UI -->
          <div id="animationTimeControllerArea" style="margin-top:12px; background:var(--bg-inset); border:1px solid var(--border-hairline); border-radius:2px; padding:12px 16px;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px; gap:8px; flex-wrap:wrap;">
              <div class="orbit-controller-actions" style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                <button id="btnOrbitPlayPause" class="btn-refresh" onclick="toggleOrbitPlayPause()" style="min-width:80px;">再生</button>
                <button id="btnPrevPass" class="btn-refresh" onclick="skipToPass(-1)" title="前のパスへ">&lt;&lt; 前パス</button>
                <button id="btnNextPass" class="btn-refresh" onclick="skipToPass(1)" title="次のパスへ">次パス &gt;&gt;</button>
                <button id="btnLiveTime" class="btn-refresh" onclick="resetToLiveTime()" style="border-color:var(--status-ok); color:var(--status-ok);">現在時刻 (LIVE)</button>
              </div>
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:0.8rem; color:var(--text-muted);">速度:</span>
                <select id="orbitSpeedSelect" class="filter-select" onchange="changeSimSpeed(this.value)" style="min-height:32px; padding:4px 8px;">
                  <option value="1">1x (等倍・LIVE)</option>
                  <option value="10">10x (10倍速)</option>
                  <option value="60" selected>60x (1分/秒)</option>
                  <option value="300">300x (5分/秒)</option>
                  <option value="1800">1800x (30分/秒)</option>
                </select>
              </div>
            </div>
            <div style="display:flex; align-items:center; gap:12px;">
              <span id="sliderTimeLabelStart" class="mono-num" style="font-size:0.75rem; color:var(--text-muted);">00:00</span>
              <input type="range" id="orbitTimeSlider" min="0" max="86400" value="43200" style="flex:1; accent-color:var(--accent); cursor:pointer;" oninput="onTimeSliderInput(this.value)">
              <span id="sliderTimeLabelEnd" class="mono-num" style="font-size:0.75rem; color:var(--text-muted);">23:59</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div><!-- /#wsOrbit -->

  <!-- 03 / GALACTIC 21CM Workspace -->
  <div id="wsGalactic" class="workspace-pane">
    <div id="galacticModal" class="workspace-panel">
      <div class="workspace-panel-header">
        <div>
          <span class="workspace-panel-code">03 / 銀河 21cm</span>
          <span class="workspace-panel-title">
            <span class="modal-title-long">天の川銀河 21cm ドリフトスキャン ＆ 水素線分光モニター</span>
            <span class="modal-title-short">銀河観測モニター</span>
          </span>
        </div>
        <button type="button" class="btn-refresh" onclick="closeGalacticModal()">観測一覧</button>
      </div>
      <div>
        <!-- Error Banner (Shown on fetch error) -->
        <div id="galacticErrorBanner" class="galactic-error-banner">
          <div style="display:flex; align-items:center; gap:8px;">
            <span class="mono-num" style="color:var(--status-err); font-weight:600;">[ERR]</span>
            <span id="galacticErrorMessage">観測データの取得に失敗しました。</span>
          </div>
          <button class="btn-sm" style="background:var(--status-err); color:var(--bg-inset); border-color:var(--status-err); font-weight:600;" onclick="galacticFetchObservations()">再試行</button>
        </div>

        <!-- Top Status Bar: Pointing & Preemption Banner -->
        <div class="galactic-panel-card" style="margin-bottom: 16px;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
            <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
              <span class="mono-num" style="font-weight:600; color:var(--accent); font-size:0.95rem;">ビーム: 北東ベランダ固定 (Az 30.0°, El 35.0°)</span>
              <span id="galacticRegionBadge" class="mono-num" style="padding:2px 8px; border-radius:2px; font-size:0.74rem; font-weight:500; background:var(--bg-surface); border:1px solid var(--border-strong); color:var(--text-primary);">判定中</span>
            </div>
            <div class="mono-num" style="font-size:0.8rem; color:var(--text-muted);">
              S3スキャン蓄積: <span id="galacticScanCount" style="color:var(--text-primary); font-weight:600;">0</span> 件
            </div>
          </div>
          <!-- Telemetry parameters grid -->
          <div class="galactic-subbox mono-num" style="display:grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap:12px; font-size:0.82rem;">
            <div><span style="color:var(--text-muted);">銀経 l:</span> <span id="galacticL" style="color:var(--accent); font-weight:600;">--</span>°</div>
            <div><span style="color:var(--text-muted);">銀緯 b:</span> <span id="galacticB" style="color:var(--accent); font-weight:600;">--</span>°</div>
            <div><span style="color:var(--text-muted);">赤経 α:</span> <span id="galacticRa" style="color:var(--text-primary);">--</span>°</div>
            <div><span style="color:var(--text-muted);">赤緯 δ:</span> <span id="galacticDec" style="color:var(--text-primary);">--</span>°</div>
            <div><span style="color:var(--text-muted);">LST:</span> <span id="galacticLst" style="color:var(--text-primary);">--</span>°</div>
            <div><span style="color:var(--text-muted);">Δv_LSR:</span> <span id="galacticLsr" style="color:var(--status-ok); font-weight:600;">--</span> km/s</div>
          </div>
          <!-- Pass Gating Policy Notice -->
          <div class="galactic-subbox" style="margin-top:12px; padding:8px 12px; font-size:0.78rem; color:var(--text-secondary); display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
            <span><strong style="color:var(--text-primary); font-weight:600;">優先制御 (PASS GATING):</strong> METEOR ≥ 25.0° / ISS・CubeSat ≥ 20.0° のみ最優先プリエンプション（低仰角パス時は銀河観測を継続）</span>
            <span class="mono-num" style="color:var(--status-ok); font-weight:500;">SDRアイドル時 周波数スイッチング自律積算</span>
          </div>
        </div>

        <!-- Scientific Interpretation & Insight Summary Card -->
        <div id="galacticInsightCard" class="galactic-insight-card">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:8px;">
            <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
              <span style="font-size:0.92rem; font-weight:600; color:var(--accent);">天文学・物理学的インサイト要約</span>
              <span id="galacticTargetArmBadge" class="mono-num" style="background:var(--bg-surface); border:1px solid var(--accent); color:var(--accent); padding:2px 8px; border-radius:2px; font-size:0.74rem; font-weight:500;">ペルセウス腕 捕捉中</span>
            </div>
            <div id="galacticCountdownBadge" class="mono-num" style="font-size:0.78rem; font-weight:500; color:var(--status-warn); background:var(--bg-surface); border:1px solid var(--border-hairline); padding:2px 10px; border-radius:2px;">
              銀河面通過: 計算中
            </div>
          </div>
          <div id="galacticInsightNarrative" style="font-size:0.82rem; line-height:1.65; color:var(--text-primary);">
            アンテナ視線は現在、太陽系（局所腕）の約 6,200 光年外側を公転する「ペルセウス腕」の濃密な中性水素ガス雲を捉えています。銀河中心を中心とした差動回転（Differential Rotation）により、外側の渦状腕が視線方向に遠ざかる（青方偏移）現象をスペクトルとして分離観測しています。
          </div>
        </div>

        <!-- Main Visualizations: 2-Column Responsive Grid -->
        <div class="galactic-viz-grid">
          <!-- Left: 21cm Hydrogen Line Spectrum & Dark Matter Inspector -->
          <div class="galactic-panel-card">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px; flex-wrap:wrap; gap:8px;">
              <div>
                <span style="font-weight:600; color:var(--text-primary); font-size:0.92rem;">21cm 水素線視線速度スペクトル</span>
                <span style="font-size:0.72rem; color:var(--text-muted); margin-left:8px;">周波数スイッチング較正</span>
              </div>
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                <span style="font-size:0.72rem; color:var(--text-muted); font-weight:500;">横軸範囲:</span>
                <div class="galactic-segmented-group" style="display:inline-flex; flex-wrap:wrap; border-radius:2px; overflow:hidden; border:1px solid var(--border-hairline); font-size:0.72rem;">
                  <button id="galacticRangeFullBtn" class="copy-btn galactic-toggle-btn" style="padding:4px 8px; border-radius:0; border:none; background:var(--accent); color:var(--bg-inset); font-weight:600;" onclick="galacticSetSpectrumRange('full')">全域 ±150</button>
                  <button id="galacticRangeArmBtn" class="copy-btn galactic-toggle-btn" style="padding:4px 8px; border-radius:0; border:none; background:var(--bg-surface); color:var(--text-secondary);" onclick="galacticSetSpectrumRange('arm')">渦状腕 -100–+50</button>
                  <button id="galacticRangeZoomBtn" class="copy-btn galactic-toggle-btn" style="padding:4px 8px; border-radius:0; border:none; background:var(--bg-surface); color:var(--text-secondary);" onclick="galacticSetSpectrumRange('zoom')">拡大 -70–+30</button>
                </div>
              </div>
            </div>

            <!-- Intuitive Quick Reading Guide -->
            <div class="galactic-subbox" style="padding:8px 12px; margin-bottom:8px; font-size:0.74rem; line-height:1.5; color:var(--text-secondary);">
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px 8px; margin-bottom:4px;">
                <span style="font-weight:600; color:var(--text-primary);">スペクトルの見方</span>
                <div id="galacticSpectrumHoverInfo" class="mono-num" style="font-size:0.72rem; color:var(--accent); font-weight:500; overflow-wrap:anywhere;">
                  波形をなぞると渦状腕・距離を表示
                </div>
              </div>
              <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap:8px; font-size:0.72rem;">
                <div><span style="color:var(--status-warn); font-weight:500;">横軸 (速度):</span> 0=太陽系近傍、マイナス=接近する外側の腕</div>
                <div><span style="color:var(--accent); font-weight:500;">縦軸 (強度):</span> 山が高いほど濃密な水素ガス雲が存在</div>
                <div><span style="color:var(--status-ok); font-weight:500;">山の数:</span> 貫通した渦状腕の層数</div>
              </div>
            </div>

            <!-- Spectrum Canvas with interactive hover cursor -->
            <div class="galactic-spectrum-stage" style="position:relative; width:100%; aspect-ratio: 2 / 1; height:auto; min-height:220px; background:var(--bg-inset); border-radius:2px; overflow:hidden; border:1px solid var(--border-hairline); cursor:crosshair;">
              <canvas id="galacticSpectrumCanvas" width="900" height="420" style="width:100%; height:100%; display:block; touch-action:pan-y;" onmousemove="galacticHandleSpectrumHover(event)" onmouseleave="galacticClearSpectrumHover()" ontouchstart="galacticHandleSpectrumTouch(event)" ontouchmove="galacticHandleSpectrumTouch(event)"></canvas>
            </div>

            <!-- Dark Matter & Galactic Rotation Analysis Panel -->
            <div id="galacticDarkMatterPanel" class="galactic-subbox" style="margin-top:12px; font-size:0.78rem;">
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px 8px; margin-bottom:8px;">
                <span style="font-weight:600; color:var(--text-primary);">暗黒物質（ダークマター）検証アナライザー</span>
                <span id="galacticDmBadge" class="mono-num" style="font-size:0.72rem; color:var(--status-ok);">フラット回転曲線実証</span>
              </div>
              <div class="galactic-mini-grid mono-num" style="display:grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap:8px; margin-bottom:8px; text-align:center;">
                <div style="background:var(--bg-inset); border:1px solid var(--border-hairline); padding:8px; border-radius:2px;">
                  <div style="color:var(--text-muted); font-size:0.72rem;">外腕実測速度 V(R)</div>
                  <div id="galacticDmMeasuredV" style="color:var(--accent); font-weight:600; margin-top:2px;">220.0 km/s</div>
                </div>
                <div style="background:var(--bg-inset); border:1px solid var(--border-hairline); padding:8px; border-radius:2px;">
                  <div style="color:var(--text-muted); font-size:0.72rem;">ケプラー予測 V_k</div>
                  <div id="galacticDmKeplerV" style="color:var(--status-err); font-weight:bold;">196.3 km/s</div>
                </div>
                <div style="background:var(--bg-inset); border:1px solid var(--border-hairline); padding:8px; border-radius:2px;">
                  <div style="color:var(--text-muted); font-size:0.72rem;">暗黒物質超過比</div>
                  <div id="galacticDmRatio" style="color:var(--status-warn); font-weight:600; margin-top:2px;">1.26 倍</div>
                </div>
              </div>
              <div id="galacticDmNote" style="font-size:0.74rem; color:var(--text-secondary); line-height:1.45;">
                中心から約 33,600 光年 (10.3 kpc) 離れたペルセウス腕がケプラー予測 (196.3 km/s) に対し秒速 220km を維持（局所超過比 1.26倍）。最外縁部 (約 20 kpc, 予測 141.2 km/s) では 2.43 倍以上の暗黒物質ハローが存在する証拠です。
              </div>
            </div>

            <!-- Observation Summary Strip -->
            <div class="galactic-mini-grid mono-num" style="margin-top:8px; display:grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap:8px; font-size:0.75rem; text-align:center;">
              <div style="background:var(--bg-surface); border:1px solid var(--border-hairline); border-radius:2px; padding:8px 4px;">
                <div style="color:var(--text-muted); font-size:0.72rem;">貫通した渦状腕</div>
                <div id="galacticDiscoveredArms" style="color:var(--text-primary); font-weight:600; font-size:0.82rem; margin-top:2px;">2層 (局所腕+ペルセウス腕)</div>
                <div style="color:var(--text-muted); font-size:0.72rem;">多層渦巻構造</div>
              </div>
              <div style="background:var(--bg-surface); border:1px solid var(--border-hairline); border-radius:2px; padding:8px 4px;">
                <div style="color:var(--text-muted); font-size:0.72rem;">最遠検出距離</div>
                <div id="galacticMaxDist" style="color:var(--status-ok); font-weight:600; font-size:0.82rem; margin-top:2px;">約 6,200 光年</div>
                <div style="color:var(--text-muted); font-size:0.72rem;">光到達時間換算</div>
              </div>
              <div style="background:var(--bg-surface); border:1px solid var(--border-hairline); border-radius:2px; padding:8px 4px;">
                <div style="color:var(--text-muted); font-size:0.72rem;">銀河の回転速度</div>
                <div id="galacticRotV" style="color:var(--accent); font-weight:600; font-size:0.82rem; margin-top:2px;">秒速 220 km</div>
                <div style="color:var(--text-muted); font-size:0.72rem;">フラット回転曲線</div>
              </div>
            </div>
          </div>

          <!-- Right: Milky Way Top-Down 2D Map & Line-of-Sight Beam Plot -->
          <div class="galactic-panel-card">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px; flex-wrap:wrap; gap:8px;">
              <div>
                <span style="font-weight:600; color:var(--text-primary); font-size:0.92rem;">天の川銀河 2D 俯瞰鳥瞰図 (Top-Down Map)</span>
                <span style="font-size:0.72rem; color:var(--text-muted); margin-left:8px;">自転＆銀河公転アニメーション</span>
              </div>
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                <div class="galactic-segmented-group" style="display:inline-flex; flex-wrap:wrap; border-radius:2px; overflow:hidden; border:1px solid var(--border-hairline); font-size:0.72rem;">
                  <button id="galacticSpeedSlowBtn" class="copy-btn galactic-toggle-btn" style="padding:4px 8px; border-radius:0; border:none; background:var(--accent); color:var(--bg-inset); font-weight:600;" onclick="galacticSetSpeed(0.25)">低速 (0.25x)</button>
                  <button id="galacticSpeedNormalBtn" class="copy-btn galactic-toggle-btn" style="padding:4px 8px; border-radius:0; border:none; background:var(--bg-surface); color:var(--text-secondary);" onclick="galacticSetSpeed(1.0)">標準 (1x)</button>
                </div>
                <button id="galacticAnimToggleBtn" class="btn-sm galactic-toggle-btn" onclick="galacticToggleAnimation()">一時停止</button>
                <div id="galacticBeamHeading" class="mono-num" style="font-size:0.75rem; color:var(--status-ok); font-weight:500;">
                  ビーム照射角: l = --°
                </div>
              </div>
            </div>
            <!-- Top-Down Map Canvas -->
            <div style="position:relative; width:100%; max-width:360px; aspect-ratio: 1 / 1; height:auto; background:var(--bg-inset); border-radius:2px; overflow:hidden; border:1px solid var(--border-hairline); margin:auto;">
              <canvas id="galacticTopDownCanvas" width="600" height="600" style="width:100%; height:100%; display:block;"></canvas>
            </div>
            <div class="mono-num" style="margin-top:8px; display:flex; justify-content:space-around; font-size:0.72rem; color:var(--text-muted); flex-wrap:wrap; gap:8px 12px;">
              <span><span style="color:var(--status-warn);">●</span> 銀河中心 (Sgr A*)</span>
              <span><span style="color:var(--status-ok);">⊙</span> 太陽系 (V=220km/s)</span>
              <span><span style="color:var(--status-err);">○</span> 人類電波バブル (~100光年)</span>
              <span><span style="color:var(--accent);">―</span> ペルセウス腕</span>
              <span><span style="color:#6CA8C4;">▲</span> 照射ビーム</span>
            </div>

            <!-- Immensity of Cosmic Distance & Scales Panel -->
            <div class="galactic-subbox" style="margin-top:12px; padding:8px 12px; font-size:0.75rem;">
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px 8px; margin-bottom:8px;">
                <span style="font-weight:600; color:var(--text-primary);">銀河のスケール感と人類の電波バブル</span>
                <span class="mono-num" style="font-size:0.72rem; color:var(--status-warn);">1銀河年 = 約2.3億年</span>
              </div>
              <div style="display:flex; flex-direction:column; gap:8px; line-height:1.45; color:var(--text-secondary); font-size:0.74rem;">
                <div class="galactic-scale-row">
                  <span class="galactic-scale-label" style="color:var(--status-err);">[電波圏] 人類の電波バブル (~100光年):</span>
                  <span>1900年以降に人類が放った電波の到達限界球。直径10万光年の銀河では <strong style="color:var(--text-primary); font-weight:500;">1画素未満（微小な点）</strong> にすぎません。</span>
                </div>
                <div class="galactic-scale-row">
                  <span class="galactic-scale-label" style="color:var(--accent);">[ペルセウス腕] ペルセウス腕 (~6,200光年):</span>
                  <span>今受信している電波は、<strong style="color:var(--text-primary); font-weight:500;">古代縄文・メソポタミア黎明期</strong> に放たれ、光速で宇宙を旅してベランダに届いた光です。</span>
                </div>
                <div class="galactic-scale-row">
                  <span class="galactic-scale-label" style="color:var(--status-warn);">[公転周期] 太陽系公転周期 (2.3億年):</span>
                  <span>太陽系が銀河を1周する時間。前回太陽系がこの位置にいた頃、地球は三畳紀（初期恐竜の時代）でした。</span>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- Section 2: 24h Galactic Drift Curve -->
        <div class="galactic-panel-card" style="margin-bottom:16px;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px; flex-wrap:wrap; gap:8px;">
            <div>
              <span style="font-weight:600; color:var(--text-primary); font-size:0.95rem;">24時間 銀河面ドリフトスキャン予測 ＆ 連続波トータルパワー</span>
              <span style="font-size:0.75rem; color:var(--text-muted); margin-left:8px;">天の川銀河面 (|b| ≤ 15°) ハイライト</span>
            </div>
            <div class="mono-num" style="display:flex; flex-wrap:wrap; gap:8px 12px; font-size:0.74rem; color:var(--text-muted);">
              <span><span style="display:inline-block; width:10px; height:10px; background:rgba(224,122,56,0.2); border:1px solid var(--accent); margin-right:4px;"></span>銀河面 (|b|≤15°)</span>
              <span><span style="display:inline-block; width:10px; height:2px; background:var(--accent); margin-right:4px; vertical-align:middle;"></span>銀緯 |b| 推移</span>
              <span><span style="display:inline-block; width:8px; height:8px; border-radius:50%; background:var(--status-err); margin-right:4px;"></span>連続波 [dB]</span>
            </div>
          </div>
          <div class="galactic-drift-stage" style="position:relative; width:100%; aspect-ratio: 3 / 1; height:auto; max-height:260px; background:var(--bg-inset); border-radius:2px; overflow:hidden; border:1px solid var(--border-hairline);">
            <canvas id="galacticDriftCanvas" width="900" height="260" style="width:100%; height:100%; display:block;"></canvas>
          </div>
        </div>

        <!-- Section 3: Recent Scans Table -->
        <div class="galactic-panel-card" style="margin-top:16px;">
          <div style="font-weight:600; color:var(--text-primary); font-size:0.9rem; margin-bottom:8px;">直近の銀河スキャン履歴 (Garage S3)</div>
          <div style="overflow-x:auto; max-width:100%; -webkit-overflow-scrolling:touch;">
            <table class="mono-num" style="width:100%; border-collapse:collapse; font-size:0.8rem; text-align:left; white-space:nowrap;">
              <thead>
                <tr style="border-bottom:1px solid var(--border-hairline); color:var(--text-muted);">
                  <th style="padding:8px;">観測日時 (UTC)</th>
                  <th style="padding:8px;">銀経 l / 銀緯 b</th>
                  <th style="padding:8px;">領域</th>
                  <th style="padding:8px;">連続波パワー</th>
                  <th style="padding:8px;">ピークSNR</th>
                  <th style="padding:8px;">積算時間</th>
                  <th style="padding:8px;">状態</th>
                </tr>
              </thead>
              <tbody id="galacticScansTableBody">
                <tr><td colspan="7" style="padding:16px; text-align:center; color:var(--text-muted); white-space:normal;">スキャン履歴を読み込み中</td></tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Section 4: Scientific Principles & Deep Dive Primer (Why & How We Know) -->
        <div id="galacticScienceGuide" class="galactic-insight-card" style="margin-top:16px; padding:16px; overflow-wrap:anywhere;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; cursor:pointer;" onclick="galacticToggleGuide('galacticGuideBody')">
            <div>
              <span style="font-family:var(--font-serif); font-weight:600; color:var(--text-primary); font-size:0.98rem;">観測科学・DSP 解説: どうやって銀河構造と暗黒物質を算出しているか</span>
              <div style="font-size:0.75rem; color:var(--text-muted); margin-top:4px;">ベランダの電波から宇宙の幾何学・質量・暗黒物質を解き明かす 5 大原理（クリックで開閉）</div>
            </div>
            <span id="galacticGuideBody-icon" class="mono-num" style="color:var(--accent); font-size:0.9rem; font-weight:600;">▼</span>
          </div>

          <div id="galacticGuideBody" style="display:block;">
            <!-- Guide Item 1 -->
            <div style="border-top:1px solid var(--border-hairline); padding:12px 0;">
              <div style="font-weight:600; color:var(--text-primary); font-size:0.85rem; margin-bottom:4px; cursor:pointer; display:flex; justify-content:space-between;" onclick="galacticToggleGuide('guideItem1')">
                <span>[Q1] どうやってペルセウス腕やハローだと特定したのか</span>
                <span id="guideItem1-icon" class="mono-num" style="color:var(--text-muted); font-size:0.75rem;">▲</span>
              </div>
              <div id="guideItem1" style="font-size:0.8rem; line-height:1.7; color:var(--text-secondary); display:block; padding-left:8px;">
                <strong style="color:var(--text-primary);">「空間の幾何学」×「電波のドップラー周波数ズレ」の掛け算</strong>で特定しています。<br>
                1. <strong style="color:var(--text-primary);">空間幾何学</strong>: 地球の自転（地方恒星時 LST）からアンテナ視線の銀河座標 (l, b) を算出。銀緯 |b| &gt; 30° なら円盤外の「銀河ハロー（深宇宙）」、|b| ≤ 15° なら「天の川銀河面」です。<br>
                2. <strong style="color:var(--text-primary);">ドップラー視線速度 (DSP)</strong>: 銀河面を向いている時、天の川の差動回転（外側ほど角速度が遅い）により、太陽系の外側を回るペルセウス腕は太陽系から見て<strong style="color:var(--text-primary);">秒速約 45 km で遠ざかります</strong>。このため 21cm 電波（1420.406 MHz）が約 213 kHz 高い方へ青方偏移し、波形上に<strong style="color:var(--text-primary);">「0 km/s（手前の局所腕）」と「-45 km/s（外側のペルセウス腕）」という 2 つの山が分離して現れます</strong>。
              </div>
            </div>

            <!-- Guide Item 2 -->
            <div style="border-top:1px solid var(--border-hairline); padding:12px 0;">
              <div style="font-weight:600; color:var(--text-primary); font-size:0.85rem; margin-bottom:4px; cursor:pointer; display:flex; justify-content:space-between;" onclick="galacticToggleGuide('guideItem2')">
                <span>[Q2] なぜ 21cm なのか（中性水素超微細構造遷移）</span>
                <span id="guideItem2-icon" class="mono-num" style="color:var(--text-muted); font-size:0.75rem;">▼</span>
              </div>
              <div id="guideItem2" style="font-size:0.8rem; line-height:1.7; color:var(--text-secondary); display:none; padding-left:8px;">
                中性水素原子（陽子1個＋電子1個）において、陽子と電子のスピン（自転）が同じ向き（平行）から逆向き（反平行）へ落ちる際、超微細構造遷移エネルギー ΔE = 5.87 × 10⁻⁶ eV を電磁波として放射します。プランクの法則 (ΔE = hν) より、その周波数は <strong style="color:var(--text-primary);">ν₀ = 1420.405751768 MHz（波長 λ = 21.106 cm）</strong> と極めて精密に決まっています。<br>
                1個の原子がこの放射を起こす確率は「約 1,100 万年に 1 回」という極微の現象ですが、銀河系内には太陽の数十億倍もの水素原子が存在するため、ベランダのアンテナで積算することで宇宙シグナルとして捉えることができます。
              </div>
            </div>

            <!-- Guide Item 3 -->
            <div style="border-top:1px solid var(--border-hairline); padding:12px 0;">
              <div style="font-weight:600; color:var(--text-primary); font-size:0.85rem; margin-bottom:4px; cursor:pointer; display:flex; justify-content:space-between;" onclick="galacticToggleGuide('guideItem3')">
                <span>[Q3] どうやって暗黒物質（ダークマター）を実証しているのか</span>
                <span id="guideItem3-icon" class="mono-num" style="color:var(--text-muted); font-size:0.75rem;">▼</span>
              </div>
              <div id="guideItem3" style="font-size:0.8rem; line-height:1.7; color:var(--text-secondary); display:none; padding-left:8px;">
                天体が銀河の重力に引き込まれず円軌道を保つ条件は、万有引力と遠心力の釣り合い <strong style="color:var(--text-primary);">V² / R = G M(R) / R²</strong>（∴ M(R) = R V² / G）です。<br>
                もし銀河の質量が目に見える星だけに集中していれば、太陽系（R₀ = 8.2 kpc, V₀ = 220 km/s）より外側にあるペルセウス腕（R ≈ 10.3 kpc）はケプラーの法則に従って <strong style="color:var(--text-primary);">V_kepler = V₀ √(R₀ / R) ≈ 196.3 km/s</strong> まで減速するはずです。<br>
                しかし受信した電波のドップラー偏移を解析すると、外側でも <strong style="color:var(--text-primary);">V_obs ≈ 220.0 km/s と減速していません（フラット回転曲線）</strong>。このペルセウス腕位置で既に <strong style="color:var(--text-primary);">(220.0 / 196.3)² ≈ 1.26 倍</strong> の質量超過があり、さらに銀河最外縁部（R ≈ 20 kpc）ではケプラー予測 141.2 km/s に対し <strong style="color:var(--text-primary);">(220.0 / 141.2)² ≈ 2.43 倍の未知の質量</strong> が必要となります。この目に見えない重力源がダークマターの証拠です。
              </div>
            </div>

            <!-- Guide Item 4 -->
            <div style="border-top:1px solid var(--border-hairline); padding:12px 0;">
              <div style="font-weight:600; color:var(--text-primary); font-size:0.85rem; margin-bottom:4px; cursor:pointer; display:flex; justify-content:space-between;" onclick="galacticToggleGuide('guideItem4')">
                <span>[Q4] どうやって渦状腕までの距離やガスの重さを計算したのか</span>
                <span id="guideItem4-icon" class="mono-num" style="color:var(--text-muted); font-size:0.75rem;">▼</span>
              </div>
              <div id="guideItem4" style="font-size:0.8rem; line-height:1.7; color:var(--text-secondary); display:none; padding-left:8px;">
                1. <strong style="color:var(--text-primary);">空間距離 d</strong>: オオルトの銀河差動回転モデル v_LSR = V₀ (R₀/R - 1) sin(l) から銀河中心距離 R を逆算し、余弦定理（三角測量）d = R₀ cos(l) + √(R² - R₀² sin²(l)) を解くことで、ペルセウス腕までの距離（約 6,200 光年〜反銀河中心方向 13,500 光年）が幾何学的に求まります。<br>
                2. <strong style="color:var(--text-primary);">ガスの総質量（柱密度）</strong>: 希薄な星間ガスにおいて、スペクトルの輝度温度 T_B(v) の面積を積分すると、視線方向の断面積 1 cm² に含まれる水素原子の総数 <strong style="color:var(--text-primary);">N_H = 1.823 × 10¹⁸ ∫ T_B(v) dv [atoms/cm²]</strong> が求まります。これに水素原子質量とアンテナ立体角を掛けることで、視野内のガスの総重量を計量できます。
              </div>
            </div>

            <!-- Guide Item 5 -->
            <div style="border-top:1px solid var(--border-hairline); padding:12px 0;">
              <div style="font-weight:600; color:var(--text-primary); font-size:0.85rem; margin-bottom:4px; cursor:pointer; display:flex; justify-content:space-between;" onclick="galacticToggleGuide('guideItem5')">
                <span>[Q5] なぜ安価な SDR ドングルで微弱な宇宙電波が受かるのか（周波数スイッチング DSP）</span>
                <span id="guideItem5-icon" class="mono-num" style="color:var(--text-muted); font-size:0.75rem;">▼</span>
              </div>
              <div id="guideItem5" style="font-size:0.8rem; line-height:1.7; color:var(--text-secondary); display:none; padding-left:8px;">
                宇宙からの水素輝線信号はわずか数ケルビン（熱雑音より数十倍微弱）であり、通常の受信ではドングル内部のアンプのゲイン傾斜・うねり（数 dB）に埋もれてしまいます。<br>
                本システムでは 15 秒おきに <strong style="color:var(--text-primary);">ON周波数（1420.406 MHz）</strong> と <strong style="color:var(--text-primary);">OFF周波数（1423.000 MHz）</strong> を交互に高速スイッチングし、除算 <strong style="color:var(--text-primary);">(P_ON - P_OFF) / P_OFF</strong> を行うことで、ハードウェア起因の歪みを数学的に相殺しています。<br>
                さらに 5 分間（300 秒）積算することで、ラジオメーターの式 <strong style="color:var(--text-primary);">ΔT_min = T_sys / √(Δf · τ)</strong> に従って熱雑音の揺らぎを約 1/1,000 に圧縮し、クリーンな宇宙信号を浮かび上がらせています。
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div><!-- /#wsGalactic -->

  <!-- 04 / ARCHIVE Workspace -->
  <div id="wsArchive" class="workspace-pane">
    <div id="backupModal" class="workspace-panel">
      <div class="workspace-panel-header">
        <div>
          <span class="workspace-panel-code">04 / バックアップ</span>
          <span class="workspace-panel-title">S3 フルバックアップ ＆ ディザスタリカバリ</span>
        </div>
        <button type="button" class="btn-refresh" onclick="closeBackupModal()">観測一覧</button>
      </div>
      <div style="font-size: 0.88rem; line-height: 1.65;">
        <div style="background: var(--bg-inset); border: 1px solid var(--border-hairline); border-radius: 2px; padding: 16px; margin-bottom: 16px;">
          <div style="font-family: var(--font-mono); font-size: 0.78rem; font-weight: 600; color: var(--accent); margin-bottom: 8px; letter-spacing: 0.02em;">Garage S3 ストレージ状況</div>
          <div id="backupStatsLoading" style="color: var(--text-secondary);">ストレージ情報を取得中</div>
          <div id="backupStatsContent" style="display: none;">
            <div class="backup-stats-grid mono-num">
              <div>総オブジェクト数: <strong id="statTotalCount" style="color:var(--text-primary);">-</strong> 件</div>
              <div>総ストレージ容量: <strong id="statTotalSize" style="color:var(--text-primary);">-</strong></div>
              <div>成果物 (results/): <span id="statResultsCount" style="color:var(--accent);">-</span> 件</div>
              <div>生データ (archive/): <span id="statArchiveCount" style="color:var(--text-primary);">-</span> 件</div>
              <div>ゴールデンRAW (golden/): <span id="statGoldenCount" style="color:var(--status-warn);">-</span> 件</div>
              <div>一時受取 (raw/): <span id="statRawCount" style="color:var(--text-secondary);">-</span> 件</div>
            </div>
          </div>
        </div>

        <div class="archive-actions-grid">
          <div class="archive-action-box">
            <div>
              <h4 style="margin: 0 0 8px 0; color: var(--text-primary); font-family: var(--font-mono); font-size: 0.85rem; font-weight: 600;">01 / フルバックアップ取得</h4>
              <p style="color: var(--text-secondary); font-size: 0.82rem; margin: 0;">
                Garage S3 内の全成果物（画像・JSON・スペクトログラム）および生 IQ / WAV 音声を単一の <code>.tar</code> アーカイブとしてストリーミング配信します。ダウンロード完了後、外部ストレージへ保管してください。
              </p>
            </div>
            <div>
              <a id="btnDownloadBackup" href="/api/backup/download" class="action-btn" style="display: inline-flex; background: var(--status-ok); border-color: var(--status-ok); color: var(--bg-inset); padding: 8px 16px; font-family: var(--font-mono); font-size: 0.8rem; font-weight: 600; text-decoration: none; border-radius: 2px; cursor: pointer;">
                バックアップをダウンロード (.tar)
              </a>
            </div>
          </div>

          <div class="archive-action-box">
            <div>
              <h4 style="margin: 0 0 8px 0; color: var(--text-primary); font-family: var(--font-mono); font-size: 0.85rem; font-weight: 600;">02 / アーカイブから復元</h4>
              <p style="color: var(--text-secondary); font-size: 0.82rem; margin: 0;">
                バックアップ <code>.tar</code> ファイルを選択すると、Garage S3 へ全データを展開・復元します。数 GB 以上の巨大バックアップ時は、ブラウザタイムアウトを防ぐため同梱の CLI ツール（<code>scripts/restore_backup.py</code>）の利用を推奨します。
              </p>
            </div>
            <div>
              <div class="restore-input-row">
                <input type="file" id="restoreFileInput" accept=".tar,.tar.gz" style="color: var(--text-secondary); font-size: 0.82rem; max-width: 100%;">
                <button id="btnExecuteRestore" class="action-btn" style="background: var(--bg-surface); color: var(--accent); border: 1px solid var(--accent); padding: 8px 16px; font-family: var(--font-mono); font-size: 0.78rem; font-weight: 600; border-radius: 2px; cursor: pointer; white-space: nowrap;" onclick="executeRestore()">復元を実行</button>
              </div>
              <div id="restoreStatus" class="mono-num" style="font-size: 0.8rem; color: var(--accent); min-height: 20px; margin-top: 8px;"></div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div><!-- /#wsArchive -->

    <!-- 05 / ANALYTICS Workspace -->
    <div id="wsAnalytics" class="workspace-pane">
      <div class="workspace-panel">
        <div class="workspace-panel-header">
          <div>
            <span class="workspace-panel-code">05 / 分析・診断</span>
            <span class="workspace-panel-title">観測オントロジー ＆ セマンティック診断ダッシュボード</span>
          </div>
          <button type="button" class="btn-refresh" onclick="analyticsLoadReport(true)">更新</button>
        </div>

        <div id="analyticsStatusBar" class="analytics-status-bar">
          <span>状態: 待機中...</span>
          <span class="mono-num">S3: analytics/latest_report.json</span>
        </div>

        <div class="analytics-card" style="margin-bottom: 14px;">
          <div class="analytics-card-title">
            <span>優先チューニングシグナル (ont_tuning_signals)</span>
            <span class="analytics-card-sub">自動検知された改善シグナル</span>
          </div>
          <div id="analyticsSignalsContainer">
            <div style="color: var(--text-muted); font-size: 0.8rem;">読み込み中...</div>
          </div>
        </div>

        <div class="analytics-grid-2">
          <div class="analytics-card">
            <div class="analytics-card-title">
              <span>衛星別 有効復調率 (QoR %)</span>
              <span class="analytics-card-sub">GOLDEN・unknown 除外</span>
            </div>
            <canvas id="analyticsQorCanvas" width="520" height="240" class="analytics-canvas"></canvas>
          </div>

          <div class="analytics-card">
            <div class="analytics-card-title">
              <span>失敗原因の内訳</span>
              <span class="analytics-card-sub">ont_pass_diagnosis 原因内訳</span>
            </div>
            <canvas id="analyticsCauseCanvas" width="520" height="240" class="analytics-canvas"></canvas>
          </div>

          <div class="analytics-card">
            <div class="analytics-card-title">
              <span>銀河 21cm 日次 SNR 推移 (dB)</span>
              <span class="analytics-card-sub">直近14日 日次平均推移</span>
            </div>
            <canvas id="analyticsGalacticCanvas" width="520" height="240" class="analytics-canvas"></canvas>
          </div>

          <div class="analytics-card">
            <div class="analytics-card-title">
              <span>チューニング前後比較 (QoR Δpt)</span>
              <span class="analytics-card-sub">直近PR前後7日比較</span>
            </div>
            <canvas id="analyticsRevisionCanvas" width="520" height="240" class="analytics-canvas"></canvas>
          </div>
        </div>

        <div class="analytics-grid-2">
          <div class="analytics-card">
            <div class="analytics-card-title">
              <span>AI画像補完の品質・フィードバック</span>
              <span class="analytics-card-sub">sem_inpaint_quality</span>
            </div>
            <div id="analyticsInpaintContainer" style="overflow-x: auto;">
              <div style="color: var(--text-muted); font-size: 0.8rem;">読み込み中...</div>
            </div>
          </div>

          <div class="analytics-card">
            <div class="analytics-card-title">
              <span>改善可能な異常パス</span>
              <span class="analytics-card-sub">is_tunable = true</span>
            </div>
            <div id="analyticsAnomaliesContainer" style="overflow-x: auto;">
              <div style="color: var(--text-muted); font-size: 0.8rem;">読み込み中...</div>
            </div>
          </div>
        </div>

        <div class="analytics-card" style="margin-top: 14px;">
          <div class="analytics-card-title">
            <span>dbt データリネージュ (analytics/dbt_observatory)</span>
            <span class="analytics-card-sub">ノードクリックで上流・下流をハイライト</span>
          </div>
          <div class="analytics-lineage-legend">
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#5c9ead;"></span>SOURCES (入力)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#7a9e7e;"></span>STAGING (整形)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#d4a039;"></span>MARTS (集計)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#e07a38;"></span>SEMANTIC (指標)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#c95d63;"></span>ONTOLOGY (診断)</span>
          </div>
          <div id="analyticsLineageDetail" class="analytics-lineage-detail">ノードをクリックすると上流・下流の依存関係と詳細を表示します。</div>
          <div class="analytics-lineage-wrap">
            <svg id="analyticsLineageSvg" width="1060" height="320" viewBox="0 0 1060 320" role="img" aria-label="dbt データリネージュ図"></svg>
          </div>
        </div>
      </div>
    </div><!-- /#wsAnalytics -->

    <!-- 06 / METEOR HRO Workspace -->
    <div id="wsMeteor" class="workspace-pane">
      <div class="workspace-panel">
        <div class="workspace-panel-header">
          <div class="workspace-panel-heading">
            <span class="workspace-panel-code">06 / 流星 HRO</span>
            <span class="workspace-panel-title">53 MHz 帯 4局同時 流星電波観測モニター</span>
          </div>
          <div style="display:flex; align-items:center; gap:12px;">
            <span id="meteorLastUpdated" class="mono-num" style="font-size:0.75rem; color:var(--text-muted);">未取得</span>
            <button type="button" class="btn-sm" onclick="meteorFetchObservations()">更新</button>
          </div>
        </div>

        <div class="meteor-kpi-grid">
          <div class="meteor-kpi-card">
            <div class="meteor-kpi-label">検出流星エコー</div>
            <div id="meteorKpiTotal" class="meteor-kpi-value mono-num">0</div>
            <div id="meteorKpiBreakdown" class="meteor-kpi-sub mono-num">短 0 · 長 0 · ヘッド 0</div>
          </div>
          <div class="meteor-kpi-card">
            <div class="meteor-kpi-label">最大 SNR</div>
            <div id="meteorKpiPeak" class="meteor-kpi-value mono-num">-- dB</div>
            <div id="meteorKpiLongest" class="meteor-kpi-sub mono-num">最長持続 -- s</div>
          </div>
          <div class="meteor-kpi-card">
            <div class="meteor-kpi-label">受信ステータス</div>
            <div id="meteorKpiStatus" class="meteor-kpi-value mono-num">待機中</div>
            <div id="meteorKpiFloor" class="meteor-kpi-sub mono-num">53.350 MHz · フロア計測中</div>
          </div>
          <div class="meteor-kpi-card">
            <div class="meteor-kpi-label">ふたご座流星群 極大まで</div>
            <div id="meteorKpiGeminids" class="meteor-kpi-value mono-num">--</div>
            <div class="meteor-kpi-sub mono-num">12/14 23:00 JST · 母天体 (3200) ファエトン</div>
          </div>
        </div>

        <div class="meteor-time-bar">
          <div class="meteor-time-controls">
            <span class="meteor-time-label mono-num">日付・時間帯 (JST)</span>
            <select id="meteorDateSelect" class="meteor-select mono-num" onchange="meteorApplyTimeFilter()">
              <option value="">最新120件 (自動)</option>
            </select>
            <select id="meteorStartHourSelect" class="meteor-select mono-num" onchange="meteorApplyTimeFilter()">
              <option value="">開始: 全時間</option>
              <option value="0">00:00</option><option value="1">01:00</option><option value="2">02:00</option><option value="3">03:00</option>
              <option value="4">04:00</option><option value="5">05:00</option><option value="6">06:00</option><option value="7">07:00</option>
              <option value="8">08:00</option><option value="9">09:00</option><option value="10">10:00</option><option value="11">11:00</option>
              <option value="12">12:00</option><option value="13">13:00</option><option value="14">14:00</option><option value="15">15:00</option>
              <option value="16">16:00</option><option value="17">17:00</option><option value="18">18:00</option><option value="19">19:00</option>
              <option value="20">20:00</option><option value="21">21:00</option><option value="22">22:00</option><option value="23">23:00</option>
            </select>
            <span class="meteor-time-label mono-num">〜</span>
            <select id="meteorEndHourSelect" class="meteor-select mono-num" onchange="meteorApplyTimeFilter()">
              <option value="">終了: 全時間</option>
              <option value="1">01:00</option><option value="2">02:00</option><option value="3">03:00</option><option value="4">04:00</option>
              <option value="5">05:00</option><option value="6">06:00</option><option value="7">07:00</option><option value="8">08:00</option>
              <option value="9">09:00</option><option value="10">10:00</option><option value="11">11:00</option><option value="12">12:00</option>
              <option value="13">13:00</option><option value="14">14:00</option><option value="15">15:00</option><option value="16">16:00</option>
              <option value="17">17:00</option><option value="18">18:00</option><option value="19">19:00</option><option value="20">20:00</option>
              <option value="21">21:00</option><option value="22">22:00</option><option value="23">23:00</option><option value="24">24:00</option>
            </select>
            <button type="button" class="meteor-gif-mini-btn mono-num" onclick="meteorResetTimeFilter()">最新に戻す</button>
            <span id="meteorFilterSummary" class="mono-num" style="font-size:0.72rem; color:var(--text-muted); margin-left:auto;"></span>
          </div>
          <div class="meteor-rec-row">
            <span class="meteor-time-label mono-num" style="color:var(--accent);">おすすめセット:</span>
            <div id="meteorRecommendedBar" class="meteor-rec-row">
              <span class="mono-num" style="font-size:0.72rem; color:var(--text-muted);">集計中...</span>
            </div>
          </div>
        </div>

        <div class="meteor-workbench-grid">
          <!-- Left: Detected Events (single-viewport scrollable timeline) -->
          <div class="meteor-card meteor-event-sidebar">
            <div class="meteor-card-header">
              <span class="meteor-card-title">検出イベント</span>
              <select id="meteorStationFilter" class="meteor-select" onchange="meteorRenderEventList()">
                <option value="ALL">全 4 局</option>
                <option value="otsu">大津 (JE3AKE)</option>
                <option value="toyokawa">豊川 (JA2SDA)</option>
                <option value="higashimurayama">東村山 (JJ1RLQ)</option>
                <option value="kashiwa">柏 (JS1TYO/1)</option>
              </select>
            </div>
            <div class="mono-num" style="font-size:0.72rem; color:var(--text-muted); margin-bottom:6px; display:flex; justify-content:space-between;">
              <span>クリック / ↑↓ キーで時刻切替</span>
              <span id="meteorEventIndexMeta">-- / --</span>
            </div>
            <div id="meteorEventList" class="meteor-event-list">
              <div style="color:var(--text-muted); font-size:0.8rem; padding:12px;">流星エコーの検出を待機中</div>
            </div>
            <div class="meteor-gif-footer">
              <div class="meteor-gif-actions">
                <div style="display:flex; gap:4px; flex-wrap:wrap;">
                  <button type="button" class="meteor-gif-mini-btn mono-num" onclick="meteorSelectTopForGif(10)">最新10件</button>
                  <button type="button" class="meteor-gif-mini-btn mono-num" onclick="meteorSelectAllForGif()">時間帯全選択</button>
                  <button type="button" class="meteor-gif-mini-btn mono-num" onclick="meteorClearGifSelection()">解除</button>
                </div>
                <span id="meteorGifCountMeta" class="mono-num" style="font-size:0.72rem; color:var(--text-muted);">未選択 (最新5件で出力)</span>
              </div>
              <div class="meteor-gif-quality-row">
                <span class="mono-num" style="font-size:0.71rem; color:var(--text-muted);">画質・長さ</span>
                <select id="meteorGifQualitySelect" class="meteor-select mono-num" style="font-size:0.71rem; padding:2px 6px;" onchange="meteorUpdateGifSelectionMeta()">
                  <option value="auto">自動調整 (件数に最適化)</option>
                  <option value="high">標準高画質 (800×450 · 18f)</option>
                  <option value="compact">ロング軽量 (640×360 · 9f)</option>
                  <option value="fast">超ロング高速 (520×292 · 6f)</option>
                </select>
              </div>
              <div style="display:flex; gap:6px;">
                <button type="button" id="meteorGifExportBtn" class="meteor-gif-export-btn mono-num" onclick="meteorGenerateDigestGif()">まとめ GIF を生成して保存</button>
                <button type="button" id="meteorGifCancelBtn" class="meteor-gif-mini-btn mono-num" style="height:32px; display:none;" onclick="meteorCancelDigestGif()">中止</button>
              </div>
              <div id="meteorGifProgressBox" class="meteor-gif-progress">
                <div class="meteor-gif-bar-bg"><div id="meteorGifProgressFill" class="meteor-gif-bar-fill"></div></div>
                <div id="meteorGifProgressText" class="mono-num" style="font-size:0.72rem; color:var(--text-secondary);"></div>
              </div>
            </div>
          </div>

          <!-- Right: Unified Replay Deck (Controls + Map + Sky + Waterfall + Envelope + Insights) -->
          <div class="meteor-card">
            <div class="meteor-card-header">
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; min-width:0;">
                <span id="meteorDetailTitle" class="meteor-card-title">流星リプレイステージ</span>
                <span id="meteorDetailBadge"></span>
                <span id="meteorDetailMeta" class="mono-num" style="font-size:0.72rem; color:var(--text-muted);">左の一覧から流星を選択</span>
              </div>
              <span id="meteorLiveBadge" class="meteor-live-status mono-num"><span class="meteor-live-dot"></span><span id="meteorLiveBadgeText">LIVE · 5s</span></span>
            </div>

            <div class="meteor-replay-bar">
              <audio id="meteorEventAudio" preload="metadata" style="display:none;"></audio>
              <button type="button" id="meteorPrevBtn" class="meteor-replay-btn mono-num" title="新しいイベント (↑)" onclick="meteorStepEvent(-1)">◀ 新</button>
              <button type="button" id="meteorNextBtn" class="meteor-replay-btn mono-num" title="過去のイベントへ遡る (↓)" onclick="meteorStepEvent(1)">旧 ▶</button>
              <button type="button" id="meteorAudioPlayBtn" class="meteor-replay-btn primary" onclick="meteorReplayActiveEvent(true)" disabled>音付きリプレイ</button>
              <button type="button" id="meteorSpeedBtn" class="meteor-replay-btn mono-num" onclick="meteorToggleReplaySpeed()">1.0x</button>
              <button type="button" id="meteorLoopBtn" class="meteor-replay-btn mono-num" onclick="meteorToggleReplayLoop()">ループ OFF</button>
              <button type="button" id="meteorAutoSoundBtn" class="meteor-replay-btn mono-num" onclick="meteorToggleAutoSound()">自動音声 OFF</button>
              <div class="meteor-audio-seek" id="meteorAudioSeekBar" onclick="meteorSeekAudio(event)">
                <div class="meteor-audio-seek-fill" id="meteorAudioSeekFill"></div>
              </div>
              <span id="meteorAudioTime" class="meteor-audio-time mono-num">0:00 / 0:00</span>
              <a id="meteorAudioDownload" class="meteor-audio-dl mono-num" href="#" download style="display:none;">WAV</a>
            </div>
            <div id="meteorAudioGuide" class="meteor-audio-guide mono-num">
              音の正体: 53 MHz 電波を 812.5 Hz 基準へ下げたビート音 (音波ではない) · 砂嵐=無反射 / 「ピン」=短 / 「ワァン…」=長・超高層風 / 「ピュイーン」=高速掃引
            </div>

            <div class="meteor-stage-grid">
              <div>
                <div class="meteor-sub-label mono-num">
                  <span>前方散乱マップ</span>
                  <span style="color:var(--text-muted);">高度 100 km 推定反射域</span>
                </div>
                <div class="meteor-canvas-wrap">
                  <canvas id="meteorMapCanvas" class="meteor-stage-canvas" width="520" height="224"></canvas>
                </div>
                <div id="meteorMapCaption" class="meteor-stage-note mono-num">
                  大津=長野・山梨上空 / 豊川=富士・静岡上空
                </div>
              </div>

              <div>
                <div class="meteor-sub-label mono-num">
                  <span>大気圏突入ビュー</span>
                  <span style="color:var(--text-muted);">放射点・SNR・超高層風連動</span>
                </div>
                <div class="meteor-canvas-wrap">
                  <canvas id="meteorSkyCanvas" class="meteor-stage-canvas" width="580" height="224"></canvas>
                </div>
                <div id="meteorRadiantCaption" class="meteor-stage-note mono-num">
                  ふたご座放射点 計算中 · 物理モデル再現
                </div>
              </div>
            </div>

            <div class="meteor-detail-charts-grid">
              <div>
                <div class="meteor-sub-label mono-num">
                  <span>拡大ウォーターフォール</span>
                  <span style="color:var(--text-muted);">±1000 Hz · 橙線=再生位置</span>
                </div>
                <div class="meteor-canvas-wrap">
                  <canvas id="meteorDetailWfCanvas" class="meteor-wf-canvas" width="560" height="164"></canvas>
                </div>
              </div>

              <div>
                <div class="meteor-sub-label mono-num">
                  <span>ミリ秒エンベロープ ＆ ドップラー偏移</span>
                  <span style="color:var(--text-muted);">青緑: SNR · 橙: 偏移</span>
                </div>
                <div class="meteor-canvas-wrap">
                  <canvas id="meteorDetailEnvCanvas" class="meteor-env-canvas" width="480" height="164"></canvas>
                </div>
              </div>
            </div>

            <div id="meteorEventInsight" class="meteor-event-insight">
              <div class="meteor-event-insight-row">
                <span class="meteor-event-insight-key mono-num">電離規模</span>
                <span id="meteorInsightScale" class="meteor-event-insight-val">イベントを選択するとプラズマ密度・流星体サイズの目安を表示します</span>
              </div>
              <div class="meteor-event-insight-row">
                <span class="meteor-event-insight-key mono-num">空域と起源</span>
                <span id="meteorInsightOrigin" class="meteor-event-insight-val">送信局距離と放射点仰角から流星純度と起源を推定します</span>
              </div>
              <div class="meteor-event-insight-row">
                <span class="meteor-event-insight-key mono-num">超高層風・速度</span>
                <span id="meteorInsightWind" class="meteor-event-insight-val">ドップラー偏移幅から高度 100 km の風や速度変化を読み解きます</span>
              </div>
            </div>
          </div>
        </div>

        <div id="meteorGlobalInsight" class="meteor-insight-strip">
          <div class="meteor-insight-head">
            <span class="meteor-insight-tag mono-num">OBSERVATION INSIGHT // いまの観測から読み取れる示唆</span>
            <span id="meteorPurityMeta" class="mono-num" style="font-size:0.72rem; color:var(--text-muted);">遠距離高純度: 0 件 · 近距離参考: 0 件</span>
          </div>
          <div id="meteorGlobalInsightText" class="meteor-insight-body">
            53 MHz 帯 4 局の観測データを集計しています。
          </div>
        </div>

        <div class="meteor-grid-2">
          <div class="meteor-card">
            <div class="meteor-card-header">
              <span class="meteor-card-title">時間別出現数（JST）</span>
              <span class="meteor-legend-row mono-num">
                <span class="meteor-legend-item"><span class="meteor-legend-dot" style="background:#5c9ead;"></span>短</span>
                <span class="meteor-legend-item"><span class="meteor-legend-dot" style="background:#d4a039;"></span>長</span>
                <span class="meteor-legend-item"><span class="meteor-legend-dot" style="background:#c9534b;"></span>ヘッド</span>
              </span>
            </div>
            <div class="meteor-canvas-wrap">
              <canvas id="meteorFluxCanvas" class="meteor-chart-canvas" width="640" height="210"></canvas>
            </div>
            <div id="meteorFluxMeta" class="meteor-stage-note mono-num">
              1時間ごとの検出エコー数推移（12/14 23:00 極大ライン対応）
            </div>
          </div>

          <div class="meteor-card">
            <div class="meteor-card-header">
              <span class="meteor-card-title">10分間 連続ウォーターフォール</span>
              <div id="meteorStationTabs" class="meteor-station-tabs"></div>
            </div>
            <div class="meteor-canvas-wrap">
              <canvas id="meteorRollingCanvas" class="meteor-chart-canvas" width="600" height="210"></canvas>
            </div>
            <div id="meteorRollingMeta" class="meteor-stage-note mono-num">
              初回サマリ待機中（1秒 Max-Hold · 10分間隔更新）
            </div>
          </div>
        </div>

        <section id="meteorSequenceSection" class="meteor-trivia-section" aria-label="流星電波観測の仕組みと検出シーケンス">
          <div class="meteor-card-header">
            <span class="meteor-card-title">流星電波観測の背景 ＆ 検出シーケンス</span>
            <span class="mono-num" style="font-size:0.72rem; color:var(--text-muted);">バイスタティック・レーダー方式 · 53 MHz 帯 CW 前方散乱</span>
          </div>
          <div id="meteorBackgroundCards" class="meteor-bg-grid">
            <div class="meteor-bg-card">
              <span class="meteor-bg-label mono-num">BACKGROUND 01 // BISTATIC RADAR</span>
              <div class="meteor-bg-title">なぜ受信機だけで広域レーダーになるのか</div>
              <div class="meteor-bg-text">遠方の観測用ビーコン局（大津・豊川など）が、周波数の安定した無変調の連続波（CW）を 53 MHz 帯で 24 時間上空へ送信しています。送信を遠方に任せ、自宅は受信専用（RTL-SDR）に徹する「バイスタティック方式」を採ることで、送信免許なしで関東〜関西の上空 100 km に広がる流星反射面を監視できます。</div>
            </div>
            <div class="meteor-bg-card">
              <span class="meteor-bg-label mono-num">BACKGROUND 02 // REFERENCE DELTA</span>
              <div class="meteor-bg-title">基準電波との「差」から突入・規模・風を読み解く</div>
              <div class="meteor-bg-text">送信局は決まった周波数と出力を保ち続けるため、受信側では普段の無音状態との違いがそのまま物理量になります。信号が突然現れれば流星突入の証拠となり、受信強度と持続時間からは電離柱の電子密度（流星の規模）が分かります。さらに基準周波数からのズレや揺れ（ドップラー偏移）を追えば、突入速度や高度 100 km の超高層風の動きも推定できます。</div>
            </div>
            <div class="meteor-bg-card">
              <span class="meteor-bg-label mono-num">BACKGROUND 03 // 4-STATION WIDEBAND</span>
              <div class="meteor-bg-title">なぜ 4 局を同時に見張っているのか</div>
              <div class="meteor-bg-text">RTL-SDR 1 台の広帯域（1.024 MHz）で 4 局を一括受信しています。大津（360 km）と豊川（220 km）は地球の丸みと山岳で直接波が遮られるため、届いた信号が流星反射である確度が極めて高い「本命局」です。一方、近距離の東村山（25 km）・柏（30 km）は受信系の動作確認や近距離フェージングとの比較に活用し、4 段階の DSP ゲートで家電雑音や航空機反射を切り分けます。</div>
            </div>
          </div>

          <!-- Visual 1: Forward Scatter Geometry Cross-Section -->
          <div class="meteor-visual-card" style="margin-bottom:12px;">
            <div class="meteor-visual-title">
              <span>前方散乱の幾何学（断面図）— なぜ遠距離局は流星だけが届くのか</span>
              <span class="mono-num" style="font-size:0.71rem; color:var(--text-muted);">鏡面反射条件 · 高度 85–110 km（下部熱圏・E層付近）</span>
            </div>
            <svg id="meteorGeometrySvg" class="meteor-visual-svg" viewBox="0 0 1120 230" role="img" aria-label="バイスタティック前方散乱の断面図">
              <defs>
                <linearGradient id="meteorAtmoGrad" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stop-color="#D4A039" stop-opacity="0.16"></stop>
                  <stop offset="100%" stop-color="#D4A039" stop-opacity="0.02"></stop>
                </linearGradient>
              </defs>
              <!-- Meteor ionization layer band (85-110km) -->
              <rect x="20" y="28" width="1080" height="44" rx="4" fill="url(#meteorAtmoGrad)" stroke="rgba(212,160,57,0.28)" stroke-dasharray="4 4"></rect>
              <text x="34" y="45" fill="#D4A039" font-family="JetBrains Mono, sans-serif" font-size="10.5" font-weight="500">流星電離層（高度 85–110 km / 大気密度が急増し流星体が蒸発・電離）</text>

              <!-- Aircraft altitude reference (10km) -->
              <line x1="20" y1="138" x2="1100" y2="138" stroke="rgba(234,232,225,0.10)" stroke-dasharray="2 4"></line>
              <text x="34" y="132" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9.5">航空機巡航高度（約 10 km）</text>

              <!-- Curved Earth surface -->
              <path d="M 20 198 Q 560 144 1100 198 L 1100 220 L 20 220 Z" fill="#1C1C1A" stroke="rgba(234,232,225,0.22)" stroke-width="1.5"></path>

              <!-- Mountain silhouette between Otsu and Tokyo -->
              <path d="M 430 165 L 485 144 L 530 156 L 575 138 L 625 162 Z" fill="#262623" stroke="rgba(234,232,225,0.18)" stroke-width="1"></path>
              <text x="548" y="182" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9.5" text-anchor="middle">南アルプス・地球の丸み</text>

              <!-- Meteor plasma trail at midpoint -->
              <line x1="510" y1="36" x2="610" y2="66" stroke="#E07A38" stroke-width="4" stroke-linecap="round"></line>
              <line x1="510" y1="36" x2="610" y2="66" stroke="#FFF2D6" stroke-width="1.5" stroke-linecap="round"></line>
              <circle cx="560" cy="51" r="14" fill="rgba(224,122,56,0.18)" stroke="#E07A38" stroke-dasharray="3 2"></circle>
              <text x="622" y="47" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10.5" font-weight="500">電離プラズマ柱（鏡面反射点）</text>
              <text x="622" y="62" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9.5">入射角 = 反射角となる接平面上で前方散乱</text>

              <!-- Forward scatter path (Otsu -> Plasma -> Tokyo) -->
              <line x1="120" y1="184" x2="554" y2="53" stroke="#D4A039" stroke-width="2" marker-end="url(#meteorArrWarn)"></line>
              <text x="310" y="106" fill="#D4A039" font-family="JetBrains Mono, sans-serif" font-size="10" text-anchor="middle" transform="rotate(-17 310 106)">53.372 MHz 連続波（50W）</text>
              <line x1="566" y1="53" x2="994" y2="184" stroke="#4E9F76" stroke-width="2.2" marker-end="url(#meteorArrOk)"></line>
              <text x="802" y="106" fill="#4E9F76" font-family="JetBrains Mono, sans-serif" font-size="10" text-anchor="middle" transform="rotate(17 802 106)">前方散乱エコー（一瞬だけ到達）</text>

              <!-- Blocked direct wave -->
              <line x1="132" y1="186" x2="508" y2="156" stroke="#C9534B" stroke-width="1.3" stroke-dasharray="5 4"></line>
              <text x="518" y="160" fill="#C9534B" font-family="JetBrains Mono, sans-serif" font-size="12" font-weight="700">×</text>
              <text x="315" y="176" fill="#C9534B" font-family="JetBrains Mono, sans-serif" font-size="9.5" text-anchor="middle">直接波は地表・山岳で遮蔽</text>

              <!-- Nearby station & aircraft scatter note -->
              <circle cx="885" cy="176" r="4" fill="#5c9ead"></circle>
              <text x="885" y="210" fill="#5c9ead" font-family="JetBrains Mono, sans-serif" font-size="9.5" text-anchor="middle">東村山・柏 (25–30km)</text>
              <line x1="885" y1="172" x2="940" y2="138" stroke="#5c9ead" stroke-width="1.1" stroke-dasharray="3 3"></line>
              <line x1="940" y1="138" x2="996" y2="182" stroke="#5c9ead" stroke-width="1.1" stroke-dasharray="3 3"></line>
              <text x="942" y="132" fill="#5c9ead" font-family="JetBrains Mono, sans-serif" font-size="9" text-anchor="middle">航空機反射</text>

              <!-- TX / RX markers -->
              <circle cx="120" cy="186" r="5" fill="#D4A039"></circle>
              <text x="120" y="210" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10.5" font-weight="500" text-anchor="middle">送信局: 大津 (JE3AKE) / 360 km</text>
              <circle cx="1000" cy="186" r="5" fill="#4E9F76"></circle>
              <text x="1000" y="210" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10.5" font-weight="500" text-anchor="middle">受信局: 東京ベランダ (RTL-SDR)</text>
            </svg>
            <div class="meteor-visual-caption">
              53 MHz の電波は通常、電離層を突き抜けて宇宙へ抜けるため、360 km 離れた大津からの直接波は地球の丸みと山岳に阻まれて東京には届きません。流星が高度 85〜110 km へ突入し、送信局と受信局を焦点とする回転楕円面の接線方向に電離プラズマ柱が作られた瞬間だけ、電波が前方散乱されてベランダのアンテナへ降り注ぎます。
            </div>
          </div>

          <div class="meteor-seq-wrap">
            <svg id="meteorSequenceSvg" class="meteor-seq-svg" viewBox="0 0 1120 356" role="img" aria-label="各地上局から自宅ベランダでの流星判定までのシーケンス図">
              <defs>
                <marker id="meteorArrMuted" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#6B6963"></path>
                </marker>
                <marker id="meteorArrTeal" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#5c9ead"></path>
                </marker>
                <marker id="meteorArrAccent" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#E07A38"></path>
                </marker>
                <marker id="meteorArrWarn" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#D4A039"></path>
                </marker>
                <marker id="meteorArrOk" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#4E9F76"></path>
                </marker>
              </defs>

              <!-- Lifelines -->
              <line x1="112" y1="54" x2="112" y2="344" stroke="rgba(234,232,225,0.14)" stroke-dasharray="4 4"></line>
              <line x1="336" y1="54" x2="336" y2="344" stroke="rgba(234,232,225,0.14)" stroke-dasharray="4 4"></line>
              <line x1="560" y1="54" x2="560" y2="344" stroke="rgba(234,232,225,0.14)" stroke-dasharray="4 4"></line>
              <line x1="784" y1="54" x2="784" y2="344" stroke="rgba(234,232,225,0.14)" stroke-dasharray="4 4"></line>
              <line x1="1008" y1="54" x2="1008" y2="344" stroke="rgba(234,232,225,0.14)" stroke-dasharray="4 4"></line>

              <!-- Actor Headers -->
              <g font-family="JetBrains Mono, -apple-system, sans-serif" text-anchor="middle">
                <rect x="20" y="10" width="184" height="42" rx="4" fill="#1C1C1A" stroke="rgba(234,232,225,0.22)"></rect>
                <text x="112" y="28" fill="#EAE8E1" font-size="11.5" font-weight="500">1. 各地上局 (送信)</text>
                <text x="112" y="44" fill="#9E9B93" font-size="10">大津 JE3AKE 等 / 53MHz CW</text>

                <rect x="244" y="10" width="184" height="42" rx="4" fill="#1C1C1A" stroke="rgba(212,160,57,0.45)"></rect>
                <text x="336" y="28" fill="#EAE8E1" font-size="11.5" font-weight="500">2. 高度 100 km 上空</text>
                <text x="336" y="44" fill="#D4A039" font-size="10">長野・山梨付近の電離帯</text>

                <rect x="468" y="10" width="184" height="42" rx="4" fill="#1C1C1A" stroke="rgba(78,159,118,0.45)"></rect>
                <text x="560" y="28" fill="#EAE8E1" font-size="11.5" font-weight="500">3. 自宅ベランダ (受信)</text>
                <text x="560" y="44" fill="#4E9F76" font-size="10">ダイポール + RTL-SDR V4</text>

                <rect x="692" y="10" width="184" height="42" rx="4" fill="#1C1C1A" stroke="rgba(92,158,173,0.45)"></rect>
                <text x="784" y="28" fill="#EAE8E1" font-size="11.5" font-weight="500">4. GPD Pocket3 (Rust)</text>
                <text x="784" y="44" fill="#5c9ead" font-size="10">meteor.rs / 32ms FFT</text>

                <rect x="916" y="10" width="184" height="42" rx="4" fill="#1C1C1A" stroke="rgba(224,122,56,0.45)"></rect>
                <text x="1008" y="28" fill="#EAE8E1" font-size="11.5" font-weight="500">5. 観測コンソール</text>
                <text x="1008" y="44" fill="#E07A38" font-size="10">S3 → 06 / 流星 HRO</text>
              </g>

              <!-- Phase 1: Normal (No Meteor) -->
              <rect x="16" y="64" width="1088" height="46" rx="4" fill="rgba(234,232,225,0.025)" stroke="rgba(234,232,225,0.07)"></rect>
              <text x="26" y="80" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="10">通常時 (流星なし)</text>
              <line x1="112" y1="96" x2="330" y2="96" stroke="#6B6963" stroke-width="1.4" marker-end="url(#meteorArrMuted)"></line>
              <text x="224" y="90" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="10.5" text-anchor="middle">53.372 MHz 連続波 (50W) を24時間送信</text>
              <line x1="336" y1="96" x2="546" y2="96" stroke="#6B6963" stroke-width="1.2" stroke-dasharray="4 4"></line>
              <text x="553" y="100" fill="#C9534B" font-family="JetBrains Mono, sans-serif" font-size="12" font-weight="600" text-anchor="middle">×</text>
              <text x="444" y="90" fill="#6B6963" font-family="JetBrains Mono, sans-serif" font-size="10" text-anchor="middle">地球の丸みと山岳で遮られ届かず (-83 dBFS 無音)</text>

              <!-- Phase 2: Meteor Forward Scatter -->
              <rect x="16" y="120" width="1088" height="74" rx="4" fill="rgba(212,160,57,0.05)" stroke="rgba(212,160,57,0.22)"></rect>
              <text x="26" y="136" fill="#D4A039" font-family="JetBrains Mono, sans-serif" font-size="10">流星突入時 (前方散乱)</text>
              <rect x="254" y="142" width="164" height="22" rx="3" fill="#1C1C1A" stroke="rgba(212,160,57,0.55)"></rect>
              <text x="336" y="157" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10" text-anchor="middle">秒速35kmで電離・プラズマ柱生成</text>
              <line x1="112" y1="180" x2="328" y2="180" stroke="#D4A039" stroke-width="1.8" marker-end="url(#meteorArrWarn)"></line>
              <text x="224" y="174" fill="#D4A039" font-family="JetBrains Mono, sans-serif" font-size="10.5" text-anchor="middle">53.372 MHz がプラズマ柱に到達</text>
              <line x1="336" y1="180" x2="552" y2="180" stroke="#4E9F76" stroke-width="2" marker-end="url(#meteorArrOk)"></line>
              <text x="448" y="174" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10.5" text-anchor="middle">前方散乱波が東京へ一瞬だけ届く</text>
              <line x1="560" y1="180" x2="776" y2="180" stroke="#5c9ead" stroke-width="1.8" marker-end="url(#meteorArrTeal)"></line>
              <text x="672" y="174" fill="#5c9ead" font-family="JetBrains Mono, sans-serif" font-size="10.5" text-anchor="middle">1.024 MSPS 生I/Q (4局一括)</text>

              <!-- Phase 3: 4-Stage Meteor Identification Gate -->
              <rect x="16" y="204" width="1088" height="86" rx="4" fill="rgba(92,158,173,0.05)" stroke="rgba(92,158,173,0.22)"></rect>
              <text x="26" y="220" fill="#5c9ead" font-family="JetBrains Mono, sans-serif" font-size="10">雑音と流星を切り分ける 4 段階 DSP ゲート（65,536点 FFT · 周波数分解能 15.6 Hz · 時間刻み 32 ms）</text>

              <g font-family="JetBrains Mono, -apple-system, sans-serif">
                <rect x="28" y="230" width="246" height="48" rx="4" fill="#1C1C1A" stroke="rgba(234,232,225,0.16)"></rect>
                <text x="40" y="248" fill="#5c9ead" font-size="10.5" font-weight="500">GATE 1 · 狭帯域スパイク検出</text>
                <text x="40" y="266" fill="#9E9B93" font-size="10">平常時の中央値より +6.0 dB 超の鋭いピーク</text>

                <rect x="296" y="230" width="246" height="48" rx="4" fill="#1C1C1A" stroke="rgba(234,232,225,0.16)"></rect>
                <text x="308" y="248" fill="#5c9ead" font-size="10.5" font-weight="500">GATE 2 · 広帯域ノイズ棄却</text>
                <text x="308" y="266" fill="#9E9B93" font-size="10">フロア全体が +4.5 dB 上昇する家電・雷を除外</text>

                <rect x="564" y="230" width="246" height="48" rx="4" fill="#1C1C1A" stroke="rgba(234,232,225,0.16)"></rect>
                <text x="576" y="248" fill="#5c9ead" font-size="10.5" font-weight="500">GATE 3 · 連続持続チェック</text>
                <text x="576" y="266" fill="#9E9B93" font-size="10">連続 3 フレーム (96 ms) 以上の持続で確定</text>

                <rect x="832" y="230" width="260" height="48" rx="4" fill="#1C1C1A" stroke="rgba(224,122,56,0.4)"></rect>
                <text x="844" y="248" fill="#E07A38" font-size="10.5" font-weight="500">GATE 4 · 物理分類 &amp; 可聴化</text>
                <text x="844" y="266" fill="#9E9B93" font-size="10">短/長/ヘッド分類 + 812.5 Hz ビート音生成</text>
              </g>

              <!-- Phase 4: Output to S3 and Viewer -->
              <line x1="784" y1="322" x2="1000" y2="322" stroke="#E07A38" stroke-width="2" marker-end="url(#meteorArrAccent)"></line>
              <text x="892" y="314" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10.5" text-anchor="middle">イベント JSON + 音声 WAV → Garage S3 (meteor/)</text>
              <text x="1008" y="338" fill="#E07A38" font-family="JetBrains Mono, sans-serif" font-size="10" text-anchor="middle">マップ表示 · 大気圏再現 · 音再生</text>
              <text x="390" y="326" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="10" text-anchor="middle">遠距離の大津 (360 km)・豊川 (220 km) は直接波も航空機反射も届きにくく、流星エコーの確度が高い</text>
            </svg>
          </div>

          <div class="meteor-station-guide mono-num">
            <div class="meteor-station-guide-item">
              <div class="meteor-station-guide-title"><span>大津 (JE3AKE)</span><span style="color:#D4A039;">360 km · 本命</span></div>
              <div class="meteor-station-guide-desc">53.372 MHz / 50W。直接波が届かない距離のため、受信できれば長野・山梨上空の流星反射である確度が極めて高い。</div>
            </div>
            <div class="meteor-station-guide-item">
              <div class="meteor-station-guide-title"><span>豊川 (JA2SDA)</span><span style="color:#D4A039;">220 km · 本命</span></div>
              <div class="meteor-station-guide-desc">53.100 MHz / 50W（GPS 同期）。周波数の基準精度が高く、富士山〜駿河湾上空の高度 100 km 反射を狙える。</div>
            </div>
            <div class="meteor-station-guide-item">
              <div class="meteor-station-guide-title"><span>東村山 (JJ1RLQ)</span><span style="color:var(--text-muted);">25 km · 参考</span></div>
              <div class="meteor-station-guide-desc">52.905 MHz / 50W。受信系の疎通確認用。近距離のため羽田・横田周辺の航空機反射も混入しやすい。</div>
            </div>
            <div class="meteor-station-guide-item">
              <div class="meteor-station-guide-title"><span>柏 (JS1TYO/1)</span><span style="color:var(--text-muted);">30 km · 参考</span></div>
              <div class="meteor-station-guide-desc">53.7458 MHz / 10W。北東方向の補助監視および近距離フェージングとの比較用。</div>
            </div>
          </div>
        </section>

        <section id="meteorTriviaSection" class="meteor-trivia-section" aria-label="流星電波観測の物理と豆知識">
          <div class="meteor-card-header">
            <span class="meteor-card-title">流星電波観測の読み解き ＆ 物理豆知識</span>
            <span class="mono-num" style="font-size:0.72rem; color:var(--text-muted);">HRO 53 MHz Forward Scatter · 高度 85–110 km</span>
          </div>

          <!-- Visual 2 & 3: Echo Types + Dawn Peak & Wavelength Law -->
          <div class="meteor-visual-grid">
            <div class="meteor-visual-card">
              <div class="meteor-visual-title">
                <span>3 種類のエコー波形と物理の違い（ウォーターフォール見本）</span>
                <span class="mono-num" style="font-size:0.7rem; color:var(--text-muted);">縦: 周波数偏移 / 横: 時間</span>
              </div>
              <svg id="meteorEchoTypesSvg" class="meteor-visual-svg" viewBox="0 0 540 190" role="img" aria-label="短・長・ヘッドエコーのウォーターフォール比較図">
                <!-- Panel 1: Underdense -->
                <rect x="8" y="8" width="166" height="174" rx="4" fill="#141413" stroke="rgba(92,158,173,0.35)"></rect>
                <text x="18" y="25" fill="#5c9ead" font-family="JetBrains Mono, sans-serif" font-size="10.5" font-weight="600">1. 短・アンダーデンス</text>
                <line x1="18" y1="84" x2="164" y2="84" stroke="rgba(234,232,225,0.16)" stroke-dasharray="3 3"></line>
                <text x="164" y="79" fill="#6B6963" font-family="JetBrains Mono, sans-serif" font-size="8.5" text-anchor="end">0 Hz</text>
                <!-- Sharp vertical-like brief blip -->
                <rect x="52" y="79" width="22" height="10" rx="2" fill="#5c9ead" opacity="0.95"></rect>
                <rect x="74" y="81" width="18" height="6" rx="2" fill="#5c9ead" opacity="0.45"></rect>
                <rect x="92" y="82" width="12" height="4" rx="2" fill="#5c9ead" opacity="0.2"></rect>
                <text x="18" y="122" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="9.5">電子線密度 q &lt; 10¹⁴ /m</text>
                <text x="18" y="138" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">電波が柱を透過しつつ散乱。</text>
                <text x="18" y="152" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">0.1〜0.5 s で指数減衰。</text>
                <text x="18" y="170" fill="#5c9ead" font-family="JetBrains Mono, sans-serif" font-size="9.5">音: 短い「ピン」</text>

                <!-- Panel 2: Overdense -->
                <rect x="187" y="8" width="166" height="174" rx="4" fill="#141413" stroke="rgba(212,160,57,0.4)"></rect>
                <text x="197" y="25" fill="#D4A039" font-family="JetBrains Mono, sans-serif" font-size="10.5" font-weight="600">2. 長・オーバーデンス</text>
                <line x1="197" y1="84" x2="343" y2="84" stroke="rgba(234,232,225,0.16)" stroke-dasharray="3 3"></line>
                <!-- Long wavy ribbon due to upper-atmosphere wind -->
                <path d="M 206 84 C 224 74, 240 96, 260 82 C 280 68, 302 95, 336 78" fill="none" stroke="#D4A039" stroke-width="7" stroke-linecap="round" opacity="0.88"></path>
                <path d="M 206 84 C 224 74, 240 96, 260 82 C 280 68, 302 95, 336 78" fill="none" stroke="#FFF2D6" stroke-width="2" stroke-linecap="round"></path>
                <text x="197" y="122" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="9.5">電子線密度 q ≥ 10¹⁴ /m</text>
                <text x="197" y="138" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">プラズマ表面で全反射し持続。</text>
                <text x="197" y="152" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">超高層風で周波数が波打つ。</text>
                <text x="197" y="170" fill="#D4A039" font-family="JetBrains Mono, sans-serif" font-size="9.5">音: 揺れる「ワァン…」</text>

                <!-- Panel 3: Head Echo -->
                <rect x="366" y="8" width="166" height="174" rx="4" fill="#141413" stroke="rgba(224,122,56,0.45)"></rect>
                <text x="376" y="25" fill="#E07A38" font-family="JetBrains Mono, sans-serif" font-size="10.5" font-weight="600">3. ヘッドエコー候補</text>
                <line x1="376" y1="84" x2="522" y2="84" stroke="rgba(234,232,225,0.16)" stroke-dasharray="3 3"></line>
                <!-- Fast downward chirp -->
                <path d="M 392 44 Q 422 72 454 106" fill="none" stroke="#E07A38" stroke-width="4.5" stroke-linecap="round"></path>
                <path d="M 392 44 Q 422 72 454 106" fill="none" stroke="#FFF2D6" stroke-width="1.5" stroke-linecap="round"></path>
                <rect x="454" y="80" width="50" height="8" rx="2" fill="#D4A039" opacity="0.55"></rect>
                <text x="376" y="122" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="9.5">突入先端の球状プラズマ反射</text>
                <text x="376" y="138" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">秒速数十 km の接近→通過で</text>
                <text x="376" y="152" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">周波数が急降下する軌跡。</text>
                <text x="376" y="170" fill="#E07A38" font-family="JetBrains Mono, sans-serif" font-size="9.5">音: 急掃引「ピュイーン」</text>
              </svg>
            </div>

            <div class="meteor-visual-card">
              <div class="meteor-visual-title">
                <span>なぜ朝方に増えるのか ＆ 53 MHz が有利な物理則</span>
                <span class="mono-num" style="font-size:0.7rem; color:var(--text-muted);">公転速度 30 km/s · Pᵣ ∝ λ³, τ ∝ λ²</span>
              </div>
              <svg id="meteorPhysicsSvg" class="meteor-visual-svg" viewBox="0 0 540 190" role="img" aria-label="地球の公転と朝方ピークおよび53MHz波長則の比較図">
                <!-- Left half: Earth orbit & Dawn peak -->
                <rect x="8" y="8" width="258" height="174" rx="4" fill="#141413" stroke="rgba(234,232,225,0.12)"></rect>
                <text x="18" y="25" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10" font-weight="600">地球の公転と朝方ピーク (06:00 JST)</text>
                <!-- Orbit arrow -->
                <line x1="136" y1="102" x2="136" y2="40" stroke="#E07A38" stroke-width="2" marker-end="url(#meteorArrAccent)"></line>
                <text x="144" y="50" fill="#E07A38" font-family="JetBrains Mono, sans-serif" font-size="9">公転進行方向 (30 km/s)</text>
                <!-- Earth circle: day right, night left -->
                <circle cx="136" cy="108" r="32" fill="#1E2B38" stroke="rgba(234,232,225,0.3)" stroke-width="1.2"></circle>
                <path d="M 136 76 A 32 32 0 0 1 136 140 Z" fill="rgba(212,160,57,0.22)"></path>
                <text x="136" y="72" fill="#D4A039" font-family="JetBrains Mono, sans-serif" font-size="9" text-anchor="middle" font-weight="600">06:00 (明け方: 正面衝突)</text>
                <text x="136" y="153" fill="#6B6963" font-family="JetBrains Mono, sans-serif" font-size="9" text-anchor="middle">18:00 (夕方: 追いつく粒のみ)</text>
                <text x="92" y="111" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="8.5" text-anchor="end">00:00</text>
                <text x="180" y="111" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="8.5">12:00</text>
                <!-- Incoming meteoroids from top -->
                <line x1="94" y1="42" x2="112" y2="66" stroke="#5c9ead" stroke-width="1.4" stroke-dasharray="2 2"></line>
                <line x1="178" y1="42" x2="160" y2="66" stroke="#5c9ead" stroke-width="1.4" stroke-dasharray="2 2"></line>
                <text x="18" y="172" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">朝方は進行方向が真上を向き散発流星が最多</text>

                <!-- Right half: Wavelength Law 53 MHz vs 137 MHz -->
                <rect x="274" y="8" width="258" height="174" rx="4" fill="#141413" stroke="rgba(234,232,225,0.12)"></rect>
                <text x="284" y="25" fill="#EAE8E1" font-family="JetBrains Mono, sans-serif" font-size="10" font-weight="600">波長則: 53 MHz vs 137 MHz</text>

                <text x="284" y="49" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9.5">受信電力 (Pᵣ ∝ λ³)</text>
                <rect x="284" y="55" width="210" height="14" rx="2" fill="#E07A38"></rect>
                <text x="498" y="66" fill="#E07A38" font-family="JetBrains Mono, sans-serif" font-size="9.5" font-weight="600">17倍</text>
                <text x="290" y="65" fill="#141413" font-family="JetBrains Mono, sans-serif" font-size="8.5" font-weight="600">53 MHz (λ = 5.66 m)</text>
                <rect x="284" y="73" width="14" height="12" rx="2" fill="#6B6963"></rect>
                <text x="304" y="83" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="8.5">137 MHz (λ = 2.19 m · 基準 1倍)</text>

                <text x="284" y="109" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9.5">エコー持続時間 (τ ∝ λ²)</text>
                <rect x="284" y="115" width="176" height="14" rx="2" fill="#4E9F76"></rect>
                <text x="466" y="126" fill="#4E9F76" font-family="JetBrains Mono, sans-serif" font-size="9.5" font-weight="600">6.7倍</text>
                <text x="290" y="125" fill="#141413" font-family="JetBrains Mono, sans-serif" font-size="8.5" font-weight="600">53 MHz (+8.2 dB 相当の滞在時間)</text>
                <rect x="284" y="133" width="26" height="12" rx="2" fill="#6B6963"></rect>
                <text x="316" y="143" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="8.5">137 MHz (基準 1倍)</text>

                <text x="284" y="172" fill="#9E9B93" font-family="JetBrains Mono, sans-serif" font-size="9">低周波ほど有利だが 30 MHz 以下は電離層雑音が増大</text>
              </svg>
            </div>
          </div>

          <div class="meteor-trivia-grid">
            <div class="meteor-trivia-card">
              <span class="meteor-trivia-num mono-num">01 // DAYTIME &amp; DAWN</span>
              <div class="meteor-trivia-title">なぜ昼間や曇天でも流星を捉えられるのか</div>
              <div class="meteor-trivia-text">波長 5.6 m の 53 MHz 電波は雲粒や雨滴による散乱をほとんど受けず、太陽光の影響も受けません。さらに午前 6 時前後は地球の公転進行方向（秒速約 30 km）が観測地の天頂付近を向くため、大気へ正面から飛び込む散発流星が増えます。肉眼では見られない昼間や明け方こそ、電波観測が本領を発揮する時間帯です。</div>
            </div>
            <div class="meteor-trivia-card">
              <span class="meteor-trivia-num mono-num">02 // WAVELENGTH LAW</span>
              <div class="meteor-trivia-title">137 MHz ではなく 53 MHz を使う理由</div>
              <div class="meteor-trivia-text">アンダーデンス散乱の受信電力は波長の 3 乗（λ³）、エコーの減衰時定数は波長の 2 乗（λ²）に比例します。気象衛星に使う 137 MHz（λ = 2.19 m）と比べると、53 MHz（λ = 5.66 m）は受信電力が約 17 倍（+12.3 dB）、持続時間が約 6.7 倍も有利です。一方、30 MHz 以下の短波帯では通常の電離層反射や銀河雑音が強まるため、50〜53 MHz 帯が流星観測の最適帯域とされています。</div>
            </div>
            <div class="meteor-trivia-card">
              <span class="meteor-trivia-num mono-num">03 // PLASMA FREQUENCY</span>
              <div class="meteor-trivia-title">短い「ピン」と長い「ワァン…」を分ける臨界密度</div>
              <div class="meteor-trivia-text">流星が空気分子と衝突して作る電離柱には、電子密度 nₑ で決まる固有のプラズマ周波数 fₚ ≈ 9√nₑ [Hz] があります。fₚ が 53 MHz を下回る（nₑ &lt; 約 3.5×10¹³ 個/m³）と、電波は柱を通り抜けながら個々の電子で弱く散乱されるため 0.1〜0.5 秒で消えます。臨界値を超えるとプラズマ柱の表面が電波を全反射する境界面になり、拡散して薄まるまで数秒〜数十秒も続くロングエコーになります。</div>
            </div>
            <div class="meteor-trivia-card">
              <span class="meteor-trivia-num mono-num">04 // BEATDOWN &amp; WIND</span>
              <div class="meteor-trivia-title">音の正体は電波の周波数変換、揺れは高度 100 km の風</div>
              <div class="meteor-trivia-text">流星が燃える高度 100 km は大気が極めて薄く、音波は地上まで届きません。ここで聴いている音は、53 MHz 帯の受信電波をデジタル信号処理で 812.5 Hz 基準の可聴域へ落としたビート音です。ロングエコー中に音程が上下して「ワァン…」と揺れるのは、高度 90〜105 km を秒速 50〜100 m で吹く超高層風が電離柱を流し、反射波に数 Hz〜十数 Hz のドップラー偏移をもたらすためです。</div>
            </div>
            <div class="meteor-trivia-card">
              <span class="meteor-trivia-num mono-num">05 // ASTEROID PARENT</span>
              <div class="meteor-trivia-title">ふたご座流星群の母天体は「岩石質の小惑星」</div>
              <div class="meteor-trivia-text">多くの流星群は氷とチリでできた彗星を起源としますが、ふたご座流星群の母天体は水星軌道の内側まで太陽へ近づく小惑星 (3200) ファエトンです。太陽熱で表面が割れて放出された岩石質の粒は密度が高く（約 2–3 g/cm³）、大気の奥深く（高度 85 km 付近）まで崩れずに突入するため、明るく電子密度の高い電離柱を作りやすいのが特徴です。</div>
            </div>
            <div class="meteor-trivia-card">
              <span class="meteor-trivia-num mono-num">06 // ASYMMETRIC PEAK</span>
              <div class="meteor-trivia-title">極大は「ゆっくり増えて、急に減る」非対称カーブ</div>
              <div class="meteor-trivia-text">地球がふたご座流星群のダストの帯を横切るとき、出現数は極大（12/14 23:00 JST 頃）に向けて 1〜2 日かけて緩やかに増え、極大を過ぎると半日〜1 日ほどで急激に減少します。これは太陽輻射圧（ポインティング・ロバートソン効果）により粒の大きさごとに軌道分布が偏るためで、時間別グラフを見ると地球がダスト帯を通り抜ける様子をそのまま追えます。</div>
            </div>
          </div>
        </section>
      </div>
    </div><!-- /#wsMeteor -->

    <!-- 07 / ONTOLOGY Workspace -->
    <div id="wsOntology" class="workspace-pane">
      <div class="workspace-panel">
        <div class="workspace-panel-header">
          <div>
            <span class="workspace-panel-code">07 / オントロジー</span>
            <span class="workspace-panel-title">openCAESAR (OML) × Ontop (VKG) デジタルスレッド &amp; 要件 V&amp;V</span>
          </div>
          <button type="button" class="btn-refresh" onclick="ontLoadReport(true)">更新</button>
        </div>

        <div id="ontStatusBar" class="analytics-status-bar">
          <span>状態: 待機中...</span>
          <span class="mono-num">S3: analytics/ontology_report.json</span>
        </div>

        <div class="ont-kpi-grid">
          <div class="ont-kpi-card">
            <div class="ont-kpi-label">openCAESAR / Openllet 推論</div>
            <div id="ontKpiReason" class="ont-kpi-value">-</div>
            <div id="ontKpiReasonSub" class="ont-kpi-sub">Consistency / Satisfiability</div>
          </div>
          <div class="ont-kpi-card">
            <div class="ont-kpi-label">要件検証 (V&amp;V) ステータス</div>
            <div id="ontKpiVV" class="ont-kpi-value">-</div>
            <div id="ontKpiVVSub" class="ont-kpi-sub">PASS / FAIL / NO_DATA</div>
          </div>
          <div class="ont-kpi-card">
            <div class="ont-kpi-label">Ontop VKG (SPARQL → DuckDB)</div>
            <div id="ontKpiOntop" class="ont-kpi-value">-</div>
            <div id="ontKpiOntopSub" class="ont-kpi-sub">OWL 2 QL + W3C SOSA / PROV-O</div>
          </div>
        </div>

        <div class="analytics-card" style="margin-bottom: 14px;">
          <div class="analytics-card-title">
            <span>OML システム・オントロジー図 (openCAESAR)</span>
            <span class="analytics-card-sub">ノードクリックで OML プロパティと接続関係を表示</span>
          </div>
          <div class="analytics-lineage-legend">
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#5c9ead;"></span>地上局 (Ground)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#7a9e7e;"></span>衛星 (Spacecraft)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#6fa89c;"></span>信号 (Signal)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#d4a039;"></span>MLモデル (ML)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#e07a38;"></span>認識論 (Epistemic)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#c95d63;"></span>要件 (Requirement)</span>
            <span class="analytics-lineage-legend-item"><span class="analytics-lineage-dot" style="background:#4ade80;"></span>検証 (Verification)</span>
          </div>
          <div class="ont-graph-wrap">
            <svg id="ontGraphSvg" width="1120" height="420" viewBox="0 0 1120 420" role="img" aria-label="OML システムオントロジー図"></svg>
          </div>
          <div id="ontNodeInspector" class="ont-node-inspector">ノードをクリックすると OML クラス、プロパティ、ソースファイル、接続エッジの詳細を表示します。</div>
        </div>

        <div class="analytics-card" style="margin-bottom: 14px;">
          <div class="analytics-card-title">
            <span>運用要件 V&amp;V ボード (Ontop SPARQL 検証)</span>
            <span class="analytics-card-sub">OML Requirement × DuckDB 実測データ</span>
          </div>
          <div id="ontVvContainer" class="ont-vv-grid">
            <div style="color: var(--text-muted); font-size: 0.8rem;">読み込み中...</div>
          </div>
        </div>

        <div class="analytics-card">
          <div class="analytics-card-title">
            <span>W3C SOSA / PROV-O 来歴クエリ結果 (WeatherSatellite サブクラス推論)</span>
            <span class="analytics-card-sub">provenance_weather_passes.rq</span>
          </div>
          <div id="ontSosaContainer" style="overflow-x: auto;">
            <div style="color: var(--text-muted); font-size: 0.8rem;">読み込み中...</div>
          </div>
        </div>
      </div>
    </div><!-- /#wsOntology -->
  </div><!-- /.workspace-shell -->

  <!-- Satellite Pass Replay & GIF Clipper Modal -->
  <div id="replayModal" class="modal" onclick="closeReplayModal(event)">
    <div class="modal-box modal-box-large" onclick="event.stopPropagation()">
      <div class="modal-header">
        <span class="modal-title" id="replayModalTitle">天球観測リプレイ ＆ GIF 切り出し</span>
        <button class="modal-close" onclick="closeReplayModal()">&times;</button>
      </div>
      <div class="modal-body">
        <div class="replay-layout">
          <!-- Left: Sky Dome Radar -->
          <div class="radar-wrapper">
            <div style="width:100%; max-width:440px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
              <span class="mono-num" style="font-size:0.8rem; font-weight:600; color:var(--text-primary);">2D 天球レーダー</span>
              <button id="btnToggleHeatmap" class="btn-sm" onclick="toggleSkyHeatmap()">実績ヒートマップ: OFF</button>
            </div>
            <canvas id="radarCanvas" width="440" height="440" class="radar-canvas"></canvas>
            <div class="radar-legend">
              <div class="legend-item"><div class="legend-color" style="background:var(--accent);"></div><span>開口窓 (Az 250–110°, El 25–60°)</span></div>
              <div class="legend-item"><div class="legend-color" style="background:rgba(78,159,118,0.5); border:1px dashed var(--status-ok);"></div><span>復調実績ヒートマップ</span></div>
              <div class="legend-item"><div class="legend-color" style="background:var(--bg-canvas); border:1px solid var(--status-err);"></div><span>南側建物遮蔽</span></div>
              <div class="legend-item"><div class="legend-color" style="background:var(--status-ok); border-radius:50%;"></div><span>衛星位置</span></div>
            </div>
          </div>

          <!-- Right: Telemetry, Replay Controls, Decoded Image & GIF Clipper -->
          <div>
            <!-- Status Badge & Telemetry -->
            <div class="telemetry-card">
              <div class="replay-telemetry-header">
                <span id="repSatLabel" class="mono-num" style="font-weight:600; color:var(--accent); font-size:0.95rem; word-break:break-word;">観測パス</span>
                <span id="windowStatusBadge" class="window-status-badge">判定中</span>
              </div>
              <div class="replay-telemetry-grid">
                <div class="telemetry-item">
                  <span class="telemetry-label">経過時刻 / JST</span>
                  <span class="telemetry-val" id="repTimeJst">--:--:--</span>
                </div>
                <div class="telemetry-item">
                  <span class="telemetry-label">方位角 (Azimuth)</span>
                  <span class="telemetry-val" id="repAz">--°</span>
                </div>
                <div class="telemetry-item">
                  <span class="telemetry-label">仰角 (Elevation)</span>
                  <span class="telemetry-val" id="repEl">--°</span>
                </div>
                <div class="telemetry-item">
                  <span class="telemetry-label">スラント距離 (Range)</span>
                  <span class="telemetry-val" id="repRange">-- km</span>
                </div>
              </div>
            </div>

            <!-- Decoded Cloud Image Preview (pops up during lock) -->
            <div id="replayDecodedBox" class="decoded-preview-box">
              <div style="font-size:0.75rem; font-weight:600; color:var(--accent); margin-bottom:4px; display:flex; justify-content:space-between;">
                <span>復調気象画像 (CADU ロック)</span>
                <span style="font-size:0.72rem; color:var(--text-secondary); font-weight:400;">タップで拡大</span>
              </div>
              <img id="replayDecodedImg" src="" style="width:100%; max-height:140px; object-fit:cover; border-radius:2px; cursor:pointer;" onclick="openImageModal(this.src)">
            </div>

            <!-- Spectrogram with Synced Red Cursor -->
            <div style="margin-bottom:8px;">
              <div style="display:flex; justify-content:space-between; font-size:0.75rem; color:var(--text-secondary); margin-bottom:4px;">
                <span>受信スペクトログラム (クリックでシーク)</span>
                <span id="repCurrentTimeText" class="mono-num">00:00 / 00:00</span>
              </div>
              <div id="replaySpectrogramContainer" class="spectrogram-wrapper" onclick="handleSpectrogramClick(event)">
                <img id="replaySpectrogramImg" src="" alt="Pass Spectrogram">
                <div id="spectrogramCursor" class="spectrogram-cursor"></div>
              </div>
            </div>

            <!-- Timeline Scrubber & Speed Controls -->
            <div style="margin-bottom:12px;">
              <input type="range" id="replayScrubber" min="0" max="406" value="0" style="width:100%; accent-color:var(--accent); cursor:pointer;" oninput="handleScrubberInput(this.value)">
              <div style="display:flex; justify-content:space-between; align-items:center; margin-top:8px; flex-wrap:wrap; gap:8px;">
                <div style="display:flex; gap:8px;">
                  <button id="btnPlayPause" class="btn-sm btn-primary-instrument" style="padding:6px 14px; min-height:36px;" onclick="togglePlayPause()">再生</button>
                  <button class="btn-sm" style="padding:6px 12px; min-height:36px;" onclick="restartPlayback()">最初から</button>
                </div>
                <div style="display:flex; gap:4px; align-items:center; font-size:0.8rem; color:var(--text-secondary);">
                  <span>速度:</span>
                  <button class="chip speed-chip active" onclick="setPlaySpeed(1, this)" style="padding:4px 10px; font-size:0.75rem;">1x</button>
                  <button class="chip speed-chip" onclick="setPlaySpeed(2, this)" style="padding:4px 10px; font-size:0.75rem;">2x</button>
                  <button class="chip speed-chip" onclick="setPlaySpeed(5, this)" style="padding:4px 10px; font-size:0.75rem;">5x</button>
                </div>
              </div>
            </div>

            <!-- GIF Clipper Section -->
            <div class="clipper-card">
              <div class="clipper-title">
                <span>GIF 切り出し ＆ ダウンロード</span>
              </div>
              <div class="clipper-controls">
                <div class="clipper-inputs-grid">
                  <div class="clipper-input-group">
                    <span>開始:</span>
                    <input type="number" id="trimStart" min="0" value="0">
                    <button class="btn-sm" onclick="setTrimStartToCurrent()">現位置</button>
                  </div>
                  <div class="clipper-input-group">
                    <span>終了:</span>
                    <input type="number" id="trimEnd" min="0" value="406">
                    <button class="btn-sm" onclick="setTrimEndToCurrent()">現位置</button>
                  </div>
                </div>
                <button class="btn-auto-window" onclick="autoSelectSkyWindowTrim()">開口窓区間を自動設定</button>
              </div>
              <button id="btnGenerateGif" class="btn-generate-gif" onclick="generateAndDownloadGif()">GIF を生成してダウンロード</button>
              <div id="gifProgressContainer" class="progress-bar-container">
                <div id="gifProgressBar" class="progress-bar-fill"></div>
              </div>
              <div id="gifProgressText" class="mono-num" style="font-size:0.75rem; color:var(--text-secondary); text-align:center; margin-top:4px;"></div>
            </div>
          </div>
        </div>
      </div>
      <div class="modal-footer">
        <button class="copy-btn" onclick="closeReplayModal()">閉じる</button>
      </div>
    </div>
  </div>

  <script src="/static/gifenc.js"></script>
  <script>
    function switchWorkspace(ws) {
      const map = {
        console: { pane: 'wsConsole', tab: 'wsTabConsole' },
        orbit: { pane: 'wsOrbit', tab: 'wsTabOrbit' },
        galactic: { pane: 'wsGalactic', tab: 'wsTabGalactic' },
        archive: { pane: 'wsArchive', tab: 'wsTabArchive' },
        analytics: { pane: 'wsAnalytics', tab: 'wsTabAnalytics' },
        meteor: { pane: 'wsMeteor', tab: 'wsTabMeteor' },
        ontology: { pane: 'wsOntology', tab: 'wsTabOntology' },
      };
      if (!map[ws]) ws = 'console';
      Object.keys(map).forEach(k => {
        const pane = document.getElementById(map[k].pane);
        const tab = document.getElementById(map[k].tab);
        if (pane) pane.classList.toggle('active', k === ws);
        if (tab) tab.classList.toggle('active', k === ws);
      });
      if (ws !== 'orbit' && typeof rafHandle !== 'undefined' && rafHandle) {
        cancelAnimationFrame(rafHandle);
        rafHandle = null;
      }
      if (ws !== 'galactic') {
        if (typeof galacticPollTimer !== 'undefined' && galacticPollTimer) {
          clearInterval(galacticPollTimer);
          galacticPollTimer = null;
        }
        if (typeof galacticStopAnimation === 'function') galacticStopAnimation();
      }
      if (ws !== 'meteor') {
        if (typeof meteorPollTimer !== 'undefined' && meteorPollTimer) {
          clearInterval(meteorPollTimer);
          meteorPollTimer = null;
        }
        if (typeof meteorStopStageLoop === 'function') meteorStopStageLoop();
      }
      if (ws === 'orbit') {
        renderMonthlyCalendar(orbitCalYear, orbitCalMonth);
      } else if (ws === 'galactic') {
        galacticFetchObservations();
        if (!galacticPollTimer) {
          galacticPollTimer = setInterval(galacticFetchObservations, 10000);
        }
        galacticStartAnimation();
      } else if (ws === 'archive') {
        loadBackupStats();
      } else if (ws === 'analytics') {
        analyticsLoadReport(false);
      } else if (ws === 'meteor') {
        meteorFetchObservations();
        if (!meteorPollTimer) {
          meteorPollTimer = setInterval(meteorFetchObservations, 5000);
        }
        if (typeof meteorStartStageLoop === 'function') meteorStartStageLoop();
      } else if (ws === 'ontology') {
        ontLoadReport(false);
      }
      window.scrollTo({ top: 0, behavior: 'auto' });
    }

    function openImageModal(src) {
      document.getElementById('modalImg').src = src;
      document.getElementById('imageModal').classList.add('active');
    }
    function closeImageModal(e) {
      if (e.target.id === 'imageModal' || e.target.classList.contains('modal-close')) {
        document.getElementById('imageModal').classList.remove('active');
      }
    }

    async function openTextModal(filename, key) {
      const modal = document.getElementById('textModal');
      const title = document.getElementById('textModalTitle');
      const content = document.getElementById('textModalContent');
      title.textContent = filename;
      content.textContent = '読み込み中...';
      modal.classList.add('active');

      try {
        const res = await fetch('/content?key=' + encodeURIComponent(key));
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const text = await res.text();
        try {
          const parsed = JSON.parse(text);
          content.textContent = JSON.stringify(parsed, null, 2);
        } catch {
          content.textContent = text;
        }
      } catch (err) {
        content.textContent = 'エラー: ファイルを読み込めませんでした (' + err.message + ')';
      }
    }
    function closeTextModal() {
      document.getElementById('textModal').classList.remove('active');
    }
    function copyModalContent() {
      const text = document.getElementById('textModalContent').textContent;
      navigator.clipboard.writeText(text).then(() => {
        alert('クリップボードにコピーしました');
      });
    }

    // --- バックアップ ＆ リストア ワークスペース ロジック ---
    function openBackupModal() {
      switchWorkspace('archive');
    }
    function closeBackupModal(e) {
      switchWorkspace('console');
    }
    async function loadBackupStats() {
      const loading = document.getElementById('backupStatsLoading');
      const content = document.getElementById('backupStatsContent');
      try {
        const res = await fetch('/api/backup/stats');
        const data = await res.json();
        document.getElementById('statTotalCount').textContent = data.total_count;
        document.getElementById('statTotalSize').textContent = (data.total_bytes / (1024*1024)).toFixed(1) + ' MB';
        document.getElementById('statResultsCount').textContent = data.results_count;
        document.getElementById('statArchiveCount').textContent = data.archive_count;
        document.getElementById('statGoldenCount').textContent = data.golden_count;
        document.getElementById('statRawCount').textContent = data.raw_count;
        loading.style.display = 'none';
        content.style.display = 'block';
      } catch (e) {
        loading.textContent = '統計取得エラー: ' + e;
      }
    }
    async function executeRestore() {
      const fileInput = document.getElementById('restoreFileInput');
      const statusDiv = document.getElementById('restoreStatus');
      const btn = document.getElementById('btnExecuteRestore');
      if (!fileInput.files || fileInput.files.length === 0) {
        alert('復元対象の .tar ファイルを選択してください。');
        return;
      }
      const file = fileInput.files[0];
      if (!confirm(`ファイル "${file.name}" (${(file.size / (1024*1024)).toFixed(1)} MB) から Garage S3 への復元を開始しますか？`)) {
        return;
      }
      btn.disabled = true;
      statusDiv.textContent = '復元中: S3 へオブジェクトをストリーミング展開しています...';
      try {
        const res = await fetch('/api/backup/restore', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/x-tar'
          },
          body: file
        });
        const data = await res.json();
        if (res.ok && data.status === 'ok') {
          statusDiv.style.color = 'var(--status-ok)';
          statusDiv.textContent = `復元完了: ${data.restored_count} 件のオブジェクトを展開しました。`;
          loadBackupStats();
          loadPasses(1, true);
        } else {
          throw new Error(data.error || 'リストア失敗');
        }
      } catch (err) {
        statusDiv.style.color = 'var(--status-err)';
        statusDiv.textContent = '復元エラー: ' + err.message;
      } finally {
        btn.disabled = false;
      }
    }

    // --- 月間軌道予測カレンダー & 複数衛星電波アニメーション ロジック ---
    let orbitCalYear = new Date().getUTCFullYear();
    let orbitCalMonth = new Date().getUTCMonth() + 1;
    let orbitCalendarMonthData = null;
    let orbitSelectedCalDate = null;

    function openOrbitCalendarModal() {
      switchWorkspace('orbit');
    }

    async function openOrbitCalendarOnDate(dateStr) {
      if (!dateStr) {
        openOrbitCalendarModal();
        return;
      }
      const parts = String(dateStr).split('-');
      const y = parseInt(parts[0], 10);
      const m = parseInt(parts[1], 10);
      switchWorkspace('orbit');
      switchOrbitTab('calendar');
      if (!isNaN(y) && !isNaN(m)) {
        await renderMonthlyCalendar(y, m);
        selectCalendarDay(dateStr);
      } else {
        await renderMonthlyCalendar(orbitCalYear, orbitCalMonth);
      }
    }

    function closeOrbitCalendarModal(e) {
      switchWorkspace('console');
    }

    function switchOrbitTab(tab) {
      const isCal = tab === 'calendar';
      const btnCal = document.getElementById('tabBtnCalendar');
      const btnAnim = document.getElementById('tabBtnAnimation');
      if (btnCal) btnCal.classList.toggle('active', isCal);
      if (btnAnim) btnAnim.classList.toggle('active', !isCal);
      const tabCal = document.getElementById('orbitCalendarTabContent');
      const tabAnim = document.getElementById('orbitAnimationTabContent');
      if (tabCal) tabCal.style.display = isCal ? 'block' : 'none';
      if (tabAnim) tabAnim.style.display = isCal ? 'none' : 'block';
      if (isCal) {
        if (rafHandle) {
          cancelAnimationFrame(rafHandle);
          rafHandle = null;
        }
      } else {
        if (typeof initWorldCanvas === 'function') {
          initWorldCanvas();
        }
      }
    }

    function prevCalendarMonth() {
      orbitCalMonth--;
      if (orbitCalMonth < 1) {
        orbitCalMonth = 12;
        orbitCalYear--;
      }
      renderMonthlyCalendar(orbitCalYear, orbitCalMonth);
    }

    function nextCalendarMonth() {
      orbitCalMonth++;
      if (orbitCalMonth > 12) {
        orbitCalMonth = 1;
        orbitCalYear++;
      }
      renderMonthlyCalendar(orbitCalYear, orbitCalMonth);
    }

    async function renderMonthlyCalendar(year, month) {
      orbitCalYear = year;
      orbitCalMonth = month;
      const titleEl = document.getElementById('calendarMonthTitle');
      if (titleEl) titleEl.textContent = `${year}年 ${month}月`;

      const gridEl = document.getElementById('calendarGrid');
      if (!gridEl) return;
      gridEl.innerHTML = '<div class="mono-num" style="grid-column: span 7; text-align:center; padding:32px; color:var(--text-secondary);">月間パスを計算中</div>';

      try {
        const res = await fetch(`/api/calendar/passes?year=${year}&month=${month}`);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        orbitCalendarMonthData = await res.json();

        const firstDayOfWeek = new Date(Date.UTC(year, month - 1, 1)).getUTCDay();
        const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
        const prevMonthLastDay = new Date(Date.UTC(year, month - 1, 0)).getUTCDate();

        let cellsHtml = '';

        for (let i = firstDayOfWeek - 1; i >= 0; i--) {
          const dayNum = prevMonthLastDay - i;
          cellsHtml += `<div class="calendar-cell is-other-month"><div class="calendar-day-num"><span>${dayNum}</span></div></div>`;
        }

        const todayStr = new Intl.DateTimeFormat('ja-CA', { timeZone: 'Asia/Tokyo' }).format(new Date());
        let defaultSelectDate = null;

        for (let d = 1; d <= daysInMonth; d++) {
          const dateStr = `${year}-${String(month).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
          const dayPasses = (orbitCalendarMonthData.days && orbitCalendarMonthData.days[dateStr]) || [];
          const hasGolden = dayPasses.some(p => p.quality_score && p.quality_score.includes('EXCELLENT'));
          const isToday = dateStr === todayStr;

          if (isToday) defaultSelectDate = dateStr;
          else if (!defaultSelectDate && d === 1) defaultSelectDate = dateStr;

          let pillsHtml = '';
          const satColors = {};
          if (orbitCalendarMonthData.satellites) {
            orbitCalendarMonthData.satellites.forEach(s => { satColors[s.name] = s.color; });
          }
          dayPasses.slice(0, 5).forEach(p => {
            const color = satColors[p.satellite] || 'var(--accent)';
            pillsHtml += `<span class="cal-pill" style="background:${color};" title="${p.satellite} (${p.max_elevation}°)"></span>`;
          });
          if (dayPasses.length > 5) {
            pillsHtml += `<span class="mono-num" style="font-size:0.72rem; color:var(--text-secondary);">+${dayPasses.length - 5}</span>`;
          }

          const starHtml = hasGolden ? '<span class="calendar-day-golden-star" title="スカイウィンドウ直撃パスあり">*</span>' : '';
          const cellClasses = ['calendar-cell'];
          if (hasGolden) cellClasses.push('has-golden');
          if (isToday) cellClasses.push('is-today');

          cellsHtml += `
            <div id="cal-cell-${dateStr}" class="${cellClasses.join(' ')}" onclick="selectCalendarDay('${dateStr}')">
              <div class="calendar-day-num">
                <span>${d}</span>
                ${starHtml}
              </div>
              <div class="calendar-pills">
                ${pillsHtml}
              </div>
            </div>
          `;
        }

        const totalRendered = firstDayOfWeek + daysInMonth;
        const nextMonthDays = (7 - (totalRendered % 7)) % 7;
        for (let n = 1; n <= nextMonthDays; n++) {
          cellsHtml += `<div class="calendar-cell is-other-month"><div class="calendar-day-num"><span>${n}</span></div></div>`;
        }

        gridEl.innerHTML = cellsHtml;

        if (defaultSelectDate) {
          selectCalendarDay(defaultSelectDate);
        }
      } catch (err) {
        console.error('Failed to load monthly calendar:', err);
        gridEl.innerHTML = '<div style="grid-column: span 7; text-align:center; padding:32px; color:var(--status-err);">カレンダーの取得に失敗しました。</div>';
      }
    }

    function selectCalendarDay(dateStr) {
      orbitSelectedCalDate = dateStr;
      document.querySelectorAll('.calendar-cell').forEach(c => c.classList.remove('active'));
      const activeCell = document.getElementById(`cal-cell-${dateStr}`);
      if (activeCell) activeCell.classList.add('active');

      const titleEl = document.getElementById('calendarSelectedDateTitle');
      const detailsEl = document.getElementById('calendarDayDetails');
      if (!detailsEl || !orbitCalendarMonthData) return;

      const passes = (orbitCalendarMonthData.days && orbitCalendarMonthData.days[dateStr]) || [];
      if (titleEl) {
        titleEl.innerHTML = `<span class="mono-num">${dateStr} のパス</span><span id="calendarSelectedPassCount" class="mono-num" style="color:var(--text-muted); font-size:0.8rem; font-weight:400;">${passes.length} 件</span>`;
      }

      if (passes.length === 0) {
        detailsEl.innerHTML = '<div style="color:var(--text-muted); text-align:center; padding:24px 12px; font-size:0.84rem;">この日の通過予定はありません。</div>';
        return;
      }

      let html = '';
      passes.forEach(p => {
        const aosJst = new Date(p.aos_time).toLocaleTimeString('ja-JP', { timeZone: 'Asia/Tokyo' });
        const losJst = new Date(p.los_time).toLocaleTimeString('ja-JP', { timeZone: 'Asia/Tokyo' });
        const isExcellent = p.quality_score.includes('EXCELLENT');
        const isGood = p.quality_score.includes('GOOD');
        const badgeCls = isExcellent ? 'is-excellent' : (isGood ? 'is-good' : '');

        const prob = (p.success_probability !== undefined && p.success_probability !== null) ? Math.round(p.success_probability * 100) : null;
        const probText = prob !== null ? `期待度: <strong class="mono-num" style="color:var(--accent);">${prob}%</strong>` : '';

        html += `
          <div class="cal-pass-card">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
              <strong style="color:var(--text-primary); font-size:0.9rem; font-weight:600;">${p.satellite}</strong>
              <span class="cal-quality-badge ${badgeCls}">${p.quality_score}</span>
            </div>
            <div class="mono-num" style="font-size:0.78rem; color:var(--text-secondary); display:flex; justify-content:space-between;">
              <span>${aosJst}–${losJst}</span>
              <span>仰角: <strong style="color:var(--text-primary);">${p.max_elevation}°</strong></span>
            </div>
            <div class="mono-num" style="font-size:0.75rem; color:var(--text-muted); display:flex; justify-content:space-between;">
              <span>開口窓: <strong style="color:var(--text-primary);">${p.window_duration_seconds} 秒</strong></span>
              <span>${probText}</span>
            </div>
            <button class="btn-observe-pass" onclick="jumpToPassAnimation('${p.satellite}', '${p.aos_time}')">このパスを観測</button>
          </div>
        `;
      });

      detailsEl.innerHTML = html;
    }

    function jumpToPassAnimation(satellite, aosTime) {
      switchOrbitTab('animation');
      if (typeof seekToPassTime === 'function') {
        seekToPassTime(satellite, aosTime);
      }
    }

    // --- 世界地図 & 昼夜ターミネーター Canvas 2D 描画エンジン ---
    class WorldMapRenderer {
      constructor(canvas) {
        this.canvas = canvas;
        this.ctx = canvas.getContext('2d');
        this.tokyo = { lat: 35.6895, lon: 139.6917 };

        this.coastlines = [
          // Eurasia
          [
            [-10, 36], [0, 44], [10, 44], [25, 40], [30, 30], [32, 10], [40, 12], [50, 12],
            [60, 25], [70, 20], [80, 15], [90, 22], [105, 10], [120, 25], [130, 32], [140, 40],
            [142, 50], [130, 60], [100, 75], [60, 70], [30, 70], [20, 60], [10, 55], [0, 50],
            [-5, 48], [-10, 36]
          ],
          // Africa
          [
            [-18, 15], [10, 37], [32, 31], [43, 12], [51, 10], [40, -15], [30, -32], [20, -35],
            [12, -18], [0, 5], [-18, 15]
          ],
          // Japan
          [
            [130, 31], [131, 34], [135, 34], [139, 35], [141, 38], [141, 41],
            [145, 44], [142, 45], [140, 42], [138, 38], [136, 36], [133, 35], [130, 31]
          ],
          // North America
          [
            [-168, 65], [-140, 70], [-90, 70], [-60, 50], [-70, 42], [-80, 25], [-97, 26],
            [-105, 20], [-115, 30], [-125, 40], [-130, 50], [-160, 58], [-168, 65]
          ],
          // South America
          [
            [-80, 9], [-60, 10], [-35, -5], [-40, -22], [-55, -35], [-65, -55], [-75, -50],
            [-70, -20], [-80, -2], [-80, 9]
          ],
          // Australia
          [
            [114, -22], [125, -15], [135, -12], [145, -15], [153, -28], [150, -38],
            [138, -35], [130, -32], [115, -34], [114, -22]
          ]
        ];
      }

      lonToX(lon) {
        let normLon = ((lon + 180) % 360 + 360) % 360 - 180;
        return ((normLon + 180) / 360) * this.canvas.width;
      }

      latToY(lat) {
        const clampedLat = Math.max(-85, Math.min(85, lat));
        return ((90 - clampedLat) / 180) * this.canvas.height;
      }

      drawMap() {
        const w = this.canvas.width;
        const h = this.canvas.height;
        const ctx = this.ctx;

        ctx.fillStyle = '#0E0E0D';
        ctx.fillRect(0, 0, w, h);

        ctx.strokeStyle = 'rgba(234, 232, 225, 0.08)';
        ctx.lineWidth = 0.5;
        for (let lon = -150; lon <= 180; lon += 30) {
          const x = this.lonToX(lon);
          ctx.beginPath();
          ctx.moveTo(x, 0);
          ctx.lineTo(x, h);
          ctx.stroke();
        }
        for (let lat = -60; lat <= 60; lat += 30) {
          const y = this.latToY(lat);
          ctx.beginPath();
          ctx.moveTo(0, y);
          ctx.lineTo(w, y);
          ctx.stroke();
        }

        const eqY = this.latToY(0);
        ctx.strokeStyle = 'rgba(224, 122, 56, 0.22)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(0, eqY);
        ctx.lineTo(w, eqY);
        ctx.stroke();

        ctx.fillStyle = '#1C1C1A';
        ctx.strokeStyle = 'rgba(234, 232, 225, 0.22)';
        ctx.lineWidth = 1.2;

        this.coastlines.forEach(poly => {
          ctx.beginPath();
          poly.forEach(([lon, lat], i) => {
            const x = this.lonToX(lon);
            const y = this.latToY(lat);
            if (i === 0) ctx.moveTo(x, y);
            else ctx.lineTo(x, y);
          });
          ctx.closePath();
          ctx.fill();
          ctx.stroke();
        });
      }

      drawTerminator(utcDate) {
        const w = this.canvas.width;
        const h = this.canvas.height;
        const ctx = this.ctx;

        const dayOfYear = Math.floor((utcDate - new Date(Date.UTC(utcDate.getUTCFullYear(), 0, 0))) / (1000 * 60 * 60 * 24));
        const deltaDeg = 23.44 * Math.sin((2 * Math.PI / 365.25) * (dayOfYear - 80));
        const deltaRad = deltaDeg * Math.PI / 180;

        const utcHours = utcDate.getUTCHours() + utcDate.getUTCMinutes() / 60 + utcDate.getUTCSeconds() / 3600;
        const lambdaSunDeg = -15 * (utcHours - 12);

        ctx.fillStyle = 'rgba(10, 10, 9, 0.56)';
        ctx.beginPath();

        const stepX = 8;
        const points = [];

        for (let x = 0; x <= w; x += stepX) {
          const lon = (x / w) * 360 - 180;
          const diffRad = (lon - lambdaSunDeg) * Math.PI / 180;
          let termLatRad = 0;
          if (Math.abs(Math.tan(deltaRad)) > 1e-5) {
            termLatRad = Math.atan(-Math.cos(diffRad) / Math.tan(deltaRad));
          } else {
            termLatRad = -Math.cos(diffRad) * 0.01;
          }
          const termLatDeg = termLatRad * 180 / Math.PI;
          const y = this.latToY(termLatDeg);
          points.push({ x, y });
        }

        if (deltaDeg >= 0) {
          ctx.moveTo(0, h);
          points.forEach(p => ctx.lineTo(p.x, p.y));
          ctx.lineTo(w, h);
          ctx.closePath();
        } else {
          ctx.moveTo(0, 0);
          points.forEach(p => ctx.lineTo(p.x, p.y));
          ctx.lineTo(w, 0);
          ctx.closePath();
        }
        ctx.fill();
      }

      drawTokyoStation() {
        const ctx = this.ctx;
        const tx = this.lonToX(this.tokyo.lon);
        const ty = this.latToY(this.tokyo.lat);

        ctx.save();
        ctx.beginPath();
        ctx.fillStyle = 'rgba(78, 159, 118, 0.14)';
        ctx.strokeStyle = 'rgba(78, 159, 118, 0.5)';
        ctx.lineWidth = 1;
        ctx.moveTo(tx, ty);
        const r = 40;
        ctx.arc(tx, ty, r, (250 - 90) * Math.PI / 180, (110 - 90) * Math.PI / 180, false);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.restore();

        ctx.save();
        ctx.fillStyle = '#4E9F76';
        ctx.beginPath();
        ctx.arc(tx, ty, 4, 0, Math.PI * 2);
        ctx.fill();

        ctx.fillStyle = '#EAE8E1';
        ctx.font = '600 9px monospace';
        ctx.fillText('TOKYO (北向きベランダ)', tx + 7, ty - 4);
        ctx.restore();
      }
    }

    // --- 複数衛星軌道伝搬 ＆ 電波伝搬物理エフェクト ---
    class MultiSatellitePropagator {
      constructor(satellites) {
        this.satellites = satellites || [];
        this.obs = { lat: 35.6895, lon: 139.6917, altKm: 0.03 };
        this.parsedSats = this.satellites.map(s => this.parseTLE(s));
      }

      parseTLE(sat) {
        // TLE Line 1: epoch year, epoch day
        // TLE Line 2: inc, raan, ecc, argp, ma, mm
        const l1 = sat.tle1 || '';
        const l2 = sat.tle2 || '';
        const epochYearShort = parseInt(l1.substring(18, 20), 10) || 26;
        const epochYear = epochYearShort < 57 ? 2000 + epochYearShort : 1900 + epochYearShort;
        const epochDay = parseFloat(l1.substring(20, 32)) || 1.0;

        // Compute epoch Date UTC
        const epochDate = new Date(Date.UTC(epochYear, 0, 1));
        epochDate.setUTCMilliseconds((epochDay - 1) * 86400 * 1000);

        const incDeg = parseFloat(l2.substring(8, 16)) || 98.7;
        const raanDeg = parseFloat(l2.substring(17, 25)) || 0.0;
        const ecc = parseFloat('.' + l2.substring(26, 33).trim()) || 0.001;
        const argpDeg = parseFloat(l2.substring(34, 42)) || 0.0;
        const maDeg = parseFloat(l2.substring(43, 51)) || 0.0;
        const mm = parseFloat(l2.substring(52, 63)) || 14.2;

        return {
          name: sat.name,
          color: sat.color || '#E07A38',
          freqMhz: sat.freq_mhz || 137.9,
          epochDate,
          incDeg,
          raanDeg,
          ecc,
          argpDeg,
          maDeg,
          mm,
        };
      }

      propagate(sat, date) {
        const deltaDays = (date.getTime() - sat.epochDate.getTime()) / (1000 * 86400);
        const n = sat.mm; // revs per day
        const a = Math.cbrt(398600.4418 / Math.pow((2 * Math.PI * n) / 86400, 2));

        // J2 nodal regression rate [deg/day]
        const j2Precession = -9.9639 * Math.pow(6378.137 / a, 3.5) * Math.cos(sat.incDeg * Math.PI / 180) / Math.pow(1 - sat.ecc * sat.ecc, 2);
        const curRaanDeg = sat.raanDeg + j2Precession * deltaDays;

        // Mean anomaly & True anomaly
        let M = (sat.maDeg + n * 360 * deltaDays) % 360;
        if (M < 0) M += 360;
        const mRad = M * Math.PI / 180;
        const nuRad = mRad + (2 * sat.ecc - Math.pow(sat.ecc, 3) / 4) * Math.sin(mRad) + 1.25 * Math.pow(sat.ecc, 2) * Math.sin(2 * mRad);

        const uRad = (sat.argpDeg * Math.PI / 180) + nuRad;
        const r = (a * (1 - sat.ecc * sat.ecc)) / (1 + sat.ecc * Math.cos(nuRad));

        const raanRad = curRaanDeg * Math.PI / 180;
        const incRad = sat.incDeg * Math.PI / 180;

        const xOrb = r * Math.cos(uRad);
        const yOrb = r * Math.sin(uRad);

        const X = xOrb * Math.cos(raanRad) - yOrb * Math.sin(raanRad) * Math.cos(incRad);
        const Y = xOrb * Math.sin(raanRad) + yOrb * Math.cos(raanRad) * Math.cos(incRad);
        const Z = yOrb * Math.sin(incRad);

        // GMST angle
        const jd = (date.getTime() / 86400000) + 2440587.5;
        const t = (jd - 2451545.0) / 36525.0;
        let gmstSec = 24110.54841 + 8640184.812866 * t + 0.093104 * t * t - 6.2e-6 * t * t * t;
        const dayFraction = (date.getUTCHours() * 3600 + date.getUTCMinutes() * 60 + date.getUTCSeconds() + date.getUTCMilliseconds() / 1000) / 86400;
        gmstSec += dayFraction * 86400 * 1.00273790935;
        const gmstDeg = ((gmstSec % 86400) / 86400) * 360;
        const gmstRad = gmstDeg * Math.PI / 180;

        // Subsatellite point
        const latRad = Math.asin(Math.max(-1, Math.min(1, Z / r)));
        const raRad = Math.atan2(Y, X);
        let lonRad = raRad - gmstRad;
        let lonDeg = (lonRad * 180 / Math.PI) % 360;
        if (lonDeg > 180) lonDeg -= 360;
        if (lonDeg < -180) lonDeg += 360;

        const latDeg = latRad * 180 / Math.PI;
        const altKm = r - 6378.137;

        return { lat: latDeg, lon: lonDeg, altKm, xEcef: X, yEcef: Y, zEcef: Z };
      }

      computeTopocentric(satPos) {
        // Convert Tokyo to ECEF
        const R = 6378.137;
        const tokyoLatRad = this.obs.lat * Math.PI / 180;
        const tokyoLonRad = this.obs.lon * Math.PI / 180;
        const tx = (R + this.obs.altKm) * Math.cos(tokyoLatRad) * Math.cos(tokyoLonRad);
        const ty = (R + this.obs.altKm) * Math.cos(tokyoLatRad) * Math.sin(tokyoLonRad);
        const tz = (R + this.obs.altKm) * Math.sin(tokyoLatRad);

        // Sat ECEF
        const satLatRad = satPos.lat * Math.PI / 180;
        const satLonRad = satPos.lon * Math.PI / 180;
        const sx = (R + satPos.altKm) * Math.cos(satLatRad) * Math.cos(satLonRad);
        const sy = (R + satPos.altKm) * Math.cos(satLatRad) * Math.sin(satLonRad);
        const sz = (R + satPos.altKm) * Math.sin(satLatRad);

        const dx = sx - tx;
        const dy = sy - ty;
        const dz = sz - tz;
        const rangeKm = Math.sqrt(dx * dx + dy * dy + dz * dz);

        // ENU
        const east = -Math.sin(tokyoLonRad) * dx + Math.cos(tokyoLonRad) * dy;
        const north = -Math.sin(tokyoLatRad) * Math.cos(tokyoLonRad) * dx - Math.sin(tokyoLatRad) * Math.sin(tokyoLonRad) * dy + Math.cos(tokyoLatRad) * dz;
        const up = Math.cos(tokyoLatRad) * Math.cos(tokyoLonRad) * dx + Math.cos(tokyoLatRad) * Math.sin(tokyoLonRad) * dy + Math.sin(tokyoLatRad) * dz;

        const elDeg = Math.asin(Math.max(-1, Math.min(1, up / rangeKm))) * 180 / Math.PI;
        let azDeg = (Math.atan2(east, north) * 180 / Math.PI) % 360;
        if (azDeg < 0) azDeg += 360;

        const inWindow = (elDeg >= 25.0 && elDeg <= 60.0) && (azDeg >= 250.0 || azDeg <= 110.0);
        const isBlocked = (elDeg >= 5.0) && !inWindow;

        return { az: azDeg, el: elDeg, rangeKm, inWindow, isBlocked };
      }

      drawWavefrontRipples(ctx, satX, satY, satColor, phase) {
        ctx.save();
        for (let k = 0; k < 3; k++) {
          const prog = (phase + k / 3) % 1;
          const radius = prog * 36;
          const alpha = (1 - prog) * 0.7;
          ctx.beginPath();
          ctx.strokeStyle = satColor;
          ctx.globalAlpha = alpha;
          ctx.lineWidth = 1.2;
          ctx.arc(satX, satY, radius, 0, Math.PI * 2);
          ctx.stroke();
        }
        ctx.restore();
      }

      drawSlantRangeBeam(ctx, satX, satY, tokyoX, tokyoY, slantRangeKm, inWindow, isBlocked, elDeg) {
        if (elDeg < 5.0) return; // Horizon cutoff (elevation >= 5 deg)

        ctx.save();
        // Free Space Path Loss relative coloring (600km: close/strong -> 2400km: far/weak)
        const normDist = Math.max(0, Math.min(1, (slantRangeKm - 600) / 1800));

        let strokeColor = '#9E9B93';
        let beamWidth = 1.0 + (1.0 - normDist) * 2.5;

        if (isBlocked) {
          ctx.setLineDash([5, 5]);
          strokeColor = '#C9534B';
          beamWidth = 1.2;
          ctx.globalAlpha = 0.65;
        } else if (inWindow) {
          strokeColor = '#4E9F76';
          beamWidth = 2.5;
          ctx.globalAlpha = 0.95;
        } else {
          // FSPL relative coloring along muted warm ramp
          const r = Math.round(212 * normDist + 224 * (1 - normDist));
          const g = Math.round(160 * normDist + 122 * (1 - normDist));
          const b = Math.round(57 * normDist + 56 * (1 - normDist));
          strokeColor = `rgb(${r},${g},${b})`;
          ctx.globalAlpha = 0.4 + (1.0 - normDist) * 0.4;
        }

        ctx.strokeStyle = strokeColor;
        ctx.lineWidth = beamWidth;
        ctx.beginPath();
        ctx.moveTo(satX, satY);
        ctx.lineTo(tokyoX, tokyoY);
        ctx.stroke();
        ctx.restore();
      }

      drawLockedCapturePulse(ctx, satX, satY, tokyoX, tokyoY, pulseProgress) {
        ctx.save();
        ctx.fillStyle = '#EAE8E1';

        for (let m = 0; m < 4; m++) {
          const t = (pulseProgress + m / 4) % 1;
          const px = (1 - t) * satX + t * tokyoX;
          const py = (1 - t) * satY + t * tokyoY;
          ctx.beginPath();
          ctx.arc(px, py, 2, 0, Math.PI * 2);
          ctx.fill();
        }

        // Tokyo antenna capture ring
        ctx.beginPath();
        ctx.strokeStyle = '#4E9F76';
        ctx.lineWidth = 1.5;
        ctx.arc(tokyoX, tokyoY, 8 + Math.sin(pulseProgress * Math.PI * 4) * 2, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }
    }

    let worldMapRenderer = null;
    let multiPropagator = null;
    let simCurrentTime = new Date();
    let simAnchorMidnight = new Date(Date.UTC(simCurrentTime.getUTCFullYear(), simCurrentTime.getUTCMonth(), simCurrentTime.getUTCDate()));
    let isOrbitAnimPlaying = true;
    let simSpeedMultiplier = 60;
    let lastRafTime = null;
    let animPulsePhase = 0;
    let rafHandle = null;
    let isSliderDragging = false;

    async function initWorldCanvas() {
      const canvas = document.getElementById('orbitWorldCanvas');
      if (!canvas) return;
      if (!worldMapRenderer) {
        worldMapRenderer = new WorldMapRenderer(canvas);
      }

      if (!multiPropagator) {
        try {
          const res = await fetch('/api/satellites/tle');
          if (res.ok) {
            const data = await res.json();
            multiPropagator = new MultiSatellitePropagator(data.satellites);
          }
        } catch (err) {
          console.error('Failed to load satellites TLE:', err);
        }
      }

      if (!rafHandle) {
        lastRafTime = performance.now();
        rafHandle = requestAnimationFrame(animationLoop);
      }
    }

    function animationLoop(now) {
      if (!lastRafTime) lastRafTime = now;
      const deltaMs = now - lastRafTime;
      lastRafTime = now;

      if (isOrbitAnimPlaying) {
        simCurrentTime = new Date(simCurrentTime.getTime() + deltaMs * simSpeedMultiplier);
      }
      animPulsePhase = (animPulsePhase + deltaMs * 0.001) % 1.0;

      renderOrbitFrame();
      rafHandle = requestAnimationFrame(animationLoop);
    }

    function renderOrbitFrame() {
      if (!worldMapRenderer) return;
      const canvas = worldMapRenderer.canvas;
      const ctx = worldMapRenderer.ctx;

      worldMapRenderer.drawMap();
      worldMapRenderer.drawTerminator(simCurrentTime);
      worldMapRenderer.drawTokyoStation();

      const tokyo = worldMapRenderer.tokyo;
      const tx = worldMapRenderer.lonToX(tokyo.lon);
      const ty = worldMapRenderer.latToY(tokyo.lat);

      let lockCount = 0;
      let activeSatName = null;
      let activeEl = -90;
      let blockedCount = 0;
      let blockedSatName = null;
      let blockedEl = -90;

      if (multiPropagator) {
        multiPropagator.parsedSats.forEach(sat => {
          const pos = multiPropagator.propagate(sat, simCurrentTime);
          const topo = multiPropagator.computeTopocentric(pos);
          const sx = worldMapRenderer.lonToX(pos.lon);
          const sy = worldMapRenderer.latToY(pos.lat);

          // Wavefront ripples
          multiPropagator.drawWavefrontRipples(ctx, sx, sy, sat.color, animPulsePhase);

          // Slant range beam
          multiPropagator.drawSlantRangeBeam(ctx, sx, sy, tx, ty, topo.rangeKm, topo.inWindow, topo.isBlocked, topo.el);

          // Capture pulse if in sky window
          if (topo.inWindow) {
            multiPropagator.drawLockedCapturePulse(ctx, sx, sy, tx, ty, animPulsePhase);
            lockCount++;
            if (topo.el > activeEl) {
              activeEl = topo.el;
              activeSatName = sat.name;
            }
          } else if (topo.isBlocked && topo.el >= 5.0) {
            blockedCount++;
            if (topo.el > blockedEl) {
              blockedEl = topo.el;
              blockedSatName = sat.name;
            }
          }

          // Satellite icon & label
          ctx.save();
          ctx.fillStyle = sat.color;
          ctx.beginPath();
          ctx.arc(sx, sy, 3.5, 0, Math.PI * 2);
          ctx.fill();

          ctx.fillStyle = '#EAE8E1';
          ctx.font = '9px monospace';
          const elStr = topo.el >= 0 ? ` (+${Math.round(topo.el)}°)` : '';
          ctx.fillText(sat.name + elStr, sx + 6, sy + 3);
          ctx.restore();
        });
      }

      // Update overlay telemetries
      const utcStr = simCurrentTime.toISOString().replace('T', ' ').slice(0, 19);
      const jstStr = new Date(simCurrentTime.getTime() + 9 * 3600 * 1000).toISOString().replace('T', ' ').slice(11, 19);
      const overlayTimeEl = document.getElementById('overlaySimTime');
      if (overlayTimeEl) {
        overlayTimeEl.textContent = `UTC: ${utcStr} (JST ${jstStr})`;
      }

      const overlayRadioEl = document.getElementById('overlayRadioStatus');
      if (overlayRadioEl) {
        if (lockCount > 0) {
          overlayRadioEl.style.color = 'var(--status-ok)';
          overlayRadioEl.textContent = `受信中 (LOCKED): ${activeSatName} (仰角 ${Math.round(activeEl)}° / 開口窓内)`;
        } else if (blockedCount > 0) {
          overlayRadioEl.style.color = 'var(--status-err)';
          overlayRadioEl.textContent = `遮蔽 (BLOCKED): ${blockedSatName} (仰角 ${Math.round(blockedEl)}° / 建物遮蔽)`;
        } else {
          overlayRadioEl.style.color = 'var(--accent)';
          overlayRadioEl.textContent = 'ビーム: 待機中 (電波伝搬監視中)';
        }
      }

      // Sync slider position with current sim day
      const slider = document.getElementById('orbitTimeSlider');
      if (slider && !isSliderDragging) {
        const midnight = new Date(Date.UTC(simCurrentTime.getUTCFullYear(), simCurrentTime.getUTCMonth(), simCurrentTime.getUTCDate()));
        const secIntoDay = Math.floor((simCurrentTime.getTime() - midnight.getTime()) / 1000);
        slider.value = secIntoDay;
      }
    }

    function toggleOrbitPlayPause() {
      isOrbitAnimPlaying = !isOrbitAnimPlaying;
      const btn = document.getElementById('btnOrbitPlayPause');
      if (btn) btn.textContent = isOrbitAnimPlaying ? '停止' : '再生';
    }

    function changeSimSpeed(val) {
      simSpeedMultiplier = parseFloat(val);
    }

    function onTimeSliderInput(val) {
      isSliderDragging = true;
      const midnight = new Date(Date.UTC(simCurrentTime.getUTCFullYear(), simCurrentTime.getUTCMonth(), simCurrentTime.getUTCDate()));
      simCurrentTime = new Date(midnight.getTime() + parseInt(val, 10) * 1000);
      renderOrbitFrame();
      setTimeout(() => { isSliderDragging = false; }, 200);
    }

    function resetToLiveTime() {
      simCurrentTime = new Date();
      isOrbitAnimPlaying = true;
      simSpeedMultiplier = 1;
      const select = document.getElementById('orbitSpeedSelect');
      if (select) select.value = '1';
      const btn = document.getElementById('btnOrbitPlayPause');
      if (btn) btn.textContent = '停止';
      renderOrbitFrame();
    }

    function seekToPassTime(satellite, aosTime) {
      const passDate = new Date(aosTime);
      simCurrentTime = new Date(passDate.getTime() - 90 * 1000);
      isOrbitAnimPlaying = true;
      simSpeedMultiplier = 60;
      const select = document.getElementById('orbitSpeedSelect');
      if (select) select.value = '60';
      const btn = document.getElementById('btnOrbitPlayPause');
      if (btn) btn.textContent = '停止';
      initWorldCanvas();
      renderOrbitFrame();
    }

    function skipToPass(direction) {
      if (!orbitCalendarMonthData || !orbitCalendarMonthData.days) return;
      const allPasses = [];
      Object.keys(orbitCalendarMonthData.days).sort().forEach(d => {
        orbitCalendarMonthData.days[d].forEach(p => allPasses.push(p));
      });
      allPasses.sort((a, b) => new Date(a.aos_time) - new Date(b.aos_time));

      const curMs = simCurrentTime.getTime();
      let targetPass = null;

      if (direction > 0) {
        targetPass = allPasses.find(p => new Date(p.aos_time).getTime() > curMs + 30000);
      } else {
        for (let i = allPasses.length - 1; i >= 0; i--) {
          if (new Date(allPasses[i].aos_time).getTime() < curMs - 30000) {
            targetPass = allPasses[i];
            break;
          }
        }
      }

      if (targetPass) {
        seekToPassTime(targetPass.satellite, targetPass.aos_time);
      }
    }

    // --- 今後の通過予測ドック ロジック ---
    function closeFuturePassesModal(e) {
      const dock = document.getElementById('futurePassesModal');
      const btn = document.getElementById('btnFuturePassesToggle');
      if (dock) dock.classList.remove('active');
      if (btn) btn.classList.remove('active');
    }

    async function openFuturePassesModal() {
      switchWorkspace('console');
      const modal = document.getElementById('futurePassesModal');
      const btn = document.getElementById('btnFuturePassesToggle');
      if (modal && modal.classList.contains('active')) {
        closeFuturePassesModal();
        return;
      }
      const listEl = document.getElementById('futurePassesList');
      if (!listEl) return;
      listEl.innerHTML = '<div style="text-align:center; padding:16px; color:var(--text-secondary); font-family:var(--font-mono); font-size:0.8rem;">今後24時間の SGP4 通過予測を計算中...</div>';
      if (modal) modal.classList.add('active');
      if (btn) btn.classList.add('active');

      try {
        const res = await fetch('/api/future-passes');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();

        if (!data.passes || data.passes.length === 0) {
          listEl.innerHTML = '<div style="text-align:center; padding:16px; color:var(--text-secondary);">向こう 24 時間にスカイウィンドウ通過予測はありません。</div>';
          return;
        }

        let html = '<div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(min(100%, 280px), 1fr)); gap:12px;">';
        data.passes.forEach(p => {
          const aosJst = new Date(p.aos_time).toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' });
          const isExcellent = p.quality_score.includes('EXCELLENT');
          const isGood = p.quality_score.includes('GOOD');
          const isFair = p.quality_score.includes('FAIR');
          const badgeColor = isExcellent ? 'var(--status-ok)' : (isGood ? 'var(--accent)' : (isFair ? 'var(--status-warn)' : 'var(--text-muted)'));

          const prob = p.success_probability !== undefined && p.success_probability !== null ? Math.round(p.success_probability * 100) : null;
          const probColor = prob !== null ? (prob >= 70 ? 'var(--status-ok)' : (prob >= 40 ? 'var(--accent)' : (prob >= 20 ? 'var(--status-warn)' : 'var(--text-secondary)'))) : 'var(--text-secondary)';
          const driftBadge = p.time_drift_seconds !== undefined && p.time_drift_seconds !== null ? `
            <div class="mono-num" style="font-size:0.72rem; color:var(--text-secondary); margin-top:8px;">
              TLE DRIFT: <strong style="color:var(--text-primary);">${p.time_drift_seconds > 0 ? '+' : ''}${p.time_drift_seconds}s</strong>
            </div>
          ` : '';

          const probBar = prob !== null ? `
            <div style="margin-top:8px; padding-top:8px; border-top:1px solid var(--border-hairline);">
              <div class="mono-num" style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px 8px; margin-bottom:4px; font-size:0.74rem;">
                <span style="color:var(--text-secondary);">DECODE PROB: <strong style="color:${probColor};">${prob}%</strong></span>
                <span style="color:var(--text-muted); font-size:0.72rem;">${p.history_summary || ''}</span>
              </div>
              <div style="width:100%; background:var(--bg-surface); border:1px solid var(--border-hairline); height:4px;">
                <div style="background:${probColor}; width:${prob}%; height:100%;"></div>
              </div>
            </div>
          ` : '';

          html += `
            <div style="background:var(--bg-inset); border:1px solid var(--border-hairline); border-radius:2px; padding:12px; min-width:0;">
              <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px; gap:8px; flex-wrap:wrap;">
                <span style="font-family:var(--font-serif); font-weight:600; color:var(--text-primary); font-size:0.95rem;">${p.satellite}</span>
                <span class="mono-num" style="border:1px solid ${badgeColor}; color:${badgeColor}; font-size:0.72rem; padding:2px 8px; border-radius:2px; font-weight:500;">${p.quality_score}</span>
              </div>
              <div class="mono-num" style="display:flex; flex-direction:column; gap:4px; font-size:0.76rem; color:var(--text-secondary);">
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px 8px;">
                  <span>AOS (JST)</span>
                  <strong style="color:var(--text-primary);">${aosJst}</strong>
                </div>
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px 8px;">
                  <span>MAX EL</span>
                  <strong style="color:var(--text-primary);">${p.max_elevation}° <span style="color:var(--text-muted); font-weight:normal;">(Az ${p.max_elevation_azimuth}°)</span></strong>
                </div>
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px 8px;">
                  <span>WINDOW</span>
                  <strong style="color:var(--accent);">${p.window_duration_seconds} s</strong>
                </div>
              </div>
              ${driftBadge}
              ${probBar}
            </div>
          `;
        });
        html += '</div>';
        listEl.innerHTML = html;
      } catch (err) {
        listEl.innerHTML = `<div style="color:var(--status-err); padding:10px;">予測データ取得エラー: ${err.message}</div>`;
      }
    }

    // --- 天球レーダー描画 ＆ 観測リプレイ ロジック ---
    let replayData = null;
    let replayCurrentSec = 0;
    let isPlaying = false;
    let playSpeed = 1;
    let playAnimationId = null;
    let lastPlayTimestamp = null;
    let replayDecodedImgElement = null;
    let showHeatmap = false;
    let skyHeatmapData = null;

    async function toggleSkyHeatmap() {
      showHeatmap = !showHeatmap;
      const btn = document.getElementById('btnToggleHeatmap');
      if (showHeatmap) {
        btn.textContent = '実績ヒートマップ: ON';
        btn.style.color = 'var(--status-ok)';
        btn.style.borderColor = 'var(--status-ok)';
        if (!skyHeatmapData) {
          try {
            const res = await fetch('/api/sky-mask/heatmap');
            if (res.ok) {
              skyHeatmapData = await res.json();
            }
          } catch (e) {
            console.error('Failed to load heatmap:', e);
          }
        }
      } else {
        btn.textContent = '実績ヒートマップ: OFF';
        btn.style.color = 'var(--text-secondary)';
        btn.style.borderColor = 'var(--border-hairline)';
      }
      renderCurrentFrame();
    }

    function formatMinSec(sec) {
      const m = Math.floor(sec / 60);
      const s = Math.floor(sec % 60);
      return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
    }

    function closeReplayModal(e) {
      if (!e || e.target.id === 'replayModal' || e.target.classList.contains('modal-close') || e.target.classList.contains('copy-btn')) {
        pausePlayback();
        document.getElementById('replayModal').classList.remove('active');
      }
    }

    async function openReplayModal(passId) {
      const modal = document.getElementById('replayModal');
      document.getElementById('replayModalTitle').textContent = `天球観測リプレイ ＆ GIF 切り出し — ${passId}`;
      document.getElementById('repSatLabel').textContent = passId;
      modal.classList.add('active');

      // 状態リセット
      pausePlayback();
      replayCurrentSec = 0;
      replayData = null;
      document.getElementById('replayScrubber').value = 0;
      document.getElementById('gifProgressContainer').style.display = 'none';
      document.getElementById('gifProgressText').textContent = '';

      try {
        const res = await fetch(`/api/passes/${encodeURIComponent(passId)}/trajectory`);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        replayData = await res.json();

        document.getElementById('replayModalTitle').textContent = `天球観測リプレイ ＆ GIF 切り出し — ${replayData.satellite}`;
        document.getElementById('repSatLabel').textContent = `${replayData.satellite} (${replayData.pass_id})`;
        const totalSec = replayData.total_seconds || (replayData.points.length - 1);
        const scrubber = document.getElementById('replayScrubber');
        scrubber.min = 0;
        scrubber.max = totalSec;
        scrubber.value = 0;
        document.getElementById('trimStart').value = 0;
        document.getElementById('trimEnd').value = totalSec;

        // スペクトログラム画像の読み込み
        const specImg = document.getElementById('replaySpectrogramImg');
        specImg.src = `/view?key=results/${encodeURIComponent(replayData.satellite)}/${encodeURIComponent(replayData.pass_id)}/spectrogram.png`;

        // 復調画像の確認
        const decodedBox = document.getElementById('replayDecodedBox');
        const decodedImg = document.getElementById('replayDecodedImg');
        if (replayData.images && replayData.images.length > 0) {
          decodedImg.src = replayData.images[0].url;
          replayDecodedImgElement = decodedImg;
        } else {
          decodedBox.style.display = 'none';
          replayDecodedImgElement = null;
        }

        renderCurrentFrame();
      } catch (err) {
        alert('軌道データの読み込みに失敗しました: ' + err.message);
        modal.classList.remove('active');
      }
    }

    function drawRadar(ctx, width, height, currentPoint, trajectoryPoints) {
      ctx.clearRect(0, 0, width, height);

      const xc = width / 2;
      const yc = height / 2;
      const margin = 26;
      const rMax = Math.min(xc, yc) - margin; // El = 0 deg

      const getRadius = (el) => Math.max(0, rMax * (1 - el / 90.0));
      const getXY = (az, el) => {
        const r = getRadius(el);
        const rad = az * Math.PI / 180.0;
        return {
          x: xc + r * Math.sin(rad),
          y: yc - r * Math.cos(rad)
        };
      };

      ctx.save();

      // 1. レーダー背景外円 (地平線 El=0)
      ctx.beginPath();
      ctx.arc(xc, yc, rMax, 0, 2 * Math.PI);
      ctx.fillStyle = '#0E0E0D';
      ctx.fill();
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.2)';
      ctx.lineWidth = 1.5;
      ctx.stroke();

      // 2. 南側建物躯体遮蔽マスク (方位 110°〜250°)
      // Canvas の円弧角度: 東が 0 度、北が -PI/2。
      // 方位角 Az からの変換: (Az - 90) * PI / 180
      const angle110 = (110 - 90) * Math.PI / 180.0;
      const angle250 = (250 - 90) * Math.PI / 180.0;
      ctx.beginPath();
      ctx.moveTo(xc, yc);
      ctx.arc(xc, yc, rMax, angle110, angle250, false);
      ctx.closePath();
      ctx.fillStyle = 'rgba(20, 20, 19, 0.88)';
      ctx.fill();
      ctx.strokeStyle = 'rgba(201, 83, 75, 0.4)';
      ctx.stroke();

      // 3. 手すり遮蔽マスク (仰角 < 25°)
      const rEl25 = getRadius(25);
      ctx.beginPath();
      ctx.arc(xc, yc, rMax, 0, 2 * Math.PI, false);
      ctx.arc(xc, yc, rEl25, 0, 2 * Math.PI, true);
      ctx.fillStyle = 'rgba(37, 37, 34, 0.45)';
      ctx.fill();

      // 4. 上階庇遮蔽マスク (仰角 > 60°)
      const rEl60 = getRadius(60);
      ctx.beginPath();
      ctx.arc(xc, yc, rEl60, 0, 2 * Math.PI, false);
      ctx.fillStyle = 'rgba(37, 37, 34, 0.65)';
      ctx.fill();

      // 5. 北向きベランダ開口窓 (スカイウィンドウ): 方位 250°〜110°, 仰角 25°〜60°
      ctx.beginPath();
      ctx.arc(xc, yc, rEl25, angle250, angle110, false);
      ctx.arc(xc, yc, rEl60, angle110, angle250, true);
      ctx.closePath();
      ctx.fillStyle = 'rgba(224, 122, 56, 0.14)';
      ctx.fill();
      ctx.strokeStyle = '#E07A38';
      ctx.lineWidth = 1.8;
      ctx.stroke();

      // 5.5 復調実績ヒートマップ ＆ 経験的 Horizon Mask
      if (showHeatmap && skyHeatmapData && skyHeatmapData.cells && skyHeatmapData.cells.length > 0) {
        const maxCount = Math.max(1, ...skyHeatmapData.cells.map(c => c.count));
        skyHeatmapData.cells.forEach(c => {
          const rInner = getRadius(c.el + 5);
          const rOuter = getRadius(c.el);
          const aStart = (c.az - 90) * Math.PI / 180.0;
          const aEnd = (c.az + 10 - 90) * Math.PI / 180.0;
          const normDensity = Math.min(1.0, c.count / maxCount);
          const alpha = 0.15 + 0.50 * normDensity;

          ctx.beginPath();
          ctx.arc(xc, yc, rOuter, aStart, aEnd, false);
          ctx.arc(xc, yc, rInner, aEnd, aStart, true);
          ctx.closePath();
          ctx.fillStyle = `rgba(78, 159, 118, ${alpha.toFixed(2)})`;
          ctx.fill();
        });

        // 実測開口境界ポリゴン (経験的 Horizon Mask)
        if (skyHeatmapData.horizon_polygon && skyHeatmapData.horizon_polygon.length > 2) {
          ctx.beginPath();
          skyHeatmapData.horizon_polygon.forEach((pt, idx) => {
            const xy = getXY(pt.az + 5, pt.el_min);
            if (idx === 0) ctx.moveTo(xy.x, xy.y);
            else ctx.lineTo(xy.x, xy.y);
          });
          for (let i = skyHeatmapData.horizon_polygon.length - 1; i >= 0; i--) {
            const pt = skyHeatmapData.horizon_polygon[i];
            const xy = getXY(pt.az + 5, pt.el_max);
            ctx.lineTo(xy.x, xy.y);
          }
          ctx.closePath();
          ctx.strokeStyle = '#4E9F76';
          ctx.lineWidth = 1.5;
          ctx.setLineDash([4, 4]);
          ctx.stroke();
          ctx.setLineDash([]);
        }
      }

      // 6. 仰角同心円グリッド (30°, 60°)
      [30, 60].forEach(el => {
        const r = getRadius(el);
        ctx.beginPath();
        ctx.arc(xc, yc, r, 0, 2 * Math.PI);
        ctx.strokeStyle = 'rgba(234, 232, 225, 0.16)';
        ctx.setLineDash([4, 4]);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = 'rgba(158, 155, 147, 0.75)';
        ctx.font = '10px monospace';
        ctx.fillText(`${el}°`, xc + 4, yc - r + 10);
      });

      // 7. 方位角放射線 (N, E, S, W)
      const cardinals = [
        { label: '北 (N 0°)', az: 0 },
        { label: '東 (E 90°)', az: 90 },
        { label: '南 (S 180°)', az: 180 },
        { label: '西 (W 270°)', az: 270 },
      ];
      cardinals.forEach(({ label, az }) => {
        const pt = getXY(az, 0);
        ctx.beginPath();
        ctx.moveTo(xc, yc);
        ctx.lineTo(pt.x, pt.y);
        ctx.strokeStyle = 'rgba(234, 232, 225, 0.14)';
        ctx.lineWidth = 1;
        ctx.stroke();

        const textPt = getXY(az, -7);
        ctx.fillStyle = az === 0 ? '#E07A38' : (az === 180 ? '#6B6963' : '#EAE8E1');
        ctx.font = '600 11px sans-serif';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(label, textPt.x, textPt.y);
      });

      // 開口窓ラベル
      const winCenterPt = getXY(0, 42.5);
      ctx.fillStyle = '#E07A38';
      ctx.font = '600 11px sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('ベランダ開口窓', winCenterPt.x, winCenterPt.y - 6);
      ctx.font = '9px monospace';
      ctx.fillStyle = 'rgba(234, 232, 225, 0.78)';
      ctx.fillText('Az 250–110° / El 25–60°', winCenterPt.x, winCenterPt.y + 8);

      // 遮蔽ラベル
      const southPt = getXY(180, 40);
      ctx.fillStyle = 'rgba(201, 83, 75, 0.85)';
      ctx.font = '600 10px sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('南側建物・躯体遮蔽', southPt.x, southPt.y);

      // 8. 観測軌道パス
      if (trajectoryPoints && trajectoryPoints.length > 1) {
        for (let i = 0; i < trajectoryPoints.length - 1; i++) {
          const p1 = trajectoryPoints[i];
          const p2 = trajectoryPoints[i + 1];
          const xy1 = getXY(p1.az, p1.el);
          const xy2 = getXY(p2.az, p2.el);

          ctx.beginPath();
          ctx.moveTo(xy1.x, xy1.y);
          ctx.lineTo(xy2.x, xy2.y);

          if (p1.in_window && p2.in_window) {
            ctx.strokeStyle = '#E07A38';
            ctx.lineWidth = 2.8;
          } else {
            ctx.strokeStyle = 'rgba(158, 155, 147, 0.4)';
            ctx.lineWidth = 1.5;
          }
          ctx.stroke();
        }
      }

      // 9. 衛星現在位置マーカー
      if (currentPoint) {
        const curXY = getXY(currentPoint.az, currentPoint.el);

        if (currentPoint.in_window) {
          ctx.beginPath();
          ctx.arc(curXY.x, curXY.y, 12, 0, 2 * Math.PI);
          ctx.strokeStyle = 'rgba(78, 159, 118, 0.55)';
          ctx.lineWidth = 1.5;
          ctx.stroke();
        }

        ctx.beginPath();
        ctx.arc(curXY.x, curXY.y, 5.5, 0, 2 * Math.PI);
        ctx.fillStyle = currentPoint.in_window ? '#4E9F76' : '#D4A039';
        ctx.fill();
        ctx.strokeStyle = '#EAE8E1';
        ctx.lineWidth = 1.5;
        ctx.stroke();

        ctx.font = '10px monospace';
        ctx.textAlign = 'left';
        ctx.fillStyle = '#EAE8E1';
        ctx.fillText(`Az ${currentPoint.az}° / El ${currentPoint.el}°`, curXY.x + 10, curXY.y - 6);
      }

      ctx.restore();
    }

    function renderCurrentFrame() {
      if (!replayData || !replayData.points || replayData.points.length === 0) return;
      const totalSec = replayData.total_seconds || (replayData.points.length - 1);
      const secIdx = Math.max(0, Math.min(Math.floor(replayCurrentSec), replayData.points.length - 1));
      const pt = replayData.points[secIdx];

      // レーダー描画
      const canvas = document.getElementById('radarCanvas');
      if (canvas) {
        const ctx = canvas.getContext('2d');
        drawRadar(ctx, canvas.width, canvas.height, pt, replayData.points);
      }

      // スペクトログラムカーソル同期
      const cursor = document.getElementById('spectrogramCursor');
      if (cursor) {
        const pct = totalSec > 0 ? (replayCurrentSec / totalSec) * 100 : 0;
        cursor.style.left = `${pct}%`;
      }

      // テレメトリ数値更新
      const curMinSec = formatMinSec(Math.floor(replayCurrentSec));
      const totalMinSec = formatMinSec(totalSec);
      document.getElementById('repCurrentTimeText').textContent = `${curMinSec} / ${totalMinSec} (t=${Math.floor(replayCurrentSec)}s)`;

      if (pt.timestamp_utc) {
        const jstStr = new Date(pt.timestamp_utc).toLocaleTimeString('ja-JP', { timeZone: 'Asia/Tokyo' });
        document.getElementById('repTimeJst').textContent = jstStr;
      } else {
        document.getElementById('repTimeJst').textContent = `t=${pt.t}s`;
      }

      document.getElementById('repAz').textContent = `${pt.az}°`;
      document.getElementById('repEl').textContent = `${pt.el}°`;
      document.getElementById('repRange').textContent = `${pt.range_km} km`;

      // スカイウィンドウ突入バッジ
      const badge = document.getElementById('windowStatusBadge');
      if (pt.in_window) {
        badge.textContent = '[OPEN] 開口窓通過中';
        badge.classList.add('is-open');
        badge.classList.remove('is-blocked');
      } else {
        badge.textContent = '[BLOCKED] 建物・手すり遮蔽';
        badge.classList.add('is-blocked');
        badge.classList.remove('is-open');
      }

      // スクラバーバー同期
      const scrubber = document.getElementById('replayScrubber');
      if (scrubber && Math.abs(scrubber.value - replayCurrentSec) > 1) {
        scrubber.value = Math.floor(replayCurrentSec);
      }

      // 復調画像ポップアップ
      const decodedBox = document.getElementById('replayDecodedBox');
      if (decodedBox && replayDecodedImgElement) {
        if (pt.has_image) {
          decodedBox.style.display = 'block';
        } else {
          decodedBox.style.display = 'none';
        }
      }
    }

    function togglePlayPause() {
      if (isPlaying) {
        pausePlayback();
      } else {
        startPlayback();
      }
    }

    function startPlayback() {
      if (!replayData || !replayData.points) return;
      const totalSec = replayData.total_seconds || (replayData.points.length - 1);
      if (replayCurrentSec >= totalSec) {
        replayCurrentSec = 0;
      }
      isPlaying = true;
      document.getElementById('btnPlayPause').textContent = '一時停止';
      lastPlayTimestamp = performance.now();
      playAnimationId = requestAnimationFrame(playStep);
    }

    function pausePlayback() {
      isPlaying = false;
      if (playAnimationId) {
        cancelAnimationFrame(playAnimationId);
        playAnimationId = null;
      }
      const btn = document.getElementById('btnPlayPause');
      if (btn) btn.textContent = '再生';
    }

    function restartPlayback() {
      replayCurrentSec = 0;
      renderCurrentFrame();
      if (!isPlaying) startPlayback();
    }

    function setPlaySpeed(speed, btnEl) {
      playSpeed = speed;
      document.querySelectorAll('.speed-chip').forEach(el => el.classList.remove('active'));
      if (btnEl) btnEl.classList.add('active');
    }

    function playStep(now) {
      if (!isPlaying || !replayData || !replayData.points) return;
      const deltaSec = (now - lastPlayTimestamp) / 1000.0;
      lastPlayTimestamp = now;

      const totalSec = replayData.total_seconds || (replayData.points.length - 1);
      replayCurrentSec += deltaSec * playSpeed;

      if (replayCurrentSec >= totalSec) {
        replayCurrentSec = totalSec;
        renderCurrentFrame();
        pausePlayback();
        return;
      }

      renderCurrentFrame();
      playAnimationId = requestAnimationFrame(playStep);
    }

    function handleScrubberInput(val) {
      replayCurrentSec = parseInt(val, 10);
      renderCurrentFrame();
    }

    function handleSpectrogramClick(e) {
      if (!replayData || !replayData.points) return;
      const rect = e.currentTarget.getBoundingClientRect();
      const clickX = e.clientX - rect.left;
      const pct = Math.max(0, Math.min(1, clickX / rect.width));
      const totalSec = replayData.total_seconds || (replayData.points.length - 1);
      replayCurrentSec = Math.round(pct * totalSec);
      document.getElementById('replayScrubber').value = replayCurrentSec;
      renderCurrentFrame();
    }

    function setTrimStartToCurrent() {
      document.getElementById('trimStart').value = Math.floor(replayCurrentSec);
    }

    function setTrimEndToCurrent() {
      document.getElementById('trimEnd').value = Math.floor(replayCurrentSec);
    }

    function autoSelectSkyWindowTrim() {
      if (!replayData || !replayData.points) return;
      const inWindowPoints = replayData.points.filter(p => p.in_window);
      if (inWindowPoints.length === 0) {
        alert('このパスにはスカイウィンドウ通過区間がありません。');
        return;
      }
      const firstT = inWindowPoints[0].t;
      const lastT = inWindowPoints[inWindowPoints.length - 1].t;
      document.getElementById('trimStart').value = firstT;
      document.getElementById('trimEnd').value = lastT;
      replayCurrentSec = firstT;
      renderCurrentFrame();
    }

    async function generateAndDownloadGif() {
      if (!replayData || !replayData.points) return;
      const gifencModule = window.gifenc || (typeof gifenc !== 'undefined' ? gifenc : null);
      if (!gifencModule) {
        alert('GIF エンコーダ (gifenc) が読み込まれていません。');
        return;
      }

      const startSec = parseInt(document.getElementById('trimStart').value, 10) || 0;
      const endSec = parseInt(document.getElementById('trimEnd').value, 10) || (replayData.points.length - 1);
      const clampedStart = Math.max(0, Math.min(startSec, replayData.points.length - 1));
      const clampedEnd = Math.max(clampedStart + 1, Math.min(endSec, replayData.points.length - 1));

      const btn = document.getElementById('btnGenerateGif');
      const progressBox = document.getElementById('gifProgressContainer');
      const progressBar = document.getElementById('gifProgressBar');
      const progressText = document.getElementById('gifProgressText');

      btn.disabled = true;
      progressBox.style.display = 'block';
      progressBar.style.width = '0%';
      progressText.textContent = 'GIF 初期化中...';

      try {
        const { GIFEncoder, quantize, applyPalette } = gifencModule;
        const gif = GIFEncoder();

        const gifCanvas = document.createElement('canvas');
        const gw = 440;
        const gh = 440;
        gifCanvas.width = gw;
        gifCanvas.height = gh;
        const gctx = gifCanvas.getContext('2d');

        const totalFrames = clampedEnd - clampedStart + 1;
        let step = 1;
        if (totalFrames > 120) step = 2; // 出力サイズ抑制

        let frameCount = 0;
        const expectedFrames = Math.ceil(totalFrames / step);

        for (let sec = clampedStart; sec <= clampedEnd; sec += step) {
          const pt = replayData.points[sec];
          drawRadar(gctx, gw, gh, pt, replayData.points);

          // 上部情報ヘッダー
          gctx.save();
          gctx.fillStyle = 'rgba(20, 20, 19, 0.9)';
          gctx.fillRect(8, 8, gw - 16, 32);
          gctx.strokeStyle = 'rgba(234, 232, 225, 0.16)';
          gctx.strokeRect(8, 8, gw - 16, 32);

          gctx.fillStyle = '#E07A38';
          gctx.font = '600 11px monospace';
          gctx.textAlign = 'left';
          gctx.fillText(`${replayData.satellite} (t=${pt.t}s)`, 16, 28);

          gctx.fillStyle = pt.in_window ? '#4E9F76' : '#D4A039';
          gctx.textAlign = 'right';
          gctx.fillText(pt.in_window ? '[OPEN] 開口窓' : '[BLOCKED] 遮蔽', gw - 16, 28);

          // 下部テレメトリバー
          gctx.fillStyle = 'rgba(20, 20, 19, 0.9)';
          gctx.fillRect(8, gh - 40, gw - 16, 32);
          gctx.strokeStyle = 'rgba(234, 232, 225, 0.16)';
          gctx.strokeRect(8, gh - 40, gw - 16, 32);

          gctx.fillStyle = '#EAE8E1';
          gctx.font = '11px monospace';
          gctx.textAlign = 'left';
          gctx.fillText(`Az: ${pt.az}° | El: ${pt.el}° | Range: ${pt.range_km}km`, 16, gh - 20);

          // 復調画像 PiP サムネイル
          if (replayDecodedImgElement && replayDecodedImgElement.complete && replayDecodedImgElement.naturalWidth > 0 && pt.has_image) {
            const thumbW = 64;
            const thumbH = 64;
            const tx = gw - thumbW - 12;
            const ty = gh - thumbH - 46;
            gctx.strokeStyle = '#E07A38';
            gctx.lineWidth = 1.5;
            gctx.strokeRect(tx, ty, thumbW, thumbH);
            gctx.drawImage(replayDecodedImgElement, tx, ty, thumbW, thumbH);
          }

          gctx.restore();

          const imgData = gctx.getImageData(0, 0, gw, gh).data;
          const palette = quantize(imgData, 256);
          const index = applyPalette(imgData, palette);
          gif.writeFrame(index, gw, gh, { palette, delay: step * 100 });

          frameCount++;
          const pct = Math.min(100, Math.round((frameCount / expectedFrames) * 100));
          progressBar.style.width = pct + '%';
          progressText.textContent = `${pct}% (${frameCount} / ${expectedFrames} フレーム処理中)`;

          await new Promise(r => setTimeout(r, 0));
        }

        gif.finish();
        const bytes = gif.bytes();
        const blob = new Blob([bytes], { type: 'image/gif' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `${replayData.pass_id}_balcony_replay.gif`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);

        progressText.textContent = `GIF 保存完了 (${Math.round(bytes.length / 1024)} KB)`;
      } catch (err) {
        console.error('GIF export error:', err);
        alert('GIF 生成中にエラーが発生しました: ' + err.message);
      } finally {
        btn.disabled = false;
      }
    }

    // --- 無限スクロール & 動的ロード & フィルタ・統計 ロジック ---
    let currentPage = 1;
    let currentCategory = 'all';
    let isDemodOnly = false;
    let isHasImageOnly = false;
    let inpaintFilterOnly = false;
    let currentMinEl = 0;
    let currentSatelliteFilter = 'all';
    let currentPeriodFilter = 'all';
    let currentSortBy = 'newest';
    let currentSearchQuery = '';
    let filterSearchDebounceTimer = null;
    let isLoading = false;
    let hasMore = true;
    let statsDetailsOpen = false;
    let timelineBuckets = [];
    let timelineTotalMatched = 0;
    let timelineBaseOffset = 0;
    let timelineNextOffset = 0;
    let timelineIsDragging = false;
    let timelineScrollRafPending = false;
    let timelineScrollHideTimer = null;

    function filterEscapeHtml(str) {
      return String(str || '').replace(/[&<>"']/g, s => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[s]));
    }

    function filterSyncUrl() {
      try {
        const params = new URLSearchParams();
        if (currentCategory && currentCategory !== 'all') params.set('category', currentCategory);
        if (isDemodOnly) params.set('demod', '1');
        if (isHasImageOnly) params.set('img', '1');
        if (inpaintFilterOnly) params.set('ai', '1');
        if (currentMinEl > 0) params.set('min_el', String(currentMinEl));
        if (currentSatelliteFilter && currentSatelliteFilter !== 'all') params.set('sat', currentSatelliteFilter);
        if (currentPeriodFilter && currentPeriodFilter !== 'all') params.set('period', currentPeriodFilter);
        if (currentSortBy && currentSortBy !== 'newest') params.set('sort', currentSortBy);
        if (currentSearchQuery.trim()) params.set('q', currentSearchQuery.trim());
        const qs = params.toString();
        const newUrl = qs ? `${window.location.pathname}?${qs}` : window.location.pathname;
        window.history.replaceState(null, '', newUrl);
      } catch (e) {
        // Ignore history errors in restricted environments
      }
      filterUpdateActiveSummary();
    }

    function filterRestoreFromUrl() {
      try {
        const params = new URLSearchParams(window.location.search);
        currentCategory = params.get('category') || 'all';
        isDemodOnly = params.get('demod') === '1' || params.get('demod_only') === 'true';
        isHasImageOnly = params.get('img') === '1' || params.get('has_image') === 'true';
        inpaintFilterOnly = params.get('ai') === '1' || params.get('inpainted_only') === 'true';
        currentMinEl = parseFloat(params.get('min_el') || '0') || 0;
        currentSatelliteFilter = params.get('sat') || params.get('satellite') || 'all';
        currentPeriodFilter = params.get('period') || 'all';
        currentSortBy = params.get('sort') || 'newest';
        currentSearchQuery = params.get('q') || '';
      } catch (e) {
        // Ignore
      }
      filterSyncUiControls();
    }

    function filterSyncUiControls() {
      document.querySelectorAll('.filter-chips .chip[data-category]').forEach(el => {
        const cat = el.getAttribute('data-category');
        el.classList.toggle('active', cat === currentCategory);
      });
      const btnDemod = document.getElementById('btnDemodOnly');
      if (btnDemod) btnDemod.classList.toggle('active', isDemodOnly);
      const btnImg = document.getElementById('btnHasImage');
      if (btnImg) btnImg.classList.toggle('active', isHasImageOnly);
      const btnInpainted = document.getElementById('btnInpaintedOnly');
      if (btnInpainted) btnInpainted.classList.toggle('active', inpaintFilterOnly);
      const btnHighEl = document.getElementById('btnHighEl');
      if (btnHighEl) btnHighEl.classList.toggle('active', currentMinEl >= 30);

      const searchInput = document.getElementById('filterSearchInput');
      if (searchInput) searchInput.value = currentSearchQuery;
      const searchClear = document.getElementById('filterSearchClear');
      if (searchClear) searchClear.classList.toggle('visible', currentSearchQuery.length > 0);

      const satSelect = document.getElementById('filterSatellite');
      if (satSelect) {
        if (currentSatelliteFilter !== 'all' && !Array.from(satSelect.options).some(o => o.value === currentSatelliteFilter)) {
          const opt = document.createElement('option');
          opt.value = currentSatelliteFilter;
          opt.textContent = currentSatelliteFilter;
          satSelect.appendChild(opt);
        }
        satSelect.value = currentSatelliteFilter;
      }
      const periodSelect = document.getElementById('filterPeriod');
      if (periodSelect) periodSelect.value = currentPeriodFilter;
      const sortSelect = document.getElementById('filterSort');
      if (sortSelect) sortSelect.value = currentSortBy;

      filterUpdateActiveSummary();
    }

    function filterUpdateActiveSummary() {
      const parts = [];
      if (currentCategory !== 'all') parts.push(`カテゴリ: ${currentCategory}`);
      if (currentSatelliteFilter !== 'all') parts.push(`衛星: ${currentSatelliteFilter}`);
      if (isDemodOnly) parts.push('復調成功のみ');
      if (isHasImageOnly) parts.push('画像あり');
      if (inpaintFilterOnly) parts.push('AI補完済み');
      if (currentMinEl > 0) parts.push(`仰角${currentMinEl}°+`);
      if (currentPeriodFilter !== 'all') parts.push(`期間: ${currentPeriodFilter}`);
      if (currentSearchQuery.trim()) parts.push(`検索: "${currentSearchQuery.trim()}"`);
      if (currentSortBy !== 'newest') {
        const sortNames = { oldest: '古い順', max_el_desc: '仰角順', packets_desc: 'パケット数順' };
        parts.push(`並替: ${sortNames[currentSortBy] || currentSortBy}`);
      }

      const summaryEl = document.getElementById('filterActiveSummary');
      if (summaryEl) {
        summaryEl.textContent = parts.length > 0 ? `適用中: ${parts.join(' / ')}` : '';
      }
      const resetBtn = document.getElementById('filterResetBtn');
      if (resetBtn) {
        resetBtn.classList.toggle('has-active', parts.length > 0);
      }
    }

    function toggleDemodFilter(btnElement) {
      isDemodOnly = !isDemodOnly;
      if (btnElement) btnElement.classList.toggle('active', isDemodOnly);
      filterSyncUrl();
      loadPasses(1, true);
    }

    function toggleHasImageFilter(btnElement) {
      isHasImageOnly = !isHasImageOnly;
      if (btnElement) btnElement.classList.toggle('active', isHasImageOnly);
      filterSyncUrl();
      loadPasses(1, true);
    }

    function inpaintToggleFilter(btnElement) {
      inpaintFilterOnly = !inpaintFilterOnly;
      if (btnElement) btnElement.classList.toggle('active', inpaintFilterOnly);
      filterSyncUrl();
      loadPasses(1, true);
    }

    function inpaintSwitchTab(btn, mode) {
      const panel = btn.closest('.inpaint-panel');
      if (!panel) return;
      panel.setAttribute('data-active-mode', mode);
      panel.querySelectorAll('.inpaint-tab-btn').forEach(el => {
        el.classList.toggle('active', el === btn);
      });
      const compareView = panel.querySelector('[data-inpaint-view="compare"]');
      const singleView = panel.querySelector('[data-inpaint-view="single"]');
      if (mode === 'compare') {
        if (compareView) compareView.style.display = 'block';
        if (singleView) singleView.style.display = 'none';
      } else {
        if (compareView) compareView.style.display = 'none';
        if (singleView) {
          singleView.style.display = 'block';
          const img = singleView.querySelector('.inpaint-single-img');
          const nextSrc = btn.getAttribute('data-img-src') || '';
          const nextLabel = btn.getAttribute('data-img-label') || mode;
          if (img && nextSrc) {
            img.src = nextSrc;
            img.alt = nextLabel;
          }
        }
      }
    }

    function inpaintUpdateSlider(rangeInput) {
      const panel = rangeInput.closest('.inpaint-panel');
      if (!panel) return;
      const val = Math.max(0, Math.min(100, parseInt(rangeInput.value, 10) || 0));
      const beforeImg = panel.querySelector('.inpaint-img-before');
      const divider = panel.querySelector('.inpaint-divider');
      const valLabel = panel.querySelector('.inpaint-slider-val');
      if (beforeImg) beforeImg.style.clipPath = `inset(0 ${100 - val}% 0 0)`;
      if (divider) divider.style.left = val + '%';
      if (valLabel) valLabel.textContent = val + '%';
    }

    function inpaintZoomCurrent(btn) {
      const panel = btn.closest('.inpaint-panel');
      if (!panel) return;
      const activeMode = panel.getAttribute('data-active-mode') || 'compare';
      let targetUrl = panel.getAttribute('data-default-zoom-src') || '';
      if (activeMode !== 'compare') {
        const activeBtn = panel.querySelector(`.inpaint-tab-btn[data-mode="${activeMode}"]`);
        const src = activeBtn ? activeBtn.getAttribute('data-img-src') : '';
        if (src) targetUrl = src;
      }
      if (targetUrl) {
        openImageModal(targetUrl);
      }
    }

    function toggleHighElFilter(btnElement) {
      currentMinEl = (currentMinEl >= 30) ? 0 : 30;
      if (btnElement) btnElement.classList.toggle('active', currentMinEl >= 30);
      filterSyncUrl();
      loadPasses(1, true);
    }

    function onFilterSearchInput(val) {
      currentSearchQuery = val || '';
      const clearBtn = document.getElementById('filterSearchClear');
      if (clearBtn) clearBtn.classList.toggle('visible', currentSearchQuery.length > 0);
      if (filterSearchDebounceTimer) clearTimeout(filterSearchDebounceTimer);
      filterSearchDebounceTimer = setTimeout(() => {
        filterSyncUrl();
        loadPasses(1, true);
      }, 280);
    }

    function clearFilterSearch() {
      currentSearchQuery = '';
      const input = document.getElementById('filterSearchInput');
      if (input) input.value = '';
      const clearBtn = document.getElementById('filterSearchClear');
      if (clearBtn) clearBtn.classList.remove('visible');
      filterSyncUrl();
      loadPasses(1, true);
    }

    function onFilterSelectChange() {
      const satSelect = document.getElementById('filterSatellite');
      const periodSelect = document.getElementById('filterPeriod');
      const sortSelect = document.getElementById('filterSort');
      currentSatelliteFilter = satSelect ? satSelect.value : 'all';
      currentPeriodFilter = periodSelect ? periodSelect.value : 'all';
      currentSortBy = sortSelect ? sortSelect.value : 'newest';
      filterSyncUrl();
      loadPasses(1, true);
    }

    function resetAllFilters() {
      currentCategory = 'all';
      isDemodOnly = false;
      isHasImageOnly = false;
      inpaintFilterOnly = false;
      currentMinEl = 0;
      currentSatelliteFilter = 'all';
      currentPeriodFilter = 'all';
      currentSortBy = 'newest';
      currentSearchQuery = '';
      filterSyncUiControls();
      filterSyncUrl();
      loadPasses(1, true);
    }

    function filterBySatelliteFromStats(satName) {
      currentSatelliteFilter = satName;
      currentCategory = 'all';
      filterSyncUiControls();
      filterSyncUrl();
      loadPasses(1, true);
    }

    function filterUpdateSatelliteDropdown(satellites) {
      const sel = document.getElementById('filterSatellite');
      if (!sel || !Array.isArray(satellites)) return;
      const prevVal = currentSatelliteFilter || sel.value || 'all';
      sel.innerHTML = '<option value="all">すべての衛星</option>';
      satellites.forEach(item => {
        const opt = document.createElement('option');
        opt.value = item.name;
        opt.textContent = `${item.name} (${item.count})`;
        sel.appendChild(opt);
      });
      if (prevVal !== 'all' && Array.from(sel.options).some(o => o.value === prevVal)) {
        sel.value = prevVal;
      } else if (prevVal !== 'all') {
        const opt = document.createElement('option');
        opt.value = prevVal;
        opt.textContent = prevVal;
        sel.appendChild(opt);
        sel.value = prevVal;
      }
    }

    async function loadPasses(page = 1, reset = false, customOffset = null) {
      if (isLoading) return;
      if (!reset && !hasMore) return;
      isLoading = true;

      const loader = document.getElementById('scrollLoader');
      if (loader) loader.classList.add('active');

      const reqOffset = (customOffset !== null && customOffset !== undefined)
        ? Math.max(0, customOffset)
        : (reset ? 0 : timelineNextOffset);

      const params = new URLSearchParams({
        page: String(page),
        offset: String(reqOffset),
        limit: '12',
        category: currentCategory,
        demod_only: isDemodOnly ? 'true' : 'false',
        has_image: isHasImageOnly ? 'true' : 'false',
        inpainted_only: inpaintFilterOnly ? 'true' : 'false',
        satellite: currentSatelliteFilter,
        period: currentPeriodFilter,
        min_el: String(currentMinEl),
        sort: currentSortBy,
        q: currentSearchQuery.trim(),
      });
      const url = `/api/passes?${params.toString()}`;
      try {
        const res = await fetch(url);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();

        const container = document.getElementById('cardsContainer');
        if (reset) {
          container.innerHTML = data.cards_html;
          currentPage = 1;
          timelineBaseOffset = (typeof data.offset === 'number') ? data.offset : reqOffset;
        } else {
          container.insertAdjacentHTML('beforeend', data.cards_html);
          currentPage = page;
        }

        hasMore = data.has_more;
        timelineNextOffset = (typeof data.next_offset === 'number') ? data.next_offset : (reqOffset + 12);
        timelineTotalMatched = data.total_matched || 0;
        if (Array.isArray(data.timeline_buckets)) {
          timelineBuckets = data.timeline_buckets;
        } else if (reset) {
          timelineBuckets = [];
        }

        const jumpBanner = document.getElementById('timelineJumpBanner');
        const jumpLabel = document.getElementById('timelineJumpLabel');
        if (jumpBanner && jumpLabel) {
          if (timelineBaseOffset > 0 && timelineTotalMatched > 0) {
            const firstCard = container.querySelector('.card');
            const dLabel = firstCard ? (firstCard.getAttribute('data-pass-date-label') || '') : '';
            jumpLabel.textContent = dLabel
              ? `${dLabel} 付近 (${timelineBaseOffset + 1}件目〜) を表示中`
              : `${timelineBaseOffset + 1}件目〜 を表示中`;
            jumpBanner.classList.add('visible');
          } else {
            jumpBanner.classList.remove('visible');
          }
        }
        timelineRenderScrubber();

        if (data.counts) {
          if (document.getElementById('count-all')) document.getElementById('count-all').textContent = data.counts.all || 0;
          if (document.getElementById('count-spacestation')) document.getElementById('count-spacestation').textContent = data.counts.spacestation || 0;
          if (document.getElementById('count-weathersatellite')) document.getElementById('count-weathersatellite').textContent = data.counts.weathersatellite || 0;
          if (document.getElementById('count-cubesat')) document.getElementById('count-cubesat').textContent = data.counts.cubesat || 0;
          if (document.getElementById('count-genericsatellite')) document.getElementById('count-genericsatellite').textContent = data.counts.genericsatellite || 0;
          if (document.getElementById('count-demod-success')) document.getElementById('count-demod-success').textContent = data.counts.demod_success || 0;
          if (document.getElementById('count-has-image')) document.getElementById('count-has-image').textContent = data.counts.has_image || 0;
          if (document.getElementById('count-inpainted')) document.getElementById('count-inpainted').textContent = data.counts.inpainted || 0;
          if (data.counts.satellites) {
            filterUpdateSatelliteDropdown(data.counts.satellites);
          }
        }

        const matchedEl = document.getElementById('matchedCount');
        if (matchedEl) {
          const renderedCount = container.querySelectorAll('.card').length;
          matchedEl.textContent = `表示中: ${renderedCount} / ${data.total_matched} 件 (全 ${data.counts ? data.counts.all : 0} 件)`;
        }

        const noMatchEl = document.getElementById('noMatchState');
        if (noMatchEl) {
          noMatchEl.style.display = (data.total_matched === 0) ? 'block' : 'none';
        }
      } catch (err) {
        console.error('Error loading passes:', err);
      } finally {
        isLoading = false;
        if (loader) loader.classList.remove('active');
        // 画面がまだ下端付近にある場合は連続ロードできるように再チェック
        setTimeout(() => {
          const consolePane = document.getElementById('wsConsole');
          if (consolePane && !consolePane.classList.contains('active')) return;
          if (!isLoading && hasMore) {
            const sentinel = document.getElementById('scrollSentinel');
            if (sentinel) {
              const rect = sentinel.getBoundingClientRect();
              if (rect.top <= window.innerHeight + 450) {
                loadPasses(currentPage + 1, false, timelineNextOffset);
              }
            }
          }
        }, 50);
      }
    }

    function setCategoryFilter(category, btnElement) {
      currentCategory = category;
      document.querySelectorAll('.filter-chips .chip[data-category]').forEach(el => el.classList.remove('active'));
      if (btnElement) btnElement.classList.add('active');
      filterSyncUrl();
      loadPasses(1, true);
    }

    function applyFilters() {
      loadPasses(1, true);
    }

    function statsToggleDetails() {
      statsDetailsOpen = !statsDetailsOpen;
      const panel = document.getElementById('statsDetailsPanel');
      const btn = document.getElementById('statsToggleBtn');
      if (panel) panel.classList.toggle('open', statsDetailsOpen);
      if (btn) btn.textContent = statsDetailsOpen ? '詳細 -' : '詳細 +';
    }

    async function statsLoadSummary() {
      try {
        const res = await fetch('/api/stats');
        if (!res.ok) return;
        const stats = await res.json();

        const setTxt = (id, val) => {
          const el = document.getElementById(id);
          if (el) el.textContent = val;
        };
        setTxt('statTotalPasses', stats.total_passes ?? 0);
        setTxt('statSuccessRate', stats.success_rate_pct ?? 0);
        setTxt('statSuccessCount', stats.demod_success_passes ?? 0);
        setTxt('statTotalPackets', (stats.total_packets ?? 0).toLocaleString());
        setTxt('statTotalImages', stats.total_images ?? 0);
        setTxt('statTotalHours', stats.total_duration_hours ?? 0);

        if (stats.oldest_pass_iso && stats.newest_pass_iso) {
          setTxt('statDateRange', `${stats.oldest_pass_iso} 〜 ${stats.newest_pass_iso}`);
        }

        // 衛星別テーブル
        const satBody = document.getElementById('statsBySatelliteBody');
        if (satBody && Array.isArray(stats.by_satellite)) {
          if (stats.by_satellite.length === 0) {
            satBody.innerHTML = '<div style="color:var(--text-muted); font-size:0.78rem;">データがありません</div>';
          } else {
            const rows = stats.by_satellite.map(s => {
              const nb = s.next_best_pass;
              let nbHtml = '<span style="color:var(--text-muted); font-size:0.72rem;">予定なし</span>';
              if (nb) {
                const star = nb.is_golden ? '[WIN] ' : '';
                const goldenCls = nb.is_golden ? ' is-golden' : '';
                const tip = `TCA: ${nb.tca_time_jst} JST / 方位: ${nb.max_elevation_azimuth}° / 開口窓: ${nb.window_duration_seconds}秒 / ${nb.quality_score}`;
                nbHtml = `
                  <button type="button" class="stats-best-pass-btn${goldenCls}" title="${filterEscapeHtml(tip)}" onclick="event.stopPropagation(); openOrbitCalendarOnDate('${filterEscapeHtml(nb.aos_date_jst)}')">
                    <span>${star}${filterEscapeHtml(nb.aos_time_jst)}</span>
                    <span class="stats-best-pass-sub">${nb.success_probability_pct}% / ${nb.max_elevation}°</span>
                  </button>
                `;
              }
              return `
                <tr class="stats-sat-row" onclick="filterBySatelliteFromStats('${filterEscapeHtml(s.satellite).replace(/'/g, "\\'")}')">
                  <td style="font-weight:500; color:var(--text-primary);">${filterEscapeHtml(s.satellite)}</td>
                  <td>${s.success}/${s.total} (${s.success_rate_pct}%)</td>
                  <td>${s.packets}pkt / ${s.images}枚</td>
                  <td>${s.avg_max_el !== null ? s.avg_max_el + '°' : '-'}</td>
                  <td>${nbHtml}</td>
                </tr>
              `;
            }).join('');
            satBody.innerHTML = `
              <table class="stats-sat-table">
                <thead><tr><th>衛星</th><th>成功/総数</th><th>成果</th><th>平均仰角</th><th>次のベスト狙い目</th></tr></thead>
                <tbody>${rows}</tbody>
              </table>
            `;
          }
        }

        // 仰角帯別成功率
        const elBody = document.getElementById('statsByElevationBody');
        if (elBody && stats.by_elevation_band) {
          const order = ['high', 'mid', 'low'];
          elBody.innerHTML = order.map(k => {
            const b = stats.by_elevation_band[k];
            if (!b) return '';
            return `
              <div class="stats-band-row">
                <div class="stats-band-header">
                  <span>${filterEscapeHtml(b.label)}</span>
                  <span>${b.success}/${b.total} (${b.rate_pct}%)</span>
                </div>
                <div class="stats-bar-track">
                  <div class="stats-bar-fill" style="width:${Math.min(100, b.rate_pct)}%"></div>
                </div>
              </div>
            `;
          }).join('');
        }

        // 直近7日間の推移
        const trendBody = document.getElementById('statsDailyTrendBody');
        if (trendBody && Array.isArray(stats.daily_trend)) {
          const maxTotal = Math.max(1, ...stats.daily_trend.map(d => d.total || 0));
          const cols = stats.daily_trend.map(d => {
            const totalPct = Math.round(((d.total || 0) / maxTotal) * 100);
            const succPct = (d.total > 0) ? Math.round(((d.success || 0) / d.total) * 100) : 0;
            return `
              <div class="stats-trend-col" title="${d.date}: 成功 ${d.success} / 全 ${d.total} 件">
                <div style="font-size:0.72rem; color:var(--text-muted);">${d.total}</div>
                <div class="stats-trend-bar-wrap">
                  <div class="stats-trend-bar-total" style="height:${totalPct}%">
                    <div class="stats-trend-bar-success" style="height:${succPct}%"></div>
                  </div>
                </div>
                <div class="stats-trend-label">${filterEscapeHtml(d.date)}</div>
              </div>
            `;
          }).join('');
          trendBody.innerHTML = `<div class="stats-trend-bars">${cols}</div>`;
        }
      } catch (err) {
        console.error('Error loading stats:', err);
      }
    }

    function refreshAllDashboardData() {
      loadPasses(1, true);
      statsLoadSummary();
    }

    function setupInfiniteScroll() {
      const sentinel = document.getElementById('scrollSentinel');
      if (!sentinel) return;

      const tryLoadMore = () => {
        const consolePane = document.getElementById('wsConsole');
        if (consolePane && !consolePane.classList.contains('active')) return;
        if (!isLoading && hasMore) {
          loadPasses(currentPage + 1, false, timelineNextOffset);
        }
      };

      const observer = new IntersectionObserver((entries) => {
        entries.forEach(entry => {
          if (entry.isIntersecting) {
            tryLoadMore();
          }
        });
      }, { rootMargin: '450px' });

      observer.observe(sentinel);

      window.addEventListener('scroll', () => {
        if (isLoading || !hasMore) return;
        const docEl = document.documentElement;
        if (window.innerHeight + window.scrollY >= docEl.scrollHeight - 550) {
          tryLoadMore();
        }
      }, { passive: true });
    }

    function timelineRatioToBucket(ratio) {
      if (!timelineBuckets || timelineBuckets.length === 0) return null;
      const clamped = Math.max(0, Math.min(1, ratio));
      const targetOffset = Math.round(clamped * Math.max(0, timelineTotalMatched - 1));
      let chosen = timelineBuckets[0];
      for (let i = 0; i < timelineBuckets.length; i++) {
        if (timelineBuckets[i].offset <= targetOffset) {
          chosen = timelineBuckets[i];
        } else {
          break;
        }
      }
      return chosen;
    }

    function timelineUpdateThumbPosition(ratio, pillText, showPill) {
      const clamped = Math.max(0, Math.min(1, ratio));
      const pct = (clamped * 100).toFixed(2) + '%';
      const thumb = document.getElementById('timelineThumb');
      const pill = document.getElementById('timelineFloatingPill');
      if (thumb) thumb.style.top = pct;
      if (pill) {
        pill.style.top = pct;
        if (pillText !== undefined && pillText !== null) {
          pill.textContent = pillText;
        }
        if (showPill !== undefined) {
          pill.classList.toggle('visible', !!showPill);
        }
      }
    }

    function timelineRenderScrubber() {
      const scrubber = document.getElementById('timelineScrubber');
      const ticksEl = document.getElementById('timelineTicks');
      if (!scrubber || !ticksEl) return;

      const isTimeSorted = (currentSortBy === 'newest' || currentSortBy === 'oldest');
      if (!isTimeSorted || !timelineBuckets || timelineBuckets.length < 2 || timelineTotalMatched <= 1) {
        scrubber.classList.remove('active');
        ticksEl.innerHTML = '';
        return;
      }

      scrubber.classList.add('active');

      // 月単位（重複除外、間隔が近すぎる場合は間引き）のティックを描画
      let ticksHtml = '';
      let lastYm = '';
      let lastPct = -20;
      const denom = Math.max(1, timelineTotalMatched - 1);
      for (let i = 0; i < timelineBuckets.length; i++) {
        const b = timelineBuckets[i];
        if (b.ym !== lastYm) {
          lastYm = b.ym;
          const pct = (b.offset / denom) * 100;
          if (pct - lastPct >= 8 || i === 0) {
            ticksHtml += `<div class="timeline-tick" style="top:${pct.toFixed(2)}%">${filterEscapeHtml(b.month_label)}</div>`;
            lastPct = pct;
          }
        }
      }
      ticksEl.innerHTML = ticksHtml;
      timelineSyncToScroll(false);
    }

    let timelineIsJumping = false;

    async function timelineJumpToBucket(bucket) {
      if (!bucket) return;
      timelineIsJumping = true;
      try {
        await loadPasses(1, true, bucket.offset);
        const container = document.getElementById('cardsContainer');
        if (container) {
          const topY = container.getBoundingClientRect().top + window.scrollY - 72;
          window.scrollTo({ top: Math.max(0, topY), behavior: 'auto' });
        }
      } finally {
        setTimeout(() => { timelineIsJumping = false; }, 150);
      }
    }

    async function timelineResetToTop() {
      timelineIsJumping = true;
      try {
        await loadPasses(1, true, 0);
        window.scrollTo({ top: 0, behavior: 'auto' });
      } finally {
        setTimeout(() => { timelineIsJumping = false; }, 150);
      }
    }

    function timelineSyncToScroll(showPillBriefly) {
      if (timelineIsDragging || timelineIsJumping || !timelineBuckets || timelineBuckets.length === 0) return;
      const container = document.getElementById('cardsContainer');
      if (!container) return;
      const cards = container.querySelectorAll('.card');
      if (!cards.length) return;

      let activeCard = cards[0];
      const probeY = 140;
      for (let i = 0; i < cards.length; i++) {
        const rect = cards[i].getBoundingClientRect();
        if (rect.bottom >= probeY) {
          activeCard = cards[i];
          break;
        }
      }

      const cardDate = activeCard.getAttribute('data-pass-date');
      let matchedBucket = timelineBuckets[0];
      if (cardDate) {
        for (let i = 0; i < timelineBuckets.length; i++) {
          if (timelineBuckets[i].date === cardDate) {
            matchedBucket = timelineBuckets[i];
            break;
          }
        }
      }
      const denom = Math.max(1, timelineTotalMatched - 1);
      const ratio = matchedBucket.offset / denom;
      const pillText = `${matchedBucket.label} (${matchedBucket.count}件)`;
      timelineUpdateThumbPosition(ratio, pillText, showPillBriefly);

      if (showPillBriefly) {
        if (timelineScrollHideTimer) clearTimeout(timelineScrollHideTimer);
        timelineScrollHideTimer = setTimeout(() => {
          if (!timelineIsDragging) {
            const pill = document.getElementById('timelineFloatingPill');
            if (pill) pill.classList.remove('visible');
          }
        }, 1200);
      }
    }

    function timelineInitScrubber() {
      const scrubber = document.getElementById('timelineScrubber');
      if (!scrubber) return;

      let pendingBucket = null;
      const getRatioFromClientY = (clientY) => {
        const rect = scrubber.getBoundingClientRect();
        const h = Math.max(1, rect.height);
        return Math.max(0, Math.min(1, (clientY - rect.top) / h));
      };

      const updateDragPreview = (clientY) => {
        const ratio = getRatioFromClientY(clientY);
        const bucket = timelineRatioToBucket(ratio);
        pendingBucket = bucket;
        if (bucket) {
          timelineUpdateThumbPosition(ratio, `${bucket.label} (${bucket.count}件)`, true);
        }
      };

      scrubber.addEventListener('pointerdown', (e) => {
        if (!timelineBuckets || timelineBuckets.length === 0) return;
        e.preventDefault();
        timelineIsDragging = true;
        scrubber.classList.add('is-dragging');
        if (scrubber.setPointerCapture) {
          try { scrubber.setPointerCapture(e.pointerId); } catch (_) {}
        }
        updateDragPreview(e.clientY);
      });

      scrubber.addEventListener('pointermove', (e) => {
        if (timelineIsDragging) {
          updateDragPreview(e.clientY);
        } else if (timelineBuckets && timelineBuckets.length > 0) {
          const ratio = getRatioFromClientY(e.clientY);
          const bucket = timelineRatioToBucket(ratio);
          if (bucket) {
            timelineUpdateThumbPosition(ratio, `${bucket.label} (${bucket.count}件)`, true);
          }
        }
      });

      const finishDrag = (e) => {
        if (!timelineIsDragging) return;
        timelineIsDragging = false;
        scrubber.classList.remove('is-dragging');
        if (pendingBucket) {
          timelineJumpToBucket(pendingBucket);
        }
        pendingBucket = null;
        setTimeout(() => {
          if (!timelineIsDragging) {
            const pill = document.getElementById('timelineFloatingPill');
            if (pill) pill.classList.remove('visible');
          }
        }, 900);
      };

      scrubber.addEventListener('pointerup', finishDrag);
      scrubber.addEventListener('pointercancel', finishDrag);
      scrubber.addEventListener('pointerleave', () => {
        if (!timelineIsDragging) {
          const pill = document.getElementById('timelineFloatingPill');
          if (pill) pill.classList.remove('visible');
        }
      });

      window.addEventListener('scroll', () => {
        if (!scrubber.classList.contains('active') || timelineIsDragging) return;
        if (timelineScrollRafPending) return;
        timelineScrollRafPending = true;
        requestAnimationFrame(() => {
          timelineScrollRafPending = false;
          timelineSyncToScroll(true);
        });
      }, { passive: true });
    }

    function openGrafanaPass(fromMs, toMs) {
      const host = window.location.hostname || 'localhost';
      const grafanaPort = '30080';
      const url = `http://${host}:${grafanaPort}/d/satellite-radio-tracker?from=${fromMs}&to=${toMs}`;
      window.open(url, '_blank');
    }

    function closeAllGeekTooltips() {
      document.querySelectorAll('.geek-tooltip.is-open').forEach(t => t.classList.remove('is-open'));
    }

    function toggleGeekTooltip(e, el) {
      e.stopPropagation();
      const tip = el.querySelector('.geek-tooltip');
      if (!tip) return;
      const wasOpen = tip.classList.contains('is-open');
      closeAllGeekTooltips();
      if (!wasOpen) tip.classList.add('is-open');
    }

    document.addEventListener('click', closeAllGeekTooltips);
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') closeAllGeekTooltips();
    });

    // --- Galactic Monitor & 21cm Hydrogen Line Spectroscopy ---
    let galacticData = null;
    let galacticPollTimer = null;
    let galacticHoverV = null;
    let galacticAnimRunning = false;
    let galacticAnimFrameId = null;
    let galacticAnimTime = 0;
    let galacticAnimSpeedMultiplier = 0.25;
    let galacticSpectrumRangeMode = 'full';

    function galacticSetSpeed(speed) {
      galacticAnimSpeedMultiplier = speed;
      const slowBtn = document.getElementById('galacticSpeedSlowBtn');
      const normalBtn = document.getElementById('galacticSpeedNormalBtn');
      if (slowBtn && normalBtn) {
        if (speed < 0.5) {
          slowBtn.style.background = 'var(--accent)';
          slowBtn.style.color = 'var(--bg-inset)';
          slowBtn.style.fontWeight = 'bold';
          normalBtn.style.background = 'var(--bg-inset)';
          normalBtn.style.color = 'var(--text-secondary)';
          normalBtn.style.fontWeight = 'normal';
        } else {
          normalBtn.style.background = 'var(--accent)';
          normalBtn.style.color = 'var(--bg-inset)';
          normalBtn.style.fontWeight = 'bold';
          slowBtn.style.background = 'var(--bg-inset)';
          slowBtn.style.color = 'var(--text-secondary)';
          slowBtn.style.fontWeight = 'normal';
        }
      }
    }

    function galacticSetSpectrumRange(mode) {
      galacticSpectrumRangeMode = mode;
      ['galacticRangeFullBtn', 'galacticRangeArmBtn', 'galacticRangeZoomBtn'].forEach(id => {
        const btn = document.getElementById(id);
        if (!btn) return;
        btn.style.background = 'var(--bg-inset)';
        btn.style.color = 'var(--text-secondary)';
        btn.style.fontWeight = 'normal';
      });
      const activeMap = {
        full: 'galacticRangeFullBtn',
        arm: 'galacticRangeArmBtn',
        zoom: 'galacticRangeZoomBtn'
      };
      const activeBtn = document.getElementById(activeMap[mode]);
      if (activeBtn) {
        activeBtn.style.background = 'var(--accent)';
        activeBtn.style.color = 'var(--bg-inset)';
        activeBtn.style.fontWeight = 'bold';
      }
      if (galacticData && galacticData.latest_spectrum) {
        galacticRenderSpectrum(galacticData.latest_spectrum);
      }
    }

    function galacticGetSpectrumRange() {
      const vRanges = {
        full: { min: -150.0, max: 150.0, step: 50 },
        arm:  { min: -100.0, max: 50.0,  step: 25 },
        zoom: { min: -70.0,  max: 30.0,  step: 10 }
      };
      return vRanges[galacticSpectrumRangeMode] || vRanges.full;
    }

    function openGalacticModal() {
      switchWorkspace('galactic');
    }

    function closeGalacticModal(e) {
      switchWorkspace('console');
    }

    function galacticStartAnimation() {
      if (galacticAnimFrameId) {
        cancelAnimationFrame(galacticAnimFrameId);
        galacticAnimFrameId = null;
      }
      galacticAnimRunning = true;
      const btn = document.getElementById('galacticAnimToggleBtn');
      if (btn) btn.textContent = '一時停止';
      function step(now) {
        if (!galacticAnimRunning) return;
        galacticAnimTime = now;
        const pt = (galacticData && galacticData.current_pointing) ? galacticData.current_pointing : null;
        galacticRenderTopDownMap(pt, now);
        galacticAnimFrameId = requestAnimationFrame(step);
      }
      galacticAnimFrameId = requestAnimationFrame(step);
    }

    function galacticStopAnimation() {
      galacticAnimRunning = false;
      if (galacticAnimFrameId) {
        cancelAnimationFrame(galacticAnimFrameId);
        galacticAnimFrameId = null;
      }
      const btn = document.getElementById('galacticAnimToggleBtn');
      if (btn) btn.textContent = '再生';
    }

    function galacticToggleAnimation() {
      if (galacticAnimRunning) {
        galacticStopAnimation();
      } else {
        galacticStartAnimation();
      }
    }

    async function galacticFetchObservations() {
      const errBanner = document.getElementById('galacticErrorBanner');
      const errMsg = document.getElementById('galacticErrorMessage');
      try {
        const res = await fetch('/api/galactic-observations');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        galacticData = data;
        if (errBanner) errBanner.style.display = 'none';
        galacticUpdateUI(data);
      } catch (err) {
        console.error('Error fetching galactic observations:', err);
        if (errBanner) {
          errBanner.style.display = 'flex';
          if (errMsg) errMsg.textContent = '観測データの取得に失敗しました: ' + (err.message || '通信エラー');
        }
      }
    }

    function galacticUpdateUI(data) {
      if (!data) return;
      const pt = data.current_pointing;
      if (pt) {
        const elL = document.getElementById('galacticL');
        if (elL) elL.textContent = pt.gal_l_deg.toFixed(1);
        const elB = document.getElementById('galacticB');
        if (elB) elB.textContent = pt.gal_b_deg.toFixed(1);
        const elRa = document.getElementById('galacticRa');
        if (elRa) elRa.textContent = pt.ra_deg.toFixed(1);
        const elDec = document.getElementById('galacticDec');
        if (elDec) elDec.textContent = pt.dec_deg.toFixed(1);
        const elLst = document.getElementById('galacticLst');
        if (elLst) elLst.textContent = pt.lst_deg.toFixed(1);
        const elLsr = document.getElementById('galacticLsr');
        if (elLsr) elLsr.textContent = (pt.lsr_correction_km_s > 0 ? '+' : '') + pt.lsr_correction_km_s.toFixed(2);

        const badge = document.getElementById('galacticRegionBadge');
        if (badge) {
          badge.textContent = pt.region_label || '不明';
          if (pt.sky_type === 'WARM_GALACTIC_PLANE') {
            badge.style.background = 'rgba(224, 122, 56, 0.16)';
            badge.style.borderColor = 'var(--accent)';
            badge.style.color = 'var(--accent)';
          } else {
            badge.style.background = 'var(--bg-surface)';
            badge.style.borderColor = 'var(--border-strong)';
            badge.style.color = 'var(--text-secondary)';
          }
        }
      }

      const countEl = document.getElementById('galacticScanCount');
      if (countEl) countEl.textContent = data.scan_count || 0;

      galacticUpdateInsights(data);
      if (!galacticAnimRunning) {
        galacticRenderTopDownMap(data.current_pointing, galacticAnimTime);
      }
      galacticRenderSpectrum(data.latest_spectrum);
      galacticRenderDrift(data.drift_curve_24h, data.scans);
      galacticRenderScansTable(data.scans);
    }

    function galacticUpdateInsights(data) {
      if (!data) return;
      const pt = data.current_pointing;
      if (!pt) return;

      const armBadge = document.getElementById('galacticTargetArmBadge');
      const narrativeEl = document.getElementById('galacticInsightNarrative');
      const countEl = document.getElementById('galacticCountdownBadge');
      const dmMV = document.getElementById('galacticDmMeasuredV');
      const dmKV = document.getElementById('galacticDmKeplerV');
      const dmRatio = document.getElementById('galacticDmRatio');
      const dmNote = document.getElementById('galacticDmNote');
      const beamHeading = document.getElementById('galacticBeamHeading');

      if (beamHeading) {
        beamHeading.textContent = 'ビーム照射角: l = ' + pt.gal_l_deg.toFixed(1) + '°';
      }

      const l = pt.gal_l_deg;
      const b = pt.gal_b_deg;
      const absB = Math.abs(b);
      const isPlane = pt.sky_type === 'WARM_GALACTIC_PLANE';

      let armName = '局所腕 (Local Spur)';
      let targetDesc = '';
      if (isPlane) {
        if (l >= 90 && l <= 145) {
          armName = 'ペルセウス腕 (Perseus Arm)';
          targetDesc = 'アンテナ視線は現在、太陽系（局所腕）の約 6,200 光年外側を公転する『ペルセウス腕』の濃密な中性水素ガス雲を貫通しています。銀河中心を中心とした差動回転により、外側の渦状腕が視線方向に遠ざかる（青方偏移 v ≈ -45 km/s）現象をスペクトルとして分離観測しています。';
        } else if (l > 145 && l <= 190) {
          armName = 'ペルセウス腕・外縁部';
          targetDesc = 'アンテナ視線は現在、反銀河中心（Anti-center）方向を指向し、ペルセウス腕からアウター腕にかけての水素ガス雲を捉えています。視線速度の広がりから、銀河外縁部までの回転速度を評価できます。';
        } else {
          armName = 'はくちょう腕・局所腕領域';
          targetDesc = 'アンテナ視線は現在、天の川銀河の内側スパイラルアーム方向を指向しています。局所腕の水素雲に加え、はくちょう座方向の活発な電波連続波が重なっています。';
        }
      } else {
        armName = '銀河ハロー (Cold Sky)';
        targetDesc = 'アンテナ視線は現在、天の川の円盤面（|b| ≤ 15°）を外れ、水素ガスが極めて希薄な深宇宙（銀河ハロー）を通過中です。連続波パワーが極小となり、周波数スイッチングにおける完全なベースライン基準（冷たい空）として機能します。';
      }

      if (armBadge) {
        armBadge.textContent = armName;
        armBadge.style.color = isPlane ? 'var(--accent)' : 'var(--text-secondary)';
        armBadge.style.borderColor = isPlane ? 'var(--accent)' : 'var(--border-strong)';
        armBadge.style.background = isPlane ? 'rgba(224, 122, 56, 0.14)' : 'var(--bg-surface)';
      }
      if (narrativeEl) {
        narrativeEl.textContent = targetDesc;
      }

      if (countEl && data.drift_curve_24h && data.drift_curve_24h.length > 0) {
        if (isPlane) {
          countEl.textContent = '銀河面 (|b|=' + absB.toFixed(1) + '° ≤ 15°) 通過中';
          countEl.style.color = 'var(--status-ok)';
          countEl.style.borderColor = 'rgba(78, 159, 118, 0.45)';
          countEl.style.background = 'rgba(78, 159, 118, 0.14)';
        } else {
          let nextStep = -1;
          for (let i = 0; i < data.drift_curve_24h.length; i++) {
            if (data.drift_curve_24h[i].abs_b_deg <= 15.0) {
              nextStep = i;
              break;
            }
          }
          if (nextStep >= 0) {
            const minutes = nextStep * 15;
            const hours = Math.floor(minutes / 60);
            const mins = minutes % 60;
            countEl.textContent = '銀河面進入まで: あと ' + (hours > 0 ? hours + '時間' : '') + mins + '分';
            countEl.style.color = 'var(--status-warn)';
            countEl.style.borderColor = 'rgba(212, 160, 57, 0.4)';
            countEl.style.background = 'rgba(212, 160, 57, 0.14)';
          } else {
            countEl.textContent = '24時間内 通過なし';
          }
        }
      }

      const V_measured = 220.0;
      const V_kepler = 196.3;
      const ratio = Math.pow(V_measured / V_kepler, 2);

      if (dmMV) dmMV.textContent = V_measured.toFixed(1) + ' km/s';
      if (dmKV) dmKV.textContent = V_kepler.toFixed(1) + ' km/s';
      if (dmRatio) dmRatio.textContent = ratio.toFixed(2) + ' 倍';
      if (dmNote) {
        dmNote.textContent = '中心から約 33,600 光年 (10.3 kpc) 離れたペルセウス腕のガスがケプラー予測 (196.3 km/s) に対し秒速 220km を維持（局所超過比 ' + ratio.toFixed(2) + ' 倍）。最外縁部 (約 20 kpc, 予測 141.2 km/s) では 2.43 倍以上の暗黒物質ハローが存在する証拠です。';
      }

      const discArmsEl = document.getElementById('galacticDiscoveredArms');
      const maxDistEl = document.getElementById('galacticMaxDist');
      const rotVEl = document.getElementById('galacticRotV');
      if (discArmsEl) {
        if (!isPlane) {
          discArmsEl.textContent = '0層 (銀河ハロー透過中)';
        } else if (l >= 90 && l <= 145) {
          discArmsEl.textContent = '2層 (局所腕+ペルセウス腕)';
        } else if (l > 145 && l <= 190) {
          discArmsEl.textContent = '2層 (局所腕+反中心外縁腕)';
        } else {
          discArmsEl.textContent = '1〜2層 (局所腕・はくちょう腕)';
        }
      }
      if (maxDistEl) {
        if (!isPlane) {
          maxDistEl.textContent = '--';
        } else if (l >= 90 && l <= 145) {
          maxDistEl.textContent = '約 6,200 光年';
        } else if (l > 145 && l <= 190) {
          maxDistEl.textContent = '約 13,500 光年';
        } else {
          maxDistEl.textContent = '約 3,000〜5,000 光年';
        }
      }
      if (rotVEl) {
        rotVEl.textContent = '秒速 ' + V_measured.toFixed(0) + ' km';
      }
    }

    function galacticSetupCanvasDpi(canvas, defaultW, defaultH) {
      const dpr = window.devicePixelRatio || 1;
      const expectedW = Math.round(defaultW * dpr);
      const expectedH = Math.round(defaultH * dpr);
      if (canvas.width !== expectedW || canvas.height !== expectedH) {
        canvas.width = expectedW;
        canvas.height = expectedH;
      }
      const ctx = canvas.getContext('2d');
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.scale(dpr, dpr);
      return { ctx, w: defaultW, h: defaultH, dpr };
    }

    function galacticRenderTopDownMap(pt, animTime) {
      const canvas = document.getElementById('galacticTopDownCanvas');
      if (!canvas) return;
      const { ctx, w, h } = galacticSetupCanvasDpi(canvas, 600, 600);
      ctx.clearRect(0, 0, w, h);

      const cx = w / 2;
      const cy = h / 2;
      const scale = (w / 2 - 25) / 16.0;

      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, w, h);

      // Rotation angle: 1 galactic revolution adjusted by galacticAnimSpeedMultiplier (default 0.25x for ~3 min/rev)
      const rotAngle = animTime ? (animTime * 0.00014 * galacticAnimSpeedMultiplier) : 0;

      // 1. Concentric Distance Grid & Cosmic Scales
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.08)';
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 4]);
      const distanceRings = [
        { r: 5, label: '5 kpc (1.6万光年)' },
        { r: 10, label: '10 kpc (3.3万光年)' },
        { r: 15, label: '15 kpc (4.9万光年)' }
      ];
      distanceRings.forEach(item => {
        ctx.beginPath();
        ctx.arc(cx, cy, item.r * scale, 0, Math.PI * 2);
        ctx.stroke();
        ctx.fillStyle = 'rgba(158, 155, 147, 0.65)';
        ctx.font = '9px monospace';
        ctx.textAlign = 'right';
        ctx.fillText(item.label, cx + item.r * scale - 6, cy - 4);
      });
      ctx.setLineDash([]);

      // 2. Galactic Center Core (Sgr A* Supermassive Black Hole & Bulge)
      const coreGrad = ctx.createRadialGradient(cx, cy, 0, cx, cy, 3.6 * scale);
      coreGrad.addColorStop(0, 'rgba(212, 160, 57, 0.85)');
      coreGrad.addColorStop(0.28, 'rgba(212, 160, 57, 0.25)');
      coreGrad.addColorStop(1, 'rgba(212, 160, 57, 0)');
      ctx.fillStyle = coreGrad;
      ctx.beginPath();
      ctx.arc(cx, cy, 3.6 * scale, 0, Math.PI * 2);
      ctx.fill();

      // 3. Rotating Spiral Arms
      const arms = [
        { name: 'Perseus', color: '#E07A38', a: 3.2, b: 0.21, thStart: 0.5, thEnd: 5.2 },
        { name: 'Scutum-Centaurus', color: '#D4A039', a: 2.4, b: 0.22, thStart: 2.1, thEnd: 6.8 },
        { name: 'Sagittarius', color: '#4E9F76', a: 2.8, b: 0.20, thStart: 3.6, thEnd: 7.9 },
        { name: 'Outer', color: '#6CA8C4', a: 4.0, b: 0.19, thStart: -1.0, thEnd: 3.8 },
      ];

      arms.forEach(arm => {
        ctx.strokeStyle = arm.color;
        ctx.lineWidth = arm.name === 'Perseus' ? 2.6 : 1.8;
        ctx.beginPath();
        let first = true;
        for (let th = arm.thStart; th <= arm.thEnd; th += 0.04) {
          const r = arm.a * Math.exp(arm.b * th);
          if (r > 15.5) break;
          const x = cx + r * scale * Math.cos(th + rotAngle);
          const y = cy + r * scale * Math.sin(th + rotAngle);
          if (first) { ctx.moveTo(x, y); first = false; }
          else { ctx.lineTo(x, y); }
        }
        ctx.stroke();
      });

      // Local Spur (Orion Arm)
      ctx.strokeStyle = '#9E9B93';
      ctx.lineWidth = 2.0;
      ctx.beginPath();
      for (let th = 1.2; th <= 2.2; th += 0.04) {
        const r = 8.0 + 0.6 * Math.sin((th - 1.2) * Math.PI);
        const x = cx + r * scale * Math.cos(th + 0.1 + rotAngle);
        const y = cy + r * scale * Math.sin(th + 0.1 + rotAngle);
        if (th === 1.2) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();

      // 4. Sun's Galactic Orbit (Dashed Line)
      const sunR = 8.2;
      ctx.strokeStyle = 'rgba(78, 159, 118, 0.28)';
      ctx.lineWidth = 1.2;
      ctx.setLineDash([3, 5]);
      ctx.beginPath();
      ctx.arc(cx, cy, sunR * scale, 0, Math.PI * 2);
      ctx.stroke();
      ctx.setLineDash([]);

      // 5. Sun's Position & Velocity Vector
      const sunOrbitAngle = -Math.PI / 2 + rotAngle;
      const sunX = cx + sunR * scale * Math.cos(sunOrbitAngle);
      const sunY = cy + sunR * scale * Math.sin(sunOrbitAngle);

      // Velocity vector arrow (tangent to circle, V = 220 km/s)
      const velAngle = sunOrbitAngle + Math.PI / 2;
      const velLen = 22;
      const velEndX = sunX + velLen * Math.cos(velAngle);
      const velEndY = sunY + velLen * Math.sin(velAngle);
      ctx.strokeStyle = '#4E9F76';
      ctx.lineWidth = 1.8;
      ctx.beginPath();
      ctx.moveTo(sunX, sunY);
      ctx.lineTo(velEndX, velEndY);
      ctx.stroke();

      const headLen = 5;
      ctx.beginPath();
      ctx.moveTo(velEndX, velEndY);
      ctx.lineTo(velEndX - headLen * Math.cos(velAngle - Math.PI / 6), velEndY - headLen * Math.sin(velAngle - Math.PI / 6));
      ctx.moveTo(velEndX, velEndY);
      ctx.lineTo(velEndX - headLen * Math.cos(velAngle + Math.PI / 6), velEndY - headLen * Math.sin(velAngle + Math.PI / 6));
      ctx.stroke();

      ctx.fillStyle = '#4E9F76';
      ctx.font = '9px monospace';
      ctx.textAlign = 'left';
      ctx.fillText('V=220km/s', velEndX + 4, velEndY + 3);

      // 6. Human Radio Bubble (~100 light years) - Dramatic scale contrast
      ctx.strokeStyle = 'rgba(201, 83, 75, 0.85)';
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.arc(sunX, sunY, 4.5, 0, Math.PI * 2);
      ctx.stroke();
      ctx.fillStyle = 'rgba(201, 83, 75, 0.35)';
      ctx.beginPath();
      ctx.arc(sunX, sunY, 1.8, 0, Math.PI * 2);
      ctx.fill();

      // 7. Earth Drift Scan Antenna Beam Cone
      const galL = pt ? pt.gal_l_deg : 30.0;
      const galLRad = (galL * Math.PI) / 180.0;
      const toCenterAngle = sunOrbitAngle + Math.PI;
      const beamAngle = toCenterAngle - galLRad;
      const beamDx = Math.cos(beamAngle);
      const beamDy = Math.sin(beamAngle);
      const beamLen = 14.0 * scale;

      const halfSpread = (20.0 * Math.PI) / 180.0;
      const ang1 = beamAngle - halfSpread;
      const ang2 = beamAngle + halfSpread;

      const beamGrad = ctx.createRadialGradient(sunX, sunY, 0, sunX, sunY, beamLen);
      beamGrad.addColorStop(0, 'rgba(108, 168, 196, 0.38)');
      beamGrad.addColorStop(0.7, 'rgba(108, 168, 196, 0.12)');
      beamGrad.addColorStop(1, 'rgba(108, 168, 196, 0)');

      ctx.fillStyle = beamGrad;
      ctx.beginPath();
      ctx.moveTo(sunX, sunY);
      ctx.arc(sunX, sunY, beamLen, ang1, ang2);
      ctx.closePath();
      ctx.fill();

      ctx.strokeStyle = '#6CA8C4';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(sunX, sunY);
      ctx.lineTo(sunX + beamDx * beamLen, sunY + beamDy * beamLen);
      ctx.stroke();

      // 8. Central Sgr A* & Sun markers
      ctx.fillStyle = '#D4A039';
      ctx.beginPath();
      ctx.arc(cx, cy, 4, 0, Math.PI * 2);
      ctx.fill();
      ctx.font = '10px monospace';
      ctx.fillStyle = '#D4A039';
      ctx.textAlign = 'left';
      ctx.fillText('Sgr A*', cx + 6, cy + 4);

      ctx.fillStyle = '#4E9F76';
      ctx.beginPath();
      ctx.arc(sunX, sunY, 5, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#EAE8E1';
      ctx.lineWidth = 1.5;
      ctx.stroke();
      ctx.fillStyle = '#EAE8E1';
      ctx.fillText('太陽系 (Sun)', sunX + 8, sunY - 4);
    }

    function galacticHandleSpectrumHover(e) {
      const canvas = document.getElementById('galacticSpectrumCanvas');
      if (!canvas) return;
      const rect = canvas.getBoundingClientRect();
      const mouseX = e.clientX - rect.left;
      const ratio = mouseX / rect.width;
      const padLeftRatio = 60 / 900;
      const chartRatio = (900 - 90) / 900;
      const r = galacticGetSpectrumRange();
      const vMin = r.min;
      const vMax = r.max;
      const v = vMin + ((ratio - padLeftRatio) / chartRatio) * (vMax - vMin);
      if (v >= vMin && v <= vMax) {
        galacticHoverV = v;
        const infoEl = document.getElementById('galacticSpectrumHoverInfo');
        if (infoEl) {
          let armName = '銀河間ガス / ハロー';
          let distStr = '';
          let timeTravelStr = '';
          if (v >= -20 && v <= 20) {
            armName = '局所腕 (Local/Orion Arm)';
            distStr = '〜1,000 光年';
            timeTravelStr = '平安時代の光';
          } else if (v >= -65 && v <= -30) {
            armName = 'ペルセウス腕 (Perseus Arm)';
            distStr = '約 6,200 光年';
            timeTravelStr = '縄文・古代メソポタミアの光';
          } else if (v < -70) {
            armName = 'アウター腕 (Outer Arm)';
            distStr = '> 15,000 光年';
            timeTravelStr = '旧石器時代の光';
          }
          infoEl.textContent = 'v=' + (v > 0 ? '+' : '') + v.toFixed(1) + ' km/s [' + armName + (distStr ? ' 距離:' + distStr : '') + (timeTravelStr ? ' (' + timeTravelStr + ')' : '') + ']';
        }
        if (galacticData && galacticData.latest_spectrum) {
          galacticRenderSpectrum(galacticData.latest_spectrum);
        }
      }
    }

    function galacticClearSpectrumHover() {
      galacticHoverV = null;
      const infoEl = document.getElementById('galacticSpectrumHoverInfo');
      if (infoEl) {
        infoEl.textContent = '波形をなぞると渦状腕・距離を表示';
      }
      if (galacticData && galacticData.latest_spectrum) {
        galacticRenderSpectrum(galacticData.latest_spectrum);
      }
    }

    function galacticHandleSpectrumTouch(e) {
      if (e.touches && e.touches.length > 0) {
        galacticHandleSpectrumHover(e.touches[0]);
      }
    }

    function galacticRenderSpectrum(spec) {
      const canvas = document.getElementById('galacticSpectrumCanvas');
      if (!canvas) return;
      const { ctx, w, h } = galacticSetupCanvasDpi(canvas, 900, 420);
      ctx.clearRect(0, 0, w, h);

      const padLeft = 60;
      const padRight = 30;
      const padTop = 32;
      const padBottom = 54;
      const chartW = w - padLeft - padRight;
      const chartH = h - padTop - padBottom;

      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, w, h);

      const r = galacticGetSpectrumRange();
      const vMin = r.min;
      const vMax = r.max;
      const vStep = r.step;
      const tempMin = -1.0;
      const tempMax = 25.0;

      function xForV(v) {
        return padLeft + ((v - vMin) / (vMax - vMin)) * chartW;
      }
      function yForT(t) {
        return padTop + chartH - ((t - tempMin) / (tempMax - tempMin)) * chartH;
      }

      // 1. Shaded Spiral Arm Zones (Clipped inside chart)
      ctx.save();
      ctx.beginPath();
      ctx.rect(padLeft, padTop, chartW, chartH);
      ctx.clip();

      const lx1 = xForV(-20);
      const lx2 = xForV(20);
      ctx.fillStyle = 'rgba(212, 160, 57, 0.08)';
      ctx.fillRect(lx1, padTop, lx2 - lx1, chartH);

      const px1 = xForV(-65);
      const px2 = xForV(-30);
      ctx.fillStyle = 'rgba(224, 122, 56, 0.08)';
      ctx.fillRect(px1, padTop, px2 - px1, chartH);

      const ox1 = xForV(-115);
      const ox2 = xForV(-75);
      ctx.fillStyle = 'rgba(108, 168, 196, 0.06)';
      ctx.fillRect(ox1, padTop, ox2 - ox1, chartH);
      ctx.restore();

      // 2. Grid lines
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.08)';
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 4]);

      // Y-axis grid & labels
      ctx.font = '10px monospace';
      ctx.fillStyle = '#9E9B93';
      ctx.textAlign = 'right';
      for (let t = 0; t <= 20; t += 5) {
        const y = yForT(t);
        ctx.beginPath();
        ctx.moveTo(padLeft, y);
        ctx.lineTo(w - padRight, y);
        ctx.stroke();
        ctx.fillText(t + ' K', padLeft - 8, y + 3);
      }

      // X-axis grid & labels (Dynamic range)
      ctx.textAlign = 'center';
      ctx.fillStyle = '#9E9B93';
      for (let v = vMin; v <= vMax + 0.1; v += vStep) {
        const x = xForV(v);
        ctx.beginPath();
        ctx.moveTo(x, padTop);
        ctx.lineTo(x, padTop + chartH);
        ctx.stroke();
        ctx.fillText((v > 0 ? '+' : '') + Math.round(v) + ' km/s', x, padTop + chartH + 18);
      }
      ctx.setLineDash([]);

      const zeroY = yForT(0);
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.24)';
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(padLeft, zeroY);
      ctx.lineTo(w - padRight, zeroY);
      ctx.stroke();

      // Axis headers
      ctx.fillStyle = '#9E9B93';
      ctx.font = '10px monospace';
      ctx.textAlign = 'left';
      ctx.fillText('相対アンテナ温度 ΔT_A [K]', padLeft, padTop - 14);

      // Centered X-axis label with redshift/blueshift indicators
      ctx.fillStyle = '#EAE8E1';
      ctx.textAlign = 'center';
      ctx.fillText('← 地球接近 (青方偏移) ── LSR 視線速度 [km/s] ── 遠ざかる (赤方偏移) →', padLeft + chartW / 2, h - 8);

      // 3. Spiral Arm Guide Indicators (Clipped inside chart)
      ctx.save();
      ctx.beginPath();
      ctx.rect(padLeft, padTop, chartW, chartH);
      ctx.clip();

      const orionX = xForV(0);
      if (orionX >= padLeft && orionX <= padLeft + chartW) {
        ctx.strokeStyle = '#D4A039';
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(orionX, padTop);
        ctx.lineTo(orionX, padTop + chartH);
        ctx.stroke();
        ctx.fillStyle = '#D4A039';
        ctx.textAlign = 'center';
        ctx.font = '10px monospace';
        ctx.fillText('局所腕 (0 km/s)', orionX, padTop + 14);
      }

      const perseusX = xForV(-45);
      if (perseusX >= padLeft && perseusX <= padLeft + chartW) {
        ctx.strokeStyle = '#E07A38';
        ctx.beginPath();
        ctx.moveTo(perseusX, padTop);
        ctx.lineTo(perseusX, padTop + chartH);
        ctx.stroke();
        ctx.fillStyle = '#E07A38';
        ctx.textAlign = 'center';
        ctx.fillText('ペルセウス腕 (-45 km/s)', perseusX, padTop + 28);
        ctx.setLineDash([]);
      }

      // 4. Spectrum curve & peaks (Clipped inside chart)
      if (spec && spec.v_lsr_km_s && spec.relative_temp_k && spec.v_lsr_km_s.length > 0) {
        const vs = spec.v_lsr_km_s;
        const ts = spec.relative_temp_k;
        ctx.strokeStyle = '#E07A38';
        ctx.lineWidth = 2;
        ctx.beginPath();
        for (let i = 0; i < vs.length; i++) {
          const x = xForV(vs[i]);
          const y = yForT(ts[i]);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.stroke();

        ctx.lineTo(xForV(vs[vs.length - 1]), zeroY);
        ctx.lineTo(xForV(vs[0]), zeroY);
        ctx.closePath();
        const grad = ctx.createLinearGradient(0, padTop, 0, zeroY);
        grad.addColorStop(0, 'rgba(224, 122, 56, 0.28)');
        grad.addColorStop(1, 'rgba(224, 122, 56, 0.0)');
        ctx.fillStyle = grad;
        ctx.fill();

        // Pin markers on peaks
        let localMaxT = -999, localPeakV = 0;
        let perseusMaxT = -999, perseusPeakV = -45;
        for (let i = 0; i < vs.length; i++) {
          const v = vs[i];
          const t = ts[i];
          if (v >= -20 && v <= 20 && t > localMaxT) {
            localMaxT = t;
            localPeakV = v;
          }
          if (v >= -65 && v <= -30 && t > perseusMaxT) {
            perseusMaxT = t;
            perseusPeakV = v;
          }
        }
        if (localMaxT > 2.0) {
          const lx = xForV(localPeakV);
          const ly = yForT(localMaxT);
          ctx.fillStyle = '#D4A039';
          ctx.beginPath();
          ctx.arc(lx, ly, 3.5, 0, Math.PI * 2);
          ctx.fill();
        }
        if (perseusMaxT > 2.0) {
          const px = xForV(perseusPeakV);
          const py = yForT(perseusMaxT);
          ctx.fillStyle = '#E07A38';
          ctx.beginPath();
          ctx.arc(px, py, 3.5, 0, Math.PI * 2);
          ctx.fill();
        }

        // Interactive Hover Marker
        if (galacticHoverV !== null) {
          const hX = xForV(galacticHoverV);
          ctx.strokeStyle = '#C9534B';
          ctx.lineWidth = 1.5;
          ctx.setLineDash([2, 2]);
          ctx.beginPath();
          ctx.moveTo(hX, padTop);
          ctx.lineTo(hX, padTop + chartH);
          ctx.stroke();
          ctx.setLineDash([]);
        }
      } else {
        ctx.fillStyle = '#9E9B93';
        ctx.font = '12px sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText('観測スペクトル待機中 (SDR アイドル時に周波数スイッチング自動積算)', w / 2, h / 2);
      }
      ctx.restore();
    }

    function galacticRenderDrift(curve, scans) {
      const canvas = document.getElementById('galacticDriftCanvas');
      if (!canvas) return;
      const { ctx, w, h } = galacticSetupCanvasDpi(canvas, 900, 260);
      ctx.clearRect(0, 0, w, h);

      const padLeft = 60;
      const padRight = 30;
      const padTop = 25;
      const padBottom = 35;
      const chartW = w - padLeft - padRight;
      const chartH = h - padTop - padBottom;

      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, w, h);

      if (!curve || curve.length === 0) {
        ctx.fillStyle = '#9E9B93';
        ctx.font = '12px sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText('24時間ドリフト予測カーブ計算中', w / 2, h / 2);
        return;
      }

      const maxSteps = curve.length - 1;
      function xForStep(s) {
        return padLeft + (s / maxSteps) * chartW;
      }
      function yForB(b) {
        return padTop + (b / 90.0) * chartH;
      }

      const planeY = yForB(15.0);
      ctx.fillStyle = 'rgba(224, 122, 56, 0.12)';
      ctx.fillRect(padLeft, padTop, chartW, planeY - padTop);

      ctx.strokeStyle = 'rgba(224, 122, 56, 0.35)';
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(padLeft, planeY);
      ctx.lineTo(w - padRight, planeY);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.font = '10px monospace';
      ctx.fillStyle = '#E07A38';
      ctx.textAlign = 'left';
      ctx.fillText('天の川銀河面 (|b| ≤ 15°)', padLeft + 6, padTop + 14);

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.08)';
      ctx.setLineDash([2, 4]);
      ctx.fillStyle = '#6B6963';
      ctx.textAlign = 'right';
      for (let b = 0; b <= 90; b += 30) {
        const y = yForB(b);
        ctx.beginPath();
        ctx.moveTo(padLeft, y);
        ctx.lineTo(w - padRight, y);
        ctx.stroke();
        ctx.fillText('|b|=' + b + '°', padLeft - 8, y + 3);
      }

      // 軸方向インジケータ（Y軸反転の直感補助）
      ctx.font = '9px sans-serif';
      ctx.fillStyle = '#E07A38';
      ctx.textAlign = 'right';
      ctx.fillText('銀河面中心 ↑', padLeft - 8, padTop - 6);
      ctx.fillStyle = '#9E9B93';
      ctx.fillText('深宇宙ハロー ↓', padLeft - 8, padTop + chartH + 12);

      ctx.textAlign = 'center';
      for (let hr = 0; hr <= 24; hr += 4) {
        const s = (hr / 24) * maxSteps;
        const x = xForStep(s);
        ctx.beginPath();
        ctx.moveTo(x, padTop);
        ctx.lineTo(x, padTop + chartH);
        ctx.stroke();
        ctx.fillText('+' + hr + 'h', x, h - 12);
      }
      ctx.setLineDash([]);

      ctx.strokeStyle = '#E07A38';
      ctx.lineWidth = 2;
      ctx.beginPath();
      for (let i = 0; i < curve.length; i++) {
        const x = xForStep(i);
        const y = yForB(curve[i].abs_b_deg);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();

      const nowX = xForStep(0);
      ctx.strokeStyle = '#4E9F76';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(nowX, padTop);
      ctx.lineTo(nowX, padTop + chartH);
      ctx.stroke();
      ctx.fillStyle = '#4E9F76';
      ctx.textAlign = 'left';
      ctx.fillText('現在', nowX + 4, padTop + chartH - 6);

      if (scans && scans.length > 0) {
        scans.forEach(s => {
          if (!s.pointing || s.pointing.gal_b_deg === undefined) return;
          const absB = Math.abs(s.pointing.gal_b_deg);
          const scanTime = new Date(s.timestamp_utc).getTime();
          const startTime = new Date(curve[0].timestamp_iso).getTime();
          const elapsedSec = (scanTime - startTime) / 1000;
          if (elapsedSec >= 0 && elapsedSec <= 86400) {
            const step = (elapsedSec / 86400) * maxSteps;
            const px = xForStep(step);
            const py = yForB(absB);
            ctx.fillStyle = '#C9534B';
            ctx.beginPath();
            ctx.arc(px, py, 4, 0, Math.PI * 2);
            ctx.fill();
          }
        });
      }
    }

    function galacticRenderScansTable(scans) {
      const tbody = document.getElementById('galacticScansTableBody');
      if (!tbody) return;
      if (!scans || scans.length === 0) {
        tbody.innerHTML = '<tr><td colspan="7" style="padding:16px; text-align:center; color:var(--text-muted);">Garage S3 に観測スキャンデータはまだありません (SDR アイドル時に自動蓄積されます)</td></tr>';
        return;
      }
      let html = '';
      scans.slice(0, 10).forEach(s => {
        const timeStr = s.timestamp_utc ? s.timestamp_utc.replace('T', ' ').replace('Z', '') : '--';
        const pt = s.pointing || {};
        const l = pt.gal_l_deg !== undefined ? pt.gal_l_deg.toFixed(1) + '°' : '--';
        const b = pt.gal_b_deg !== undefined ? pt.gal_b_deg.toFixed(1) + '°' : '--';
        const region = pt.region_label || '--';
        const rf = s.rf_metrics || {};
        const pwr = rf.continuum_power_db !== undefined ? rf.continuum_power_db.toFixed(1) + ' dB' : '--';
        const snr = rf.peak_line_snr_db !== undefined ? rf.peak_line_snr_db.toFixed(1) + ' dB' : '--';
        const dur = s.integration_sec ? s.integration_sec.toFixed(0) + 's' : '--';
        const status = s.preempted ? '<span style="color:var(--status-warn);">衛星プリエンプション</span>' : '<span style="color:var(--status-ok);">正常完了</span>';
        html += '<tr style="border-bottom:1px solid var(--border-hairline);">' +
          '<td style="padding:8px;">' + timeStr + '</td>' +
          '<td style="padding:8px;">l=' + l + ', b=' + b + '</td>' +
          '<td style="padding:8px;">' + region + '</td>' +
          '<td style="padding:8px;">' + pwr + '</td>' +
          '<td style="padding:8px;">' + snr + '</td>' +
          '<td style="padding:8px;">' + dur + '</td>' +
          '<td style="padding:8px;">' + status + '</td>' +
        '</tr>';
      });
      tbody.innerHTML = html;
    }

    function galacticToggleGuide(id) {
      const el = document.getElementById(id);
      if (!el) return;
      const isHidden = el.style.display === 'none';
      el.style.display = isHidden ? 'block' : 'none';
      const icon = document.getElementById(id + '-icon');
      if (icon) {
        icon.textContent = isHidden ? '▲' : '▼';
      }
    }

    window.addEventListener('DOMContentLoaded', () => {
      filterRestoreFromUrl();
      loadPasses(1, true);
      statsLoadSummary();
      setupInfiniteScroll();
      timelineInitScrubber();
    });

    let analyticsReportCache = null;

    function analyticsEscapeHtml(str) {
      return String(str == null ? '' : str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    async function analyticsLoadReport(forceReload) {
      const statusBar = document.getElementById('analyticsStatusBar');
      if (analyticsReportCache && !forceReload) {
        analyticsRenderAll(analyticsReportCache);
        return;
      }
      if (statusBar) {
        statusBar.innerHTML = '<span>状態: 診断レポートを取得中...</span><span class="mono-num">S3: analytics/latest_report.json</span>';
      }
      try {
        const resp = await fetch('/api/analytics/report', { cache: 'no-store' });
        const data = await resp.json();
        analyticsReportCache = data;
        analyticsRenderAll(data);
      } catch (err) {
        if (statusBar) {
          statusBar.innerHTML = `<span style="color:var(--status-err);">状態: 取得エラー (${analyticsEscapeHtml(err.message)})</span>`;
        }
      }
    }

    function analyticsRenderAll(data) {
      const statusBar = document.getElementById('analyticsStatusBar');
      if (!data || !data.available) {
        const msg = (data && data.error) ? data.error : 'analytics/latest_report.json が未生成です';
        if (statusBar) {
          statusBar.innerHTML = `<span style="color:var(--accent);">状態: レポート未配信 (${analyticsEscapeHtml(msg)})</span><span class="mono-num">run generate_review_context.py --publish-s3</span>`;
        }
        const sigBox = document.getElementById('analyticsSignalsContainer');
        if (sigBox) {
          sigBox.innerHTML = '<div style="color:var(--text-muted); font-size:0.8rem;">定期レビューまたは CLI から <code>--publish-s3</code> でレポートを配信するとここにグラフが表示されます。</div>';
        }
        return;
      }

      if (statusBar) {
        const gen = data.generated_at_utc ? data.generated_at_utc.replace('T', ' ').slice(0, 19) + ' UTC' : '-';
        statusBar.innerHTML = `<span>状態: 取得済み // 対象期間: <strong>${analyticsEscapeHtml(data.window_label || '7d')}</strong> (${analyticsEscapeHtml(data.window_days || 7)}日)</span><span class="mono-num">生成時刻: ${analyticsEscapeHtml(gen)}</span>`;
      }

      analyticsRenderSignals(data.tuning_signals || []);
      analyticsDrawQorChart(data.satellite_qor || []);
      analyticsDrawCauseChart(data.diagnosis_causes || []);
      analyticsDrawGalacticChart(data.galactic_daily_trend || []);
      analyticsDrawRevisionChart(data.revision_impact || []);
      analyticsRenderInpaintTable(data.inpaint_quality || []);
      analyticsRenderAnomaliesTable(data.tunable_anomalies || []);
      analyticsRenderLineage(data.dbt_lineage || null);
    }

    function analyticsRenderSignals(signals) {
      const el = document.getElementById('analyticsSignalsContainer');
      if (!el) return;
      if (!signals.length) {
        el.innerHTML = '<div style="color:var(--status-ok); font-size:0.82rem;">発火した優先改善シグナルはありません。</div>';
        return;
      }
      el.innerHTML = signals.map(s => {
        const badgeCls = s.severity === 'high' ? 'analytics-badge-high' : 'analytics-badge-medium';
        return `<div class="analytics-signal-row">
          <span class="${badgeCls}">${analyticsEscapeHtml(String(s.severity || '').toUpperCase())}</span>
          <div>
            <div style="font-family:var(--font-mono); font-weight:600; color:var(--text-primary);">${analyticsEscapeHtml(s.signal_id)} // ${analyticsEscapeHtml(s.target_entity)}</div>
            <div style="color:var(--text-secondary); margin-top:2px;">${analyticsEscapeHtml(s.evidence_summary)}</div>
            <div style="color:var(--text-muted); font-size:0.74rem; margin-top:2px;">推奨アクション: ${analyticsEscapeHtml(s.recommended_action)}</div>
          </div>
        </div>`;
      }).join('');
    }

    function analyticsSetupCanvas(canvasId) {
      const canvas = document.getElementById(canvasId);
      if (!canvas) return null;
      const ctx = canvas.getContext('2d');
      const w = canvas.width;
      const h = canvas.height;
      ctx.clearRect(0, 0, w, h);
      ctx.fillStyle = '#0e0e0d';
      ctx.fillRect(0, 0, w, h);
      return { ctx, w, h };
    }

    function analyticsDrawEmpty(ctx, w, h, msg) {
      ctx.fillStyle = '#8b8a84';
      ctx.font = '12px monospace';
      ctx.textAlign = 'center';
      ctx.fillText(msg, w / 2, h / 2);
    }

    function analyticsDrawQorChart(rows) {
      const setup = analyticsSetupCanvas('analyticsQorCanvas');
      if (!setup) return;
      const { ctx, w, h } = setup;
      if (!rows.length) { analyticsDrawEmpty(ctx, w, h, 'QoR データなし'); return; }

      const padL = 44, padR = 16, padT = 22, padB = 42;
      const cw = w - padL - padR;
      const ch = h - padT - padB;

      ctx.strokeStyle = '#2a2a27';
      ctx.lineWidth = 1;
      [0, 25, 50, 75, 100].forEach(v => {
        const y = padT + ch - (v / 100) * ch;
        ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
        ctx.fillStyle = '#8b8a84';
        ctx.font = '10px monospace';
        ctx.textAlign = 'right';
        ctx.fillText(v + '%', padL - 6, y + 3);
      });

      const slot = cw / rows.length;
      const barW = Math.min(48, slot * 0.55);
      rows.forEach((r, idx) => {
        const qor = Number(r.effective_qor_pct || 0);
        const cx = padL + slot * idx + slot / 2;
        const bh = Math.max(2, (qor / 100) * ch);
        const y = padT + ch - bh;
        ctx.fillStyle = qor >= 20 ? '#5fb878' : (qor > 0 ? '#d4a039' : '#d9534f');
        ctx.fillRect(cx - barW / 2, y, barW, bh);

        ctx.fillStyle = '#e5e5e0';
        ctx.font = '10px monospace';
        ctx.textAlign = 'center';
        ctx.fillText(qor.toFixed(1) + '%', cx, y - 5);

        ctx.fillStyle = '#a8a7a0';
        ctx.fillText(String(r.canonical_sat_id || '').slice(0, 12), cx, h - 22);
        const snrText = r.mean_snr_db != null ? `SNR ${r.mean_snr_db}dB` : `n=${r.total_passes}`;
        ctx.fillStyle = '#73726c';
        ctx.fillText(snrText, cx, h - 8);
      });
    }

    function analyticsDrawCauseChart(rows) {
      const setup = analyticsSetupCanvas('analyticsCauseCanvas');
      if (!setup) return;
      const { ctx, w, h } = setup;
      if (!rows.length) { analyticsDrawEmpty(ctx, w, h, '診断データなし'); return; }

      const maxVal = Math.max(1, ...rows.map(r => Number(r.pass_count || 0)));
      const padL = 160, padR = 46, padT = 18, padB = 18;
      const cw = w - padL - padR;
      const rowH = Math.min(34, (h - padT - padB) / rows.length);

      rows.forEach((r, idx) => {
        const val = Number(r.pass_count || 0);
        const y = padT + idx * rowH + 6;
        const barH = Math.max(14, rowH - 12);
        const bw = (val / maxVal) * cw;

        ctx.fillStyle = '#c8c7c0';
        ctx.font = '11px monospace';
        ctx.textAlign = 'right';
        ctx.fillText(String(r.failure_cause || ''), padL - 10, y + barH * 0.72);

        let color = '#8b8a84';
        if (r.failure_cause === 'Healthy') color = '#5fb878';
        else if (r.is_tunable) color = '#d9534f';
        else if (r.is_ml_retrain_signal) color = '#d4a039';

        ctx.fillStyle = color;
        ctx.fillRect(padL, y, Math.max(3, bw), barH);

        ctx.fillStyle = '#e5e5e0';
        ctx.textAlign = 'left';
        ctx.fillText(String(val), padL + Math.max(3, bw) + 8, y + barH * 0.72);
      });
    }

    function analyticsDrawGalacticChart(rows) {
      const setup = analyticsSetupCanvas('analyticsGalacticCanvas');
      if (!setup) return;
      const { ctx, w, h } = setup;
      if (!rows.length) { analyticsDrawEmpty(ctx, w, h, '21cm 推移データなし'); return; }

      const dates = [...new Set(rows.map(r => r.scan_date_utc))].sort();
      const skyColors = {
        WARM_GALACTIC_PLANE: '#d4a039',
        INTERMEDIATE: '#5fb878',
        COLD_HALO: '#5b9bd5',
      };
      const snrs = rows.map(r => Number(r.mean_peak_line_snr_db || 0));
      const minY = Math.min(0, Math.floor(Math.min(...snrs)));
      const maxY = Math.max(2, Math.ceil(Math.max(...snrs) + 0.5));

      const padL = 44, padR = 16, padT = 26, padB = 34;
      const cw = w - padL - padR;
      const ch = h - padT - padB;

      ctx.strokeStyle = '#2a2a27';
      ctx.lineWidth = 1;
      for (let i = 0; i <= 4; i++) {
        const v = minY + ((maxY - minY) * i) / 4;
        const y = padT + ch - ((v - minY) / (maxY - minY)) * ch;
        ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
        ctx.fillStyle = '#8b8a84';
        ctx.font = '10px monospace';
        ctx.textAlign = 'right';
        ctx.fillText(v.toFixed(1), padL - 6, y + 3);
      }

      const bySky = {};
      rows.forEach(r => {
        if (!bySky[r.sky_type]) bySky[r.sky_type] = {};
        bySky[r.sky_type][r.scan_date_utc] = Number(r.mean_peak_line_snr_db || 0);
      });

      let legX = padL;
      Object.keys(bySky).forEach(sky => {
        const color = skyColors[sky] || '#a8a7a0';
        ctx.strokeStyle = color;
        ctx.lineWidth = 2;
        ctx.beginPath();
        let started = false;
        dates.forEach((d, idx) => {
          if (bySky[sky][d] == null) return;
          const x = dates.length === 1 ? padL + cw / 2 : padL + (idx / (dates.length - 1)) * cw;
          const y = padT + ch - ((bySky[sky][d] - minY) / (maxY - minY)) * ch;
          if (!started) { ctx.moveTo(x, y); started = true; } else { ctx.lineTo(x, y); }
          ctx.fillStyle = color;
          ctx.fillRect(x - 2, y - 2, 4, 4);
        });
        ctx.stroke();

        const skyLegendLabels = {
          WARM_GALACTIC_PLANE: '銀河面 (WARM)',
          INTERMEDIATE: '中銀緯 (MID)',
          COLD_HALO: 'ハロー (COLD)',
        };
        ctx.fillStyle = color;
        ctx.font = '10px monospace';
        ctx.textAlign = 'left';
        ctx.fillText(skyLegendLabels[sky] || sky, legX, 14);
        legX += 130;
      });

      if (dates.length > 0) {
        ctx.fillStyle = '#8b8a84';
        ctx.font = '10px monospace';
        ctx.textAlign = 'left';
        ctx.fillText(dates[0].slice(5), padL, h - 10);
        if (dates.length > 1) {
          ctx.textAlign = 'right';
          ctx.fillText(dates[dates.length - 1].slice(5), w - padR, h - 10);
        }
      }
    }

    function analyticsDrawRevisionChart(rows) {
      const setup = analyticsSetupCanvas('analyticsRevisionCanvas');
      if (!setup) return;
      const { ctx, w, h } = setup;
      const items = rows.filter(r => r.qor_delta_pt != null).slice(0, 7);
      if (!items.length) { analyticsDrawEmpty(ctx, w, h, '前後比較データなし'); return; }

      const maxAbs = Math.max(10, ...items.map(r => Math.abs(Number(r.qor_delta_pt || 0))));
      const padL = 175, padR = 54, padT = 18, padB = 18;
      const cw = w - padL - padR;
      const zeroX = padL + cw / 2;
      const rowH = Math.min(28, (h - padT - padB) / items.length);

      ctx.strokeStyle = '#4a4a44';
      ctx.beginPath(); ctx.moveTo(zeroX, padT); ctx.lineTo(zeroX, h - padB); ctx.stroke();

      items.forEach((r, idx) => {
        const delta = Number(r.qor_delta_pt || 0);
        const y = padT + idx * rowH + 4;
        const barH = Math.max(12, rowH - 10);
        const bw = (Math.abs(delta) / maxAbs) * (cw / 2);
        const bx = delta >= 0 ? zeroX : zeroX - bw;

        ctx.fillStyle = '#c8c7c0';
        ctx.font = '10px monospace';
        ctx.textAlign = 'right';
        const label = `${String(r.revision || '').slice(0, 14)} ${String(r.canonical_sat_id || '').slice(0, 9)}`;
        ctx.fillText(label, padL - 8, y + barH * 0.78);

        ctx.fillStyle = delta > 0 ? '#5fb878' : (delta < 0 ? '#d9534f' : '#8b8a84');
        ctx.fillRect(bx, y, Math.max(2, bw), barH);

        ctx.fillStyle = '#e5e5e0';
        ctx.textAlign = 'left';
        ctx.fillText((delta >= 0 ? '+' : '') + delta.toFixed(1) + 'pt', w - padR + 4, y + barH * 0.78);
      });
    }

    function analyticsRenderInpaintTable(rows) {
      const el = document.getElementById('analyticsInpaintContainer');
      if (!el) return;
      if (!rows.length) {
        el.innerHTML = '<div style="color:var(--text-muted); font-size:0.8rem;">データがありません。</div>';
        return;
      }
      const trs = rows.map(r => `<tr>
        <td>${analyticsEscapeHtml(r.notebook_ref)} (${analyticsEscapeHtml(String(r.config_hash || '').slice(0, 8))})</td>
        <td>${analyticsEscapeHtml(r.run_count)}</td>
        <td>${analyticsEscapeHtml(r.tier_a_count)}/${analyticsEscapeHtml(r.tier_b_count)}/${analyticsEscapeHtml(r.tier_c_count)}</td>
        <td>${analyticsEscapeHtml(r.single_band_dropout_rate_pct)}%</td>
        <td>${analyticsEscapeHtml(r.large_gap_rate_pct)}%</td>
      </tr>`).join('');
      el.innerHTML = `<table class="analytics-table">
        <thead><tr><th>モデル</th><th>実行数</th><th>評価 A/B/C</th><th>Ch欠損率</th><th>大欠損率 (&gt;Patch)</th></tr></thead>
        <tbody>${trs}</tbody>
      </table>`;
    }

    function analyticsRenderAnomaliesTable(rows) {
      const el = document.getElementById('analyticsAnomaliesContainer');
      if (!el) return;
      if (!rows.length) {
        el.innerHTML = '<div style="color:var(--status-ok); font-size:0.8rem;">チューニング対象の異常パスはありません。</div>';
        return;
      }
      const trs = rows.map(r => `<tr>
        <td>${analyticsEscapeHtml(r.pass_id)}</td>
        <td>${analyticsEscapeHtml(r.failure_cause)}</td>
        <td>${r.snr_db != null ? analyticsEscapeHtml(r.snr_db) + ' dB' : '-'}</td>
        <td>${r.actual_tca_drift_seconds != null ? analyticsEscapeHtml(r.actual_tca_drift_seconds) + ' s' : '-'}</td>
      </tr>`).join('');
      el.innerHTML = `<table class="analytics-table">
        <thead><tr><th>パス ID</th><th>原因</th><th>SNR</th><th>TCA ズレ (Drift)</th></tr></thead>
        <tbody>${trs}</tbody>
      </table>`;
    }

    function analyticsRenderLineage(lineage) {
      const svg = document.getElementById('analyticsLineageSvg');
      const detailEl = document.getElementById('analyticsLineageDetail');
      if (!svg) return;
      const nodes = (lineage && Array.isArray(lineage.nodes)) ? lineage.nodes : [];
      const edges = (lineage && Array.isArray(lineage.edges)) ? lineage.edges : [];
      while (svg.firstChild) svg.removeChild(svg.firstChild);

      if (!nodes.length) {
        svg.setAttribute('viewBox', '0 0 1060 120');
        svg.setAttribute('height', '120');
        if (detailEl) {
          detailEl.textContent = 'リネージュ情報がレポートに含まれていません（generate_review_context.py --run-dbt --publish-s3 で生成）。';
        }
        return;
      }

      const layerOrder = ['source', 'staging', 'marts', 'semantic', 'ontology'];
      const layerColors = {
        source: '#5c9ead',
        staging: '#7a9e7e',
        marts: '#d4a039',
        semantic: '#e07a38',
        ontology: '#c95d63'
      };
      const layerLabels = {
        source: 'SOURCES (入力)',
        staging: 'STAGING (整形)',
        marts: 'MARTS (集計)',
        semantic: 'SEMANTIC (指標)',
        ontology: 'ONTOLOGY (診断)'
      };

      const grouped = {};
      layerOrder.forEach(l => { grouped[l] = []; });
      nodes.forEach(n => {
        const l = grouped[n.layer] ? n.layer : 'marts';
        grouped[l].push(n);
      });

      const maxPerCol = Math.max(1, ...layerOrder.map(l => grouped[l].length));
      const boxW = 176;
      const boxH = 38;
      const colGap = 36;
      const rowGap = 14;
      const padX = 18;
      const topY = 38;
      const svgW = padX * 2 + layerOrder.length * boxW + (layerOrder.length - 1) * colGap;
      const svgH = Math.max(220, topY + maxPerCol * boxH + (maxPerCol - 1) * rowGap + 22);
      svg.setAttribute('width', String(svgW));
      svg.setAttribute('height', String(svgH));
      svg.setAttribute('viewBox', `0 0 ${svgW} ${svgH}`);

      const ns = 'http://www.w3.org/2000/svg';
      const posById = {};
      const childrenMap = {};
      const parentsMap = {};
      nodes.forEach(n => {
        childrenMap[n.id] = [];
        parentsMap[n.id] = [];
      });
      edges.forEach(e => {
        if (childrenMap[e.from] && parentsMap[e.to]) {
          childrenMap[e.from].push(e.to);
          parentsMap[e.to].push(e.from);
        }
      });

      layerOrder.forEach((layer, colIdx) => {
        const x = padX + colIdx * (boxW + colGap);
        const colNodes = grouped[layer];
        const colHeight = colNodes.length * boxH + Math.max(0, colNodes.length - 1) * rowGap;
        const startY = topY + Math.max(0, (svgH - topY - 20 - colHeight) / 2);

        const hdr = document.createElementNS(ns, 'text');
        hdr.setAttribute('x', String(x));
        hdr.setAttribute('y', '20');
        hdr.setAttribute('fill', layerColors[layer] || '#9aa4b2');
        hdr.setAttribute('font-family', 'JetBrains Mono, monospace');
        hdr.setAttribute('font-size', '10');
        hdr.setAttribute('font-weight', '700');
        hdr.textContent = `${layerLabels[layer]} (${colNodes.length})`;
        svg.appendChild(hdr);

        colNodes.forEach((n, rowIdx) => {
          posById[n.id] = {
            x: x,
            y: startY + rowIdx * (boxH + rowGap),
            node: n
          };
        });
      });

      const edgeEls = [];
      const edgeGroup = document.createElementNS(ns, 'g');
      edges.forEach(e => {
        const src = posById[e.from];
        const dst = posById[e.to];
        if (!src || !dst) return;
        const x1 = src.x + boxW;
        const y1 = src.y + boxH / 2;
        const x2 = dst.x;
        const y2 = dst.y + boxH / 2;
        const dx = Math.max(24, (x2 - x1) * 0.5);
        const path = document.createElementNS(ns, 'path');
        path.setAttribute('d', `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`);
        path.setAttribute('class', 'analytics-lineage-edge');
        path.setAttribute('stroke', '#3c4654');
        path.setAttribute('stroke-width', '1.3');
        path.setAttribute('opacity', '0.75');
        edgeGroup.appendChild(path);
        edgeEls.push({ from: e.from, to: e.to, el: path });
      });
      svg.appendChild(edgeGroup);

      let selectedId = null;
      const nodeEls = {};

      function collectReachable(startId, adj) {
        const visited = new Set([startId]);
        const queue = [startId];
        while (queue.length) {
          const cur = queue.shift();
          (adj[cur] || []).forEach(nxt => {
            if (!visited.has(nxt)) {
              visited.add(nxt);
              queue.push(nxt);
            }
          });
        }
        return visited;
      }

      function applyHighlight(targetId) {
        selectedId = targetId;
        if (!targetId) {
          Object.keys(nodeEls).forEach(id => { nodeEls[id].setAttribute('opacity', '1'); });
          edgeEls.forEach(e => {
            e.el.setAttribute('stroke', '#3c4654');
            e.el.setAttribute('stroke-width', '1.3');
            e.el.setAttribute('opacity', '0.75');
          });
          if (detailEl) {
            detailEl.textContent = 'ノードをクリックすると上流・下流の依存関係と詳細を表示します。';
          }
          return;
        }

        const upSet = collectReachable(targetId, parentsMap);
        const downSet = collectReachable(targetId, childrenMap);
        const activeSet = new Set([...upSet, ...downSet]);
        Object.keys(nodeEls).forEach(id => {
          nodeEls[id].setAttribute('opacity', activeSet.has(id) ? '1' : '0.18');
        });
        edgeEls.forEach(e => {
          const onUp = upSet.has(e.from) && upSet.has(e.to);
          const onDown = downSet.has(e.from) && downSet.has(e.to);
          if (onUp || onDown) {
            e.el.setAttribute('stroke', onDown ? '#d4a039' : '#5c9ead');
            e.el.setAttribute('stroke-width', '2.1');
            e.el.setAttribute('opacity', '0.95');
          } else {
            e.el.setAttribute('stroke', '#3c4654');
            e.el.setAttribute('stroke-width', '1.0');
            e.el.setAttribute('opacity', '0.12');
          }
        });

        const info = posById[targetId] ? posById[targetId].node : null;
        if (detailEl && info) {
          const rowsText = info.row_count != null ? `${info.row_count} rows` : 'rows: -';
          const upCnt = Math.max(0, upSet.size - 1);
          const downCnt = Math.max(0, downSet.size - 1);
          const desc = info.description ? ` — ${info.description}` : '';
          detailEl.innerHTML =
            `<strong>${analyticsEscapeHtml(info.name)}</strong> ` +
            `[${analyticsEscapeHtml(info.layer)} / ${analyticsEscapeHtml(info.materialized)} / ${analyticsEscapeHtml(rowsText)}] ` +
            `// upstream: ${upCnt}, downstream: ${downCnt}${analyticsEscapeHtml(desc)}`;
        }
      }

      svg.onclick = () => applyHighlight(null);

      const nodeGroup = document.createElementNS(ns, 'g');
      Object.keys(posById).forEach(id => {
        const { x, y, node } = posById[id];
        const color = layerColors[node.layer] || '#9aa4b2';
        const g = document.createElementNS(ns, 'g');
        g.setAttribute('class', 'analytics-lineage-node');

        const rect = document.createElementNS(ns, 'rect');
        rect.setAttribute('x', String(x));
        rect.setAttribute('y', String(y));
        rect.setAttribute('width', String(boxW));
        rect.setAttribute('height', String(boxH));
        rect.setAttribute('rx', '3');
        rect.setAttribute('fill', '#181c22');
        rect.setAttribute('stroke', '#303844');
        rect.setAttribute('stroke-width', '1');
        g.appendChild(rect);

        const bar = document.createElementNS(ns, 'rect');
        bar.setAttribute('x', String(x));
        bar.setAttribute('y', String(y));
        bar.setAttribute('width', '4');
        bar.setAttribute('height', String(boxH));
        bar.setAttribute('rx', '1');
        bar.setAttribute('fill', color);
        g.appendChild(bar);

        const label = document.createElementNS(ns, 'text');
        label.setAttribute('x', String(x + 10));
        label.setAttribute('y', String(y + 16));
        label.setAttribute('fill', '#e6edf3');
        label.setAttribute('font-family', 'JetBrains Mono, monospace');
        label.setAttribute('font-size', '10.5');
        label.setAttribute('font-weight', '600');
        label.textContent = node.name.length > 20 ? node.name.slice(0, 19) + '…' : node.name;
        g.appendChild(label);

        const meta = document.createElementNS(ns, 'text');
        meta.setAttribute('x', String(x + 10));
        meta.setAttribute('y', String(y + 30));
        meta.setAttribute('fill', '#8b949e');
        meta.setAttribute('font-family', 'JetBrains Mono, monospace');
        meta.setAttribute('font-size', '9');
        const rc = node.row_count != null ? `${node.row_count} rows` : '-';
        meta.textContent = `${node.materialized} · ${rc}`;
        g.appendChild(meta);

        g.onclick = (ev) => {
          ev.stopPropagation();
          applyHighlight(selectedId === id ? null : id);
        };

        nodeGroup.appendChild(g);
        nodeEls[id] = g;
      });
      svg.appendChild(nodeGroup);
    }

    // =========================================================================
    // 06 / Meteor HRO Monitor (Dark Instrument Polish)
    // =========================================================================
    let meteorPollTimer = null;
    let meteorCachedData = null;
    let meteorSelectedStation = 'otsu';
    let meteorSelectedEventKey = null;
    let meteorCurrentEventDetail = null;
    let meteorKnownEventIds = new Set();
    let meteorInitializedKnown = false;
    let meteorAutoSoundEnabled = false;
    let meteorStageRaf = null;
    let meteorAnimState = null;
    let meteorAudioBound = false;
    let meteorReplaySpeed = 1.0;
    let meteorReplayLoop = false;
    let meteorWfCacheKey = null;
    let meteorWfCacheCanvas = null;
    const METEOR_GIF_MAX_EVENTS = 60;
    let meteorGifSelectedKeys = new Set();
    let meteorFilterDate = '';
    let meteorFilterStartHour = '';
    let meteorFilterEndHour = '';
    let meteorGifCancelRequested = false;

    const meteorGeoStations = {
      tokyo: { name: '東京 RX', short: '東京', callsign: 'RX', lat: 35.6895, lon: 139.6917, isRx: true },
      otsu: { name: '大津', short: '大津', callsign: 'JE3AKE', lat: 35.0045, lon: 135.8686, distKm: 360, far: true, region: '長野・山梨上空' },
      toyokawa: { name: '豊川', short: '豊川', callsign: 'JA2SDA', lat: 34.8267, lon: 137.3767, distKm: 220, far: true, region: '富士・静岡上空' },
      higashimurayama: { name: '東村山', short: '東村山', callsign: 'JJ1RLQ', lat: 35.7546, lon: 139.4685, distKm: 25, far: false, region: '東京西部 (近距離)' },
      kashiwa: { name: '柏', short: '柏', callsign: 'JS1TYO/1', lat: 35.8676, lon: 139.9757, distKm: 30, far: false, region: '千葉北東 (近距離)' },
    };

    const meteorCoastPolylines = [
      [
        [135.0, 34.4], [135.35, 34.65], [135.42, 34.45], [135.15, 34.22], [135.2, 33.9],
        [135.75, 33.45], [136.0, 33.7], [136.3, 34.05], [136.85, 34.35], [136.65, 34.65],
        [136.9, 35.05], [136.95, 34.72], [137.25, 34.78], [137.65, 34.68], [138.22, 34.62],
        [138.35, 34.98], [138.75, 35.1], [138.88, 34.62], [139.15, 35.15], [139.45, 35.32],
        [139.68, 35.15], [139.65, 35.45], [139.85, 35.65], [140.08, 35.58], [139.82, 35.12],
        [139.95, 34.92], [140.42, 35.2], [140.85, 35.72], [140.68, 36.15], [140.62, 36.55],
        [140.82, 36.98], [141.02, 37.35],
      ],
      [
        [135.0, 35.65], [135.45, 35.65], [135.75, 35.55], [136.05, 35.75], [136.22, 36.22],
        [136.65, 36.65], [136.95, 37.3], [137.18, 36.82], [137.65, 36.95], [138.25, 37.18],
        [138.72, 37.45], [139.05, 37.92],
      ],
    ];

    const meteorBgStars = Array.from({ length: 52 }, (_, i) => ({
      x: ((i * 73 + 19) % 100) / 100,
      y: ((i * 41 + 11) % 76) / 100,
      r: (i % 5 === 0) ? 1.2 : 0.75,
      a: 0.16 + ((i * 29) % 36) / 100,
    }));

    function meteorSetupCanvas(canvas, fallbackW, fallbackH) {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const rect = canvas.getBoundingClientRect();
      const W = Math.max(240, Math.round(rect.width || fallbackW));
      const H = Math.max(120, Math.round(rect.height || fallbackH));
      const targetW = Math.round(W * dpr);
      const targetH = Math.round(H * dpr);
      if (canvas.width !== targetW || canvas.height !== targetH) {
        canvas.width = targetW;
        canvas.height = targetH;
      }
      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      return { ctx, W, H };
    }

    function meteorComputeGeminidsRadiant(dateObj) {
      const latRad = 35.6895 * Math.PI / 180;
      const lonDeg = 139.6917;
      const raDeg = 112.0;
      const decRad = 33.0 * Math.PI / 180;
      const jd = (dateObj.getTime() / 86400000) + 2440587.5;
      const d = jd - 2451545.0;
      const gmst = (280.46061837 + 360.98564736629 * d) % 360;
      const lstDeg = ((gmst + lonDeg) % 360 + 360) % 360;
      const haRad = ((lstDeg - raDeg + 540) % 360 - 180) * Math.PI / 180;

      const sinAlt = Math.sin(decRad) * Math.sin(latRad) + Math.cos(decRad) * Math.cos(latRad) * Math.cos(haRad);
      const altRad = Math.asin(Math.max(-1, Math.min(1, sinAlt)));
      const cosAzNum = Math.sin(decRad) - Math.sin(altRad) * Math.sin(latRad);
      const cosAzDen = Math.max(1e-6, Math.cos(altRad) * Math.cos(latRad));
      let azDeg = Math.acos(Math.max(-1, Math.min(1, cosAzNum / cosAzDen))) * 180 / Math.PI;
      if (Math.sin(haRad) > 0) azDeg = 360 - azDeg;
      return { elDeg: altRad * 180 / Math.PI, azDeg };
    }

    function meteorFormatSec(sec) {
      if (!isFinite(sec) || sec < 0) return '0:00';
      const total = Math.floor(sec);
      const m = Math.floor(total / 60);
      const s = total % 60;
      return `${m}:${String(s).padStart(2, '0')}`;
    }

    function meteorBindAudioControls() {
      if (meteorAudioBound) return;
      const audioEl = document.getElementById('meteorEventAudio');
      if (!audioEl) return;
      meteorAudioBound = true;
      const updateUi = () => {
        const playBtn = document.getElementById('meteorAudioPlayBtn');
        const fill = document.getElementById('meteorAudioSeekFill');
        const timeEl = document.getElementById('meteorAudioTime');
        const cur = audioEl.currentTime || 0;
        const dur = isFinite(audioEl.duration) ? audioEl.duration : 0;
        if (playBtn) playBtn.textContent = audioEl.paused ? '音付きリプレイ' : '一時停止';
        if (fill && !audioEl.paused && dur > 0) fill.style.width = `${Math.min(100, (cur / dur) * 100)}%`;
        if (timeEl) timeEl.textContent = `${meteorFormatSec(cur)} / ${meteorFormatSec(dur)}`;
      };
      audioEl.addEventListener('timeupdate', updateUi);
      audioEl.addEventListener('loadedmetadata', updateUi);
      audioEl.addEventListener('play', updateUi);
      audioEl.addEventListener('pause', updateUi);
      audioEl.addEventListener('ended', updateUi);
    }

    function meteorToggleAudioPlayback() {
      const audioEl = document.getElementById('meteorEventAudio');
      if (!audioEl || !audioEl.src) return;
      if (audioEl.paused) {
        if (meteorCurrentEventDetail) {
          meteorTriggerStageAnimation(meteorCurrentEventDetail, false);
        }
        audioEl.currentTime = 0;
        audioEl.play().catch(() => {});
      } else {
        audioEl.pause();
      }
    }

    function meteorSeekAudio(ev) {
      const bar = document.getElementById('meteorAudioSeekBar');
      if (!bar || !meteorAnimState) return;
      const rect = bar.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
      const span = Math.max(0.2, meteorAnimState.tEnd - meteorAnimState.tStart);
      const targetTRel = meteorAnimState.tStart + frac * span;
      meteorAnimState.startedAtMs = performance.now() - ((targetTRel - meteorAnimState.tStart) / meteorReplaySpeed) * 1000;
      const audioEl = document.getElementById('meteorEventAudio');
      if (audioEl && isFinite(audioEl.duration) && audioEl.duration > 0) {
        const audioOffset = Math.max(0, Math.min(audioEl.duration, targetTRel - meteorAnimState.audioBaseTRel));
        audioEl.currentTime = audioOffset;
      }
    }

    function meteorToggleReplaySpeed() {
      meteorReplaySpeed = meteorReplaySpeed === 1.0 ? 0.5 : 1.0;
      const btn = document.getElementById('meteorSpeedBtn');
      if (btn) {
        btn.textContent = `${meteorReplaySpeed.toFixed(1)}x`;
        btn.classList.toggle('active', meteorReplaySpeed < 1.0);
      }
      const audioEl = document.getElementById('meteorEventAudio');
      if (audioEl) {
        audioEl.playbackRate = meteorReplaySpeed;
      }
      if (meteorCurrentEventDetail) {
        meteorTriggerStageAnimation(meteorCurrentEventDetail, false);
      }
    }

    function meteorGetFilteredEvents() {
      const filter = (document.getElementById('meteorStationFilter') || {}).value || 'ALL';
      const allEvents = (meteorCachedData && meteorCachedData.events) ? meteorCachedData.events : [];
      return filter === 'ALL' ? allEvents : allEvents.filter(e => e.station_id === filter);
    }

    function meteorStepEvent(delta) {
      const filtered = meteorGetFilteredEvents();
      if (filtered.length === 0) return;
      let idx = filtered.findIndex(e => e.s3_key === meteorSelectedEventKey);
      if (idx < 0) idx = 0;
      const nextIdx = Math.max(0, Math.min(filtered.length - 1, idx + delta));
      if (filtered[nextIdx] && filtered[nextIdx].s3_key) {
        meteorSelectEvent(encodeURIComponent(filtered[nextIdx].s3_key), meteorAutoSoundEnabled);
        const listEl = document.getElementById('meteorEventList');
        if (listEl && listEl.children[nextIdx]) {
          listEl.children[nextIdx].scrollIntoView({ block: 'nearest' });
        }
      }
    }

    document.addEventListener('keydown', (e) => {
      const ws = document.getElementById('wsMeteor');
      if (!ws || !ws.classList.contains('active')) return;
      const tag = (e.target && e.target.tagName) ? e.target.tagName.toUpperCase() : '';
      if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
      if (e.key === 'ArrowDown' || e.key === 'j') {
        e.preventDefault();
        meteorStepEvent(1);
      } else if (e.key === 'ArrowUp' || e.key === 'k') {
        e.preventDefault();
        meteorStepEvent(-1);
      }
    });

    function meteorToggleReplayLoop() {
      meteorReplayLoop = !meteorReplayLoop;
      const btn = document.getElementById('meteorLoopBtn');
      if (btn) {
        btn.textContent = meteorReplayLoop ? 'ループ ON' : 'ループ OFF';
        btn.classList.toggle('active', meteorReplayLoop);
      }
      if (meteorReplayLoop && meteorCurrentEventDetail) {
        meteorTriggerStageAnimation(meteorCurrentEventDetail, false);
      }
    }

    function meteorToggleAutoSound() {
      meteorAutoSoundEnabled = !meteorAutoSoundEnabled;
      const btn = document.getElementById('meteorAutoSoundBtn');
      if (btn) {
        btn.textContent = meteorAutoSoundEnabled ? '自動音声 ON' : '自動音声 OFF';
        btn.classList.toggle('active', meteorAutoSoundEnabled);
      }
    }

    function meteorTriggerStageAnimation(ev, playSound) {
      if (!ev) return;
      const env = ev.envelope || {};
      const tArr = env.t_rel_sec || [];
      const snrArr = env.snr_db || [];
      const offArr = env.peak_offset_hz || [];
      const audioBaseTRel = tArr.length > 0 ? tArr[0] : -2.0;
      const rawEnd = tArr.length > 0 ? tArr[tArr.length - 1] : Math.max(1.2, Number(ev.duration_sec || 0.5) + 1.0);
      const tStart = Math.max(audioBaseTRel, -0.6);
      const tEnd = Math.max(tStart + 1.2, Math.min(rawEnd, Number(ev.duration_sec || 0.5) + 1.4));
      const evDate = ev.detected_at_utc ? new Date(ev.detected_at_utc) : new Date();
      const radiant = meteorComputeGeminidsRadiant(isNaN(evDate.getTime()) ? new Date() : evDate);

      const steepnessDeg = radiant.elDeg > 8 ? Math.min(82, Math.max(18, radiant.elDeg)) : 46;
      const dirSign = (radiant.azDeg >= 0 && radiant.azDeg < 180) ? -1 : 1;

      let hash = 0;
      const idStr = String(ev.event_id || ev.s3_key || 'm');
      for (let i = 0; i < idStr.length; i++) hash = ((hash << 5) - hash + idStr.charCodeAt(i)) | 0;
      const seedFrac = (Math.abs(hash) % 100) / 100;

      meteorAnimState = {
        event: ev,
        startedAtMs: performance.now(),
        audioBaseTRel,
        tStart,
        tEnd,
        totalDurSec: Math.max(1.2, tEnd - tStart),
        tArr,
        snrArr,
        offArr,
        radiant,
        steepnessDeg,
        dirSign,
        seedFrac,
      };

      const badge = document.getElementById('meteorLiveBadge');
      const badgeText = document.getElementById('meteorLiveBadgeText');
      if (badge) badge.classList.add('alert');
      if (badgeText) badgeText.textContent = `再生中 · ${ev.callsign || ev.station_id}`;

      if (playSound) {
        const audioEl = document.getElementById('meteorEventAudio');
        if (audioEl && ev.audio_s3_key) {
          const url = '/api/meteor-audio?key=' + encodeURIComponent(ev.audio_s3_key);
          if (audioEl.getAttribute('src') !== url) {
            audioEl.src = url;
          }
          audioEl.playbackRate = meteorReplaySpeed;
          const startAudioSec = Math.max(0, tStart - audioBaseTRel);
          const startPlay = () => {
            try { audioEl.currentTime = startAudioSec; } catch (_) {}
            audioEl.play().catch(() => {});
          };
          if (audioEl.readyState >= 1) {
            startPlay();
          } else {
            audioEl.addEventListener('loadedmetadata', startPlay, { once: true });
            audioEl.load();
          }
        }
      }
    }

    function meteorReplayActiveEvent(playSound) {
      const audioEl = document.getElementById('meteorEventAudio');
      if (playSound && audioEl && !audioEl.paused) {
        audioEl.pause();
        return;
      }
      if (meteorCurrentEventDetail) {
        meteorTriggerStageAnimation(meteorCurrentEventDetail, playSound);
      }
    }

    function meteorGetReplayCursor(nowMs) {
      if (!meteorAnimState) return null;
      const elapsedSim = ((nowMs - meteorAnimState.startedAtMs) / 1000) * meteorReplaySpeed;
      const loopSpan = meteorAnimState.totalDurSec + 0.55;
      if (meteorReplayLoop && elapsedSim > loopSpan) {
        meteorAnimState.startedAtMs = nowMs;
        return { tRel: meteorAnimState.tStart, isPlaying: true, progress: 0 };
      }
      const isPlaying = elapsedSim <= meteorAnimState.totalDurSec;
      const tRel = isPlaying
        ? (meteorAnimState.tStart + elapsedSim)
        : meteorAnimState.tEnd;
      const progress = Math.max(0, Math.min(1, elapsedSim / Math.max(0.1, meteorAnimState.totalDurSec)));
      return { tRel, isPlaying, progress };
    }

    function meteorStartStageLoop() {
      meteorBindAudioControls();
      if (meteorStageRaf) return;
      const tick = (nowMs) => {
        const cursor = meteorGetReplayCursor(nowMs);
        meteorDrawLiveMap(nowMs, cursor);
        meteorDrawLiveSky(nowMs, cursor);
        if (meteorCurrentEventDetail && cursor) {
          const fill = document.getElementById('meteorAudioSeekFill');
          const timeEl = document.getElementById('meteorAudioTime');
          const audioEl = document.getElementById('meteorEventAudio');
          if (fill && (!audioEl || audioEl.paused)) {
            fill.style.width = `${(cursor.progress * 100).toFixed(1)}%`;
            if (timeEl && meteorAnimState) {
              const curSim = cursor.progress * meteorAnimState.totalDurSec;
              timeEl.textContent = `${meteorFormatSec(curSim)} / ${meteorFormatSec(meteorAnimState.totalDurSec)}`;
            }
          }
          if (cursor.isPlaying) {
            meteorDrawEventWaterfall(meteorCurrentEventDetail.waterfall || {}, cursor.tRel);
            meteorDrawEventEnvelope(meteorCurrentEventDetail.envelope || {}, cursor.tRel);
          }
        }
        meteorStageRaf = requestAnimationFrame(tick);
      };
      meteorStageRaf = requestAnimationFrame(tick);
    }

    function meteorStopStageLoop() {
      if (meteorStageRaf) {
        cancelAnimationFrame(meteorStageRaf);
        meteorStageRaf = null;
      }
    }

    function meteorSampleEnvelopeAt(anim, tRelSec) {
      const tArr = anim.tArr;
      const snrArr = anim.snrArr;
      const offArr = anim.offArr;
      if (!tArr || tArr.length === 0) {
        const active = tRelSec >= 0 && tRelSec <= Number(anim.event.duration_sec || 0.5);
        return {
          snr: active ? Number(anim.event.max_snr_db || 16) : 9.0,
          offsetHz: Number(anim.event.peak_offset_hz || 0),
          intensity: active ? 1.0 : 0.0,
        };
      }
      let lo = 0, hi = tArr.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (tArr[mid] < tRelSec) lo = mid + 1;
        else hi = mid;
      }
      const snr = snrArr[lo] ?? 9.0;
      const offsetHz = offArr[lo] ?? 0.0;
      const intensity = Math.max(0, Math.min(1, (snr - 10.5) / 11.5));
      return { snr, offsetHz, intensity };
    }

    function meteorDrawLiveMap(nowMs, cursor) {
      const canvas = document.getElementById('meteorMapCanvas');
      if (!canvas) return;
      const { ctx, W, H } = meteorSetupCanvas(canvas, 520, 204);
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      const lonMin = 134.8, lonMax = 141.6;
      const latMin = 33.4, latMax = 37.6;
      const proj = (lat, lon) => ({
        x: ((lon - lonMin) / (lonMax - lonMin)) * W,
        y: (1 - (lat - latMin) / (latMax - latMin)) * H,
      });

      // 経緯度ヘアライン
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.05)';
      ctx.lineWidth = 1;
      for (let lon = 135; lon <= 141; lon++) {
        const p1 = proj(latMin, lon), p2 = proj(latMax, lon);
        ctx.beginPath(); ctx.moveTo(p1.x, p1.y); ctx.lineTo(p2.x, p2.y); ctx.stroke();
      }
      for (let lat = 34; lat <= 37; lat++) {
        const p1 = proj(lat, lonMin), p2 = proj(lat, lonMax);
        ctx.beginPath(); ctx.moveTo(p1.x, p1.y); ctx.lineTo(p2.x, p2.y); ctx.stroke();
      }

      // 海岸線
      ctx.strokeStyle = 'rgba(158, 155, 147, 0.42)';
      ctx.lineWidth = 1.25;
      meteorCoastPolylines.forEach(line => {
        ctx.beginPath();
        line.forEach(([lon, lat], idx) => {
          const p = proj(lat, lon);
          if (idx === 0) ctx.moveTo(p.x, p.y);
          else ctx.lineTo(p.x, p.y);
        });
        ctx.stroke();
      });

      const rx = proj(meteorGeoStations.tokyo.lat, meteorGeoStations.tokyo.lon);

      // 北向き開口扇形
      ctx.save();
      ctx.fillStyle = 'rgba(234, 232, 225, 0.03)';
      ctx.beginPath();
      ctx.moveTo(rx.x, rx.y);
      ctx.arc(rx.x, rx.y, 68, Math.PI, 0, false);
      ctx.closePath();
      ctx.fill();
      ctx.restore();

      let activeStationId = null;
      let animIntensity = 0;
      let animProgress = 0;
      let tRelMap = -1;
      if (meteorAnimState && cursor) {
        tRelMap = cursor.tRel;
        if (cursor.isPlaying) {
          activeStationId = meteorAnimState.event.station_id;
          const sample = meteorSampleEnvelopeAt(meteorAnimState, tRelMap);
          const inHit = tRelMap >= -0.05 && tRelMap <= Number(meteorAnimState.event.duration_sec || 0.4) + 0.5;
          animIntensity = inHit ? Math.max(0.55, sample.intensity) : 0.2;
          const entrySpan = Math.max(0.35, Math.min(0.85, Number(meteorAnimState.event.duration_sec || 0.45)));
          animProgress = Math.max(0, Math.min(1, (tRelMap + 0.15) / entrySpan));
        } else {
          const badge = document.getElementById('meteorLiveBadge');
          const badgeText = document.getElementById('meteorLiveBadgeText');
          if (badge && badge.classList.contains('alert')) {
            badge.classList.remove('alert');
            if (badgeText) badgeText.textContent = 'LIVE · 5s';
          }
        }
      }

      const selectedId = meteorCurrentEventDetail ? meteorCurrentEventDetail.station_id : null;

      // 送信局ごとの楕円・伝搬パス
      ['otsu', 'toyokawa', 'higashimurayama', 'kashiwa'].forEach(stId => {
        const st = meteorGeoStations[stId];
        const tx = proj(st.lat, st.lon);
        const midX = (rx.x + tx.x) / 2;
        const midY = (rx.y + tx.y) / 2;
        const dx = rx.x - tx.x;
        const dy = rx.y - tx.y;
        const distPx = Math.hypot(dx, dy);
        const angle = Math.atan2(dy, dx);
        const isActive = activeStationId === stId;
        const isSelected = !activeStationId && selectedId === stId;

        const radX = st.far ? Math.max(34, distPx * 0.42) : 20;
        const radY = st.far ? Math.max(18, distPx * 0.21) : 14;

        ctx.save();
        ctx.translate(midX, midY);
        ctx.rotate(angle);
        ctx.beginPath();
        ctx.ellipse(0, 0, radX, radY, 0, 0, Math.PI * 2);
        if (isActive) {
          ctx.fillStyle = st.far
            ? `rgba(212, 160, 57, ${(0.16 + 0.34 * animIntensity).toFixed(3)})`
            : `rgba(224, 122, 56, ${(0.16 + 0.30 * animIntensity).toFixed(3)})`;
          ctx.fill();
          ctx.strokeStyle = st.far ? '#D4A039' : '#E07A38';
          ctx.lineWidth = 1.8;
        } else if (isSelected) {
          ctx.fillStyle = 'rgba(212, 160, 57, 0.08)';
          ctx.fill();
          ctx.strokeStyle = 'rgba(212, 160, 57, 0.45)';
          ctx.lineWidth = 1.2;
        } else {
          ctx.fillStyle = st.far ? 'rgba(92, 158, 173, 0.04)' : 'rgba(158, 155, 147, 0.02)';
          ctx.fill();
          ctx.strokeStyle = st.far ? 'rgba(92, 158, 173, 0.28)' : 'rgba(158, 155, 147, 0.16)';
          ctx.lineWidth = 1;
          if (!st.far) ctx.setLineDash([3, 3]);
        }
        ctx.stroke();
        ctx.restore();

        // 伝搬パス
        ctx.save();
        ctx.strokeStyle = isActive
          ? `rgba(224, 122, 56, ${(0.5 + 0.45 * animIntensity).toFixed(3)})`
          : isSelected
          ? 'rgba(212, 160, 57, 0.35)'
          : 'rgba(158, 155, 147, 0.14)';
        ctx.lineWidth = isActive ? 1.6 : 1;
        if (isActive) {
          ctx.setLineDash([6, 4]);
          ctx.lineDashOffset = -(nowMs * 0.04);
        }
        ctx.beginPath();
        ctx.moveTo(tx.x, tx.y);
        ctx.lineTo(midX, midY);
        ctx.lineTo(rx.x, rx.y);
        ctx.stroke();
        ctx.restore();

        // 流星閃光・反射波紋・電波パルスドット
        if (isActive && meteorAnimState) {
          const pulsePhase = ((nowMs * 0.0018 * meteorReplaySpeed) % 1);
          // Tx -> 反射点 へ向かう電波の粒
          const p1x = tx.x + (midX - tx.x) * pulsePhase;
          const p1y = tx.y + (midY - tx.y) * pulsePhase;
          ctx.fillStyle = '#D4A039';
          ctx.beginPath();
          ctx.arc(p1x, p1y, 2.8, 0, Math.PI * 2);
          ctx.fill();

          // 反射点 -> 東京 RX へ跳ね返る電波の粒 (tRel >= -0.05 で発光)
          if (tRelMap >= -0.08) {
            const p2x = midX + (rx.x - midX) * pulsePhase;
            const p2y = midY + (rx.y - midY) * pulsePhase;
            ctx.fillStyle = '#4E9F76';
            ctx.beginPath();
            ctx.arc(p2x, p2y, 3.0, 0, Math.PI * 2);
            ctx.fill();

            // 反射点の波紋リング
            const rippleR = 6 + ((tRelMap + 0.1) * 32) % 34;
            const rippleA = Math.max(0, (1 - rippleR / 40) * 0.65 * animIntensity);
            ctx.strokeStyle = `rgba(212, 160, 57, ${rippleA.toFixed(3)})`;
            ctx.lineWidth = 1.4;
            ctx.beginPath();
            ctx.arc(midX, midY, rippleR, 0, Math.PI * 2);
            ctx.stroke();

            // 高度100km ホットスポット上空を駆け抜ける流星閃光
            const azRad = (meteorAnimState.radiant.azDeg + 180) * Math.PI / 180;
            const streakLen = st.far ? 52 : 28;
            const vx = Math.sin(azRad) * streakLen;
            const vy = -Math.cos(azRad) * streakLen;
            const sx = midX - vx * 0.5;
            const sy = midY - vy * 0.5;
            const hx = sx + vx * animProgress;
            const hy = sy + vy * animProgress;

            ctx.save();
            ctx.strokeStyle = `rgba(234, 232, 225, ${(0.45 + 0.55 * animIntensity).toFixed(3)})`;
            ctx.lineWidth = 2.8;
            ctx.lineCap = 'round';
            ctx.beginPath();
            ctx.moveTo(sx + vx * Math.max(0, animProgress - 0.6), sy + vy * Math.max(0, animProgress - 0.6));
            ctx.lineTo(hx, hy);
            ctx.stroke();

            ctx.fillStyle = `rgba(224, 122, 56, ${(0.35 * animIntensity).toFixed(3)})`;
            ctx.beginPath();
            ctx.arc(hx, hy, 8.5, 0, Math.PI * 2);
            ctx.fill();

            ctx.fillStyle = '#EAE8E1';
            ctx.beginPath();
            ctx.arc(hx, hy, 3.4 + 2.0 * animIntensity, 0, Math.PI * 2);
            ctx.fill();
            ctx.restore();
          }
        }

        // 送信局ドット
        ctx.fillStyle = isActive ? '#E07A38' : (st.far ? '#5c9ead' : '#9E9B93');
        ctx.beginPath();
        ctx.arc(tx.x, tx.y, isActive ? 4.5 : 3.2, 0, Math.PI * 2);
        ctx.fill();
      });

      // 東京受信局ドット
      ctx.fillStyle = '#4E9F76';
      ctx.beginPath();
      ctx.arc(rx.x, rx.y, 4.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#EAE8E1';
      ctx.lineWidth = 1.2;
      ctx.stroke();

      // 重ならない引き出し線ラベル配置
      const labelSpecs = [
        { id: 'otsu', dx: -10, dy: -16, align: 'left', text: '大津 JE3AKE' },
        { id: 'toyokawa', dx: -8, dy: 20, align: 'center', text: '豊川 JA2SDA' },
        { id: 'higashimurayama', dx: -44, dy: -34, align: 'right', text: '東村山 JJ1RLQ' },
        { id: 'kashiwa', dx: 26, dy: -36, align: 'left', text: '柏 JS1TYO/1' },
        { id: 'tokyo', dx: 24, dy: 28, align: 'left', text: '東京 RX' },
      ];
      ctx.font = '11px JetBrains Mono, monospace';
      labelSpecs.forEach(spec => {
        const st = meteorGeoStations[spec.id];
        const pt = proj(st.lat, st.lon);
        const lx = Math.max(10, Math.min(W - 10, pt.x + spec.dx));
        const ly = Math.max(14, Math.min(H - 10, pt.y + spec.dy));
        const highlight = activeStationId === spec.id || spec.id === 'tokyo';

        // 近接3局のみ引き出し線を描画
        if (spec.id === 'higashimurayama' || spec.id === 'kashiwa' || spec.id === 'tokyo') {
          ctx.strokeStyle = 'rgba(234, 232, 225, 0.22)';
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(pt.x, pt.y);
          ctx.lineTo(lx, ly - 3);
          ctx.stroke();
        }
        ctx.fillStyle = highlight ? '#EAE8E1' : '#9E9B93';
        ctx.textAlign = spec.align;
        ctx.fillText(spec.text, lx, ly);
      });
    }

    function meteorDrawLiveSky(nowMs, cursor) {
      const canvas = document.getElementById('meteorSkyCanvas');
      if (!canvas) return;
      const { ctx, W, H } = meteorSetupCanvas(canvas, 580, 204);
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      meteorBgStars.forEach(s => {
        ctx.fillStyle = `rgba(234, 232, 225, ${s.a.toFixed(2)})`;
        ctx.beginPath();
        ctx.arc(s.x * W, s.y * H, s.r, 0, Math.PI * 2);
        ctx.fill();
      });

      const altToY = (altKm) => 18 + (1 - altKm / 130) * (H - 44);
      const y110 = altToY(110);
      const y85 = altToY(85);
      const y0 = altToY(0);

      // 高度 85〜110 km 流星発光層と地表シルエット (ラベルより先に描画)
      ctx.fillStyle = 'rgba(234, 232, 225, 0.035)';
      ctx.fillRect(52, y110, W - 64, y85 - y110);
      ctx.fillStyle = '#141413';
      ctx.fillRect(52, y0, W - 64, H - y0);

      ctx.font = '11px JetBrains Mono, monospace';
      [120, 100, 80, 50, 0].forEach(alt => {
        const y = altToY(alt);
        ctx.strokeStyle = alt === 100 ? 'rgba(224, 122, 56, 0.28)' : 'rgba(234, 232, 225, 0.08)';
        ctx.setLineDash(alt === 0 ? [] : [4, 4]);
        ctx.beginPath();
        ctx.moveTo(52, y);
        ctx.lineTo(W - 12, y);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = alt === 100 ? '#E07A38' : '#9E9B93';
        ctx.textAlign = 'right';
        ctx.fillText(alt === 0 ? '0 km' : `${alt} km`, 46, y + 4);
      });

      const nowRadiant = meteorComputeGeminidsRadiant(new Date());
      const radCap = document.getElementById('meteorRadiantCaption');
      if (radCap) {
        const stateText = nowRadiant.elDeg >= 60 ? '天頂付近'
          : nowRadiant.elDeg >= 10 ? '上昇中'
          : '地平線下';
        radCap.textContent = `ふたご座放射点 仰角 ${nowRadiant.elDeg.toFixed(1)}° / 方位 ${nowRadiant.azDeg.toFixed(0)}° (${stateText}) · 物理モデル再現`;
      }

      const activeRad = meteorAnimState ? meteorAnimState.radiant : nowRadiant;
      if (activeRad.elDeg > 0) {
        const rx = 68 + (activeRad.azDeg / 360) * (W - 140);
        const ry = 22 + (1 - Math.min(90, activeRad.elDeg) / 90) * (y85 - 26);
        ctx.strokeStyle = 'rgba(212, 160, 57, 0.65)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.arc(rx, ry, 6, 0, Math.PI * 2);
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(rx - 10, ry); ctx.lineTo(rx + 10, ry);
        ctx.moveTo(rx, ry - 10); ctx.lineTo(rx, ry + 10);
        ctx.stroke();
        ctx.fillStyle = '#D4A039';
        ctx.textAlign = 'left';
        ctx.fillText('ふたご座放射点', rx + 12, ry + 4);
      }

      if (!meteorAnimState) {
        ctx.fillStyle = '#9E9B93';
        ctx.font = '12px JetBrains Mono, monospace';
        ctx.textAlign = 'center';
        ctx.fillText('高度 85–110 km 監視中 · 下の一覧から選択または新着を待機', W / 2, (y110 + y85) / 2 + 4);
        return;
      }

      const ev = meteorAnimState.event;
      const dur = Math.max(0.25, Number(ev.duration_sec || 0.4));
      const isPlaying = cursor ? cursor.isPlaying : false;
      const tRel = cursor ? cursor.tRel : dur;
      const progress = cursor ? cursor.progress : 1.0;
      const sample = isPlaying
        ? meteorSampleEnvelopeAt(meteorAnimState, tRel)
        : { snr: Number(ev.max_snr_db || 15), offsetHz: Number(ev.peak_offset_hz || 0), intensity: 0.65 };

      const angleRad = meteorAnimState.steepnessDeg * Math.PI / 180;
      const startY = altToY(122);
      const endY = altToY(ev.echo_class === 'LONG_OVERDENSE' ? 80 : 88);
      const dropH = endY - startY;
      const horizRun = (dropH / Math.max(0.35, Math.tan(angleRad))) * meteorAnimState.dirSign;
      const centerX = 148 + meteorAnimState.seedFrac * (W - 310);
      const x0 = centerX - horizRun * 0.5;
      const y0m = startY;
      const x1 = centerX + horizRun * 0.5;
      const y1m = endY;

      // tRel = -0.15s から突入開始し、約 0.45s で高度 122km -> 88km を駆け抜ける
      const entryDur = ev.echo_class === 'HEAD_ECHO_CANDIDATE' ? 0.32 : 0.46;
      const elapsedFromEntry = tRel + 0.15;
      const headProg = isPlaying ? Math.max(0, Math.min(1, elapsedFromEntry / entryDur)) : 1.0;
      const fadeOut = isPlaying
        ? (elapsedFromEntry < 0 ? 0 : Math.max(0.35, 1 - Math.max(0, tRel - dur) / 1.2))
        : 0.55; // 再生終了後も軌跡がはっきり視認できる明るさを保持

      const windElapsed = isPlaying ? Math.max(0, elapsedFromEntry) : Math.min(2.6, dur + 0.4);
      const windAmp = Math.min(30, Math.abs(sample.offsetHz) * 0.07 + (ev.echo_class === 'LONG_OVERDENSE' ? windElapsed * 5.2 : windElapsed * 1.5));
      const segments = 28;
      const maxSeg = Math.max(2, Math.floor(segments * headProg));
      const baseAlpha = Math.min(1, (0.38 + 0.62 * sample.intensity) * fadeOut);
      const trailColor = ev.echo_class === 'LONG_OVERDENSE'
        ? `rgba(212, 160, 57, ${baseAlpha.toFixed(3)})`
        : ev.echo_class === 'HEAD_ECHO_CANDIDATE'
        ? `rgba(201, 83, 75, ${baseAlpha.toFixed(3)})`
        : `rgba(92, 158, 173, ${baseAlpha.toFixed(3)})`;

      if (headProg > 0.01) {
        ctx.save();
        // 外側の拡散プラズマ柱
        ctx.strokeStyle = trailColor;
        ctx.lineWidth = (ev.echo_class === 'LONG_OVERDENSE' ? 6.0 : 4.2) + Math.min(6, windElapsed * 1.4) * sample.intensity;
        ctx.lineCap = 'round';
        ctx.beginPath();
        for (let i = 0; i <= maxSeg; i++) {
          const u = i / segments;
          const age = Math.max(0, windElapsed - u * entryDur);
          const sway = Math.sin(u * Math.PI * 2.5 + windElapsed * 1.5) * windAmp * Math.min(1, age * 0.7) * Math.sin(u * Math.PI);
          const px = x0 + (x1 - x0) * u + sway;
          const py = y0m + (y1m - y0m) * u;
          if (i === 0) ctx.moveTo(px, py);
          else ctx.lineTo(px, py);
        }
        ctx.stroke();

        // 中心の白熱コア
        ctx.strokeStyle = `rgba(234, 232, 225, ${(baseAlpha * 0.92).toFixed(3)})`;
        ctx.lineWidth = isPlaying ? 2.0 : 1.4;
        ctx.stroke();

        // 突入中の流星ヘッド (2層ハロー + 白熱コア)
        if (isPlaying && headProg > 0 && headProg < 1) {
          const hx = x0 + (x1 - x0) * headProg;
          const hy = y0m + (y1m - y0m) * headProg;
          ctx.fillStyle = `rgba(224, 122, 56, ${(0.35 + 0.35 * sample.intensity).toFixed(3)})`;
          ctx.beginPath();
          ctx.arc(hx, hy, 12 + 5 * sample.intensity, 0, Math.PI * 2);
          ctx.fill();
          ctx.fillStyle = '#EAE8E1';
          ctx.beginPath();
          ctx.arc(hx, hy, 4.5 + 2.8 * sample.intensity, 0, Math.PI * 2);
          ctx.fill();
        }

        // ピーク発光コールアウト (視認性向上)
        if (headProg >= 0.45) {
          const midPx = (x0 + x1) / 2;
          const midPy = (y0m + y1m) / 2;
          ctx.fillStyle = isPlaying ? '#EAE8E1' : '#9E9B93';
          ctx.font = '10.5px JetBrains Mono, monospace';
          ctx.textAlign = 'left';
          ctx.fillText(`PEAK ${Number(ev.max_snr_db || 0).toFixed(1)} dB`, midPx + 14, midPy);
        }
        ctx.restore();
      } else if (isPlaying) {
        ctx.fillStyle = '#9E9B93';
        ctx.font = '11px JetBrains Mono, monospace';
        ctx.textAlign = 'center';
        ctx.fillText(`突入直前 (${tRel.toFixed(2)} s)...`, W / 2, (y110 + y85) / 2 + 4);
      }

      // 静かな右上テレメトリ枠
      ctx.fillStyle = 'rgba(20, 20, 19, 0.88)';
      ctx.fillRect(W - 224, 12, 212, 64);
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.16)';
      ctx.lineWidth = 1;
      ctx.strokeRect(W - 224, 12, 212, 64);
      ctx.font = '11px JetBrains Mono, monospace';
      ctx.textAlign = 'left';
      ctx.fillStyle = '#EAE8E1';
      ctx.fillText(`${ev.station_name || ev.station_id} (${ev.callsign || ''})`, W - 214, 29);
      ctx.fillStyle = '#9E9B93';
      ctx.fillText(isPlaying ? `t ${tRel >= 0 ? '+' : ''}${tRel.toFixed(2)} s · SNR ${sample.snr.toFixed(1)} dB` : `最大 ${Number(ev.max_snr_db || 0).toFixed(1)} dB · 持続 ${dur.toFixed(2)} s`, W - 214, 47);
      ctx.fillStyle = '#E07A38';
      ctx.fillText(`Δf ${sample.offsetHz >= 0 ? '+' : ''}${sample.offsetHz.toFixed(1)} Hz · ${meteorReplaySpeed.toFixed(1)}x`, W - 214, 65);

      // Canvas 最下端のリプレイ進行バー
      ctx.fillStyle = 'rgba(234, 232, 225, 0.08)';
      ctx.fillRect(0, H - 3, W, 3);
      ctx.fillStyle = '#E07A38';
      ctx.fillRect(0, H - 3, W * progress, 3);
    }

    function meteorColorRamp(norm) {
      const v = Math.max(0, Math.min(1, norm));
      // Warm Graphite (#0E0E0D) -> Deep Teal -> Amber -> Warm White
      if (v < 0.25) {
        const t = v / 0.25;
        return [Math.round(14 + 14 * t), Math.round(14 + 34 * t), Math.round(13 + 45 * t)];
      } else if (v < 0.58) {
        const t = (v - 0.25) / 0.33;
        return [Math.round(28 + 64 * t), Math.round(48 + 110 * t), Math.round(58 + 115 * t)];
      } else if (v < 0.84) {
        const t = (v - 0.58) / 0.26;
        return [Math.round(92 + 120 * t), Math.round(158 + 2 * t), Math.round(173 - 116 * t)];
      } else {
        const t = (v - 0.84) / 0.16;
        return [Math.round(212 + 22 * t), Math.round(160 + 72 * t), Math.round(57 + 168 * t)];
      }
    }

    function meteorFormatJst(isoStr) {
      if (!isoStr) return '--';
      const d = new Date(isoStr);
      if (isNaN(d.getTime())) return isoStr;
      return d.toLocaleString('ja-JP', {
        timeZone: 'Asia/Tokyo',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
      });
    }

    function meteorClassBadgeHtml(cls, compact = false) {
      if (cls === 'LONG_OVERDENSE') {
        return `<span class="meteor-badge meteor-badge-long">${compact ? '長' : '長・オーバーデンス'}</span>`;
      }
      if (cls === 'HEAD_ECHO_CANDIDATE') {
        return `<span class="meteor-badge meteor-badge-head">${compact ? 'ヘッド' : 'ヘッドエコー候補'}</span>`;
      }
      return `<span class="meteor-badge meteor-badge-short">${compact ? '短' : '短・アンダーデンス'}</span>`;
    }

    function meteorUpdateGeminidsCountdown() {
      const el = document.getElementById('meteorKpiGeminids');
      if (!el) return;
      const peakMs = Date.parse('2026-12-14T23:00:00+09:00');
      const diffSec = Math.round((peakMs - Date.now()) / 1000);
      const absSec = Math.abs(diffSec);
      const days = Math.floor(absSec / 86400);
      const hrs = Math.floor((absSec % 86400) / 3600);
      const mins = Math.floor((absSec % 3600) / 60);
      const pad2 = (n) => String(n).padStart(2, '0');
      el.textContent = diffSec > 0 ? `${days}d ${pad2(hrs)}h ${pad2(mins)}m` : `+${days}d ${pad2(hrs)}h`;
    }

    function meteorBuildObservationsUrl() {
      const params = new URLSearchParams();
      if (meteorFilterDate) {
        params.set('date', meteorFilterDate);
        params.set('limit', '300');
      }
      if (meteorFilterStartHour !== '') {
        params.set('start_hour', meteorFilterStartHour);
      }
      if (meteorFilterEndHour !== '') {
        params.set('end_hour', meteorFilterEndHour);
      }
      const qs = params.toString();
      return qs ? `/api/meteor-observations?${qs}` : '/api/meteor-observations';
    }

    function meteorRenderTimeFilterControls(data) {
      const dateSel = document.getElementById('meteorDateSelect');
      const dates = data.available_dates || [];
      if (dateSel) {
        const currentVal = meteorFilterDate;
        const options = ['<option value="">最新120件 (自動)</option>'];
        dates.forEach(d => {
          const val = d.date_jst || '';
          const cnt = d.count || 0;
          const selected = val === currentVal ? ' selected' : '';
          options.push(`<option value="${val}"${selected}>${val} (${cnt}件)</option>`);
        });
        dateSel.innerHTML = options.join('');
        dateSel.value = currentVal;
      }

      const startSel = document.getElementById('meteorStartHourSelect');
      const endSel = document.getElementById('meteorEndHourSelect');
      if (startSel) startSel.value = meteorFilterStartHour;
      if (endSel) endSel.value = meteorFilterEndHour;

      const summaryEl = document.getElementById('meteorFilterSummary');
      const af = data.applied_filter || {};
      if (summaryEl) {
        if (meteorFilterDate) {
          const hRange = (meteorFilterStartHour !== '' || meteorFilterEndHour !== '')
            ? ` ${meteorFilterStartHour !== '' ? String(meteorFilterStartHour).padStart(2, '0') : '00'}:00–${meteorFilterEndHour !== '' ? String(meteorFilterEndHour).padStart(2, '0') : '24'}:00`
            : ' 全時間';
          summaryEl.textContent = `${meteorFilterDate}${hRange} · 該当 ${af.matched_total != null ? af.matched_total : (data.events || []).length}件`;
        } else {
          summaryEl.textContent = `全期間から最新 ${(data.events || []).length}件を表示中`;
        }
      }

      const recBar = document.getElementById('meteorRecommendedBar');
      const recs = data.recommended_sets || [];
      if (recBar) {
        if (recs.length === 0) {
          recBar.innerHTML = '<span class="mono-num" style="font-size:0.72rem; color:var(--text-muted);">おすすめ候補はまだありません</span>';
        } else {
          recBar.innerHTML = recs.map(r => {
            const isActive = (
              meteorFilterDate === r.date_jst &&
              String(meteorFilterStartHour) === String(r.start_hour) &&
              String(meteorFilterEndHour) === String(r.end_hour)
            );
            return `<button type="button" class="meteor-rec-chip mono-num${isActive ? ' active' : ''}" title="クリックでこの時間帯を表示し、まとめて GIF 選択します" onclick="meteorApplyRecommendedSet('${r.date_jst}', ${r.start_hour}, ${r.end_hour})"><span class="meteor-rec-tag">${r.tag}</span><span>${r.label}</span><span style="color:var(--text-secondary);">(${r.event_count}件)</span></button>`;
          }).join('');
        }
      }
    }

    function meteorApplyTimeFilter() {
      const dateSel = document.getElementById('meteorDateSelect');
      const startSel = document.getElementById('meteorStartHourSelect');
      const endSel = document.getElementById('meteorEndHourSelect');
      meteorFilterDate = dateSel ? dateSel.value : '';
      meteorFilterStartHour = startSel ? startSel.value : '';
      meteorFilterEndHour = endSel ? endSel.value : '';
      if (meteorFilterStartHour !== '' && meteorFilterEndHour !== '' && Number(meteorFilterEndHour) <= Number(meteorFilterStartHour)) {
        meteorFilterEndHour = String(Math.min(24, Number(meteorFilterStartHour) + 1));
        if (endSel) endSel.value = meteorFilterEndHour;
      }
      meteorGifSelectedKeys.clear();
      meteorFetchObservations(false);
    }

    function meteorResetTimeFilter() {
      meteorFilterDate = '';
      meteorFilterStartHour = '';
      meteorFilterEndHour = '';
      meteorGifSelectedKeys.clear();
      meteorFetchObservations(false);
    }

    function meteorApplyRecommendedSet(dateJst, startHour, endHour) {
      meteorFilterDate = String(dateJst || '');
      meteorFilterStartHour = String(startHour);
      meteorFilterEndHour = String(endHour);
      meteorGifSelectedKeys.clear();
      meteorFetchObservations(true);
    }

    async function meteorFetchObservations(autoSelectForGif = false) {
      meteorUpdateGeminidsCountdown();
      meteorBindAudioControls();
      try {
        const res = await fetch(meteorBuildObservationsUrl());
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        meteorCachedData = data;
        meteorRenderTimeFilterControls(data);
        meteorRenderDashboard(data);
        if (autoSelectForGif) {
          meteorSelectAllForGif();
        }
        const upd = document.getElementById('meteorLastUpdated');
        if (upd) {
          upd.textContent = meteorFormatJst(new Date().toISOString()) + ' JST';
        }
      } catch (err) {
        const upd = document.getElementById('meteorLastUpdated');
        if (upd) upd.textContent = '取得エラー: ' + err.message;
      }
    }

    function meteorRenderDashboard(data) {
      const events = data.events || [];
      const counts = data.counts || {};
      const total = counts.total || events.length || 0;
      const cShort = counts.short_underdense || 0;
      const cLong = counts.long_overdense || 0;
      const cHead = counts.head_echo_candidate || 0;

      const elTotal = document.getElementById('meteorKpiTotal');
      const elBreak = document.getElementById('meteorKpiBreakdown');
      const elPeak = document.getElementById('meteorKpiPeak');
      const elLongest = document.getElementById('meteorKpiLongest');
      const elStatus = document.getElementById('meteorKpiStatus');
      const elFloor = document.getElementById('meteorKpiFloor');

      if (elTotal) elTotal.textContent = String(total);
      if (elBreak) elBreak.textContent = `短 ${cShort} · 長 ${cLong} · ヘッド ${cHead}`;

      let maxSnr = null;
      let maxDur = null;
      events.forEach(ev => {
        if (ev.max_snr_db != null && (maxSnr === null || ev.max_snr_db > maxSnr)) maxSnr = ev.max_snr_db;
        if (ev.duration_sec != null && (maxDur === null || ev.duration_sec > maxDur)) maxDur = ev.duration_sec;
      });
      if (elPeak) elPeak.textContent = maxSnr !== null ? `${maxSnr.toFixed(1)} dB` : '-- dB';
      if (elLongest) elLongest.textContent = maxDur !== null ? `最長持続 ${maxDur.toFixed(2)} s` : '最長持続 -- s';

      const latestSum = data.latest_summary || null;
      if (latestSum && latestSum.stations && latestSum.stations.length > 0) {
        const avgFloor = latestSum.stations.reduce((acc, s) => acc + Number(s.avg_noise_floor_db || 0), 0) / latestSum.stations.length;
        if (elStatus) elStatus.textContent = `${latestSum.stations.length}局 稼働中`;
        if (elFloor) elFloor.textContent = `53.350 MHz · 平均フロア ${avgFloor.toFixed(1)} dB`;
      } else {
        if (elStatus) elStatus.textContent = total > 0 ? '受信中' : 'サマリ待機';
        if (elFloor) elFloor.textContent = '53.350 MHz · 1.024 MSPS';
      }

      meteorRenderFluxChart(data.hourly_flux || []);
      meteorRenderStationTabs(latestSum);
      meteorRenderRollingWaterfall(latestSum);
      meteorRenderEventList();
      meteorUpdateGlobalInsight(events, latestSum);

      let newlyArrived = null;
      if (meteorInitializedKnown) {
        for (const ev of events) {
          if (ev.event_id && !meteorKnownEventIds.has(ev.event_id)) {
            newlyArrived = ev;
            break;
          }
        }
      }
      events.forEach(ev => { if (ev.event_id) meteorKnownEventIds.add(ev.event_id); });
      meteorInitializedKnown = true;

      if (newlyArrived && newlyArrived.s3_key) {
        meteorSelectEvent(encodeURIComponent(newlyArrived.s3_key), meteorAutoSoundEnabled);
      } else if (data.latest_event && (!meteorSelectedEventKey || !events.some(e => e.s3_key === meteorSelectedEventKey))) {
        meteorSelectedEventKey = data.latest_event.s3_key || null;
        meteorRenderEventDetail(data.latest_event, false);
      }
    }

    function meteorBuildContinuousHourly(hourly) {
      const map = new Map();
      (hourly || []).forEach(h => map.set(h.hour_jst, h));
      const nowJstMs = Date.now() + 9 * 3600 * 1000;
      const nowHourFloor = Math.floor(nowJstMs / 3600000) * 3600000;
      let startMs = nowHourFloor - 11 * 3600000;
      if (hourly && hourly.length > 0) {
        const firstIso = hourly[0].hour_jst.replace(' ', 'T') + ':00Z';
        const parsed = Date.parse(firstIso);
        if (!isNaN(parsed)) {
          startMs = Math.min(startMs, parsed);
          startMs = Math.max(startMs, nowHourFloor - 23 * 3600000);
        }
      }
      const out = [];
      for (let t = startMs; t <= nowHourFloor; t += 3600000) {
        const d = new Date(t);
        const key = `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}-${String(d.getUTCDate()).padStart(2, '0')} ${String(d.getUTCHours()).padStart(2, '0')}:00`;
        const hit = map.get(key);
        out.push({
          hour_jst: key,
          short_underdense: hit ? (hit.short_underdense || 0) : 0,
          long_overdense: hit ? (hit.long_overdense || 0) : 0,
          head_echo_candidate: hit ? (hit.head_echo_candidate || 0) : 0,
        });
      }
      return out;
    }

    function meteorRenderFluxChart(hourly) {
      const canvas = document.getElementById('meteorFluxCanvas');
      if (!canvas) return;
      const { ctx, W, H } = meteorSetupCanvas(canvas, 640, 220);
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      const padL = 40, padR = 16, padT = 16, padB = 32;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const series = meteorBuildContinuousHourly(hourly);

      let maxVal = 4;
      series.forEach(h => {
        const sum = h.short_underdense + h.long_overdense + h.head_echo_candidate;
        if (sum > maxVal) maxVal = sum;
      });
      maxVal = Math.ceil(maxVal * 1.2);

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.07)';
      ctx.lineWidth = 1;
      ctx.font = '11px JetBrains Mono, monospace';
      for (let g = 0; g <= 4; g++) {
        const y = padT + (plotH * g) / 4;
        ctx.beginPath();
        ctx.moveTo(padL, y);
        ctx.lineTo(W - padR, y);
        ctx.stroke();
        const labelVal = Math.round(maxVal * (1 - g / 4));
        ctx.fillStyle = '#9E9B93';
        ctx.textAlign = 'right';
        ctx.fillText(String(labelVal), padL - 8, y + 4);
      }

      const step = plotW / Math.max(1, series.length);
      const barW = Math.max(6, Math.min(22, step * 0.56));

      series.forEach((h, i) => {
        const x = padL + i * step + (step - barW) / 2;
        let curY = padT + plotH;
        const drawSeg = (cnt, color) => {
          if (cnt <= 0) return;
          const bh = (cnt / maxVal) * plotH;
          curY -= bh;
          ctx.fillStyle = color;
          ctx.fillRect(x, curY, barW, bh);
        };
        drawSeg(h.short_underdense, '#5c9ead');
        drawSeg(h.long_overdense, '#D4A039');
        drawSeg(h.head_echo_candidate, '#C9534B');

        if (h.hour_jst === '2026-12-14 23:00') {
          ctx.strokeStyle = '#E07A38';
          ctx.setLineDash([4, 3]);
          ctx.beginPath();
          ctx.moveTo(x + barW / 2, padT);
          ctx.lineTo(x + barW / 2, padT + plotH);
          ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = '#E07A38';
          ctx.textAlign = 'center';
          ctx.fillText('極大', x + barW / 2, padT - 4);
        }

        const labelStep = Math.max(1, Math.ceil(series.length / 6));
        if (i % labelStep === 0 || i === series.length - 1) {
          ctx.fillStyle = '#9E9B93';
          ctx.textAlign = 'center';
          const shortLbl = h.hour_jst.slice(11, 13) + 'h';
          ctx.fillText(shortLbl, x + barW / 2, H - 10);
        }
      });
    }

    function meteorRenderStationTabs(latestSum) {
      const wrap = document.getElementById('meteorStationTabs');
      if (!wrap) return;
      const stations = (latestSum && latestSum.stations) ? latestSum.stations : [
        { station_id: 'otsu', callsign: 'JE3AKE', station_name: '大津' },
        { station_id: 'toyokawa', callsign: 'JA2SDA', station_name: '豊川' },
        { station_id: 'higashimurayama', callsign: 'JJ1RLQ', station_name: '東村山' },
        { station_id: 'kashiwa', callsign: 'JS1TYO/1', station_name: '柏' },
      ];
      if (!stations.some(s => s.station_id === meteorSelectedStation)) {
        meteorSelectedStation = stations[0].station_id;
      }
      wrap.innerHTML = stations.map(s => {
        const active = s.station_id === meteorSelectedStation ? ' active' : '';
        const shortName = (meteorGeoStations[s.station_id] && meteorGeoStations[s.station_id].short) || s.station_name;
        return `<button type="button" class="meteor-station-btn${active}" title="${s.station_name} (${s.callsign})" onclick="meteorSelectStation('${s.station_id}')">${shortName}</button>`;
      }).join('');
    }

    function meteorSelectStation(stId) {
      meteorSelectedStation = stId;
      if (meteorCachedData) {
        meteorRenderStationTabs(meteorCachedData.latest_summary);
        meteorRenderRollingWaterfall(meteorCachedData.latest_summary);
      }
    }

    function meteorRenderRollingWaterfall(latestSum) {
      const canvas = document.getElementById('meteorRollingCanvas');
      const metaEl = document.getElementById('meteorRollingMeta');
      if (!canvas) return;
      const { ctx, W, H } = meteorSetupCanvas(canvas, 600, 220);
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      if (!latestSum || !latestSum.stations) {
        ctx.fillStyle = '#9E9B93';
        ctx.font = '12px JetBrains Mono, monospace';
        ctx.textAlign = 'center';
        ctx.fillText('10分間ウォーターフォール待機中', W / 2, H / 2);
        return;
      }

      const st = latestSum.stations.find(s => s.station_id === meteorSelectedStation) || latestSum.stations[0];
      const grid = (st && st.rolling_waterfall_db) ? st.rolling_waterfall_db : [];
      if (grid.length === 0 || grid[0].length === 0) {
        ctx.fillStyle = '#9E9B93';
        ctx.font = '12px JetBrains Mono, monospace';
        ctx.textAlign = 'center';
        ctx.fillText('スペクトルデータなし', W / 2, H / 2);
        return;
      }

      const padL = 56, padR = 12, padT = 12, padB = 28;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const nCols = grid.length;
      const nBins = grid[0].length;

      const offCanvas = document.createElement('canvas');
      offCanvas.width = nCols;
      offCanvas.height = nBins;
      const offCtx = offCanvas.getContext('2d');
      const img = offCtx.createImageData(nCols, nBins);
      for (let t = 0; t < nCols; t++) {
        const row = grid[t];
        for (let b = 0; b < nBins; b++) {
          const norm = (row[b] - 2.0) / 18.0;
          const [r, g, bl] = meteorColorRamp(norm);
          const yIdx = nBins - 1 - b;
          const p = (yIdx * nCols + t) * 4;
          img.data[p] = r;
          img.data[p + 1] = g;
          img.data[p + 2] = bl;
          img.data[p + 3] = 255;
        }
      }
      offCtx.putImageData(img, 0, 0);
      ctx.imageSmoothingEnabled = false;
      ctx.drawImage(offCanvas, padL, padT, plotW, plotH);

      const midY = padT + plotH / 2;
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.2)';
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, midY);
      ctx.lineTo(padL + plotW, midY);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = '#9E9B93';
      ctx.font = '11px JetBrains Mono, monospace';
      ctx.textAlign = 'right';
      ctx.fillText('+600Hz', padL - 6, padT + 10);
      ctx.fillText('0Hz', padL - 6, midY + 4);
      ctx.fillText('-600Hz', padL - 6, padT + plotH);

      ctx.textAlign = 'left';
      ctx.fillText(meteorFormatJst(latestSum.window_start_utc).slice(6), padL, H - 8);
      ctx.textAlign = 'right';
      ctx.fillText(meteorFormatJst(latestSum.window_end_utc).slice(6), padL + plotW, H - 8);

      if (metaEl) {
        metaEl.textContent = `${st.station_name} (${st.callsign} · ${(st.nominal_freq_hz / 1e6).toFixed(4)} MHz) · フロア ${Number(st.avg_noise_floor_db).toFixed(1)} dB · 最大 ${Number(st.max_snr_db).toFixed(1)} dB`;
      }
    }

    function meteorRenderEventList() {
      const container = document.getElementById('meteorEventList');
      const indexMeta = document.getElementById('meteorEventIndexMeta');
      const prevBtn = document.getElementById('meteorPrevBtn');
      const nextBtn = document.getElementById('meteorNextBtn');
      if (!container) return;
      const filtered = meteorGetFilteredEvents();
      const selIdx = filtered.findIndex(e => e.s3_key === meteorSelectedEventKey);

      if (indexMeta) {
        indexMeta.textContent = filtered.length > 0 ? `${selIdx >= 0 ? selIdx + 1 : 1} / ${filtered.length}` : '0 / 0';
      }
      if (prevBtn) prevBtn.disabled = filtered.length === 0 || selIdx <= 0;
      if (nextBtn) nextBtn.disabled = filtered.length === 0 || selIdx < 0 || selIdx >= filtered.length - 1;

      if (filtered.length === 0) {
        container.innerHTML = '<div style="color:var(--text-muted); font-size:0.8rem; padding:12px;">該当する流星エコーはまだありません</div>';
        return;
      }

      container.innerHTML = filtered.map(ev => {
        const active = ev.s3_key === meteorSelectedEventKey ? ' active' : '';
        const checked = meteorGifSelectedKeys.has(ev.s3_key) ? ' checked' : '';
        const shortName = (meteorGeoStations[ev.station_id] && meteorGeoStations[ev.station_id].short) || ev.station_name || ev.station_id;
        return `
          <div class="meteor-event-item${active}" onclick="meteorSelectEvent('${encodeURIComponent(ev.s3_key)}')">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;">
              <div style="display:flex; align-items:center; gap:6px; min-width:0;">
                <input type="checkbox" class="meteor-event-check" aria-label="GIF対象に含める"${checked} onclick="event.stopPropagation(); meteorToggleGifSelect('${encodeURIComponent(ev.s3_key)}', this.checked)">
                <span class="mono-num" style="font-size:0.78rem; font-weight:500; color:var(--text-primary); white-space:nowrap;">${meteorFormatJst(ev.detected_at_utc)}</span>
              </div>
              ${meteorClassBadgeHtml(ev.echo_class, true)}
            </div>
            <div class="mono-num" style="font-size:0.74rem; color:var(--text-secondary); display:flex; justify-content:space-between; align-items:center; gap:8px; padding-left:20px;">
              <span style="white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${shortName} (${ev.callsign || ''})</span>
              <span style="white-space:nowrap; flex-shrink:0;">${Number(ev.max_snr_db).toFixed(1)} dB · ${Number(ev.duration_sec).toFixed(2)} s</span>
            </div>
          </div>
        `;
      }).join('');
      meteorUpdateGifSelectionMeta();
    }

    function meteorResolveGifProfile(eventCount, mode) {
      if (mode === 'high') {
        return { width: 800, height: 450, framesPerEvent: 18, frameDelayMs: 90, endDelayMs: 360, label: '標準高画質' };
      }
      if (mode === 'compact') {
        return { width: 640, height: 360, framesPerEvent: 9, frameDelayMs: 95, endDelayMs: 280, label: 'ロング軽量' };
      }
      if (mode === 'fast') {
        return { width: 520, height: 292, framesPerEvent: 6, frameDelayMs: 90, endDelayMs: 220, label: '超ロング高速' };
      }
      // auto: 件数に応じて自動的に画質・フレーム数を最適化
      if (eventCount <= 15) {
        return { width: 800, height: 450, framesPerEvent: 18, frameDelayMs: 90, endDelayMs: 360, label: '自動: 標準高画質' };
      }
      if (eventCount <= 35) {
        return { width: 640, height: 360, framesPerEvent: 10, frameDelayMs: 95, endDelayMs: 280, label: '自動: ロング軽量' };
      }
      return { width: 520, height: 292, framesPerEvent: 7, frameDelayMs: 90, endDelayMs: 220, label: '自動: 超ロング高速' };
    }

    function meteorUpdateGifSelectionMeta() {
      const meta = document.getElementById('meteorGifCountMeta');
      const btn = document.getElementById('meteorGifExportBtn');
      const qualSel = document.getElementById('meteorGifQualitySelect');
      const filtered = meteorGetFilteredEvents();
      const validSet = new Set(filtered.map(e => e.s3_key));
      let count = 0;
      meteorGifSelectedKeys.forEach(k => { if (validSet.has(k)) count++; });
      const targetN = count > 0 ? Math.min(METEOR_GIF_MAX_EVENTS, count) : Math.min(5, filtered.length);
      const prof = meteorResolveGifProfile(targetN, qualSel ? qualSel.value : 'auto');
      if (meta) {
        if (count > 0) {
          meta.textContent = `${count}件選択中 (最大${METEOR_GIF_MAX_EVENTS}件 · ${prof.width}×${prof.height})`;
          meta.style.color = 'var(--accent)';
        } else {
          meta.textContent = targetN > 0 ? `未選択 (最新${targetN}件で出力)` : 'イベント待機中';
          meta.style.color = 'var(--text-muted)';
        }
      }
      if (btn) {
        btn.disabled = filtered.length === 0;
        btn.textContent = count > 0 ? `選択した ${targetN}件を GIF 保存` : 'まとめ GIF を生成して保存';
      }
    }

    function meteorToggleGifSelect(encodedKey, isChecked) {
      const key = decodeURIComponent(encodedKey);
      if (isChecked) {
        if (meteorGifSelectedKeys.size >= METEOR_GIF_MAX_EVENTS) {
          meteorRenderEventList();
          return;
        }
        meteorGifSelectedKeys.add(key);
      } else {
        meteorGifSelectedKeys.delete(key);
      }
      meteorUpdateGifSelectionMeta();
    }

    function meteorSelectTopForGif(limit) {
      const filtered = meteorGetFilteredEvents();
      meteorGifSelectedKeys.clear();
      filtered.slice(0, Math.min(METEOR_GIF_MAX_EVENTS, limit)).forEach(e => {
        if (e.s3_key) meteorGifSelectedKeys.add(e.s3_key);
      });
      meteorRenderEventList();
    }

    function meteorSelectAllForGif() {
      const filtered = meteorGetFilteredEvents();
      meteorGifSelectedKeys.clear();
      filtered.slice(0, METEOR_GIF_MAX_EVENTS).forEach(e => {
        if (e.s3_key) meteorGifSelectedKeys.add(e.s3_key);
      });
      meteorRenderEventList();
    }

    function meteorClearGifSelection() {
      meteorGifSelectedKeys.clear();
      meteorRenderEventList();
    }

    function meteorCancelDigestGif() {
      meteorGifCancelRequested = true;
    }

    async function meteorSelectEvent(encodedKey, playSound = false) {
      const key = decodeURIComponent(encodedKey);
      meteorSelectedEventKey = key;
      meteorRenderEventList();
      try {
        const res = await fetch('/api/meteor-event?key=' + encodeURIComponent(key));
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const ev = await res.json();
        meteorRenderEventDetail(ev, playSound);
      } catch (err) {
        const meta = document.getElementById('meteorDetailMeta');
        if (meta) meta.textContent = '読み込み失敗: ' + err.message;
      }
    }

    function meteorRenderEventDetail(ev, playSound = false) {
      meteorCurrentEventDetail = ev;
      meteorBindAudioControls();
      const titleEl = document.getElementById('meteorDetailTitle');
      const badgeEl = document.getElementById('meteorDetailBadge');
      const metaEl = document.getElementById('meteorDetailMeta');
      const audioEl = document.getElementById('meteorEventAudio');
      const playBtn = document.getElementById('meteorAudioPlayBtn');
      const dlLink = document.getElementById('meteorAudioDownload');
      const fill = document.getElementById('meteorAudioSeekFill');
      const timeEl = document.getElementById('meteorAudioTime');

      if (titleEl) {
        titleEl.textContent = `${ev.station_name || ev.station_id} (${ev.callsign || ''}) · ${meteorFormatJst(ev.detected_at_utc)}`;
      }
      if (badgeEl) {
        badgeEl.innerHTML = meteorClassBadgeHtml(ev.echo_class);
      }
      if (metaEl) {
        const off = Number(ev.peak_offset_hz || 0);
        const offStr = `${off >= 0 ? '+' : ''}${off.toFixed(1)} Hz`;
        metaEl.textContent = `持続 ${Number(ev.duration_sec).toFixed(2)} s · 最大 ${Number(ev.max_snr_db).toFixed(1)} dB (+${Number(ev.max_excess_snr_db).toFixed(1)} dB) · 偏移 ${offStr} · 幅 ${Number(ev.doppler_span_hz).toFixed(1)} Hz`;
      }
      if (audioEl && ev.audio_s3_key) {
        const audioUrl = '/api/meteor-audio?key=' + encodeURIComponent(ev.audio_s3_key);
        if (audioEl.getAttribute('src') !== audioUrl) {
          audioEl.src = audioUrl;
          audioEl.load();
          if (fill) fill.style.width = '0%';
          if (timeEl) timeEl.textContent = '0:00 / 0:00';
        }
        if (playBtn) {
          playBtn.disabled = false;
          playBtn.textContent = '音付きリプレイ';
        }
        if (dlLink) {
          dlLink.href = audioUrl;
          dlLink.style.display = 'inline-block';
        }
      }

      meteorDrawEventWaterfall(ev.waterfall || {});
      meteorDrawEventEnvelope(ev.envelope || {});
      meteorUpdateEventInsight(ev);
      meteorTriggerStageAnimation(ev, playSound);
    }

    function meteorUpdateGlobalInsight(events, latestSum) {
      const purityEl = document.getElementById('meteorPurityMeta');
      const textEl = document.getElementById('meteorGlobalInsightText');
      if (!textEl) return;

      const farIds = new Set(['otsu', 'toyokawa']);
      let farCount = 0;
      let nearCount = 0;
      let otsuCount = 0;
      let toyokawaCount = 0;
      let longCount = 0;
      (events || []).forEach(ev => {
        if (farIds.has(ev.station_id)) {
          farCount += 1;
          if (ev.station_id === 'otsu') otsuCount += 1;
          if (ev.station_id === 'toyokawa') toyokawaCount += 1;
        } else {
          nearCount += 1;
        }
        if (ev.echo_class === 'LONG_OVERDENSE') longCount += 1;
      });

      if (purityEl) {
        purityEl.textContent = `遠距離高純度 ${farCount} 件 (大津 ${otsuCount} / 豊川 ${toyokawaCount}) · 近距離参考 ${nearCount} 件`;
      }

      const nowRad = meteorComputeGeminidsRadiant(new Date());
      const peakMs = Date.parse('2026-12-14T23:00:00+09:00');
      const hoursToPeak = (peakMs - Date.now()) / 3600000;

      let phaseNote = '';
      if (hoursToPeak > 36) {
        phaseNote = `極大の約 ${Math.round(hoursToPeak / 24)} 日前（ベースライン収集期）です。現在の出現数が平常時の散発流星レベルとなり、12/13 夜以降の増加カーブを比較する基準になります。`;
      } else if (hoursToPeak > 6) {
        phaseNote = `極大まであと ${Math.round(hoursToPeak)} 時間（上昇カーブ突入期）です。時間別出現数グラフの立ち上がりと、大津・豊川でのロングエコー増加に注目してください。`;
      } else if (hoursToPeak >= -12) {
        phaseNote = 'ふたご座流星群の極大ピーク帯です。地球が小惑星ファエトンのダスト帯中心を横断しており、高純度な遠距離エコーと長いオーバーデンス反射が集中しやすい時間帯です。';
      } else {
        phaseNote = '極大通過後の急減フェーズです。ふたご座流星群特有の非対称なダスト分布により、極大前より速いペースで出現数が平常レベルへ戻っていきます。';
      }

      const radNote = nowRad.elDeg > 10
        ? `現在ふたご座放射点は仰角 ${nowRad.elDeg.toFixed(0)}° に昇っており、群流星が直接降り注ぐ条件です。`
        : `現在ふたご座放射点は地平線下 (仰角 ${nowRad.elDeg.toFixed(0)}°) のため、いま入るエコーは主に太陽系を漂う散発流星です。`;

      const farNote = farCount > 0
        ? `すでに直接波が届かない遠距離局 (大津・豊川) で ${farCount} 件の前方散乱を捕捉済みです。`
        : '遠距離局 (大津・豊川) での高純度流星エコーを待機中です。';

      textEl.textContent = `${farNote}${radNote}${phaseNote}`;
    }

    function meteorUpdateEventInsight(ev) {
      const scaleEl = document.getElementById('meteorInsightScale');
      const originEl = document.getElementById('meteorInsightOrigin');
      const windEl = document.getElementById('meteorInsightWind');
      if (!scaleEl || !originEl || !windEl || !ev) return;

      const dur = Number(ev.duration_sec || 0);
      const snr = Number(ev.max_snr_db || 0);
      const span = Number(ev.doppler_span_hz || 0);
      const drift = Number(ev.doppler_drift_hz_per_sec || 0);
      const off = Number(ev.peak_offset_hz || 0);
      const st = meteorGeoStations[ev.station_id] || { distKm: 0, far: false, region: '不明' };

      // 1. 電離規模とプラズマ密度
      if (ev.echo_class === 'HEAD_ECHO_CANDIDATE') {
        scaleEl.textContent = `周波数掃引幅 ${span.toFixed(0)} Hz (変化率 ${drift.toFixed(0)} Hz/s) の急峻な偏移を検出。高速突入する流星体先端の球状プラズマ反射、または近接移動体による急速な経路長変化を示唆します。`;
      } else if (ev.echo_class === 'LONG_OVERDENSE') {
        scaleEl.textContent = `持続 ${dur.toFixed(2)} s · 最大 ${snr.toFixed(1)} dB。臨界電子密度 (約 3.5×10¹³ /m³) を超えて金属棒のように全反射するオーバーデンス・エコーで、小石〜豆粒クラスの明るい流星体に相当します。`;
      } else {
        scaleEl.textContent = `持続 ${dur.toFixed(2)} s · 最大 ${snr.toFixed(1)} dB。砂粒クラス (約 1 mm 以下) の流星体によるアンダーデンス・エコーで、電離柱が高度 100 km の大気へ両極性拡散して素早く減衰したことを示します。`;
      }

      // 2. 空域と起源 (遠距離純度 + 検出時刻の放射点仰角)
      const evDate = ev.detected_at_utc ? new Date(ev.detected_at_utc) : new Date();
      const rad = meteorComputeGeminidsRadiant(isNaN(evDate.getTime()) ? new Date() : evDate);
      const pureText = st.far
        ? `距離 ${st.distKm} km の遠距離局のため直接波は届かず流星純度が極めて高く、${st.region} (高度約 100 km) での前方散乱を示唆。`
        : `距離 ${st.distKm} km の近距離局 (${st.region}) のため、高空の流星反射に加えて航空機フラッターや局地フェージングが混入し得ます。`;
      const radText = rad.elDeg > 5
        ? `検出時刻のふたご座放射点は仰角 ${rad.elDeg.toFixed(1)}° にあり、ふたご座流星群の有力候補です。`
        : `検出時刻のふたご座放射点は地平線下 (仰角 ${rad.elDeg.toFixed(1)}°) のため、散発流星 (スポラディック) の可能性が高いです。`;
      originEl.textContent = `${pureText}${radText}`;

      // 3. 超高層風・ドップラー偏移 (53.35 MHz では λ/2 ≈ 2.81 m/s per Hz)
      const windEstMs = Math.abs(span) * 2.81;
      if (span <= 20) {
        windEl.textContent = `ドップラー幅 ${span.toFixed(1)} Hz (FFT 1 ビン相当 · 偏移 ${off >= 0 ? '+' : ''}${off.toFixed(1)} Hz) で極めて安定した反射。短時間のため超高層風による電離柱の歪みはまだ顕著化していません。`;
      } else if (ev.echo_class === 'LONG_OVERDENSE') {
        windEl.textContent = `ドップラー幅 ${span.toFixed(1)} Hz (視線速度換算の目安 約 ${Math.min(180, windEstMs).toFixed(0)} m/s)。高度 100 km の超高層風によって電離柱が流され変形している兆候を読み取れます。`;
      } else {
        windEl.textContent = `ドップラー幅 ${span.toFixed(1)} Hz · 傾き ${drift.toFixed(0)} Hz/s。反射点の急速な移動による経路長変化が捉えられています。`;
      }
    }

    function meteorDrawEventWaterfall(wf, playheadTRel = null) {
      const canvas = document.getElementById('meteorDetailWfCanvas');
      if (!canvas) return;
      const { ctx, W, H } = meteorSetupCanvas(canvas, 560, 148);
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      const grid = wf.snr_grid_db || [];
      const times = wf.t_rel_sec || [];
      const freqs = wf.freq_offset_hz || [];
      if (grid.length === 0 || grid[0].length === 0) {
        ctx.fillStyle = '#9E9B93';
        ctx.font = '12px JetBrains Mono, monospace';
        ctx.textAlign = 'center';
        ctx.fillText('ウォーターフォールデータなし', W / 2, H / 2);
        return;
      }

      const padL = 56, padR = 12, padT = 10, padB = 26;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const nT = grid.length;
      const nF = grid[0].length;
      const cacheKey = `${meteorSelectedEventKey || ''}_${nT}_${nF}`;

      if (meteorWfCacheKey !== cacheKey || !meteorWfCacheCanvas) {
        const off = document.createElement('canvas');
        off.width = nT;
        off.height = nF;
        const offCtx = off.getContext('2d');
        const img = offCtx.createImageData(nT, nF);
        for (let t = 0; t < nT; t++) {
          const row = grid[t];
          for (let f = 0; f < nF; f++) {
            const norm = (row[f] - 1.0) / 21.0;
            const [r, g, b] = meteorColorRamp(norm);
            const yIdx = nF - 1 - f;
            const idx = (yIdx * nT + t) * 4;
            img.data[idx] = r;
            img.data[idx + 1] = g;
            img.data[idx + 2] = b;
            img.data[idx + 3] = 255;
          }
        }
        offCtx.putImageData(img, 0, 0);
        meteorWfCacheKey = cacheKey;
        meteorWfCacheCanvas = off;
      }
      ctx.imageSmoothingEnabled = false;
      ctx.drawImage(meteorWfCacheCanvas, padL, padT, plotW, plotH);

      const midY = padT + plotH / 2;
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.2)';
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(padL, midY);
      ctx.lineTo(padL + plotW, midY);
      ctx.stroke();

      const tMin = times[0] ?? 0;
      const tMax = times[times.length - 1] ?? 1;
      if (tMax > tMin && tMin <= 0 && tMax >= 0) {
        const x0 = padL + ((0 - tMin) / (tMax - tMin)) * plotW;
        ctx.strokeStyle = 'rgba(234, 232, 225, 0.35)';
        ctx.beginPath();
        ctx.moveTo(x0, padT);
        ctx.lineTo(x0, padT + plotH);
        ctx.stroke();
      }
      ctx.setLineDash([]);

      // リプレイ同期プレイヘッド縦線
      if (playheadTRel !== null && tMax > tMin && playheadTRel >= tMin && playheadTRel <= tMax) {
        const xp = padL + ((playheadTRel - tMin) / (tMax - tMin)) * plotW;
        ctx.strokeStyle = '#E07A38';
        ctx.lineWidth = 1.8;
        ctx.beginPath();
        ctx.moveTo(xp, padT);
        ctx.lineTo(xp, padT + plotH);
        ctx.stroke();
        ctx.lineWidth = 1;
      }

      const fMin = freqs[0] ?? -1000;
      const fMax = freqs[freqs.length - 1] ?? 1000;
      ctx.fillStyle = '#9E9B93';
      ctx.font = '10.5px JetBrains Mono, monospace';
      ctx.textAlign = 'right';
      ctx.fillText(`+${Math.round(fMax)}Hz`, padL - 6, padT + 10);
      ctx.fillText('0Hz', padL - 6, midY + 4);
      ctx.fillText(`${Math.round(fMin)}Hz`, padL - 6, padT + plotH);

      ctx.textAlign = 'left';
      ctx.fillText(`${tMin.toFixed(1)} s`, padL, H - 7);
      ctx.textAlign = 'center';
      ctx.fillText('t = 0 s', padL + plotW / 2, H - 7);
      ctx.textAlign = 'right';
      ctx.fillText(`+${tMax.toFixed(1)} s`, padL + plotW, H - 7);
    }

    function meteorDrawEventEnvelope(env, playheadTRel = null) {
      const canvas = document.getElementById('meteorDetailEnvCanvas');
      if (!canvas) return;
      const { ctx, W, H } = meteorSetupCanvas(canvas, 480, 148);
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      const times = env.t_rel_sec || [];
      const snrs = env.snr_db || [];
      const offs = env.peak_offset_hz || [];
      if (times.length < 2) return;

      const padL = 48, padR = 50, padT = 12, padB = 26;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const tMin = times[0];
      const tMax = Math.max(times[times.length - 1], tMin + 0.1);
      const maxSnr = Math.max(20, ...snrs);
      const minSnr = Math.min(4, ...snrs);

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.08)';
      ctx.font = '10.5px JetBrains Mono, monospace';
      for (let g = 0; g <= 3; g++) {
        const y = padT + (plotH * g) / 3;
        ctx.beginPath();
        ctx.moveTo(padL, y);
        ctx.lineTo(W - padR, y);
        ctx.stroke();
        const v = maxSnr - ((maxSnr - minSnr) * g) / 3;
        ctx.fillStyle = '#9E9B93';
        ctx.textAlign = 'right';
        ctx.fillText(`${v.toFixed(0)} dB`, padL - 6, y + 4);
      }

      ctx.strokeStyle = '#5c9ead';
      ctx.lineWidth = 1.75;
      ctx.beginPath();
      times.forEach((t, i) => {
        const x = padL + ((t - tMin) / (tMax - tMin)) * plotW;
        const y = padT + (1 - (snrs[i] - minSnr) / Math.max(1, maxSnr - minSnr)) * plotH;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();

      ctx.fillStyle = '#E07A38';
      times.forEach((t, i) => {
        if ((env.excess_snr_db && env.excess_snr_db[i] >= 3.0) || snrs[i] >= 13.0) {
          const x = padL + ((t - tMin) / (tMax - tMin)) * plotW;
          const clampedOff = Math.max(-1000, Math.min(1000, offs[i] || 0));
          const y = padT + (0.5 - clampedOff / 2000) * plotH;
          ctx.fillRect(x - 2, y - 2, 4, 4);
        }
      });

      // リプレイ同期プレイヘッド縦線
      if (playheadTRel !== null && tMax > tMin && playheadTRel >= tMin && playheadTRel <= tMax) {
        const xp = padL + ((playheadTRel - tMin) / (tMax - tMin)) * plotW;
        ctx.strokeStyle = '#E07A38';
        ctx.lineWidth = 1.8;
        ctx.beginPath();
        ctx.moveTo(xp, padT);
        ctx.lineTo(xp, padT + plotH);
        ctx.stroke();
        ctx.lineWidth = 1;
      }

      ctx.fillStyle = '#E07A38';
      ctx.textAlign = 'left';
      ctx.fillText('+1 kHz', W - padR + 5, padT + 9);
      ctx.fillText('0 Hz', W - padR + 5, padT + plotH / 2 + 4);
      ctx.fillText('-1 kHz', W - padR + 5, padT + plotH);
    }

    // =========================================================================
    // Meteor Digest GIF Exporter (800x450 16:9 Client-side gifenc.js)
    // =========================================================================
    function meteorBuildDigestWfCanvas(wf) {
      const grid = (wf && wf.snr_grid_db) ? wf.snr_grid_db : [];
      if (grid.length === 0 || grid[0].length === 0) return null;
      const nT = grid.length;
      const nF = grid[0].length;
      const off = document.createElement('canvas');
      off.width = nT;
      off.height = nF;
      const offCtx = off.getContext('2d');
      const img = offCtx.createImageData(nT, nF);
      for (let t = 0; t < nT; t++) {
        const row = grid[t];
        for (let f = 0; f < nF; f++) {
          const norm = (row[f] - 1.0) / 21.0;
          const [r, g, b] = meteorColorRamp(norm);
          const yIdx = nF - 1 - f;
          const idx = (yIdx * nT + t) * 4;
          img.data[idx] = r;
          img.data[idx + 1] = g;
          img.data[idx + 2] = b;
          img.data[idx + 3] = 255;
        }
      }
      offCtx.putImageData(img, 0, 0);
      return off;
    }

    function meteorDrawDigestMapPane(ctx, x0, y0, W, H, ev, animMeta, tRel, animIntensity, animProgress, frameStep) {
      ctx.save();
      ctx.translate(x0, y0);
      ctx.beginPath();
      ctx.rect(0, 0, W, H);
      ctx.clip();
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      const lonMin = 134.8, lonMax = 141.6;
      const latMin = 33.4, latMax = 37.6;
      const proj = (lat, lon) => ({
        x: ((lon - lonMin) / (lonMax - lonMin)) * W,
        y: (1 - (lat - latMin) / (latMax - latMin)) * H,
      });

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.05)';
      ctx.lineWidth = 1;
      for (let lon = 135; lon <= 141; lon++) {
        const p1 = proj(latMin, lon), p2 = proj(latMax, lon);
        ctx.beginPath(); ctx.moveTo(p1.x, p1.y); ctx.lineTo(p2.x, p2.y); ctx.stroke();
      }
      for (let lat = 34; lat <= 37; lat++) {
        const p1 = proj(lat, lonMin), p2 = proj(lat, lonMax);
        ctx.beginPath(); ctx.moveTo(p1.x, p1.y); ctx.lineTo(p2.x, p2.y); ctx.stroke();
      }

      ctx.strokeStyle = 'rgba(158, 155, 147, 0.42)';
      ctx.lineWidth = 1.2;
      meteorCoastPolylines.forEach(line => {
        ctx.beginPath();
        line.forEach(([lon, lat], idx) => {
          const p = proj(lat, lon);
          if (idx === 0) ctx.moveTo(p.x, p.y);
          else ctx.lineTo(p.x, p.y);
        });
        ctx.stroke();
      });

      const rx = proj(meteorGeoStations.tokyo.lat, meteorGeoStations.tokyo.lon);
      ['otsu', 'toyokawa', 'higashimurayama', 'kashiwa'].forEach(stId => {
        const st = meteorGeoStations[stId];
        const tx = proj(st.lat, st.lon);
        const midX = (rx.x + tx.x) / 2;
        const midY = (rx.y + tx.y) / 2;
        const distPx = Math.hypot(rx.x - tx.x, rx.y - tx.y);
        const angle = Math.atan2(rx.y - tx.y, rx.x - tx.x);
        const isActive = ev.station_id === stId;
        const radX = st.far ? Math.max(28, distPx * 0.42) : 16;
        const radY = st.far ? Math.max(15, distPx * 0.21) : 11;

        ctx.save();
        ctx.translate(midX, midY);
        ctx.rotate(angle);
        ctx.beginPath();
        ctx.ellipse(0, 0, radX, radY, 0, 0, Math.PI * 2);
        if (isActive) {
          ctx.fillStyle = st.far
            ? `rgba(212, 160, 57, ${(0.18 + 0.34 * animIntensity).toFixed(3)})`
            : `rgba(224, 122, 56, ${(0.18 + 0.30 * animIntensity).toFixed(3)})`;
          ctx.fill();
          ctx.strokeStyle = st.far ? '#D4A039' : '#E07A38';
          ctx.lineWidth = 1.6;
        } else {
          ctx.fillStyle = 'rgba(92, 158, 173, 0.03)';
          ctx.fill();
          ctx.strokeStyle = 'rgba(158, 155, 147, 0.16)';
          ctx.lineWidth = 1;
        }
        ctx.stroke();
        ctx.restore();

        ctx.strokeStyle = isActive ? 'rgba(224, 122, 56, 0.7)' : 'rgba(158, 155, 147, 0.14)';
        ctx.lineWidth = isActive ? 1.5 : 1;
        ctx.beginPath();
        ctx.moveTo(tx.x, tx.y); ctx.lineTo(midX, midY); ctx.lineTo(rx.x, rx.y);
        ctx.stroke();

        if (isActive) {
          const pulsePhase = (frameStep * 0.14) % 1;
          ctx.fillStyle = '#D4A039';
          ctx.beginPath();
          ctx.arc(tx.x + (midX - tx.x) * pulsePhase, tx.y + (midY - tx.y) * pulsePhase, 2.6, 0, Math.PI * 2);
          ctx.fill();

          if (tRel >= -0.08) {
            ctx.fillStyle = '#4E9F76';
            ctx.beginPath();
            ctx.arc(midX + (rx.x - midX) * pulsePhase, midY + (rx.y - midY) * pulsePhase, 2.8, 0, Math.PI * 2);
            ctx.fill();

            const rippleR = 5 + ((tRel + 0.1) * 28) % 28;
            ctx.strokeStyle = `rgba(212, 160, 57, ${Math.max(0, (1 - rippleR / 34) * 0.65).toFixed(3)})`;
            ctx.lineWidth = 1.3;
            ctx.beginPath();
            ctx.arc(midX, midY, rippleR, 0, Math.PI * 2);
            ctx.stroke();

            const azRad = (animMeta.radiant.azDeg + 180) * Math.PI / 180;
            const len = st.far ? 42 : 24;
            const vx = Math.sin(azRad) * len;
            const vy = -Math.cos(azRad) * len;
            const sx = midX - vx * 0.5, sy = midY - vy * 0.5;
            const hx = sx + vx * animProgress, hy = sy + vy * animProgress;
            ctx.strokeStyle = '#EAE8E1';
            ctx.lineWidth = 2.4;
            ctx.beginPath();
            ctx.moveTo(sx + vx * Math.max(0, animProgress - 0.6), sy + vy * Math.max(0, animProgress - 0.6));
            ctx.lineTo(hx, hy);
            ctx.stroke();
            ctx.fillStyle = '#EAE8E1';
            ctx.beginPath();
            ctx.arc(hx, hy, 3.2, 0, Math.PI * 2);
            ctx.fill();
          }
        }

        ctx.fillStyle = isActive ? '#E07A38' : '#5c9ead';
        ctx.beginPath();
        ctx.arc(tx.x, tx.y, isActive ? 4 : 2.8, 0, Math.PI * 2);
        ctx.fill();
      });

      ctx.fillStyle = '#4E9F76';
      ctx.beginPath();
      ctx.arc(rx.x, rx.y, 4, 0, Math.PI * 2);
      ctx.fill();

      ctx.font = '10px monospace';
      const labels = [
        { id: 'otsu', dx: -8, dy: -12, align: 'left', text: '大津' },
        { id: 'toyokawa', dx: -6, dy: 16, align: 'center', text: '豊川' },
        { id: 'higashimurayama', dx: -34, dy: -24, align: 'right', text: '東村山' },
        { id: 'kashiwa', dx: 20, dy: -24, align: 'left', text: '柏' },
        { id: 'tokyo', dx: 18, dy: 20, align: 'left', text: '東京 RX' },
      ];
      labels.forEach(l => {
        const st = meteorGeoStations[l.id];
        const pt = proj(st.lat, st.lon);
        const lx = Math.max(8, Math.min(W - 8, pt.x + l.dx));
        const ly = Math.max(12, Math.min(H - 8, pt.y + l.dy));
        ctx.fillStyle = (ev.station_id === l.id || l.id === 'tokyo') ? '#EAE8E1' : '#9E9B93';
        ctx.textAlign = l.align;
        ctx.fillText(l.text, lx, ly);
      });

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.14)';
      ctx.strokeRect(0.5, 0.5, W - 1, H - 1);
      ctx.restore();
    }

    function meteorDrawDigestSkyPane(ctx, x0, y0, W, H, ev, animMeta, tRel, sample) {
      ctx.save();
      ctx.translate(x0, y0);
      ctx.beginPath();
      ctx.rect(0, 0, W, H);
      ctx.clip();
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      meteorBgStars.forEach(s => {
        ctx.fillStyle = `rgba(234, 232, 225, ${s.a.toFixed(2)})`;
        ctx.beginPath();
        ctx.arc(s.x * W, s.y * H, s.r, 0, Math.PI * 2);
        ctx.fill();
      });

      const altToY = (altKm) => 16 + (1 - altKm / 130) * (H - 36);
      const y110 = altToY(110), y85 = altToY(85), y0g = altToY(0);
      ctx.fillStyle = 'rgba(234, 232, 225, 0.035)';
      ctx.fillRect(46, y110, W - 56, y85 - y110);
      ctx.fillStyle = '#141413';
      ctx.fillRect(46, y0g, W - 56, H - y0g);

      ctx.font = '10px monospace';
      [120, 100, 80, 50, 0].forEach(alt => {
        const y = altToY(alt);
        ctx.strokeStyle = alt === 100 ? 'rgba(224, 122, 56, 0.3)' : 'rgba(234, 232, 225, 0.08)';
        ctx.setLineDash(alt === 0 ? [] : [4, 4]);
        ctx.beginPath(); ctx.moveTo(46, y); ctx.lineTo(W - 10, y); ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = alt === 100 ? '#E07A38' : '#9E9B93';
        ctx.textAlign = 'right';
        ctx.fillText(`${alt} km`, 42, y + 3);
      });

      const dur = Math.max(0.25, Number(ev.duration_sec || 0.4));
      const angleRad = animMeta.steepnessDeg * Math.PI / 180;
      const startY = altToY(122);
      const endY = altToY(ev.echo_class === 'LONG_OVERDENSE' ? 80 : 88);
      const horizRun = ((endY - startY) / Math.max(0.35, Math.tan(angleRad))) * animMeta.dirSign;
      const cx = 110 + animMeta.seedFrac * (W - 220);
      const sx = cx - horizRun * 0.5, sy = startY;
      const ex = cx + horizRun * 0.5, ey = endY;

      const entryDur = ev.echo_class === 'HEAD_ECHO_CANDIDATE' ? 0.32 : 0.46;
      const elapsedFromEntry = tRel + 0.15;
      const headProg = Math.max(0, Math.min(1, elapsedFromEntry / entryDur));
      const fadeOut = elapsedFromEntry < 0 ? 0 : Math.max(0.35, 1 - Math.max(0, tRel - dur) / 1.2);
      const windElapsed = Math.max(0, elapsedFromEntry);
      const windAmp = Math.min(26, Math.abs(sample.offsetHz) * 0.06 + (ev.echo_class === 'LONG_OVERDENSE' ? windElapsed * 4.8 : windElapsed * 1.4));

      if (headProg > 0.01) {
        const baseAlpha = Math.min(1, (0.4 + 0.6 * sample.intensity) * fadeOut);
        const col = ev.echo_class === 'LONG_OVERDENSE'
          ? `rgba(212, 160, 57, ${baseAlpha.toFixed(3)})`
          : ev.echo_class === 'HEAD_ECHO_CANDIDATE'
          ? `rgba(201, 83, 75, ${baseAlpha.toFixed(3)})`
          : `rgba(92, 158, 173, ${baseAlpha.toFixed(3)})`;
        ctx.strokeStyle = col;
        ctx.lineWidth = (ev.echo_class === 'LONG_OVERDENSE' ? 5.2 : 3.8) + Math.min(5, windElapsed * 1.2) * sample.intensity;
        ctx.lineCap = 'round';
        ctx.beginPath();
        const segs = 24;
        const maxS = Math.max(2, Math.floor(segs * headProg));
        for (let i = 0; i <= maxS; i++) {
          const u = i / segs;
          const age = Math.max(0, windElapsed - u * entryDur);
          const sway = Math.sin(u * Math.PI * 2.5 + windElapsed * 1.5) * windAmp * Math.min(1, age * 0.7) * Math.sin(u * Math.PI);
          const px = sx + (ex - sx) * u + sway;
          const py = sy + (ey - sy) * u;
          if (i === 0) ctx.moveTo(px, py);
          else ctx.lineTo(px, py);
        }
        ctx.stroke();

        ctx.strokeStyle = `rgba(234, 232, 225, ${(baseAlpha * 0.9).toFixed(3)})`;
        ctx.lineWidth = 1.8;
        ctx.stroke();

        if (headProg < 1) {
          const hx = sx + (ex - sx) * headProg;
          const hy = sy + (ey - sy) * headProg;
          ctx.fillStyle = 'rgba(224, 122, 56, 0.45)';
          ctx.beginPath(); ctx.arc(hx, hy, 11, 0, Math.PI * 2); ctx.fill();
          ctx.fillStyle = '#EAE8E1';
          ctx.beginPath(); ctx.arc(hx, hy, 4.5, 0, Math.PI * 2); ctx.fill();
        }
        if (headProg >= 0.45) {
          ctx.fillStyle = '#EAE8E1';
          ctx.textAlign = 'left';
          ctx.fillText(`PEAK ${Number(ev.max_snr_db || 0).toFixed(1)} dB`, (sx + ex) / 2 + 12, (sy + ey) / 2);
        }
      }

      // HUD
      ctx.fillStyle = 'rgba(20, 20, 19, 0.88)';
      ctx.fillRect(W - 178, 10, 168, 44);
      ctx.strokeStyle = 'rgba(234, 232, 225, 0.16)';
      ctx.strokeRect(W - 178, 10, 168, 44);
      ctx.textAlign = 'left';
      ctx.fillStyle = '#EAE8E1';
      ctx.fillText(`t ${tRel >= 0 ? '+' : ''}${tRel.toFixed(2)}s · SNR ${sample.snr.toFixed(1)}dB`, W - 170, 27);
      ctx.fillStyle = '#E07A38';
      ctx.fillText(`Δf ${sample.offsetHz >= 0 ? '+' : ''}${sample.offsetHz.toFixed(1)} Hz`, W - 170, 44);

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.14)';
      ctx.strokeRect(0.5, 0.5, W - 1, H - 1);
      ctx.restore();
    }

    function meteorDrawDigestWfPane(ctx, x0, y0, W, H, wf, wfOff, tRel) {
      ctx.save();
      ctx.translate(x0, y0);
      ctx.fillStyle = '#0E0E0D';
      ctx.fillRect(0, 0, W, H);

      const padL = 54, padR = 12, padT = 10, padB = 22;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      if (wfOff) {
        ctx.imageSmoothingEnabled = false;
        ctx.drawImage(wfOff, padL, padT, plotW, plotH);
      }

      const times = (wf && wf.t_rel_sec) ? wf.t_rel_sec : [0, 1];
      const tMin = times[0] ?? 0;
      const tMax = times[times.length - 1] ?? 1;
      const midY = padT + plotH / 2;

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.2)';
      ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(padL, midY); ctx.lineTo(padL + plotW, midY); ctx.stroke();
      ctx.setLineDash([]);

      if (tMax > tMin && tRel >= tMin && tRel <= tMax) {
        const xp = padL + ((tRel - tMin) / (tMax - tMin)) * plotW;
        ctx.strokeStyle = '#E07A38';
        ctx.lineWidth = 2;
        ctx.beginPath(); ctx.moveTo(xp, padT); ctx.lineTo(xp, padT + plotH); ctx.stroke();
        ctx.lineWidth = 1;
      }

      ctx.fillStyle = '#9E9B93';
      ctx.font = '10px monospace';
      ctx.textAlign = 'right';
      ctx.fillText('+1000Hz', padL - 6, padT + 9);
      ctx.fillText('0Hz', padL - 6, midY + 3);
      ctx.fillText('-1000Hz', padL - 6, padT + plotH);
      ctx.textAlign = 'left';
      ctx.fillText(`${tMin.toFixed(1)} s`, padL, H - 6);
      ctx.textAlign = 'center';
      ctx.fillText('拡大ウォーターフォール (同期プレイヘッド)', padL + plotW / 2, H - 6);
      ctx.textAlign = 'right';
      ctx.fillText(`+${tMax.toFixed(1)} s`, padL + plotW, H - 6);

      ctx.strokeStyle = 'rgba(234, 232, 225, 0.14)';
      ctx.strokeRect(0.5, 0.5, W - 1, H - 1);
      ctx.restore();
    }

    async function meteorGenerateDigestGif() {
      const gifencModule = window.gifenc || (typeof gifenc !== 'undefined' ? gifenc : null);
      if (!gifencModule) {
        alert('GIF エンコーダ (gifenc) が読み込まれていません。');
        return;
      }
      const filtered = meteorGetFilteredEvents();
      if (filtered.length === 0) return;

      let chosen = filtered.filter(e => meteorGifSelectedKeys.has(e.s3_key)).slice(0, METEOR_GIF_MAX_EVENTS);
      if (chosen.length === 0) {
        chosen = filtered.slice(0, Math.min(5, filtered.length));
      }
      // 古い順 -> 新しい順の時系列ダイジェストに整列
      chosen = chosen.slice().reverse();

      const qualSel = document.getElementById('meteorGifQualitySelect');
      const profile = meteorResolveGifProfile(chosen.length, qualSel ? qualSel.value : 'auto');

      const btn = document.getElementById('meteorGifExportBtn');
      const cancelBtn = document.getElementById('meteorGifCancelBtn');
      const box = document.getElementById('meteorGifProgressBox');
      const fill = document.getElementById('meteorGifProgressFill');
      const text = document.getElementById('meteorGifProgressText');

      meteorGifCancelRequested = false;
      if (btn) btn.disabled = true;
      if (cancelBtn) cancelBtn.style.display = 'inline-block';
      if (box) box.style.display = 'flex';
      if (fill) fill.style.width = '0%';
      if (text) text.textContent = `${chosen.length}件の詳細データを取得中 (${profile.label})...`;

      try {
        // 同時接続を抑えつつ 6 件ずつバッチ並列フェッチ
        const details = [];
        const batchSize = 6;
        for (let i = 0; i < chosen.length; i += batchSize) {
          if (meteorGifCancelRequested) {
            throw new Error('生成を中止しました');
          }
          const slice = chosen.slice(i, i + batchSize);
          const batchRes = await Promise.all(slice.map(async (item) => {
            if (meteorCurrentEventDetail && meteorCurrentEventDetail.s3_key === item.s3_key) {
              return meteorCurrentEventDetail;
            }
            const res = await fetch('/api/meteor-event?key=' + encodeURIComponent(item.s3_key));
            if (!res.ok) return null;
            return await res.json();
          }));
          batchRes.forEach(ev => { if (ev) details.push(ev); });
          if (text) text.textContent = `詳細データを取得中 (${Math.min(i + batchSize, chosen.length)}/${chosen.length}件)...`;
        }

        if (details.length === 0) {
          throw new Error('詳細データを取得できませんでした');
        }

        const { GIFEncoder, quantize, applyPalette } = gifencModule;
        const gif = GIFEncoder();
        const baseW = 800, baseH = 450;
        const gw = profile.width, gh = profile.height;
        const scaleX = gw / baseW, scaleY = gh / baseH;
        const canvas = document.createElement('canvas');
        canvas.width = gw;
        canvas.height = gh;
        const gctx = canvas.getContext('2d');

        const framesPerEvent = profile.framesPerEvent;
        const totalFrames = details.length * framesPerEvent;
        let doneFrames = 0;

        for (let ei = 0; ei < details.length; ei++) {
          if (meteorGifCancelRequested) {
            throw new Error('生成を中止しました');
          }
          const ev = details[ei];
          const wfOff = meteorBuildDigestWfCanvas(ev.waterfall || {});
          const env = ev.envelope || {};
          const tArr = env.t_rel_sec || [];
          const snrArr = env.snr_db || [];
          const offArr = env.peak_offset_hz || [];
          const audioBase = tArr.length > 0 ? tArr[0] : -2.0;
          const rawEnd = tArr.length > 0 ? tArr[tArr.length - 1] : Math.max(1.2, Number(ev.duration_sec || 0.5) + 1.0);
          const tStart = Math.max(audioBase, -0.45);
          const tEnd = Math.max(tStart + 1.0, Math.min(rawEnd, Number(ev.duration_sec || 0.5) + 1.0));

          const evDate = ev.detected_at_utc ? new Date(ev.detected_at_utc) : new Date();
          const radiant = meteorComputeGeminidsRadiant(isNaN(evDate.getTime()) ? new Date() : evDate);
          const steepnessDeg = radiant.elDeg > 8 ? Math.min(82, Math.max(18, radiant.elDeg)) : 46;
          const dirSign = (radiant.azDeg >= 0 && radiant.azDeg < 180) ? -1 : 1;
          let hash = 0;
          const idStr = String(ev.event_id || ev.s3_key || 'm');
          for (let i = 0; i < idStr.length; i++) hash = ((hash << 5) - hash + idStr.charCodeAt(i)) | 0;
          const seedFrac = (Math.abs(hash) % 100) / 100;
          const animMeta = { event: ev, tArr, snrArr, offArr, radiant, steepnessDeg, dirSign, seedFrac };

          const clsLabel = ev.echo_class === 'LONG_OVERDENSE' ? '長・オーバーデンス'
            : ev.echo_class === 'HEAD_ECHO_CANDIDATE' ? 'ヘッドエコー候補' : '短・アンダーデンス';

          for (let fi = 0; fi < framesPerEvent; fi++) {
            if (meteorGifCancelRequested) {
              throw new Error('生成を中止しました');
            }
            const frac = framesPerEvent > 1 ? (fi / (framesPerEvent - 1)) : 1;
            const tRel = tStart + frac * (tEnd - tStart);
            const sample = meteorSampleEnvelopeAt(animMeta, tRel);
            const inHit = tRel >= -0.05 && tRel <= Number(ev.duration_sec || 0.4) + 0.45;
            const animIntensity = inHit ? Math.max(0.55, sample.intensity) : 0.25;
            const entrySpan = Math.max(0.35, Math.min(0.85, Number(ev.duration_sec || 0.45)));
            const animProgress = Math.max(0, Math.min(1, (tRel + 0.15) / entrySpan));

            gctx.save();
            gctx.scale(scaleX, scaleY);

            gctx.fillStyle = '#141413';
            gctx.fillRect(0, 0, baseW, baseH);

            // Top title bar
            gctx.fillStyle = '#1C1C1A';
            gctx.fillRect(0, 0, baseW, 34);
            gctx.strokeStyle = 'rgba(234, 232, 225, 0.12)';
            gctx.beginPath(); gctx.moveTo(0, 34.5); gctx.lineTo(baseW, 34.5); gctx.stroke();

            gctx.font = '600 11.5px monospace';
            gctx.fillStyle = '#E07A38';
            gctx.textAlign = 'left';
            gctx.fillText('VERANDA OBSERVATORY // 53 MHz METEOR HRO DIGEST', 12, 21);

            gctx.fillStyle = '#EAE8E1';
            gctx.textAlign = 'right';
            gctx.fillText(`[ ${ei + 1} / ${details.length} ]  ${meteorFormatJst(ev.detected_at_utc)} JST`, baseW - 12, 21);

            // Middle: Map (left) + Sky (right)
            meteorDrawDigestMapPane(gctx, 12, 42, 382, 206, ev, animMeta, tRel, animIntensity, animProgress, fi);
            meteorDrawDigestSkyPane(gctx, 406, 42, 382, 206, ev, animMeta, tRel, sample);

            // Lower: Waterfall with synced playhead
            meteorDrawDigestWfPane(gctx, 12, 256, 776, 152, ev.waterfall || {}, wfOff, tRel);

            // Footer telemetry strip
            gctx.fillStyle = '#1C1C1A';
            gctx.fillRect(12, 414, 776, 26);
            gctx.strokeStyle = 'rgba(234, 232, 225, 0.12)';
            gctx.strokeRect(12.5, 414.5, 775, 25);

            gctx.font = '11px monospace';
            gctx.fillStyle = '#EAE8E1';
            gctx.textAlign = 'left';
            const off = Number(ev.peak_offset_hz || 0);
            gctx.fillText(
              `${ev.station_name || ev.station_id} (${ev.callsign || ''}) · ${clsLabel} · 持続 ${Number(ev.duration_sec).toFixed(2)} s · 最大 ${Number(ev.max_snr_db).toFixed(1)} dB · 偏移 ${off >= 0 ? '+' : ''}${off.toFixed(1)} Hz`,
              20,
              431
            );

            // Overall progress hairline at bottom
            const overallFrac = (doneFrames + 1) / totalFrames;
            gctx.fillStyle = '#E07A38';
            gctx.fillRect(0, baseH - 3, baseW * overallFrac, 3);
            gctx.restore();

            const rgba = gctx.getImageData(0, 0, gw, gh).data;
            const palette = quantize(rgba, 256);
            const index = applyPalette(rgba, palette);
            const delayMs = fi === framesPerEvent - 1 ? profile.endDelayMs : profile.frameDelayMs;
            gif.writeFrame(index, gw, gh, { palette, delay: delayMs });

            doneFrames++;
            const pct = Math.min(100, Math.round((doneFrames / totalFrames) * 100));
            if (fill) fill.style.width = `${pct}%`;
            if (text) text.textContent = `GIF 生成中 ${pct}% (${ei + 1}/${details.length}件 · ${gw}×${gh})`;
            await new Promise(r => setTimeout(r, 0));
          }
        }

        gif.finish();
        const bytes = gif.bytes();
        const blob = new Blob([bytes], { type: 'image/gif' });
        const url = URL.createObjectURL(blob);
        const now = new Date();
        let fileTag = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}_${String(now.getHours()).padStart(2, '0')}${String(now.getMinutes()).padStart(2, '0')}`;
        if (meteorFilterDate) {
          const dClean = meteorFilterDate.replace(/-/g, '');
          const hStart = meteorFilterStartHour !== '' ? String(meteorFilterStartHour).padStart(2, '0') : '00';
          const hEnd = meteorFilterEndHour !== '' ? String(meteorFilterEndHour).padStart(2, '0') : '24';
          fileTag = `${dClean}_${hStart}-${hEnd}`;
        }
        const a = document.createElement('a');
        a.href = url;
        a.download = `meteor_hro_digest_${fileTag}_${details.length}events.gif`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(() => URL.revokeObjectURL(url), 10000);

        const sizeStr = bytes.length >= 1024 * 1024
          ? `${(bytes.length / (1024 * 1024)).toFixed(1)} MB`
          : `${Math.round(bytes.length / 1024)} KB`;
        if (text) text.textContent = `保存完了 (${sizeStr} · ${details.length}件 · ${gw}×${gh})`;
      } catch (err) {
        if (text) text.textContent = `生成エラー: ${err.message}`;
      } finally {
        if (btn) btn.disabled = false;
        if (cancelBtn) cancelBtn.style.display = 'none';
      }
    }
    // =========================================================================
    // 07 / ONTOLOGY Workspace (openCAESAR OML + Ontop VKG)
    // =========================================================================
    let ontCachedReport = null;
    let ontSelectedNodeId = null;

    function ontEscHtml(str) {
      return String(str == null ? '' : str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    async function ontLoadReport(forceReload) {
      if (ontCachedReport && !forceReload) {
        ontRenderAll(ontCachedReport);
        return;
      }
      const statusEl = document.getElementById('ontStatusBar');
      if (statusEl) {
        statusEl.innerHTML = '<span>状態: S3 からオントロジーレポートを取得中...</span><span class="mono-num">S3: analytics/ontology_report.json</span>';
      }
      try {
        const resp = await fetch('/api/analytics/ontology', { cache: 'no-store' });
        const data = await resp.json();
        if (!data || data.available === false) {
          const msg = (data && data.error) ? data.error : 'analytics/ontology_report.json が未生成です';
          if (statusEl) {
            statusEl.innerHTML = `<span>未公開: ${ontEscHtml(msg)}</span><span class="mono-num">generate_ontology_report.py --publish-s3 を実行してください</span>`;
          }
          document.getElementById('ontVvContainer').innerHTML = '<div style="color:var(--text-muted);font-size:0.8rem;">オントロジーレポートがまだ S3 に公開されていません。</div>';
          document.getElementById('ontSosaContainer').innerHTML = '<div style="color:var(--text-muted);font-size:0.8rem;">データなし</div>';
          return;
        }
        ontCachedReport = data;
        ontRenderAll(data);
      } catch (err) {
        if (statusEl) {
          statusEl.innerHTML = `<span>取得エラー: ${ontEscHtml(err.message)}</span><span class="mono-num">S3: analytics/ontology_report.json</span>`;
        }
      }
    }

    function ontRenderAll(data) {
      const statusEl = document.getElementById('ontStatusBar');
      const genAt = data.generated_at_utc ? String(data.generated_at_utc).replace('T', ' ').slice(0, 19) + ' UTC' : '-';
      if (statusEl) {
        statusEl.innerHTML = `<span>最終生成: <strong class="mono-num">${ontEscHtml(genAt)}</strong></span><span class="mono-num">S3: analytics/ontology_report.json</span>`;
      }

      const reason = data.oml_reasoning || {};
      const reasonBadge = reason.status === 'CONSISTENT'
        ? '<span class="ont-badge ont-badge-pass">CONSISTENT</span>'
        : (reason.status === 'INCONSISTENT'
          ? '<span class="ont-badge ont-badge-fail">INCONSISTENT</span>'
          : '<span class="ont-badge ont-badge-nodata">NOT_RUN</span>');
      document.getElementById('ontKpiReason').innerHTML = reasonBadge;
      document.getElementById('ontKpiReasonSub').textContent = `Satisfiable クラス: ${reason.satisfiable_count || 0}`;

      const vvSum = data.vv_summary || {};
      document.getElementById('ontKpiVV').innerHTML =
        `<span style="color:#4ade80;">${vvSum.pass || 0} PASS</span> / <span style="color:#f87171;">${vvSum.fail || 0} FAIL</span>`;
      document.getElementById('ontKpiVVSub').textContent = `全 ${vvSum.total || 0} 要件 (NO_DATA: ${vvSum.no_data || 0})`;

      const ontop = data.ontop_engine || {};
      document.getElementById('ontKpiOntop').textContent = ontop.version || (ontop.available ? 'Available' : 'Unavailable');
      const errCount = ontop.errors ? Object.keys(ontop.errors).length : 0;
      document.getElementById('ontKpiOntopSub').textContent = `実行 SPARQL: ${ontop.queries_executed || 0} 本 / エラー: ${errCount} 件`;

      ontRenderGraph(data.graph || { nodes: [], edges: [] });
      ontRenderVvCards(data.vv_requirements || []);
      ontRenderSosaTable(data.sosa_provenance_sample || []);
    }

    function ontRenderGraph(graph) {
      const svg = document.getElementById('ontGraphSvg');
      if (!svg) return;
      const nodes = graph.nodes || [];
      const edges = graph.edges || [];
      if (!nodes.length) {
        svg.innerHTML = '<text x="20" y="40" fill="#94a3b8" font-size="13">OML ノードがありません</text>';
        return;
      }

      const layerCols = ['ground', 'spacecraft', 'signal', 'ml', 'epistemic', 'requirement', 'verification'];
      const layerColors = {
        ground: '#5c9ead',
        spacecraft: '#7a9e7e',
        signal: '#6fa89c',
        ml: '#d4a039',
        epistemic: '#e07a38',
        requirement: '#c95d63',
        verification: '#4ade80',
        other: '#94a3b8'
      };
      const grouped = {};
      layerCols.forEach(c => { grouped[c] = []; });
      nodes.forEach(n => {
        const l = grouped[n.layer] ? n.layer : 'other';
        if (!grouped[l]) grouped[l] = [];
        grouped[l].push(n);
      });

      const colWidth = 154;
      const nodeW = 132;
      const nodeH = 44;
      const padX = 16;
      const padY = 26;
      const pos = {};
      let maxRows = 1;

      layerCols.forEach((col, ci) => {
        const arr = grouped[col] || [];
        if (arr.length > maxRows) maxRows = arr.length;
        arr.forEach((n, ri) => {
          const x = padX + ci * colWidth;
          const y = padY + ri * 64;
          pos[n.id] = { x, y, cx: x + nodeW / 2, cy: y + nodeH / 2, node: n };
        });
      });

      const totalW = padX * 2 + layerCols.length * colWidth;
      const totalH = Math.max(360, padY * 2 + maxRows * 64);
      svg.setAttribute('width', String(totalW));
      svg.setAttribute('height', String(totalH));
      svg.setAttribute('viewBox', `0 0 ${totalW} ${totalH}`);

      const connectedIds = new Set();
      if (ontSelectedNodeId) {
        connectedIds.add(ontSelectedNodeId);
        edges.forEach(e => {
          if (e.source === ontSelectedNodeId) connectedIds.add(e.target);
          if (e.target === ontSelectedNodeId) connectedIds.add(e.source);
        });
      }

      let html = '<defs><marker id="ontArrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/></marker></defs>';

      edges.forEach(e => {
        const s = pos[e.source];
        const t = pos[e.target];
        if (!s || !t) return;
        const active = !ontSelectedNodeId || e.source === ontSelectedNodeId || e.target === ontSelectedNodeId;
        const stroke = active && ontSelectedNodeId ? '#5c9ead' : '#475569';
        const opacity = active ? (ontSelectedNodeId ? '0.95' : '0.45') : '0.12';
        const dx = (t.cx - s.cx) * 0.45;
        const d = `M ${s.cx} ${s.cy} C ${s.cx + dx} ${s.cy}, ${t.cx - dx} ${t.cy}, ${t.cx} ${t.cy}`;
        html += `<path d="${d}" fill="none" stroke="${stroke}" stroke-width="${active && ontSelectedNodeId ? 2 : 1.2}" opacity="${opacity}" marker-end="url(#ontArrow)"/>`;
      });

      Object.keys(pos).forEach(id => {
        const p = pos[id];
        const n = p.node;
        const color = layerColors[n.layer] || '#94a3b8';
        const isSelected = id === ontSelectedNodeId;
        const isDim = ontSelectedNodeId && !connectedIds.has(id);
        let strokeColor = isSelected ? '#ffffff' : color;
        if (n.vv_status === 'PASS') strokeColor = '#4ade80';
        if (n.vv_status === 'FAIL') strokeColor = '#c95d63';
        const label = (n.canonical_id || n.oml_name || '').slice(0, 16);
        const sub = (n.oml_type || '').slice(0, 18);
        html += `<g style="cursor:pointer;" opacity="${isDim ? 0.25 : 1}" onclick="ontSelectNode('${ontEscHtml(id)}')">`;
        html += `<rect x="${p.x}" y="${p.y}" width="${nodeW}" height="${nodeH}" rx="7" fill="rgba(22,25,30,0.94)" stroke="${strokeColor}" stroke-width="${isSelected ? 2.4 : 1.4}"/>`;
        html += `<rect x="${p.x}" y="${p.y}" width="5" height="${nodeH}" rx="2" fill="${color}"/>`;
        html += `<text x="${p.x + 12}" y="${p.y + 18}" fill="#f8fafc" font-size="11" font-weight="700" font-family="ui-monospace,monospace">${ontEscHtml(label)}</text>`;
        html += `<text x="${p.x + 12}" y="${p.y + 34}" fill="#94a3b8" font-size="9.5">${ontEscHtml(sub)}</text>`;
        html += '</g>';
      });

      svg.innerHTML = html;
    }

    function ontSelectNode(nodeId) {
      ontSelectedNodeId = (ontSelectedNodeId === nodeId) ? null : nodeId;
      if (!ontCachedReport) return;
      const graph = ontCachedReport.graph || { nodes: [], edges: [] };
      ontRenderGraph(graph);
      const box = document.getElementById('ontNodeInspector');
      if (!box) return;
      if (!ontSelectedNodeId) {
        box.textContent = 'ノードをクリックすると OML クラス、プロパティ、ソースファイル、接続エッジの詳細を表示します。';
        return;
      }
      const node = (graph.nodes || []).find(n => n.id === ontSelectedNodeId);
      if (!node) return;
      const outEdges = (graph.edges || []).filter(e => e.source === node.id).map(e => `${e.relation} → ${e.target}`);
      const inEdges = (graph.edges || []).filter(e => e.target === node.id).map(e => `${e.source} → ${e.relation}`);
      const propLines = Object.entries(node.properties || {}).map(([k, v]) => `<code>${ontEscHtml(k)}</code>=${ontEscHtml(v)}`).join(' / ');
      box.innerHTML =
        `<div><strong>${ontEscHtml(node.label)}</strong> <span class="mono-num" style="color:#94a3b8;">(${ontEscHtml(node.id)} : ${ontEscHtml(node.oml_type)})</span></div>` +
        (node.description ? `<div style="margin-top:4px;">${ontEscHtml(node.description)}</div>` : '') +
        `<div style="margin-top:4px;font-size:0.74rem;color:#94a3b8;">Source: <code>${ontEscHtml(node.source_file || '-')}</code></div>` +
        (propLines ? `<div style="margin-top:4px;font-size:0.74rem;">Properties: ${propLines}</div>` : '') +
        (outEdges.length ? `<div style="margin-top:4px;font-size:0.74rem;color:#5c9ead;">Out: ${ontEscHtml(outEdges.join(', '))}</div>` : '') +
        (inEdges.length ? `<div style="margin-top:4px;font-size:0.74rem;color:#d4a039;">In: ${ontEscHtml(inEdges.join(', '))}</div>` : '');
    }

    function ontRenderVvCards(reqs) {
      const container = document.getElementById('ontVvContainer');
      if (!container) return;
      if (!reqs.length) {
        container.innerHTML = '<div style="color:var(--text-muted);font-size:0.8rem;">要件定義がありません。</div>';
        return;
      }
      container.innerHTML = reqs.map(r => {
        const badgeCls = r.status === 'PASS' ? 'ont-badge-pass' : (r.status === 'FAIL' ? 'ont-badge-fail' : 'ont-badge-nodata');
        const evidenceRows = r.evidence_rows || [];
        let evidenceHtml = '';
        if (evidenceRows.length > 0) {
          const cols = Object.keys(evidenceRows[0]);
          evidenceHtml = '<div style="overflow-x:auto;margin-top:8px;"><table class="analytics-table"><thead><tr>' +
            cols.map(c => `<th>${ontEscHtml(c)}</th>`).join('') +
            '</tr></thead><tbody>' +
            evidenceRows.slice(0, 5).map(row => '<tr>' + cols.map(c => `<td class="mono-num">${ontEscHtml(row[c])}</td>`).join('') + '</tr>').join('') +
            '</tbody></table></div>';
        }
        return `<div class="ont-vv-card">` +
          `<div class="ont-vv-head"><strong>${ontEscHtml(r.requirement_id)}: ${ontEscHtml(r.label)}</strong><span class="ont-badge ${badgeCls}">${ontEscHtml(r.status)}</span></div>` +
          `<div class="ont-vv-meta">${ontEscHtml(r.summary || r.description)}</div>` +
          `<div class="ont-vv-meta mono-num">閾値: ${ontEscHtml(r.threshold_operator)} ${ontEscHtml(r.threshold_value)} ${ontEscHtml(r.threshold_unit)} | SPARQL: ${ontEscHtml(r.sparql_file || '-')}</div>` +
          (r.status === 'FAIL' && r.recommended_action ? `<div class="ont-vv-action">推奨アクション: ${ontEscHtml(r.recommended_action)}</div>` : '') +
          evidenceHtml +
          `</div>`;
      }).join('');
    }

    function ontRenderSosaTable(rows) {
      const el = document.getElementById('ontSosaContainer');
      if (!el) return;
      if (!rows.length) {
        el.innerHTML = '<div style="color:var(--text-muted);font-size:0.8rem;">SOSA 来歴レコードがありません。</div>';
        return;
      }
      el.innerHTML = '<table class="analytics-table"><thead><tr>' +
        '<th>Pass ID</th><th>Satellite (WeatherSatellite)</th><th>Observed (UTC)</th><th>Epistemic Status</th><th>ML Config Hash</th><th>Seam L1</th><th>Config PR</th>' +
        '</tr></thead><tbody>' +
        rows.map(r =>
          `<tr>` +
          `<td class="mono-num">${ontEscHtml(r.passId)}</td>` +
          `<td class="mono-num">${ontEscHtml(r.satId)}</td>` +
          `<td class="mono-num">${ontEscHtml(String(r.observedAt || '').slice(0, 19))}</td>` +
          `<td>${ontEscHtml(r.epistemicStatus)}</td>` +
          `<td class="mono-num">${ontEscHtml(r.configHash || '-')}</td>` +
          `<td class="mono-num">${ontEscHtml(r.seamJumpL1 || '-')}</td>` +
          `<td class="mono-num">${ontEscHtml(r.configPr || '-')}</td>` +
          `</tr>`
        ).join('') +
        '</tbody></table>';
    }
  </script>
</body>
</html>
"""


def parse_pass_id(pass_id: str):
    """
    pass_id から衛星名と開始日時 (UTC) を抽出。
    例: 'METEOR-M2 3_20261025_005344' -> ('METEOR-M2 3', datetime(2026, 10, 25, 0, 53, 44, tzinfo=timezone.utc))
    例: '20261025_005344' -> (None, datetime(2026, 10, 25, 0, 53, 44, tzinfo=timezone.utc))
    """
    match = re.search(r"(\d{8}_\d{6})", pass_id)
    if not match:
        return None, None

    dt_str = match.group(1)
    try:
        dt = datetime.strptime(dt_str, "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None, None

    prefix = pass_id[:match.start()].rstrip("_")
    sat_name = prefix if prefix else None
    return sat_name, dt


def generate_trajectory_data(pass_id: str, cache) -> dict:
    """
    指定された pass_id の軌道時系列データ (Az, El, Range, in_window, has_image) と
    復調画像一覧を生成。
    """
    pdata = cache._passes.get(pass_id) or {}
    satellite = pdata.get("satellite")
    parsed_sat, parsed_dt = parse_pass_id(pass_id)

    if not satellite:
        satellite = parsed_sat

    if not satellite:
        return None

    start_time = parsed_dt
    if not start_time:
        start_time = pdata.get("last_modified_dt") or datetime.now(timezone.utc)

    summary = pdata.get("summary") or {}
    duration = summary.get("duration_seconds", 406.0)
    try:
        duration_sec = int(float(duration))
    except (ValueError, TypeError):
        duration_sec = 406

    tle = load_tle_for_satellite(satellite)
    if not tle:
        return None

    calc = OrbitCalculator()
    points = calc.calculate_trajectory(
        tle_line1=tle[0],
        tle_line2=tle[1],
        start_time=start_time,
        duration_seconds=duration_sec,
        step_seconds=1
    )

    # 復調画像の抽出（AI 補完済み AVHRR 221 があれば先頭に優先配置）
    files = pdata.get("files") or {}
    images = []
    inpainted_primary = "ml_inpainted/avhrr_221_inpainted.png"
    if inpainted_primary in files:
        images.append({
            "name": "avhrr_221_inpainted.png",
            "url": f"/view?key={urllib.parse.quote(files[inpainted_primary], safe='/:')}"
        })
    for fname, key in files.items():
        if fname.lower().endswith(".png") and "spectrogram" not in fname.lower() and not is_inpainted_file(fname):
            images.append({
                "name": os.path.basename(fname),
                "url": f"/view?key={urllib.parse.quote(key, safe='/:')}"
            })

    # packets 内の画像リストもフォールバック確認
    if not images and pdata.get("packets"):
        pkts = pdata.get("packets", {}).get("packets", [])
        for pkt in pkts:
            for img_name in pkt.get("images", []):
                images.append({
                    "name": img_name,
                    "url": f"/view?key=results/{urllib.parse.quote(satellite)}/{urllib.parse.quote(pass_id)}/{urllib.parse.quote(img_name)}"
                })

    has_decoded_images = len(images) > 0
    # 画像が存在する場合、スカイウィンドウ内かつピーク付近のポイントに has_image = True を付与
    point_dicts = []
    for pt in points:
        pt_dict = asdict(pt)
        if has_decoded_images and pt.in_window:
            pt_dict["has_image"] = True
        point_dicts.append(pt_dict)

    return {
        "pass_id": pass_id,
        "satellite": satellite,
        "total_seconds": duration_sec,
        "points": point_dicts,
        "images": images,
    }


def generate_future_passes_data(now_dt=None, horizon_hours: int = 24, cache=None) -> dict:
    """
    今後 horizon_hours 時間における北向きベランダスカイウィンドウ通過予測リストを生成。
    直近の復調実績統計（cache）および実測タイムドリフトを反映して成功確率・期待スコアを算出。
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    elif now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    if cache is None:
        try:
            cache = pass_cache
        except Exception:
            cache = None

    history_stats = cache.get_satellite_history_stats() if cache else None
    time_drifts = cache.compute_satellite_time_drifts() if cache else None
    heatmap_data = cache.compute_sky_heatmap() if cache else None
    empirical_mask = heatmap_data.get("empirical_mask") if heatmap_data else None

    targets = []
    for sat_name in DEFAULT_TARGET_TLES.keys():
        tle = load_tle_for_satellite(sat_name)
        if tle:
            targets.append((sat_name, tle[0], tle[1]))

    calc = OrbitCalculator()
    future_passes = calc.find_future_passes(
        targets=targets,
        start_time=now_dt,
        horizon_hours=horizon_hours,
        step_seconds=30,
        history_stats=history_stats,
        time_drifts=time_drifts,
        empirical_mask=empirical_mask,
    )

    return {
        "generated_at": now_dt.isoformat(),
        "passes": [asdict(p) for p in future_passes]
    }


_calendar_passes_cache = {}
_CALENDAR_CACHE_TTL = 3600.0


def get_satellites_tle_data() -> dict:
    """
    対象衛星の最新 TLE 2行および表示色・周波数などのメタデータを返却。
    """
    meta_info = {
        "METEOR-M2 3": {"color": "#E07A38", "freq_mhz": 137.9, "type": "WeatherSatellite"},
        "METEOR-M2 4": {"color": "#6CA8C4", "freq_mhz": 137.1, "type": "WeatherSatellite"},
        "ISS (ZARYA)": {"color": "#C9534B", "freq_mhz": 145.825, "type": "SpaceStation"},
        "FUNCUBE-1 (AO-73)": {"color": "#D4A039", "freq_mhz": 145.935, "type": "CubeSat"},
    }

    satellites = []
    for name in DEFAULT_TARGET_TLES.keys():
        tle = load_tle_for_satellite(name)
        if tle:
            info = meta_info.get(name, {"color": "#9E9B93", "freq_mhz": 145.0, "type": "Satellite"})
            satellites.append({
                "name": name,
                "tle1": tle[0],
                "tle2": tle[1],
                "color": info["color"],
                "freq_mhz": info["freq_mhz"],
                "type": info["type"],
            })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "satellites": satellites,
    }


def get_month_passes_cached(year: int, month: int, cache=None) -> dict:
    """
    指定年月のパス予測データを取得。インメモリキャッシュ（TTL: 3600秒）を利用。
    """
    now = time.time()
    cache_key = (year, month)
    if cache_key in _calendar_passes_cache:
        cached_ts, cached_data = _calendar_passes_cache[cache_key]
        if now - cached_ts < _CALENDAR_CACHE_TTL:
            return cached_data

    if cache is None:
        try:
            cache = pass_cache
        except Exception:
            cache = None

    history_stats = cache.get_satellite_history_stats() if cache else None
    time_drifts = cache.compute_satellite_time_drifts() if cache else None
    heatmap_data = cache.compute_sky_heatmap() if cache else None
    empirical_mask = heatmap_data.get("empirical_mask") if heatmap_data else None

    calc = OrbitCalculator()
    data = calc.find_month_passes(
        year=year,
        month=month,
        history_stats=history_stats,
        time_drifts=time_drifts,
        empirical_mask=empirical_mask,
    )
    _calendar_passes_cache[cache_key] = (now, data)
    return data


_next_best_passes_cache = {}
_NEXT_BEST_CACHE_TTL = 3600.0


def get_next_best_passes_cached(now_dt=None, horizon_days: int = 30, cache=None) -> dict:
    """
    今後 horizon_days 日間における各衛星の「次のベストな復調が狙えるパス」を算出して返す。
    選定基準: success_probability 最大 -> max_elevation 最大 -> window_duration_seconds 最大 -> 最短日時。
    """
    use_cache = now_dt is None
    now_ts = time.time()
    cache_key = int(horizon_days)
    if use_cache and cache_key in _next_best_passes_cache:
        cached_ts, cached_data = _next_best_passes_cache[cache_key]
        if now_ts - cached_ts < _NEXT_BEST_CACHE_TTL:
            return cached_data

    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    elif now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    if cache is None:
        try:
            cache = pass_cache
        except Exception:
            cache = None

    history_stats = cache.get_satellite_history_stats() if cache else None
    time_drifts = cache.compute_satellite_time_drifts() if cache else None
    heatmap_data = cache.compute_sky_heatmap() if cache else None
    empirical_mask = heatmap_data.get("empirical_mask") if heatmap_data else None

    targets = []
    for sat_name in DEFAULT_TARGET_TLES.keys():
        tle = load_tle_for_satellite(sat_name)
        if tle:
            targets.append((sat_name, tle[0], tle[1]))

    if not targets:
        return {}

    calc = OrbitCalculator()
    future_passes = calc.find_future_passes(
        targets=targets,
        start_time=now_dt,
        horizon_hours=max(24, int(horizon_days) * 24),
        step_seconds=60,
        history_stats=history_stats,
        time_drifts=time_drifts,
        empirical_mask=empirical_mask,
    )

    jst = timezone(timedelta(hours=9))
    best_by_sat = {}
    for p in future_passes:
        prob = p.success_probability if p.success_probability is not None else 0.0
        try:
            aos_dt = datetime.fromisoformat(p.aos_time)
            tca_dt = datetime.fromisoformat(p.tca_time)
        except Exception:
            continue
        aos_ts = aos_dt.timestamp()
        score_key = (
            round(prob, 4),
            float(p.max_elevation),
            int(p.window_duration_seconds),
            -aos_ts,
        )
        prev = best_by_sat.get(p.satellite)
        if prev is None or score_key > prev[0]:
            aos_jst = aos_dt.astimezone(jst)
            tca_jst = tca_dt.astimezone(jst)
            best_by_sat[p.satellite] = (
                score_key,
                {
                    "aos_time_jst": aos_jst.strftime("%m/%d %H:%M"),
                    "aos_date_jst": aos_jst.strftime("%Y-%m-%d"),
                    "aos_iso": p.aos_time,
                    "tca_time_jst": tca_jst.strftime("%m/%d %H:%M"),
                    "max_elevation": p.max_elevation,
                    "max_elevation_azimuth": p.max_elevation_azimuth,
                    "window_duration_seconds": p.window_duration_seconds,
                    "success_probability_pct": round(prob * 100.0, 1),
                    "quality_score": p.quality_score,
                    "is_golden": "EXCELLENT" in (p.quality_score or ""),
                },
            )

    result = {sat: val[1] for sat, val in best_by_sat.items()}
    if use_cache:
        _next_best_passes_cache[cache_key] = (now_ts, result)
    return result


def generate_s3_backup_stream(s3_client, bucket: str, prefixes=("results/", "archive/", "golden/", "raw/")):
    """
    Garage S3 の対象プレフィックス配下にある全オブジェクトを、
    ディスク一時ファイルを作らず 512 バイトブロック単位の Tar ストリームとして順次イールドする。
    """
    paginator = s3_client.get_paginator("list_objects_v2")
    seen_keys = set()

    for prefix in prefixes:
        try:
            pages = paginator.paginate(Bucket=bucket, Prefix=prefix)
            for page in pages:
                for item in page.get("Contents", []):
                    key = item["Key"]
                    if key in seen_keys or key.endswith("/"):
                        continue
                    seen_keys.add(key)
                    size = item["Size"]
                    mtime = item.get("LastModified")
                    mtime_ts = int(mtime.timestamp()) if hasattr(mtime, "timestamp") else int(time.time())

                    ti = tarfile.TarInfo(name=key)
                    ti.size = size
                    ti.mtime = mtime_ts
                    ti.mode = 0o644
                    yield ti.tobuf()

                    if size > 0:
                        obj = s3_client.get_object(Bucket=bucket, Key=key)
                        body = obj["Body"]
                        while chunk := body.read(65536):
                            yield chunk

                        pad = (512 - (size % 512)) % 512
                        if pad > 0:
                            yield b"\x00" * pad
        except Exception as e:
            print(f"Error streaming prefix {prefix} in backup: {e}", flush=True)

    yield b"\x00" * 1024


def get_s3_backup_stats(s3_client, bucket: str) -> dict:
    paginator = s3_client.get_paginator("list_objects_v2")
    stats = {
        "status": "ok",
        "total_count": 0,
        "total_bytes": 0,
        "results_count": 0,
        "archive_count": 0,
        "golden_count": 0,
        "raw_count": 0,
    }
    for prefix in ("results/", "archive/", "golden/", "raw/"):
        try:
            pages = paginator.paginate(Bucket=bucket, Prefix=prefix)
            for page in pages:
                for item in page.get("Contents", []):
                    key = item["Key"]
                    if key.endswith("/"):
                        continue
                    stats["total_count"] += 1
                    stats["total_bytes"] += item["Size"]
                    if key.startswith("results/"):
                        stats["results_count"] += 1
                    elif key.startswith("archive/"):
                        stats["archive_count"] += 1
                    elif key.startswith("golden/"):
                        stats["golden_count"] += 1
                    elif key.startswith("raw/"):
                        stats["raw_count"] += 1
        except Exception as e:
            print(f"Error counting stats for {prefix}: {e}", flush=True)
    return stats


def get_satellite_type(p: dict) -> str:
    summary = p.get("summary") or {}
    sat_type = summary.get("satellite_type")
    if sat_type:
        return sat_type

    sat_upper = (p.get("satellite") or "").upper()
    if "ISS" in sat_upper:
        return "SpaceStation"
    elif "METEOR" in sat_upper:
        return "WeatherSatellite"
    elif "FUNCUBE" in sat_upper or "AO-73" in sat_upper:
        return "CubeSat"
    return "GenericSatellite"


def has_decoded_images(p: dict) -> bool:
    """スペクトログラムおよび AI 補完物以外の復調画像ファイルが存在するか判定する。"""
    files = p.get("files") or {}
    file_keys = files.keys() if isinstance(files, dict) else files
    return any(
        any(fname.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".bmp"))
        and "spectrogram" not in fname.lower()
        and not is_inpainted_file(fname)
        for fname in file_keys
    )


def count_decoded_images(p: dict) -> int:
    """スペクトログラムおよび AI 補完物以外の復調画像ファイル数を返す。"""
    files = p.get("files") or {}
    file_keys = files.keys() if isinstance(files, dict) else files
    return sum(
        1
        for fname in file_keys
        if any(fname.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".bmp"))
        and "spectrogram" not in fname.lower()
        and not is_inpainted_file(fname)
    )


def is_demod_successful(p: dict) -> bool:
    """
    パスデータが復調に成功した（中身が見える成果が得られた）かを判定する。
    - 気象衛星: スペクトログラム以外の復調気象画像（MSU-MR 等）が 1 枚以上生成されていること
    - キューブサット / 宇宙ステーション / その他: デコードされたパケット数が 1 件以上あること
    """
    if has_decoded_images(p):
        return True

    summary = p.get("summary") or {}
    packets_count = summary.get("packets_count", 0)
    if packets_count > 0:
        return True

    return False


def get_pass_timestamp(p: dict) -> datetime:
    """パスの観測開始日時 (UTC) を返す。"""
    pass_id = p.get("pass_id", "")
    _, parsed_dt = parse_pass_id(pass_id)
    dt = parsed_dt or p.get("last_modified_dt")
    if dt is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if getattr(dt, "tzinfo", None) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def get_pass_max_elevation(p: dict, compute_if_missing: bool = False):
    """
    パスの最大仰角を返す。キャッシュ済みなら即返し、compute_if_missing=True の場合のみ
    TLE から軽量に算出して p['max_elevation'] へキャッシュする。
    """
    max_el = p.get("max_elevation")
    if max_el is None:
        summary = p.get("summary") or {}
        max_el = summary.get("max_elevation")
    if max_el is None:
        tm = p.get("telemetry_metrics") or {}
        max_el = tm.get("max_elevation")
    if max_el is not None:
        try:
            return float(max_el)
        except (TypeError, ValueError):
            return None

    if not compute_if_missing:
        return None

    sat = p.get("satellite") or ""
    pass_id = p.get("pass_id") or ""
    _, parsed_dt = parse_pass_id(pass_id)
    tle = load_tle_for_satellite(sat)
    if parsed_dt and tle:
        try:
            summary = p.get("summary") or {}
            dur = int(float(summary.get("duration_seconds") or summary.get("recording_duration_sec") or 240.0))
            calc = OrbitCalculator()
            pts = calc.calculate_trajectory(tle[0], tle[1], parsed_dt, dur, step_seconds=15)
            if pts:
                val = float(max(pt.el for pt in pts))
                p["max_elevation"] = val
                return val
        except Exception:
            pass
    return None


def pass_matches_query(p: dict, q_lower: str) -> bool:
    """キーワードが衛星名・パスID・サマリー・パケット内容に部分一致するか判定する。"""
    if not q_lower:
        return True
    sat = (p.get("satellite") or "").lower()
    pass_id = (p.get("pass_id") or "").lower()
    if q_lower in sat or q_lower in pass_id:
        return True

    summary = p.get("summary") or {}
    for key in ("summary_text", "signal_type", "frequency_label"):
        val = summary.get(key)
        if val and q_lower in str(val).lower():
            return True

    packets = p.get("packets")
    if packets:
        try:
            pkt_str = json.dumps(packets, ensure_ascii=False).lower()
            if q_lower in pkt_str:
                return True
        except Exception:
            pass
    return False


def filter_and_sort_passes(
    all_passes: list,
    *,
    category: str = "all",
    demod_only: bool = False,
    has_image: bool = False,
    inpainted_only: bool = False,
    satellite: str = "all",
    period: str = "all",
    min_el: float = 0.0,
    q: str = "",
    sort_by: str = "newest",
    now_dt: datetime | None = None,
) -> tuple[list, dict]:
    """
    パス一覧を各種条件でフィルタリング・ソートし、集計カウントとともに返す。
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    counts = {
        "all": 0,
        "spacestation": 0,
        "weathersatellite": 0,
        "cubesat": 0,
        "genericsatellite": 0,
        "demod_success": 0,
        "has_image": 0,
        "inpainted": 0,
        "satellites": [],
    }
    sat_counts = {}
    for p in all_passes:
        st = get_satellite_type(p).lower()
        counts["all"] += 1
        if st in counts:
            counts[st] += 1
        if is_demod_successful(p):
            counts["demod_success"] += 1
        if has_decoded_images(p):
            counts["has_image"] += 1
        if has_inpainted_images(p):
            counts["inpainted"] += 1
        sat_name = p.get("satellite") or ""
        if sat_name:
            sat_counts[sat_name] = sat_counts.get(sat_name, 0) + 1

    counts["satellites"] = [
        {"name": name, "count": cnt}
        for name, cnt in sorted(sat_counts.items(), key=lambda x: (-x[1], x[0]))
    ]

    period_hours_map = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}
    cutoff_dt = None
    if period in period_hours_map:
        cutoff_dt = now_dt - timedelta(hours=period_hours_map[period])

    need_el = (min_el > 0.0) or (sort_by == "max_el_desc")
    q_lower = (q or "").strip().lower()

    matched_passes = []
    for p in all_passes:
        st = get_satellite_type(p)
        if category != "all" and st.lower() != category.lower():
            continue
        if satellite and satellite != "all" and (p.get("satellite") or "") != satellite:
            continue
        if demod_only and not is_demod_successful(p):
            continue
        if has_image and not has_decoded_images(p):
            continue
        if inpainted_only and not has_inpainted_images(p):
            continue
        if cutoff_dt is not None and get_pass_timestamp(p) < cutoff_dt:
            continue
        if min_el > 0.0:
            el = get_pass_max_elevation(p, compute_if_missing=need_el)
            if el is None or el < min_el:
                continue
        if q_lower and not pass_matches_query(p, q_lower):
            continue
        matched_passes.append(p)

    if sort_by == "oldest":
        matched_passes.sort(key=get_pass_timestamp)
    elif sort_by == "max_el_desc":
        matched_passes.sort(
            key=lambda p: (
                el if (el := get_pass_max_elevation(p, compute_if_missing=True)) is not None else -1.0,
                get_pass_timestamp(p),
            ),
            reverse=True,
        )
    elif sort_by == "packets_desc":
        matched_passes.sort(
            key=lambda p: (
                int((p.get("summary") or {}).get("packets_count", 0) or 0),
                count_decoded_images(p),
                get_pass_timestamp(p),
            ),
            reverse=True,
        )
    else:
        matched_passes.sort(key=get_pass_timestamp, reverse=True)

    return matched_passes, counts


def build_timeline_buckets(matched_passes: list, sort_by: str = "newest") -> list[dict]:
    """
    時系列ソート (newest / oldest) のパス一覧から、Google Photos 風タイムラインスクラバー用の
    JST 日付バケット一覧（date, ym, label, short_label, month_label, offset, count）を生成する。
    """
    if sort_by not in ("newest", "oldest") or not matched_passes:
        return []

    jst = timezone(timedelta(hours=9))
    buckets = []
    bucket_map = {}

    for idx, p in enumerate(matched_passes):
        ts = get_pass_timestamp(p)
        if ts.year <= 1970:
            continue
        ts_jst = ts.astimezone(jst)
        date_str = ts_jst.strftime("%Y-%m-%d")
        if date_str not in bucket_map:
            b = {
                "date": date_str,
                "ym": ts_jst.strftime("%Y-%m"),
                "label": f"{ts_jst.year}年{ts_jst.month}月{ts_jst.day}日",
                "short_label": f"{ts_jst.month}/{ts_jst.day}",
                "month_label": f"{ts_jst.year}年{ts_jst.month}月",
                "offset": idx,
                "count": 1,
            }
            bucket_map[date_str] = b
            buckets.append(b)
        else:
            bucket_map[date_str]["count"] += 1

    return buckets


def compute_observation_stats(
    all_passes: list,
    now_dt: datetime | None = None,
    next_best_passes: dict | None = None,
) -> dict:
    """
    全観測パスからダッシュボード上部ミニバー向けの統計情報を集計する。
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    jst = timezone(timedelta(hours=9))
    now_jst = now_dt.astimezone(jst)

    total_passes = len(all_passes)
    demod_success_passes = 0
    total_packets = 0
    total_images = 0
    total_duration_sec = 0.0
    timestamps = []

    sat_map = {}
    el_bands = {
        "high": {"label": "高仰角 (45°+)", "total": 0, "success": 0, "rate_pct": 0.0},
        "mid": {"label": "中仰角 (20°〜45°)", "total": 0, "success": 0, "rate_pct": 0.0},
        "low": {"label": "低仰角 (<20°)", "total": 0, "success": 0, "rate_pct": 0.0},
    }

    # 直近7日間 (JST) の日付バケット
    daily_buckets = {}
    daily_order = []
    for offset in range(6, -1, -1):
        d = (now_jst - timedelta(days=offset)).date()
        key = d.strftime("%Y-%m-%d")
        daily_order.append((key, d.strftime("%m/%d")))
        daily_buckets[key] = {"total": 0, "success": 0}

    for p in all_passes:
        sat = p.get("satellite") or "Unknown"
        st = get_satellite_type(p)
        summary = p.get("summary") or {}
        pkts = int(summary.get("packets_count", 0) or 0)
        imgs = count_decoded_images(p)
        dur = summary.get("duration_seconds") or summary.get("recording_duration_sec") or 0.0
        try:
            dur_val = float(dur)
        except (TypeError, ValueError):
            dur_val = 0.0

        success = is_demod_successful(p)
        if success:
            demod_success_passes += 1
        total_packets += pkts
        total_images += imgs
        total_duration_sec += max(0.0, dur_val)

        ts = get_pass_timestamp(p)
        if ts.year > 1970:
            timestamps.append(ts)
            ts_jst_key = ts.astimezone(jst).strftime("%Y-%m-%d")
            if ts_jst_key in daily_buckets:
                daily_buckets[ts_jst_key]["total"] += 1
                if success:
                    daily_buckets[ts_jst_key]["success"] += 1

        if sat not in sat_map:
            sat_map[sat] = {
                "satellite": sat,
                "satellite_type": st,
                "total": 0,
                "success": 0,
                "packets": 0,
                "images": 0,
                "el_sum": 0.0,
                "el_count": 0,
            }
        entry = sat_map[sat]
        entry["total"] += 1
        if success:
            entry["success"] += 1
        entry["packets"] += pkts
        entry["images"] += imgs

        max_el = get_pass_max_elevation(p, compute_if_missing=True)
        if max_el is not None and max_el > 0.0:
            entry["el_sum"] += max_el
            entry["el_count"] += 1
            if max_el >= 45.0:
                band = "high"
            elif max_el >= 20.0:
                band = "mid"
            else:
                band = "low"
            el_bands[band]["total"] += 1
            if success:
                el_bands[band]["success"] += 1

    for band_data in el_bands.values():
        t = band_data["total"]
        band_data["rate_pct"] = round((band_data["success"] / t) * 100.0, 1) if t > 0 else 0.0

    by_satellite = []
    next_best_map = next_best_passes or {}
    for entry in sorted(sat_map.values(), key=lambda x: (-x["total"], x["satellite"])):
        t = entry["total"]
        by_satellite.append({
            "satellite": entry["satellite"],
            "satellite_type": entry["satellite_type"],
            "total": t,
            "success": entry["success"],
            "success_rate_pct": round((entry["success"] / t) * 100.0, 1) if t > 0 else 0.0,
            "packets": entry["packets"],
            "images": entry["images"],
            "avg_max_el": round(entry["el_sum"] / entry["el_count"], 1) if entry["el_count"] > 0 else None,
            "next_best_pass": next_best_map.get(entry["satellite"]),
        })

    daily_trend = [
        {
            "date": label,
            "total": daily_buckets[key]["total"],
            "success": daily_buckets[key]["success"],
        }
        for key, label in daily_order
    ]

    success_rate_pct = round((demod_success_passes / total_passes) * 100.0, 1) if total_passes > 0 else 0.0

    return {
        "total_passes": total_passes,
        "demod_success_passes": demod_success_passes,
        "success_rate_pct": success_rate_pct,
        "total_packets": total_packets,
        "total_images": total_images,
        "total_duration_hours": round(total_duration_sec / 3600.0, 1),
        "oldest_pass_iso": min(timestamps).astimezone(jst).strftime("%Y-%m-%d") if timestamps else None,
        "newest_pass_iso": max(timestamps).astimezone(jst).strftime("%Y-%m-%d") if timestamps else None,
        "by_satellite": by_satellite,
        "by_elevation_band": el_bands,
        "daily_trend": daily_trend,
        "next_best_passes": next_best_map,
    }


def resolve_card_metadata(p: dict):
    summary = p.get("summary") or {}
    sat = p.get("satellite", "")
    sat_upper = sat.upper()

    sat_type = get_satellite_type(p)
    signal_type = summary.get("signal_type")
    freq_label = summary.get("frequency_label")
    raw_icon = summary.get("display_icon")
    icon = raw_icon if (isinstance(raw_icon, str) and raw_icon.isascii() and raw_icon.strip()) else None
    summary_text = summary.get("summary_text", "")

    if not signal_type or not freq_label or not icon:
        if sat_type == "SpaceStation":
            signal_type = signal_type or "APRS / AX.25 (1200bps AFSK)"
            freq_label = freq_label or "145.825 MHz"
            icon = icon or "[ISS]"
        elif sat_type == "WeatherSatellite":
            signal_type = signal_type or "LRPT (QPSK 72kbps)"
            freq_label = freq_label or "137.900 MHz"
            icon = icon or "[METEOR]"
        elif sat_type == "CubeSat":
            signal_type = signal_type or "BPSK (1200bps Telemetry)"
            freq_label = freq_label or "145.935 MHz"
            icon = icon or "[CUBESAT]"
        else:
            signal_type = signal_type or "Audio / RF Spectrum"
            freq_label = freq_label or "-"
            icon = icon or "[SAT]"

    return sat_type, signal_type, freq_label, icon, summary_text


TELEMETRY_EXPLANATIONS = {
    "tca": {
        "title": "TCA (Time of Closest Approach / 最接近通過時刻)",
        "formula": "v_r(t) = 0,  d(Range)/dt = 0",
        "theory": "衛星が観測点に最も接近し、視線速度がゼロとなる基準時刻。接近（負の視線速度）から離脱（正の視線速度）へ反転する境界点です。",
        "balcony": "空間距離が最小となるため電波強度がピークに達し、ドップラー偏移がゼロを横切る観測のコア時刻です。",
    },
    "elevation": {
        "title": "Max Elevation & Azimuth (最大仰角・通過方位)",
        "formula": "El = arcsin(u / Range),  Az = arctan2(e, n)",
        "theory": "地平線 (0°) から天頂 (90°) を測る最高仰角と、その瞬間の水平方位角（北0°, 東90°, 南180°, 西270°）。",
        "balcony": "北向き開口窓 (El 25°〜60°, Az 250°〜110°) に最大仰角が収まるパスほど、上階の庇や手すりの遮蔽を避けて強力な直接波を受信できます。",
    },
    "window": {
        "title": "Sky Window Duration (開口窓滞在時間)",
        "formula": "T_window = Σ [t | Az(t) ∈ [250°, 110°] ∧ El(t) ∈ [25°, 60°]]",
        "theory": "ベランダの幾何学的視野限界（手すり下限〜庇上限）内を衛星が通過した実効時間と、進入・離脱方位。",
        "balcony": "南側を鉄筋コンクリートが遮るため、直接波を受信できる正味のチャンスはこの開口窓通過時間（通常2〜4分間）に限られます。",
    },
    "norad": {
        "title": "NORAD Cat ID & Orbit Type (軌道分類)",
        "formula": "TLE Line 1 (Columns 3-7: Catalog Number), 軌道傾斜角 i",
        "theory": "北米航空宇宙防衛司令部が付与する一意の衛星番号と、軌道傾斜角 i から分類される軌道特性。",
        "balcony": "ISS (i=51.6°) は西から東へ傾いて飛び、気象衛星やCubeSat (i≈98° 太陽同期極軌道) は北極上空からベランダ正面へ進入します。",
    },
    "range": {
        "title": "Slant Range (斜距離・空間幾何距離)",
        "formula": "Range = |r_sat(t) - r_obs| = √(e² + n² + u²) [km]",
        "theory": "地上局アンテナから衛星本体までの直線空間距離。",
        "balcony": "低軌道衛星は約500km（直上付近）から2500km（地平線付近）まで激変し、電波の幾何学的拡散減衰（FSPL）に直結します。",
    },
    "fspl": {
        "title": "FSPL (自由空間伝搬損失)",
        "formula": "FSPL = 20 log₁₀(d_km) + 20 log₁₀(f_MHz) + 32.44 [dB]",
        "theory": "等方性アンテナから放射された電波が、真空中を球面拡散伝搬する際の幾何学的減衰量。",
        "balcony": "距離変動に伴いパス中に 10〜15 dB も減衰量が変化し、AOS/LOS 付近と TCA 付近での受信電力の山なり曲線の主因となります。",
    },
    "doppler": {
        "title": "Doppler Shift & df/dt (ドップラー周波数偏移)",
        "formula": "Δf = -f₀ × (v_r / c) [Hz],  df/dt [Hz/s]",
        "theory": "衛星の高速飛行（時速約2.8万km）に伴う相対視線速度 v_r による周波数ズレと、TCA通過時の周波数変化率。",
        "balcony": "TCA通過時に変化率 df/dt（S字カーブの傾き）が最大となり、スペクトログラム上に美しい変曲点として刻まれます。",
    },
    "protocol": {
        "title": "Protocol & Modulation (物理・通信諸元)",
        "formula": "AFSK 1200bps (Bell 202) / BPSK / QPSK 72kbps",
        "theory": "高周波搬送波にデジタルビット列を変調する方式と、データリンク層プロトコル（AX.25等）。",
        "balcony": "ISSは音声FM帯でのAFSK変調、CubeSatは低電力に強いBPSK、気象衛星は高密度画像を送るQPSKを採用しています。",
    },
    "decode": {
        "title": "Decode Stats & CRC (パケット復号実績)",
        "formula": "CRC-16-CCITT / FCS Checksum Pass",
        "theory": "受信電波からノイズを取り除き、誤り検出符号 (CRC) を通過した正常パケットの検出数。",
        "balcony": "ベランダの手すり反射（マルチパス）や都市雑音に打ち勝ち、1ビットの誤りもなく地上局で復号できた正味の実績です。",
    },
}


def resolve_pass_telemetry_metrics(p: dict) -> dict:
    """
    パスデータ p から地上局テレメトリ諸元を算出・キャッシュして返す。
    TLE 計算が不可能な場合でも安全なフォールバック値を返す。
    """
    if p.get("telemetry_metrics"):
        return p["telemetry_metrics"]

    satellite = p.get("satellite", "")
    pass_id = p.get("pass_id", "")
    cat_info = lookup_satellite_catalog(satellite)
    summary = p.get("summary") or {}

    duration = summary.get("duration_seconds") or summary.get("recording_duration_sec") or 406.0
    try:
        duration_sec = int(float(duration))
    except (ValueError, TypeError):
        duration_sec = 406

    parsed_sat, start_time = parse_pass_id(pass_id)
    if not start_time:
        start_time = p.get("last_modified_dt") or datetime.now(timezone.utc)

    tle = load_tle_for_satellite(satellite)
    metrics = None
    if tle:
        try:
            calc = OrbitCalculator()
            points = calc.calculate_trajectory(
                tle_line1=tle[0],
                tle_line2=tle[1],
                start_time=start_time,
                duration_seconds=duration_sec,
                step_seconds=5,
            )
            metrics = compute_pass_telemetry_metrics(
                satellite_name=satellite,
                points=points,
                freq_mhz=cat_info.get("default_freq_mhz"),
                norad_id=cat_info.get("norad_id"),
                inclination_deg=cat_info.get("inclination_deg"),
            )
        except Exception as e:
            print(f"Error computing telemetry metrics for {pass_id}: {e}", flush=True)

    if not metrics:
        # 安全なフォールバック辞書
        metrics = {
            "satellite": satellite,
            "norad_id": cat_info.get("norad_id"),
            "orbit_type": cat_info.get("orbit_type", "LEO"),
            "inclination_deg": cat_info.get("inclination_deg"),
            "protocol": cat_info.get("protocol", "RF Spectrum"),
            "freq_mhz": cat_info.get("default_freq_mhz", 145.825),
            "tca_time_iso": p.get("last_modified", "-"),
            "tca_second": 0,
            "max_elevation": 0.0,
            "max_elevation_azimuth": 0.0,
            "min_range_km": 0.0,
            "max_range_km": 0.0,
            "min_fspl_db": 0.0,
            "max_fspl_db": 0.0,
            "delta_fspl_db": 0.0,
            "max_doppler_hz": 0.0,
            "tca_df_dt_hz_s": 0.0,
            "window_duration_seconds": 0,
            "window_aos_az": None,
            "window_los_az": None,
        }

    p["telemetry_metrics"] = metrics
    return metrics


def render_telemetry_grid_html(metrics: dict, packets_count: int, sat_type: str, last_modified_str: str) -> str:
    """
    HUD 風 地上局テレメトリグリッド（9項目）およびギーク解説ツールチップを生成。
    """
    def make_item(key: str, icon: str, label: str, val_main: str, val_sub: str, col_class: str) -> str:
        exp = TELEMETRY_EXPLANATIONS.get(key, {})
        title_esc = html.escape(exp.get("title", label))
        formula_esc = html.escape(exp.get("formula", ""))
        theory_esc = html.escape(exp.get("theory", ""))
        balcony_esc = html.escape(exp.get("balcony", ""))

        return f"""
        <div class="telemetry-item {col_class}">
          <div class="telemetry-label-row">
            <span class="telemetry-label" onclick="toggleGeekTooltip(event, this.parentElement.parentElement)">
              {icon} {label} <span class="telemetry-info-badge">ⓘ</span>
            </span>
          </div>
          <div class="telemetry-val">
            {val_main} <span class="telemetry-subval">{val_sub}</span>
          </div>
          <div class="geek-tooltip" onclick="event.stopPropagation()">
            <div class="geek-tooltip-header">
              <div class="geek-tooltip-title">{title_esc}</div>
              <button type="button" class="geek-tooltip-close" aria-label="解説を閉じる" onclick="closeAllGeekTooltips()">&times;</button>
            </div>
            <div class="geek-tooltip-section">
              <div class="geek-tooltip-tag">物理・数学的定義</div>
              <div class="geek-tooltip-formula">{formula_esc}</div>
              <div class="geek-tooltip-body">{theory_esc}</div>
            </div>
            <div class="geek-tooltip-section">
              <div class="geek-tooltip-tag">ベランダ観測メモ</div>
              <div class="geek-tooltip-body">{balcony_esc}</div>
            </div>
          </div>
        </div>
        """

    # 1. TCA
    tca_iso = metrics.get("tca_time_iso", "")
    tca_disp = tca_iso
    if "T" in tca_iso:
        try:
            dt = datetime.fromisoformat(tca_iso.replace("Z", "+00:00"))
            tca_disp = dt.strftime("%H:%M:%S UTC")
        except Exception:
            pass
    item_tca = make_item("tca", "01", "TCA (最接近)", tca_disp, f"(t={metrics.get('tca_second', 0)}s)", "telemetry-col-left")

    # 2. Max El
    max_el = metrics.get("max_elevation", 0.0)
    max_el_az = metrics.get("max_elevation_azimuth", 0.0)
    item_el = make_item("elevation", "02", "MAX EL (最大仰角)", f"{max_el}°", f"(Az {max_el_az}°)", "telemetry-col-center")

    # 3. Sky Window
    win_sec = metrics.get("window_duration_seconds", 0)
    aos_az = metrics.get("window_aos_az")
    los_az = metrics.get("window_los_az")
    win_sub = f"({aos_az}°→{los_az}°)" if (aos_az is not None and los_az is not None) else "(遮蔽なし)"
    item_win = make_item("window", "03", "SKY WINDOW (開口窓)", f"{win_sec} 秒", win_sub, "telemetry-col-right")

    # 4. NORAD
    norad_id = metrics.get("norad_id")
    norad_str = f"#{norad_id}" if norad_id else "-"
    orbit_type = metrics.get("orbit_type", "LEO")
    item_norad = make_item("norad", "04", "NORAD / 軌道", norad_str, f"({orbit_type})", "telemetry-col-left")

    # 5. Slant Range
    min_r = metrics.get("min_range_km", 0.0)
    max_r = metrics.get("max_range_km", 0.0)
    item_range = make_item("range", "05", "SLANT RANGE (斜距離)", f"{min_r} km", f"(Max: {max_r}km)", "telemetry-col-center")

    # 6. FSPL
    min_fspl = metrics.get("min_fspl_db", 0.0)
    delta_fspl = metrics.get("delta_fspl_db", 0.0)
    item_fspl = make_item("fspl", "06", "FSPL (伝搬損失)", f"{min_fspl} dB", f"(Δ {delta_fspl}dB)", "telemetry-col-right")

    # 7. Doppler
    max_dop = metrics.get("max_doppler_hz", 0.0)
    df_dt = metrics.get("tca_df_dt_hz_s", 0.0)
    item_dop = make_item("doppler", "07", "DOPPLER (理論偏移)", f"±{max_dop} Hz", f"({df_dt} Hz/s)", "telemetry-col-left")

    # 8. Protocol
    proto = metrics.get("protocol", "RF Spectrum")
    freq_mhz = metrics.get("freq_mhz", 145.825)
    item_proto = make_item("protocol", "08", "PROTOCOL (通信諸元)", proto, f"({freq_mhz} MHz)", "telemetry-col-center")

    # 9. Decode Stats
    stats_main = f"{packets_count} パケット" if sat_type == "SpaceStation" else f"{packets_count} フレーム"
    stats_sub = "CRC正常" if packets_count > 0 else "信号なし"
    item_decode = make_item("decode", "09", "DECODE STATS (復号)", stats_main, f"({stats_sub})", "telemetry-col-right")

    return f"""
    <div class="telemetry-panel">
      <div class="telemetry-panel-header">
        <span>テレメトリ ＆ 軌道諸元 (Telemetry &amp; Orbital)</span>
        <span class="telemetry-panel-hint">ⓘ で物理解説を表示</span>
      </div>
      <div class="telemetry-grid">
        {item_tca}
        {item_el}
        {item_win}
        {item_norad}
        {item_range}
        {item_fspl}
        {item_dop}
        {item_proto}
        {item_decode}
      </div>
    </div>
    """


def extract_telemetry_fields(pkt: dict) -> dict:
    """
    CubeSat 等のテレメトリフレームから主要な生体諸元（電圧・電流・温度・日照等）を安全に抽出。
    """
    if not isinstance(pkt, dict):
        return {}

    t = pkt.get("telemetry")
    if not isinstance(t, dict):
        t = pkt

    # 小文字化・記号除去キーのマッピングを作成
    t_lower = {}
    for k, v in t.items():
        clean_key = str(k).lower().replace("_", "").replace("-", "")
        t_lower[clean_key] = v

    res = {}

    # 1. バッテリ電圧 (batteryvoltage / battery_voltage / battvolt)
    for k in ["batteryvoltage", "battvolt", "vbatt", "batteryv"]:
        if k in t_lower and t_lower[k] not in ("", None):
            try:
                val = float(t_lower[k])
                if val > 100:  # mV 単位
                    res["battery_voltage"] = f"{val / 1000.0:.2f} V"
                else:
                    res["battery_voltage"] = f"{val:.2f} V"
                break
            except (ValueError, TypeError):
                pass

    # 2. バッテリ温度 (batterytemp / epstemperature / boardtemp)
    for k in ["batterytemp", "epstemperature", "batttemp", "boardtemp"]:
        if k in t_lower and t_lower[k] not in ("", None):
            try:
                val = float(t_lower[k])
                res["battery_temp"] = f"{val:.1f} ℃"
                break
            except (ValueError, TypeError):
                pass

    # 3. 太陽電池発電電流 / 電圧 (photocurrent / solar_panel_voltage / photovoltage)
    for k in ["photocurrent", "solarcurrent"]:
        if k in t_lower and t_lower[k] not in ("", None):
            try:
                val = float(t_lower[k])
                res["solar_current"] = f"{val:.0f} mA"
                break
            except (ValueError, TypeError):
                pass
    if "solar_current" not in res:
        for k in ["solarpanelvoltage", "photovoltage"]:
            if k in t_lower and t_lower[k] not in ("", None):
                try:
                    val = float(t_lower[k])
                    res["solar_current"] = f"{val:.2f} V"
                    break
                except (ValueError, TypeError):
                    pass

    # 4. システム消費電流 (systemcurrent / syscurrent)
    for k in ["systemcurrent", "syscurrent", "buscurrent"]:
        if k in t_lower and t_lower[k] not in ("", None):
            try:
                val = float(t_lower[k])
                res["system_current"] = f"{val:.0f} mA"
                break
            except (ValueError, TypeError):
                pass

    # 5. RF 送信出力 (fwdpwr / txpower)
    for k in ["fwdpwr", "txpwr", "rfpower", "txpower"]:
        if k in t_lower and t_lower[k] not in ("", None):
            try:
                val = float(t_lower[k])
                res["tx_power"] = f"{val:.0f} mW"
                break
            except (ValueError, TypeError):
                pass

    # 6. 日照 / 蝕環境 (eclipse)
    if "eclipse" in t_lower:
        e_val = str(t_lower["eclipse"]).strip().lower()
        if e_val in ("false", "0", "no"):
            res["orbit_sunlight"] = "日照中 (Sun)"
        elif e_val in ("true", "1", "yes"):
            res["orbit_sunlight"] = "蝕・日陰 (Eclipse)"

    # 7. シーケンス番号 (seqnumber / sequencenumber / seq)
    for k in ["seqnumber", "sequencenumber", "seq"]:
        if k in t_lower and t_lower[k] not in ("", None):
            res["sequence_number"] = f"#{t_lower[k]}"
            break
    if "sequence_number" not in res and isinstance(pkt.get("sequence_number"), (int, str)):
        res["sequence_number"] = f"#{pkt['sequence_number']}"

    # 8. セーフモード (safemode)
    if "safemode" in t_lower:
        s_val = str(t_lower["safemode"]).strip().lower()
        res["safe_mode"] = "SAFE MODE" if s_val in ("true", "1", "yes") else "NORMAL"

    # 9. リブート回数 (rebootcount)
    if "rebootcount" in t_lower and t_lower["rebootcount"] not in ("", None):
        try:
            res["reboot_count"] = f"{int(t_lower['rebootcount']):,}"
        except (ValueError, TypeError):
            res["reboot_count"] = str(t_lower["rebootcount"])

    return res


def render_packet_preview_html(packet_items: list, sat_type: str) -> str:
    """
    受信したパケット（CubeSat 宇宙機生体テレメトリ / APRS 等）をインラインでチラ見せ表示。
    """
    if not packet_items:
        return ""

    # 最新の最大2件を表示
    recent_pkts = packet_items[-2:]

    # CubeSat テレメトリかどうかの判定
    has_telemetry = any(
        isinstance(p, dict) and (
            "telemetry" in p
            or "batteryvoltage" in p
            or "photocurrent" in p
            or "battery_voltage" in p
            or "eps_temperature" in p
            or "seqnumber" in p
        )
        for p in recent_pkts
    ) or (sat_type == "CubeSat")

    if has_telemetry:
        # 最新フレームから HUD 諸元を抽出
        latest_pkt = recent_pkts[-1] if recent_pkts else {}
        hud_fields = extract_telemetry_fields(latest_pkt)

        hud_grid_html = ""
        if hud_fields:
            hud_items = []
            if "sequence_number" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">Frame Seq</span>
                  <span class="hud-stat-val status-good">{html.escape(hud_fields['sequence_number'])}</span>
                </div>
                """)
            if "battery_voltage" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">Batt Voltage</span>
                  <span class="hud-stat-val">{html.escape(hud_fields['battery_voltage'])}</span>
                </div>
                """)
            if "battery_temp" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">Batt Temp</span>
                  <span class="hud-stat-val">{html.escape(hud_fields['battery_temp'])}</span>
                </div>
                """)
            if "solar_current" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">Solar Gen</span>
                  <span class="hud-stat-val status-good">{html.escape(hud_fields['solar_current'])}</span>
                </div>
                """)
            if "system_current" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">Bus Current</span>
                  <span class="hud-stat-val">{html.escape(hud_fields['system_current'])}</span>
                </div>
                """)
            if "tx_power" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">RF Tx Power</span>
                  <span class="hud-stat-val">{html.escape(hud_fields['tx_power'])}</span>
                </div>
                """)
            if "orbit_sunlight" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">Orbit Illum</span>
                  <span class="hud-stat-val">{html.escape(hud_fields['orbit_sunlight'])}</span>
                </div>
                """)
            if "safe_mode" in hud_fields:
                is_warn = "SAFE" in hud_fields["safe_mode"]
                val_cls = "status-warn" if is_warn else "status-good"
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">System Mode</span>
                  <span class="hud-stat-val {val_cls}">{html.escape(hud_fields['safe_mode'])}</span>
                </div>
                """)
            if "reboot_count" in hud_fields:
                hud_items.append(f"""
                <div class="hud-stat-item">
                  <span class="hud-stat-label">Reboot Count</span>
                  <span class="hud-stat-val">{html.escape(hud_fields['reboot_count'])}</span>
                </div>
                """)

            hud_grid_html = f"""
            <div class="cubesat-telemetry-hud">
              {''.join(hud_items)}
            </div>
            """

        # フレームごとのサマリ行
        lines_html = []
        for pkt in recent_pkts:
            f_fields = extract_telemetry_fields(pkt)
            seq = f_fields.get("sequence_number", "")
            ftype = pkt.get("frame_type") or pkt.get("satellite") or "Telemetry"
            ts = pkt.get("timestamp", "")
            ts_short = ts.split("T")[-1][:8] if "T" in ts else ts

            parts = []
            if "battery_voltage" in f_fields:
                parts.append(f"Batt: {f_fields['battery_voltage']}")
            if "solar_current" in f_fields:
                parts.append(f"Solar: {f_fields['solar_current']}")
            if "battery_temp" in f_fields:
                parts.append(f"Temp: {f_fields['battery_temp']}")
            if "tx_power" in f_fields:
                parts.append(f"Tx: {f_fields['tx_power']}")
            if "orbit_sunlight" in f_fields:
                parts.append(f_fields["orbit_sunlight"])

            summary_info = " | ".join(parts) if parts else html.escape(str(pkt.get("telemetry") or pkt.get("raw_frame", ""))[:80])
            seq_part = f"""<span class="packet-preview-src">{html.escape(seq or ftype)}</span>"""
            ts_part = f"""<span style="color: var(--text-muted); font-size: 0.72rem; margin-right: 4px;">[{html.escape(ts_short)}]</span>""" if ts_short else ""

            line = f"""
            <div class="packet-preview-line">
              {ts_part}{seq_part}: {summary_info}
            </div>
            """
            lines_html.append(line)

        content_html = hud_grid_html + "".join(lines_html)
        title_text = f"テレメトリプレビュー ({len(packet_items)} フレーム中 直近 {len(recent_pkts)} 件)"
    else:
        # APRS / パケット通信
        lines_html = []
        for pkt in recent_pkts:
            src = html.escape(str(pkt.get("from") or pkt.get("source") or ""))
            dst = html.escape(str(pkt.get("to") or pkt.get("destination") or ""))
            route = pkt.get("route") or []
            route_str = f" via {html.escape(','.join(route))}" if route else ""

            payload = pkt.get("comment") or pkt.get("message") or pkt.get("data") or pkt.get("raw") or ""
            payload_esc = html.escape(str(payload))

            if src or dst:
                prefix = f"""<span class="packet-preview-src">&gt; {src or 'SRC'}</span><span class="packet-preview-dst">&gt;{dst or 'DST'}{route_str}:</span>"""
            else:
                prefix = f"""<span class="packet-preview-src">&gt; FRAME:</span>"""

            line = f"""
            <div class="packet-preview-line">
              {prefix} {payload_esc}
            </div>
            """
            lines_html.append(line)

        content_html = "".join(lines_html)
        title_text = f"パケットプレビュー ({len(packet_items)} 件中 直近 {len(recent_pkts)} 件)"

    return f"""
    <div class="packet-preview-container">
      <div class="packet-preview-header">
        <span>{title_text}</span>
        <span style="font-family: var(--font-mono); font-size: 0.72rem; color: var(--status-ok);">CRC: PASS</span>
      </div>
      {content_html}
    </div>
    """


def render_inpainted_panel_html(p: dict) -> str:
    """AI 欠損補完成果物の専用表示・Before/After 比較パネル HTML を生成する。"""
    if not has_inpainted_images(p):
        return ""

    files = p.get("files") or {}
    meta = p.get("inpaint_meta") or {}
    model_m = meta.get("model") or {}
    qual_m = meta.get("quality") or {}
    ist = meta.get("input_stats") or {}
    reg = meta.get("registration") or {}

    ver_raw = meta.get("generated_at_utc") or model_m.get("config_hash") or ""
    v_qs = f"&v={urllib.parse.quote(str(ver_raw))}" if ver_raw else ""

    def _view_url(s3_key: str | None) -> str:
        if not s3_key:
            return ""
        return f"/view?key={urllib.parse.quote(s3_key)}{v_qs}"

    avhrr_key = files.get("ml_inpainted/avhrr_221_inpainted.png")
    if not avhrr_key:
        avhrr_key = next(
            (
                v
                for k, v in files.items()
                if is_inpainted_file(k) and k.lower().endswith((".png", ".jpg", ".jpeg"))
            ),
            None,
        )
    msu124_key = files.get("ml_inpainted/msu_mr_124_inpainted.png")
    raw_key = files.get("ml_inpainted/raw_avhrr_221_aligned.png") or files.get("msu_mr_rgb_AVHRR_221_False_Color.png")
    mask_key = files.get("ml_inpainted/inpaint_mask_overlay.png")

    avhrr_url = _view_url(avhrr_key)
    msu124_url = _view_url(msu124_key)
    raw_url = _view_url(raw_key)
    mask_url = _view_url(mask_key)

    can_compare = bool(avhrr_url and raw_url)
    default_mode = "compare" if can_compare else ("ai221" if avhrr_url else ("ai124" if msu124_url else "mask"))
    default_single_url = avhrr_url or msu124_url or mask_url or raw_url
    default_zoom_url = avhrr_url or msu124_url or mask_url or raw_url

    tab_defs = []
    if can_compare:
        tab_defs.append(("compare", "比較", avhrr_url, "AI 補完前後比較"))
    if avhrr_url:
        tab_defs.append(("ai221", "AI 221", avhrr_url, "AI 補完 AVHRR 221"))
    if msu124_url:
        tab_defs.append(("ai124", "AI 124", msu124_url, "AI 補完 MSU-MR 124"))
    if raw_url:
        tab_defs.append(("raw", "補完前 (RAW)", raw_url, "補完前 Raw AVHRR 221"))
    if mask_url:
        tab_defs.append(("mask", "マスク (MASK)", mask_url, "実測・AI補完領域マスク"))

    tabs_html = "".join(
        f'<button type="button" class="inpaint-tab-btn{" active" if m_id == default_mode else ""}" '
        f'data-mode="{m_id}" data-img-src="{html.escape(m_url)}" data-img-label="{html.escape(m_alt)}" '
        f'onclick="inpaintSwitchTab(this, \'{m_id}\')">{m_label}</button>'
        for m_id, m_label, m_url, m_alt in tab_defs
    )

    mode_code = str(model_m.get("mode") or "")
    if mode_code == "temporal_prev_11ch":
        model_badge = "PREV-GUIDED 11CH"
    elif mode_code == "single_pass_8ch":
        model_badge = "SINGLE-PASS 8CH"
    else:
        model_badge = "AI INPAINT"

    tier_txt = html.escape(str(qual_m.get("tier") or "AI"))
    valid_str = f"{ist['any_valid_pct']:.1f}%" if isinstance(ist.get("any_valid_pct"), (int, float)) else "-"
    filled_str = f"{ist['missing_pct']:.1f}%" if isinstance(ist.get("missing_pct"), (int, float)) else "-"
    gap_str = f"{int(ist['max_gap_px'])} px" if isinstance(ist.get("max_gap_px"), (int, float)) else "-"
    reg_mode = str(reg.get("mode") or "-")
    agree = reg.get("clear_agree_pct")
    reg_str = f"{reg_mode} ({agree:.1f}%)" if isinstance(agree, (int, float)) and agree > 0 else reg_mode
    reg_esc = html.escape(reg_str)
    note_esc = html.escape(
        str(
            qual_m.get("note")
            or "実測走査線はそのまま保持し、欠損領域のみを AI 補完しています。補完範囲は MASK タブで確認できます。"
        )
    )

    compare_html = ""
    if can_compare:
        compare_html = f"""
        <div class="inpaint-compare-wrap" data-inpaint-view="compare" style="display:{'block' if default_mode == 'compare' else 'none'};">
          <div class="inpaint-compare-inner">
            <img class="inpaint-img-base" loading="lazy" src="{html.escape(avhrr_url)}" alt="AI 補完 AVHRR 221">
            <img class="inpaint-img-before" loading="lazy" src="{html.escape(raw_url)}" alt="補完前 Raw AVHRR 221">
            <div class="inpaint-divider"></div>
            <span class="inpaint-corner-label inpaint-corner-left">補完前 (生画像)</span>
            <span class="inpaint-corner-label inpaint-corner-right">AI補完後</span>
          </div>
          <div class="inpaint-slider-bar">
            <span>補完前</span>
            <input type="range" class="inpaint-slider-range" min="0" max="100" value="50" oninput="inpaintUpdateSlider(this)" aria-label="補完前後比較スライダー">
            <span>AI補完</span>
            <span class="inpaint-slider-val">50%</span>
          </div>
        </div>
        """

    single_display = "none" if default_mode == "compare" else "block"
    single_html = f"""
      <div class="inpaint-single-wrap" data-inpaint-view="single" style="display:{single_display};">
        <img class="inpaint-single-img" loading="lazy" src="{html.escape(default_single_url)}" alt="AI 補完画像" onclick="openImageModal(this.src)">
        <span class="spectrogram-hint">拡大</span>
      </div>
    """

    return f"""
    <div class="inpaint-panel" data-active-mode="{default_mode}" data-default-zoom-src="{html.escape(default_zoom_url)}">
      <div class="inpaint-header">
        <div class="inpaint-title-group">
          <span class="inpaint-title">[AI-ML] 欠損補完リコンストラクション</span>
          <span class="inpaint-model-tag">{model_badge}</span>
          <span class="inpaint-tier-tag">{tier_txt}</span>
        </div>
        <div class="inpaint-tabs">
          {tabs_html}
          <button type="button" class="inpaint-zoom-btn" onclick="inpaintZoomCurrent(this)">拡大</button>
        </div>
      </div>
      <div class="inpaint-stage">
        {compare_html}
        {single_html}
      </div>
      <div class="inpaint-meta-strip">
        <span class="inpaint-meta-cell">有効画素 (VALID): <strong>{valid_str}</strong></span>
        <span class="inpaint-meta-cell">補完率 (FILLED): <strong>{filled_str}</strong></span>
        <span class="inpaint-meta-cell">最大欠損 (MAX GAP): <strong>{gap_str}</strong></span>
        <span class="inpaint-meta-cell">位置合わせ (REG): <strong>{reg_esc}</strong></span>
      </div>
      <div class="inpaint-note">{note_esc}</div>
    </div>
    """


def render_card_html(p: dict) -> str:
    spectrogram_html = ""
    if "spectrogram.png" in p.get("files", {}):
        img_url = f"/view?key={urllib.parse.quote(p['files']['spectrogram.png'])}"
        spectrogram_html = f"""
        <div class="spectrogram-container">
          <img class="spectrogram-img" loading="lazy" src="{img_url}" alt="Spectrogram" onclick="openImageModal('{img_url}')">
          <span class="spectrogram-hint">拡大</span>
        </div>
        """

    inpainted_panel_html = render_inpainted_panel_html(p)

    decoded_images_html = ""
    for fname, fkey in p.get("files", {}).items():
        if fname != "spectrogram.png" and not is_inpainted_file(fname) and any(fname.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg")):
            decoded_img_url = f"/view?key={urllib.parse.quote(fkey)}"
            decoded_images_html += f"""
            <div class="spectrogram-container" style="margin-top: 8px;">
              <div style="padding: 4px 10px; font-family: var(--font-mono); font-size: 0.72rem; background: var(--bg-surface); border-bottom: 1px solid var(--border-hairline); color: var(--accent); font-weight: 600; text-align: left; overflow-wrap: anywhere; word-break: break-word;">
                [IMG] 復調気象画像: {fname}
              </div>
              <img class="spectrogram-img" loading="lazy" src="{decoded_img_url}" alt="{fname}" onclick="openImageModal('{decoded_img_url}')">
              <span class="spectrogram-hint">拡大</span>
            </div>
            """

    summary = p.get("summary") or {}
    status = summary.get("status", "completed")
    packets_count = summary.get("packets_count", 0)
    sat = p.get("satellite", "")
    sat_upper = sat.upper()

    sat_type, signal_type, freq_label, icon, summary_text = resolve_card_metadata(p)

    is_success = is_demod_successful(p)

    summary_box_html = ""
    if summary_text:
        sbox_class = "summary-box" if is_success else "summary-box summary-box-muted"
        summary_box_html = f"""
        <div class="{sbox_class}">
          <span>{icon}</span>
          <span>{summary_text}</span>
        </div>
        """

    summary_accordion = ""
    if summary:
        pretty_summary = json.dumps(summary, indent=2, ensure_ascii=False)
        summary_accordion = f"""
        <details class="data-accordion">
          <summary>解析サマリ (summary.json)</summary>
          <div class="accordion-content">
            <pre class="code-block"><code>{pretty_summary}</code></pre>
          </div>
        </details>
        """

    packets_accordion = ""
    packets_data = p.get("packets") or {}
    if isinstance(packets_data, list):
        packet_items = packets_data
    else:
        packet_items = packets_data.get("packets") or packets_data.get("frames", [])
    if packet_items:
        pretty_packets = "\n\n".join([json.dumps(item, indent=2, ensure_ascii=False) for item in packet_items])
        accordion_title = f"パケット ({len(packet_items)} 件)"
        if "FUNCUBE" in sat_upper or "AO-73" in sat_upper:
            accordion_title = f"テレメトリフレーム ({len(packet_items)} 件)"
        open_attr = " open" if is_success else ""
        packets_accordion = f"""
        <details class="data-accordion"{open_attr}>
          <summary>{accordion_title}</summary>
          <div class="accordion-content">
            <pre class="code-block"><code>{pretty_packets}</code></pre>
          </div>
        </details>
        """
    elif "ISS" in sat_upper:
        packets_accordion = f"""
        <details class="data-accordion">
          <summary>APRS パケット (0 件)</summary>
          <div class="accordion-content">
            <pre class="code-block"><code>パケットは検出されませんでした (0 packets)</code></pre>
          </div>
        </details>
        """
    elif "FUNCUBE" in sat_upper or "AO-73" in sat_upper:
        packets_accordion = f"""
        <details class="data-accordion">
          <summary>BPSK テレメトリフレーム (0 件)</summary>
          <div class="accordion-content">
            <pre class="code-block"><code>テレメトリフレームは検出されませんでした (0 frames)</code></pre>
          </div>
        </details>
        """

    file_rows = []
    for fname, fkey in p.get("files", {}).items():
        dl_url = f"/download?key={urllib.parse.quote(fkey)}"

        if fname.endswith(".png"):
            view_btn = f"""<button class="action-btn btn-view" onclick="openImageModal('/view?key={urllib.parse.quote(fkey)}')">表示</button>"""
        elif fname.endswith(".json") or fname.endswith(".txt"):
            view_btn = f"""<button class="action-btn btn-view" onclick="openTextModal('{fname}', '{fkey}')">内容確認</button>"""
        else:
            view_btn = ""

        fname_esc = html.escape(fname)
        file_row = f"""
        <div class="file-row">
          <div class="file-info">
            <span class="file-icon mono-num">[FILE]</span>
            <span class="file-name" title="{fname_esc}">{fname_esc}</span>
          </div>
          <div class="file-actions">
            {view_btn}
            <a class="action-btn btn-download" href="{dl_url}">保存</a>
          </div>
        </div>
        """
        file_rows.append(file_row)

    files_grid_html = "".join(file_rows)
    files_accordion = f"""
    <details class="data-accordion files-accordion">
      <summary>ファイル一覧 ({len(file_rows)} 件: プレビュー ＆ ダウンロード)</summary>
      <div class="accordion-content">
        <div class="files-grid">
          {files_grid_html}
        </div>
      </div>
    </details>
    """ if file_rows else ""
    badge_class = f"badge-{sat_type.lower()}"
    has_data_val = "true" if is_success else "false"

    if is_success:
        status_badge_html = '<span class="badge-status badge-status-success">復調成功</span>'
    else:
        status_badge_html = '<span class="badge-status badge-status-failure">データなし (0)</span>'

    # 地上局テレメトリ諸元 & パケットプレビューの生成
    metrics = resolve_pass_telemetry_metrics(p)
    telemetry_panel_html = render_telemetry_grid_html(metrics, packets_count, sat_type, p.get("last_modified", ""))
    packet_preview_html = render_packet_preview_html(packet_items, sat_type)

    # Grafana タイムレンジの計算（パス開始・終了の前後180秒マージン付き、Epoch ms）
    parsed_sat, pass_dt = parse_pass_id(p.get("pass_id", ""))
    base_dt = pass_dt or p.get("last_modified_dt") or datetime.now(timezone.utc)
    if hasattr(base_dt, "tzinfo") and base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=timezone.utc)
    base_ts = int(base_dt.timestamp()) if hasattr(base_dt, "timestamp") else int(time.time())
    dur_sec = 406
    try:
        dur_sec = int(float(summary.get("duration_seconds") or summary.get("recording_duration_sec") or 406.0))
    except (ValueError, TypeError):
        dur_sec = 406
    from_ms = (base_ts - 180) * 1000
    to_ms = (base_ts + dur_sec + 180) * 1000
    jst_tz = timezone(timedelta(hours=9))
    base_jst = base_dt.astimezone(jst_tz)
    pass_date_str = base_jst.strftime("%Y-%m-%d")
    pass_date_label = f"{base_jst.year}年{base_jst.month}月{base_jst.day}日"

    inpainted_badge_html = '<span class="badge-tag badge-inpainted">AI補完済み</span>' if has_inpainted_images(p) else ""

    return f"""
    <div class="card" data-satellite-type="{sat_type}" data-satellite-name="{sat}" data-packets-count="{packets_count}" data-has-data="{has_data_val}" data-pass-date="{pass_date_str}" data-pass-date-label="{pass_date_label}">
      <div class="card-header">
        <div class="sat-header-left">
          <div class="sat-name"><span class="sat-code-tag">{icon}</span>{p.get('satellite', '')}</div>
          <div class="sat-badges">
            <span class="badge-tag {badge_class}">{sat_type}</span>
            <span class="badge-tag badge-freq">{freq_label}</span>
            <span class="badge-tag badge-signal">{signal_type}</span>
            {inpainted_badge_html}
          </div>
          <div class="pass-id">{p.get('pass_id', '')}</div>
        </div>
        <div class="sat-header-right">
          <button class="btn-sm btn-replay" onclick="openReplayModal('{p.get('pass_id', '')}')">リプレイ</button>
          <button class="btn-sm btn-grafana" onclick="openGrafanaPass({from_ms}, {to_ms})">Grafana</button>
          {status_badge_html}
        </div>
      </div>
      <div class="card-body">
        {spectrogram_html}
        {inpainted_panel_html}
        {decoded_images_html}
        {summary_box_html}
        {telemetry_panel_html}
        {packet_preview_html}
        {summary_accordion}
        {packets_accordion}
        {files_accordion}
      </div>
    </div>
    """


class PassDataCache:
    def __init__(self, s3_client, s3_bucket: str, ttl_seconds: float = 10.0):
        self.s3_client = s3_client
        self.s3_bucket = s3_bucket
        self.ttl_seconds = ttl_seconds
        self.last_sync_time = 0.0
        self._passes = {}
        self._file_mtimes = {}
        self._heatmap_cache = None
        self._lock = threading.Lock()

    def get_all_passes(self):
        now = time.time()
        if self._passes and (now - self.last_sync_time < self.ttl_seconds):
            return sorted(
                self._passes.values(),
                key=lambda x: x.get("last_modified_dt", datetime.min.replace(tzinfo=timezone.utc)),
                reverse=True
            )

        with self._lock:
            now = time.time()
            if self._passes and (now - self.last_sync_time < self.ttl_seconds):
                return sorted(
                    self._passes.values(),
                    key=lambda x: x.get("last_modified_dt", datetime.min.replace(tzinfo=timezone.utc)),
                    reverse=True
                )

            paginator = self.s3_client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.s3_bucket, Prefix="results/")

            active_pass_ids = set()
            new_file_mtimes = {}

            for page in pages:
                for item in page.get("Contents", []):
                    key = item["Key"]
                    mtime = item["LastModified"]
                    new_file_mtimes[key] = mtime

                    parts = key.split("/")
                    if len(parts) >= 4:
                        sat = parts[1]
                        pass_id = parts[2]
                        filename = "/".join(parts[3:])
                        active_pass_ids.add(pass_id)

                        if pass_id not in self._passes:
                            self._passes[pass_id] = {
                                "satellite": sat,
                                "pass_id": pass_id,
                                "last_modified": mtime.strftime("%Y-%m-%d %H:%M:%S UTC"),
                                "last_modified_dt": mtime,
                                "files": {},
                                "summary": None,
                                "packets": None,
                                "inpaint_meta": None,
                            }
                        else:
                            if not is_inpainted_file(filename) and mtime > self._passes[pass_id]["last_modified_dt"]:
                                self._passes[pass_id]["last_modified_dt"] = mtime
                                self._passes[pass_id]["last_modified"] = mtime.strftime("%Y-%m-%d %H:%M:%S UTC")

                        self._passes[pass_id]["files"][filename] = key

            fetch_tasks = []
            for pass_id in active_pass_ids:
                pdata = self._passes[pass_id]
                if "summary.json" in pdata["files"]:
                    skey = pdata["files"]["summary.json"]
                    current_mtime = new_file_mtimes.get(skey)
                    if pdata["summary"] is None or self._file_mtimes.get(skey) != current_mtime:
                        fetch_tasks.append((pass_id, "summary", skey))

                if "packets.json" in pdata["files"]:
                    pkey = pdata["files"]["packets.json"]
                    current_mtime = new_file_mtimes.get(pkey)
                    if pdata["packets"] is None or self._file_mtimes.get(pkey) != current_mtime:
                        fetch_tasks.append((pass_id, "packets", pkey))

                if INPAINT_META_FILE in pdata["files"]:
                    mkey = pdata["files"][INPAINT_META_FILE]
                    current_mtime = new_file_mtimes.get(mkey)
                    if pdata.get("inpaint_meta") is None or self._file_mtimes.get(mkey) != current_mtime:
                        fetch_tasks.append((pass_id, "inpaint_meta", mkey))

            def _fetch_s3_json(task):
                pid, field, key = task
                try:
                    obj = self.s3_client.get_object(Bucket=self.s3_bucket, Key=key)
                    data = json.loads(obj["Body"].read().decode("utf-8"))
                    return pid, field, data
                except Exception:
                    return pid, field, None

            if fetch_tasks:
                max_workers = min(16, len(fetch_tasks))
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                    for pid, field, data in executor.map(_fetch_s3_json, fetch_tasks):
                        if data is not None and pid in self._passes:
                            self._passes[pid][field] = data

            self._file_mtimes = new_file_mtimes
            for stale_id in list(self._passes.keys()):
                if stale_id not in active_pass_ids:
                    del self._passes[stale_id]

            self.last_sync_time = time.time()

            return sorted(
                self._passes.values(),
                key=lambda x: x.get("last_modified_dt", datetime.min.replace(tzinfo=timezone.utc)),
                reverse=True
            )

    def get_satellite_history_stats(self) -> dict:
        """
        キャッシュされた全パス情報から、衛星別・仰角帯別の復調成功実績を集計。
        直近のシステム改善（アンテナ・DSP）を迅速に反映するため、
        半減期 7 日の指数時間減衰重み (exponential decay weight) を適用。
        """
        if not self._passes and self.s3_client:
            try:
                self.get_all_passes()
            except Exception:
                pass

        now_dt = datetime.now(timezone.utc)
        stats = {}
        for pass_id, pdata in self._passes.items():
            pid = pdata.get("pass_id") or pass_id
            sat = pdata.get("satellite")
            if not sat:
                sat, _ = parse_pass_id(pid)
            if not sat:
                continue

            if sat not in stats:
                stats[sat] = {
                    "total_passes": 0,
                    "successful_passes": 0,
                    "weighted_total": 0.0,
                    "weighted_success": 0.0,
                    "overall_success_rate": 0.0,
                    "elevation_bands": {
                        "high": {"total": 0, "success": 0, "weighted_total": 0.0, "weighted_success": 0.0, "recent_total": 0, "recent_success": 0, "rate": 0.0},
                        "mid": {"total": 0, "success": 0, "weighted_total": 0.0, "weighted_success": 0.0, "recent_total": 0, "recent_success": 0, "rate": 0.0},
                        "low": {"total": 0, "success": 0, "weighted_total": 0.0, "weighted_success": 0.0, "recent_total": 0, "recent_success": 0, "rate": 0.0},
                    }
                }

            # 復調成功判定: packets_count > 0 または画像ファイルが存在
            summary = pdata.get("summary") or {}
            packets_count = summary.get("packets_count", 0)
            files = pdata.get("files") or {}
            has_images = any(
                f.lower().endswith(".png") and "spectrogram" not in f.lower() and not is_inpainted_file(f)
                for f in files
            )
            is_success = (packets_count > 0) or has_images

            # パスの観測時刻と経過日数・指数忘却重み (半減期 7.0日)
            parsed_sat, parsed_dt = parse_pass_id(pass_id)
            pass_time = parsed_dt or pdata.get("last_modified_dt") or now_dt
            if hasattr(pass_time, "tzinfo") and pass_time.tzinfo is None:
                pass_time = pass_time.replace(tzinfo=timezone.utc)
            delta_days = max(0.0, (now_dt - pass_time).total_seconds() / 86400.0)
            weight = float(2.0 ** (-delta_days / 7.0))
            is_recent_14d = delta_days <= 14.0

            # 最大仰角の判定
            max_el = pdata.get("max_elevation")
            if max_el is None:
                max_el = summary.get("max_elevation")
            if max_el is None:
                tle = load_tle_for_satellite(sat)
                if parsed_dt and tle:
                    try:
                        dur = int(float(summary.get("duration_seconds") or summary.get("recording_duration_sec") or 240.0))
                        calc = OrbitCalculator()
                        pts = calc.calculate_trajectory(tle[0], tle[1], parsed_dt, dur, step_seconds=15)
                        if pts:
                            max_el = max(p.el for p in pts)
                            pdata["max_elevation"] = max_el
                    except Exception:
                        pass

            if max_el is None:
                max_el = 25.0

            if max_el >= 35.0:
                band = "high"
            elif max_el >= 20.0:
                band = "mid"
            else:
                band = "low"

            s_entry = stats[sat]
            s_entry["total_passes"] += 1
            s_entry["weighted_total"] += weight
            if is_success:
                s_entry["successful_passes"] += 1
                s_entry["weighted_success"] += weight

            b_entry = s_entry["elevation_bands"][band]
            b_entry["total"] += 1
            b_entry["weighted_total"] += weight
            if is_recent_14d:
                b_entry["recent_total"] += 1
            if is_success:
                b_entry["success"] += 1
                b_entry["weighted_success"] += weight
                if is_recent_14d:
                    b_entry["recent_success"] += 1

        for sat, s_entry in stats.items():
            tot = s_entry["total_passes"]
            succ = s_entry["successful_passes"]
            s_entry["overall_success_rate"] = (succ / tot) if tot > 0 else 0.0
            for b_name, b_entry in s_entry["elevation_bands"].items():
                b_tot = b_entry["total"]
                b_succ = b_entry["success"]
                b_entry["rate"] = (b_succ / b_tot) if b_tot > 0 else 0.0

        return stats

    def compute_sky_heatmap(self) -> dict:
        """
        全復調成功パスの軌道点群 (Az, El) を集計し、
        天球グリッドセル (Az: 10°ステップ, El: 5°ステップ) の通過カウントと
        方位角ごとの実効開口境界 (horizon_polygon) を算出。
        """
        if self._heatmap_cache is not None:
            return self._heatmap_cache

        if not self._passes and self.s3_client:
            try:
                self.get_all_passes()
            except Exception:
                pass

        grid_counts = {}
        az_elevations = {b: [] for b in range(36)}
        successful_passes_count = 0

        for pass_id, pdata in self._passes.items():
            summary = pdata.get("summary") or {}
            packets_count = summary.get("packets_count", 0)
            files = pdata.get("files") or {}
            has_images = any(
                f.lower().endswith(".png") and "spectrogram" not in f.lower() and not is_inpainted_file(f)
                for f in files
            )
            if not (packets_count > 0 or has_images):
                continue

            pid = pdata.get("pass_id") or pass_id
            sat = pdata.get("satellite")
            parsed_sat, parsed_dt = parse_pass_id(pid)
            if not sat:
                sat = parsed_sat
            if not sat:
                continue

            start_time = parsed_dt or pdata.get("last_modified_dt")
            if not start_time:
                continue

            dur = int(float(summary.get("duration_seconds") or summary.get("recording_duration_sec") or 240.0))
            # 異常な長大パス (406秒等) に対し、北向きベランダの上限滞在時間 (300秒) で安全ガード
            dur = min(300, max(30, dur))

            tle = load_tle_for_satellite(sat)
            if not tle:
                continue

            try:
                calc = OrbitCalculator()
                pts = calc.calculate_trajectory(tle[0], tle[1], start_time, dur, step_seconds=5)
                # 北向きベランダ開口部 (西 240° 〜 北 0° 〜 東 120°、仰角 10°以上) に限定
                # 鉄筋コンクリート壁裏 (南側: 120°〜240°) のゴースト点群を除外
                valid_pts = [
                    p for p in pts
                    if p.el >= 10.0 and ((p.az >= 240.0) or (p.az <= 120.0))
                ]
                if not valid_pts:
                    continue

                successful_passes_count += 1
                for p in valid_pts:
                    norm_az = p.az % 360.0
                    az_bin = int(norm_az // 10.0) % 36
                    el_bin = int(max(0.0, min(89.9, p.el)) // 5.0)

                    cell_key = (az_bin, el_bin)
                    grid_counts[cell_key] = grid_counts.get(cell_key, 0) + 1
                    az_elevations[az_bin].append(p.el)
            except Exception:
                pass

        cells = []
        for (az_b, el_b), cnt in grid_counts.items():
            cells.append({
                "az": az_b * 10,
                "el": el_b * 5,
                "az_center": az_b * 10 + 5.0,
                "el_center": el_b * 5 + 2.5,
                "count": cnt,
            })

        horizon_polygon = []
        empirical_mask = {}
        for b in range(36):
            az_deg = b * 10
            els = az_elevations[b]
            if els:
                el_min = round(min(els), 1)
                el_max = round(max(els), 1)
                horizon_polygon.append({
                    "az": az_deg,
                    "el_min": el_min,
                    "el_max": el_max,
                })
                empirical_mask[b] = (el_min, el_max)

        result = {
            "total_successful_passes": successful_passes_count,
            "cells": cells,
            "horizon_polygon": horizon_polygon,
            "empirical_mask": empirical_mask,
        }
        if self._passes:
            self._heatmap_cache = result
        return result

    def compute_satellite_time_drifts(self) -> dict:
        """
        各衛星の直近復調パスから、実測通過時刻 (actual TCA) と SGP4 計算 TCA の
        差分 (time drift seconds) を算出。
        メタデータに actual_tca_drift_seconds がある場合はそれを採用し、
        ない場合は実測 TCA (actual_tca) と SGP4 TCA の差分から推定。
        """
        if not self._passes and self.s3_client:
            try:
                self.get_all_passes()
            except Exception:
                pass

        drifts = {}
        sorted_passes = sorted(
            self._passes.values(),
            key=lambda x: x.get("last_modified_dt", datetime.min.replace(tzinfo=timezone.utc)),
            reverse=True
        )

        for pdata in sorted_passes:
            pid = pdata.get("pass_id") or ""
            sat = pdata.get("satellite")
            if not sat:
                sat, _ = parse_pass_id(pid)
            if not sat or sat in drifts:
                continue

            summary = pdata.get("summary") or {}
            drift_val = summary.get("actual_tca_drift_seconds")
            if drift_val is not None:
                try:
                    drifts[sat] = float(drift_val)
                    continue
                except (ValueError, TypeError):
                    pass

            actual_tca_str = summary.get("actual_tca") or summary.get("tca_time")
            if actual_tca_str:
                try:
                    actual_dt = datetime.fromisoformat(actual_tca_str)
                    if actual_dt.tzinfo is None:
                        actual_dt = actual_dt.replace(tzinfo=timezone.utc)
                    _, parsed_dt = parse_pass_id(pid)
                    tle = load_tle_for_satellite(sat)
                    if parsed_dt and tle:
                        dur = int(float(summary.get("duration_seconds") or summary.get("recording_duration_sec") or 406.0))
                        calc = OrbitCalculator()
                        pts = calc.calculate_trajectory(tle[0], tle[1], parsed_dt, dur, step_seconds=5)
                        if pts:
                            tca_pt = max(pts, key=lambda p: p.el)
                            sgp4_tca_dt = parsed_dt + timedelta(seconds=tca_pt.t)
                            diff = (actual_dt - sgp4_tca_dt).total_seconds()
                            drifts[sat] = round(diff, 1)
                except Exception:
                    pass

        return drifts


pass_cache = PassDataCache(s3_client, S3_BUCKET)


def fetch_analytics_report(
    s3_client,
    bucket: str,
    key: str = "analytics/latest_report.json",
) -> Dict[str, Any]:
    """Garage S3 から analytics/latest_report.json を取得する。"""
    if not s3_client:
        return {"available": False, "error": "S3 client is not configured"}
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=key)
        data = json.loads(obj["Body"].read().decode("utf-8"))
        if isinstance(data, dict):
            data.setdefault("available", True)
            return data
        return {"available": False, "error": "Invalid analytics report format"}
    except Exception as e:
        return {"available": False, "error": str(e)}


def fetch_ontology_report(
    s3_client,
    bucket: str,
    key: str = "analytics/ontology_report.json",
) -> Dict[str, Any]:
    """Garage S3 から openCAESAR + Ontop の ontology_report.json を取得する。"""
    return fetch_analytics_report(s3_client, bucket, key=key)


def fetch_galactic_observations(
    s3_client,
    bucket: str,
    limit: int = 96,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    S3 の galactic/ 配下からスキャン結果 JSON を最大 limit 件、並列フェッチして集計。
    データが存在しない初期状態でも理論ポインティング・24時間ドリフト予測カーブを返す。
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    elif now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    # 1. 現在の理論ポインティングと 24時間ドリフト予測曲線を算出
    current_pointing = compute_galactic_pointing(az_deg=30.0, el_deg=35.0, dt=now_dt)
    drift_curve = compute_galactic_24h_drift_curve(az_deg=30.0, el_deg=35.0, start_dt=now_dt, step_minutes=15)

    scans = []
    try:
        resp = s3_client.list_objects_v2(Bucket=bucket, Prefix="galactic/")
        contents = resp.get("Contents", [])
        json_items = [item for item in contents if item["Key"].endswith(".json")]
        json_items.sort(key=lambda x: x["LastModified"], reverse=True)
        selected_keys = [item["Key"] for item in json_items[:limit]]

        def fetch_json(k):
            try:
                obj = s3_client.get_object(Bucket=bucket, Key=k)
                data = json.loads(obj["Body"].read().decode("utf-8"))
                data["s3_key"] = k
                return data
            except Exception:
                return None

        if selected_keys:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(selected_keys))) as executor:
                results = list(executor.map(fetch_json, selected_keys))
                scans = [r for r in results if r is not None]
    except Exception as e:
        print(f"Error fetching galactic observations from S3: {e}", flush=True)

    # 2. 最新スペクトル (S3 実データがあれば最新スキャンから、無ければ理論予測合成スペクトル)
    if scans:
        latest_spectrum = scans[0].get("spectrum", {})
    else:
        # S3 データ未蓄積時の理論ガイドスペクトル (視線速度 [-150, +150] km/s)
        import math
        v_lsr_list = [round(-150.0 + i * 2.0, 1) for i in range(151)]
        is_plane = current_pointing["sky_type"] == "WARM_GALACTIC_PLANE"
        gal_l = current_pointing["gal_l_deg"]
        perseus_peak_v = -45.0 if 95.0 <= gal_l <= 140.0 else -10.0
        temp_list = []
        for v in v_lsr_list:
            if is_plane:
                sig = 8.0 * math.exp(-((v - 0.0) / 12.0) ** 2) + 18.0 * math.exp(-((v - perseus_peak_v) / 10.0) ** 2)
                temp_list.append(round(sig + 0.2 * math.sin(v), 2))
            else:
                temp_list.append(round(0.05 * math.cos(v * 0.1), 2))
        latest_spectrum = {
            "v_lsr_km_s": v_lsr_list,
            "relative_temp_k": temp_list,
        }

    return {
        "scan_count": len(scans),
        "current_pointing": current_pointing,
        "drift_curve_24h": drift_curve,
        "latest_spectrum": latest_spectrum,
        "scans": scans,
    }


def _list_s3_keys_paginated(s3_client, bucket: str, prefix: str) -> List[Dict[str, Any]]:
    """S3 プレフィックス配下のオブジェクト一覧をページネーション対応で全件取得"""
    items: List[Dict[str, Any]] = []
    continuation_token = None
    while True:
        kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
        if continuation_token:
            kwargs["ContinuationToken"] = continuation_token
        resp = s3_client.list_objects_v2(**kwargs)
        items.extend(resp.get("Contents", []))
        if not resp.get("IsTruncated"):
            break
        continuation_token = resp.get("NextContinuationToken")
    return items


_METEOR_KEY_TS_RE = re.compile(r"_(\d{8})_(\d{6})(?:_\d+)?\.json$")


def _extract_meteor_event_dt_jst(item: Dict[str, Any]) -> Optional[datetime]:
    """S3 イベントキー名または LastModified から JST の日時を抽出する。"""
    jst_tz = timezone(timedelta(hours=9))
    key = str(item.get("Key") or "")
    m = _METEOR_KEY_TS_RE.search(key)
    if m:
        try:
            dt_utc = datetime.strptime(f"{m.group(1)}_{m.group(2)}", "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
            return dt_utc.astimezone(jst_tz)
        except Exception:
            pass
    lm = item.get("LastModified")
    if isinstance(lm, datetime):
        if lm.tzinfo is None:
            lm = lm.replace(tzinfo=timezone.utc)
        return lm.astimezone(jst_tz)
    if isinstance(lm, str) and lm:
        try:
            dt_utc = datetime.fromisoformat(lm.replace("Z", "+00:00"))
            if dt_utc.tzinfo is None:
                dt_utc = dt_utc.replace(tzinfo=timezone.utc)
            return dt_utc.astimezone(jst_tz)
        except Exception:
            pass
    return None


def _build_meteor_recommended_sets(
    hourly_counts: Dict[tuple, int],
    max_sets: int = 5,
) -> List[Dict[str, Any]]:
    """JST の (date_jst, hour) ごとの件数から GIF 作成向けのおすすめ時間帯セットを抽出する。"""
    if not hourly_counts:
        return []

    by_date: Dict[str, Dict[int, int]] = {}
    for (d_str, hr), cnt in hourly_counts.items():
        if cnt > 0:
            by_date.setdefault(d_str, {})[hr] = cnt

    candidates: List[Dict[str, Any]] = []
    for d_str, hmap in by_date.items():
        for h in range(24):
            c1 = hmap.get(h, 0)
            if c1 <= 0:
                continue
            # 1時間で十分多い時間帯(>=25件)は1時間枠を優先、少ない時間帯は連続2時間枠も候補化
            if c1 >= 25:
                candidates.append(
                    {
                        "date_jst": d_str,
                        "start_hour": h,
                        "end_hour": h + 1,
                        "event_count": c1,
                        "score": c1 * 1.15,
                    }
                )
            else:
                c2 = c1 + hmap.get(h + 1, 0) if h < 23 else c1
                end_h = h + 2 if (h < 23 and hmap.get(h + 1, 0) > 0) else h + 1
                candidates.append(
                    {
                        "date_jst": d_str,
                        "start_hour": h,
                        "end_hour": end_h,
                        "event_count": c2 if end_h == h + 2 else c1,
                        "score": float(c2 if end_h == h + 2 else c1),
                    }
                )

    candidates.sort(key=lambda x: (x["score"], x["event_count"], x["date_jst"]), reverse=True)

    selected: List[Dict[str, Any]] = []
    for cand in candidates:
        if len(selected) >= max_sets:
            break
        overlaps = any(
            s["date_jst"] == cand["date_jst"]
            and not (cand["end_hour"] <= s["start_hour"] or cand["start_hour"] >= s["end_hour"])
            for s in selected
        )
        if overlaps:
            continue

        d_str = cand["date_jst"]
        sh = cand["start_hour"]
        eh = cand["end_hour"]
        cnt = cand["event_count"]
        short_date = d_str[5:].replace("-", "/") if len(d_str) == 10 else d_str
        is_geminids_peak = d_str.endswith(("-12-13", "-12-14", "-12-15"))
        if len(selected) == 0:
            tag = "最多ピーク"
        elif is_geminids_peak:
            tag = "極大期"
        else:
            tag = "高密度"

        selected.append(
            {
                "id": f"{d_str}_{sh:02d}_{eh:02d}",
                "date_jst": d_str,
                "start_hour": sh,
                "end_hour": eh,
                "event_count": cnt,
                "recommended_gif_count": min(cnt, 60),
                "label": f"{short_date} {sh:02d}:00–{eh:02d}:00",
                "tag": tag,
            }
        )

    return selected


def fetch_meteor_observations(
    s3_client,
    bucket: str,
    event_limit: int = 120,
    summary_limit: int = 24,
    date_jst: Optional[str] = None,
    start_hour: Optional[int] = None,
    end_hour: Optional[int] = None,
) -> Dict[str, Any]:
    """
    S3 の meteor/ 配下から流星イベント JSON および 10 分サマリ JSON を並列フェッチして集計。
    date_jst / start_hour / end_hour 指定時は対象時間帯のみを絞り込んでフェッチする。
    """
    events_meta: List[Dict[str, Any]] = []
    latest_event: Optional[Dict[str, Any]] = None
    latest_summary: Optional[Dict[str, Any]] = None
    hourly_buckets: Dict[str, Dict[str, int]] = {}
    counts = {
        "total": 0,
        "short_underdense": 0,
        "long_overdense": 0,
        "head_echo_candidate": 0,
    }
    available_dates: List[Dict[str, Any]] = []
    recommended_sets: List[Dict[str, Any]] = []
    matched_total = 0

    norm_date = date_jst.strip() if isinstance(date_jst, str) and date_jst.strip() else None
    norm_start = max(0, min(23, int(start_hour))) if start_hour is not None else None
    norm_end = max(1, min(24, int(end_hour))) if end_hour is not None else None
    if norm_start is not None and norm_end is not None and norm_end <= norm_start:
        norm_end = min(24, norm_start + 1)

    try:
        all_items = _list_s3_keys_paginated(s3_client, bucket, "meteor/")
        event_items = [it for it in all_items if "/events/" in it["Key"] and it["Key"].endswith(".json")]
        summary_items = [it for it in all_items if "/summaries/" in it["Key"] and it["Key"].endswith(".json")]

        event_items.sort(key=lambda x: x["LastModified"], reverse=True)
        summary_items.sort(key=lambda x: x["LastModified"], reverse=True)

        # キー名/LastModified から全日程・時間帯の件数を軽量集計
        date_counts: Dict[str, int] = {}
        global_hourly_counts: Dict[tuple, int] = {}
        filtered_event_items: List[Dict[str, Any]] = []
        for it in event_items:
            dt_jst = _extract_meteor_event_dt_jst(it)
            if dt_jst is not None:
                d_str = dt_jst.strftime("%Y-%m-%d")
                h_int = dt_jst.hour
                date_counts[d_str] = date_counts.get(d_str, 0) + 1
                global_hourly_counts[(d_str, h_int)] = global_hourly_counts.get((d_str, h_int), 0) + 1
            else:
                d_str = None
                h_int = None

            if norm_date is not None and d_str != norm_date:
                continue
            if norm_start is not None and (h_int is None or h_int < norm_start):
                continue
            if norm_end is not None and (h_int is None or h_int >= norm_end):
                continue
            filtered_event_items.append(it)

        available_dates = [
            {"date_jst": d, "count": date_counts[d]}
            for d in sorted(date_counts.keys(), reverse=True)
        ]
        recommended_sets = _build_meteor_recommended_sets(global_hourly_counts, max_sets=5)
        matched_total = len(filtered_event_items)

        selected_event_keys = [it["Key"] for it in filtered_event_items[:event_limit]]
        selected_summary_keys = [it["Key"] for it in summary_items[:summary_limit]]

        def fetch_json(key: str):
            try:
                obj = s3_client.get_object(Bucket=bucket, Key=key)
                data = json.loads(obj["Body"].read().decode("utf-8"))
                data["s3_key"] = key
                return data
            except Exception:
                return None

        fetch_targets = selected_event_keys + selected_summary_keys[:1]
        fetched_map: Dict[str, Dict[str, Any]] = {}
        if fetch_targets:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(fetch_targets))) as executor:
                for k, res in zip(fetch_targets, executor.map(fetch_json, fetch_targets)):
                    if res is not None:
                        fetched_map[k] = res

        if selected_summary_keys and selected_summary_keys[0] in fetched_map:
            latest_summary = fetched_map[selected_summary_keys[0]]

        jst_tz = timezone(timedelta(hours=9))
        for idx, key in enumerate(selected_event_keys):
            ev = fetched_map.get(key)
            if not ev:
                continue
            if idx == 0:
                latest_event = ev

            echo_cls = ev.get("echo_class", "SHORT_UNDERDENSE")
            counts["total"] += 1
            if echo_cls == "LONG_OVERDENSE":
                counts["long_overdense"] += 1
            elif echo_cls == "HEAD_ECHO_CANDIDATE":
                counts["head_echo_candidate"] += 1
            else:
                counts["short_underdense"] += 1

            detected_iso = ev.get("detected_at_utc", "")
            try:
                dt_utc = datetime.fromisoformat(detected_iso.replace("Z", "+00:00"))
                if dt_utc.tzinfo is None:
                    dt_utc = dt_utc.replace(tzinfo=timezone.utc)
                hour_jst = dt_utc.astimezone(jst_tz).strftime("%Y-%m-%d %H:00")
                b = hourly_buckets.setdefault(
                    hour_jst,
                    {"short_underdense": 0, "long_overdense": 0, "head_echo_candidate": 0},
                )
                if echo_cls == "LONG_OVERDENSE":
                    b["long_overdense"] += 1
                elif echo_cls == "HEAD_ECHO_CANDIDATE":
                    b["head_echo_candidate"] += 1
                else:
                    b["short_underdense"] += 1
            except Exception:
                pass

            # 一覧には重い 2D ウォーターフォール配列を含めず軽量メタデータのみ返す
            events_meta.append(
                {
                    "s3_key": key,
                    "event_id": ev.get("event_id"),
                    "detected_at_utc": detected_iso,
                    "station_id": ev.get("station_id"),
                    "station_name": ev.get("station_name"),
                    "callsign": ev.get("callsign"),
                    "nominal_freq_hz": ev.get("nominal_freq_hz"),
                    "echo_class": echo_cls,
                    "duration_sec": ev.get("duration_sec"),
                    "max_snr_db": ev.get("max_snr_db"),
                    "max_excess_snr_db": ev.get("max_excess_snr_db"),
                    "peak_offset_hz": ev.get("peak_offset_hz"),
                    "doppler_span_hz": ev.get("doppler_span_hz"),
                    "doppler_drift_hz_per_sec": ev.get("doppler_drift_hz_per_sec"),
                    "audio_s3_key": ev.get("audio_s3_key"),
                }
            )
    except Exception as e:
        print(f"Error fetching meteor observations from S3: {e}", flush=True)

    hourly_flux = [
        {"hour_jst": h, **hourly_buckets[h]}
        for h in sorted(hourly_buckets.keys())
    ]

    return {
        "counts": counts,
        "hourly_flux": hourly_flux,
        "latest_summary": latest_summary,
        "latest_event": latest_event,
        "events": events_meta,
        "available_dates": available_dates,
        "recommended_sets": recommended_sets,
        "applied_filter": {
            "date_jst": norm_date,
            "start_hour": norm_start,
            "end_hour": norm_end,
            "event_limit": event_limit,
            "matched_total": matched_total,
            "truncated": matched_total > len(events_meta),
        },
    }


def fetch_meteor_event_detail(s3_client, bucket: str, key: str) -> Optional[Dict[str, Any]]:
    """指定された meteor/ イベント JSON の詳細 (拡大ウォーターフォール・エンベロープ含む) を取得"""
    if not key or not key.startswith("meteor/") or not key.endswith(".json") or ".." in key:
        return None
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=key)
        data = json.loads(obj["Body"].read().decode("utf-8"))
        data["s3_key"] = key
        return data
    except Exception:
        return None


class DashboardHandler(BaseHTTPRequestHandler):
    def send_bytes_response(self, status: int, content_type: str, body: bytes, cache_control: str = "no-cache", extra_headers: list = None):
        accept_encoding = self.headers.get("Accept-Encoding", "")
        compressed_body, is_gzip = compress_body_if_supported(accept_encoding, body)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if is_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(compressed_body)))
        self.send_header("Cache-Control", cache_control)
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(compressed_body)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return

        if path.startswith("/static/"):
            rel_path = path[len("/static/"):]
            local_file = os.path.join(os.path.dirname(__file__), "static", rel_path)
            if os.path.isfile(local_file):
                ctype = "application/javascript" if local_file.endswith(".js") else "application/octet-stream"
                with open(local_file, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(content)
                return
            self.send_error(404, "Static file not found")
            return

        if path == "/api/passes":
            try:
                page = max(1, int(query.get("page", ["1"])[0]))
            except ValueError:
                page = 1
            try:
                limit = max(1, min(100, int(query.get("limit", ["12"])[0])))
            except ValueError:
                limit = 12
            category = query.get("category", ["all"])[0]
            has_data_param = query.get("has_data", ["false"])[0].lower() in ["true", "1", "yes"]
            demod_only_param = query.get("demod_only", ["false"])[0].lower() in ["true", "1", "yes"]
            filter_demod = has_data_param or demod_only_param
            has_image_param = query.get("has_image", ["false"])[0].lower() in ["true", "1", "yes"]
            inpainted_only_param = query.get("inpainted_only", ["false"])[0].lower() in ["true", "1", "yes"]
            satellite_param = query.get("satellite", ["all"])[0]
            period_param = query.get("period", ["all"])[0]
            sort_param = query.get("sort", ["newest"])[0]
            q_param = query.get("q", [""])[0]
            try:
                min_el_param = max(0.0, float(query.get("min_el", ["0"])[0]))
            except ValueError:
                min_el_param = 0.0

            all_passes = pass_cache.get_all_passes()
            matched_passes, counts = filter_and_sort_passes(
                all_passes,
                category=category,
                demod_only=filter_demod,
                has_image=has_image_param,
                inpainted_only=inpainted_only_param,
                satellite=satellite_param,
                period=period_param,
                min_el=min_el_param,
                q=q_param,
                sort_by=sort_param,
            )

            total_matched = len(matched_passes)
            offset_raw = query.get("offset", [None])[0]
            if offset_raw is not None:
                try:
                    start_idx = max(0, min(int(offset_raw), total_matched))
                except ValueError:
                    start_idx = (page - 1) * limit
            else:
                start_idx = (page - 1) * limit
            end_idx = start_idx + limit
            page_items = matched_passes[start_idx:end_idx]
            has_more = end_idx < total_matched
            timeline_buckets = build_timeline_buckets(matched_passes, sort_by=sort_param)

            cards_html = "".join(render_card_html(p) for p in page_items)

            body = json.dumps({
                "cards_html": cards_html,
                "has_more": has_more,
                "total_matched": total_matched,
                "offset": start_idx,
                "next_offset": end_idx,
                "timeline_buckets": timeline_buckets,
                "counts": counts
            }).encode("utf-8")

            self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="no-cache")
            return

        if path == "/api/stats":
            all_passes = pass_cache.get_all_passes()
            next_best_passes = get_next_best_passes_cached(cache=pass_cache)
            stats = compute_observation_stats(all_passes, next_best_passes=next_best_passes)
            body = json.dumps(stats).encode("utf-8")
            self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="no-cache")
            return

        if path == "/api/pending-tasks":
            pending_count = 0
            try:
                resp = s3_client.list_objects_v2(Bucket=S3_BUCKET, Prefix="raw/")
                for item in resp.get("Contents", []):
                    if any(item["Key"].lower().endswith(ext) for ext in (".wav", ".u8", ".raw", ".cadu")):
                        pending_count += 1
            except Exception as e:
                print(f"Error checking pending tasks: {e}", flush=True)

            body = json.dumps({"pending_count": pending_count}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return

        if path.startswith("/api/passes/") and path.endswith("/trajectory"):
            pass_id = urllib.parse.unquote(path[len("/api/passes/"):-len("/trajectory")])
            data = generate_trajectory_data(pass_id, pass_cache)
            if not data:
                self.send_error(404, f"Trajectory data or TLE not found for pass {pass_id}")
                return
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=300")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/future-passes":
            try:
                data = generate_future_passes_data(cache=pass_cache)
                body = json.dumps(data).encode("utf-8")
                self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="public, max-age=60")
                return
            except Exception as e:
                print(f"Error generating future passes: {e}", flush=True)
                err_body = json.dumps({"error": str(e), "passes": []}).encode("utf-8")
                self.send_bytes_response(500, "application/json; charset=utf-8", err_body, cache_control="no-cache")
                return

        if path == "/api/galactic-observations":
            data = fetch_galactic_observations(s3_client, S3_BUCKET)
            body = json.dumps(data).encode("utf-8")
            self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="no-cache")
            return

        if path == "/api/meteor-observations":
            date_param = query.get("date", [None])[0]
            start_h_raw = query.get("start_hour", [None])[0]
            end_h_raw = query.get("end_hour", [None])[0]
            limit_raw = query.get("limit", [None])[0]
            start_h = int(start_h_raw) if start_h_raw is not None and start_h_raw.isdigit() else None
            end_h = int(end_h_raw) if end_h_raw is not None and end_h_raw.isdigit() else None
            default_limit = 300 if date_param else 120
            req_limit = int(limit_raw) if limit_raw is not None and limit_raw.isdigit() else default_limit
            req_limit = max(1, min(300, req_limit))
            data = fetch_meteor_observations(
                s3_client,
                S3_BUCKET,
                event_limit=req_limit,
                date_jst=date_param,
                start_hour=start_h,
                end_hour=end_h,
            )
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="no-cache")
            return

        if path == "/api/meteor-event":
            key = query.get("key", [None])[0]
            data = fetch_meteor_event_detail(s3_client, S3_BUCKET, key or "")
            if data is None:
                self.send_error(404, "Meteor event not found")
                return
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="public, max-age=300")
            return

        if path == "/api/meteor-audio":
            key = query.get("key", [None])[0]
            if not key or not key.startswith("meteor/") or not key.endswith(".wav") or ".." in key:
                self.send_error(400, "Invalid meteor audio key")
                return
            try:
                obj = s3_client.get_object(Bucket=S3_BUCKET, Key=key)
                data = obj["Body"].read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self.send_error(404, f"Meteor audio not found: {e}")
            return

        if path == "/api/analytics/report":
            data = fetch_analytics_report(s3_client, S3_BUCKET)
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="no-cache")
            return

        if path == "/api/analytics/ontology":
            data = fetch_ontology_report(s3_client, S3_BUCKET)
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="no-cache")
            return

        if path == "/api/satellites/tle":
            data = get_satellites_tle_data()
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=300")
            self.end_headers()
            self.wfile.write(body)
            return

        if path.startswith("/api/calendar/passes"):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            now_dt = datetime.now(timezone.utc)
            try:
                year = int(qs.get("year", [now_dt.year])[0])
                month = int(qs.get("month", [now_dt.month])[0])
                data = get_month_passes_cached(year, month, cache=pass_cache)
                body = json.dumps(data).encode("utf-8")
                self.send_bytes_response(200, "application/json; charset=utf-8", body, cache_control="public, max-age=300")
                return
            except Exception as e:
                print(f"Error generating calendar passes: {e}", flush=True)
                err_body = json.dumps({"error": str(e), "year": now_dt.year, "month": now_dt.month, "days": {}}).encode("utf-8")
                self.send_bytes_response(500, "application/json; charset=utf-8", err_body, cache_control="no-cache")
                return

        if path == "/api/sky-mask/heatmap":
            data = pass_cache.compute_sky_heatmap()
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=60")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/backup/stats":
            stats = get_s3_backup_stats(s3_client, S3_BUCKET)
            body = json.dumps(stats).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/backup/download":
            ts_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            filename = f"radio_astronomy_backup_{ts_str}.tar"
            self.send_response(200)
            self.send_header("Content-Type", "application/x-tar")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            try:
                for chunk in generate_s3_backup_stream(s3_client, S3_BUCKET):
                    self.wfile.write(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                print(f"Error streaming backup: {e}", flush=True)
            return

        if path == "/metrics":
            pending_count = 0
            try:
                resp = s3_client.list_objects_v2(Bucket=S3_BUCKET, Prefix="raw/")
                for item in resp.get("Contents", []):
                    if any(item["Key"].lower().endswith(ext) for ext in (".wav", ".u8", ".raw", ".cadu")):
                        pending_count += 1
            except Exception:
                pass

            metrics_text = (
                f"# HELP satellite_pending_analysis_tasks Number of raw satellite recordings waiting for analysis\n"
                f"# TYPE satellite_pending_analysis_tasks gauge\n"
                f"satellite_pending_analysis_tasks {pending_count}\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(metrics_text)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(metrics_text)
            return

        if path == "/view":
            key = query.get("key", [None])[0]
            if not key:
                self.send_error(400, "Missing key parameter")
                return
            try:
                obj = s3_client.get_object(Bucket=S3_BUCKET, Key=key)
                content_type = obj.get("ContentType", "application/octet-stream")
                if key.endswith(".png"):
                    content_type = "image/png"
                elif key.endswith(".json"):
                    content_type = "application/json"

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(obj["ContentLength"]))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                
                body = obj["Body"]
                while chunk := body.read(65536):
                    self.wfile.write(chunk)
            except Exception as e:
                self.send_error(404, f"Object not found: {e}")
            return

        if path == "/content":
            key = query.get("key", [None])[0]
            if not key:
                self.send_error(400, "Missing key parameter")
                return
            try:
                obj = s3_client.get_object(Bucket=S3_BUCKET, Key=key)
                data = obj["Body"].read()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self.send_error(404, f"Object read error: {e}")
            return

        if path == "/download":
            key = query.get("key", [None])[0]
            if not key:
                self.send_error(400, "Missing key parameter")
                return
            try:
                obj = s3_client.get_object(Bucket=S3_BUCKET, Key=key)
                filename = os.path.basename(key)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Content-Length", str(obj["ContentLength"]))
                self.end_headers()
                
                body = obj["Body"]
                while chunk := body.read(65536):
                    self.wfile.write(chunk)
            except Exception as e:
                self.send_error(404, f"Object not found: {e}")
            return

        if path == "/" or path == "/index.html":
            self.render_dashboard()
            return

        self.send_error(404, "Not Found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/backup/restore":
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length <= 0:
                self.send_error(400, "Empty restore payload")
                return

            restored_count = 0
            restored_bytes = 0
            try:
                class LimitedReader:
                    def __init__(self, rfile, limit):
                        self.rfile = rfile
                        self.limit = limit
                        self.read_so_far = 0

                    def read(self, size=-1):
                        if self.read_so_far >= self.limit:
                            return b""
                        if size < 0:
                            to_read = self.limit - self.read_so_far
                        else:
                            to_read = min(size, self.limit - self.read_so_far)
                        chunk = self.rfile.read(to_read)
                        self.read_so_far += len(chunk)
                        return chunk

                limited_stream = LimitedReader(self.rfile, content_length)
                with tarfile.open(fileobj=limited_stream, mode="r|*") as tf:
                    for member in tf:
                        if not member.isfile():
                            continue
                        name = member.name.lstrip("/")
                        if ".." in name or not any(name.startswith(p) for p in ("results/", "archive/", "golden/", "raw/")):
                            continue
                        f = tf.extractfile(member)
                        if f:
                            s3_client.upload_fileobj(f, Bucket=S3_BUCKET, Key=name)
                            restored_count += 1
                            restored_bytes += member.size

                pass_cache.last_sync_time = 0.0

                body = json.dumps({
                    "status": "ok",
                    "restored_count": restored_count,
                    "restored_bytes": restored_bytes
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                print(f"Error during restore: {e}", flush=True)
                err_body = json.dumps({"status": "error", "error": str(e)}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
            return

        self.send_error(404, "Not Found")

    def render_dashboard(self):
        try:
            body = HTML_TEMPLATE.replace("__BUCKET__", S3_BUCKET)
            encoded = body.encode("utf-8")
            self.send_bytes_response(200, "text/html; charset=utf-8", encoded, cache_control="no-cache")
        except Exception as e:
            self.send_error(500, f"Dashboard render error: {e}")

    def log_message(self, format, *args):
        print(f"[{self.log_date_time_string()}] {format % args}")


async def run_dispatcher():
    print(f"📡 [Dispatcher] Background dispatcher started (Temporal: {TEMPORAL_HOST})", flush=True)
    temporal_client = None

    while True:
        try:
            if temporal_client is None:
                try:
                    temporal_client = await Client.connect(TEMPORAL_HOST)
                    print(f"✅ [Dispatcher] Connected to Temporal Server at {TEMPORAL_HOST}", flush=True)
                except Exception as e:
                    await asyncio.sleep(5)
                    continue

            # S3 の raw/ プレフィックスをスキャン
            resp = s3_client.list_objects_v2(Bucket=S3_BUCKET, Prefix="raw/")
            for item in resp.get("Contents", []):
                key = item["Key"]
                if not any(key.lower().endswith(ext) for ext in (".wav", ".u8", ".raw", ".cadu")):
                    continue
                parts = key.split("/")
                if len(parts) >= 3:
                    satellite = parts[1]
                    filename = parts[2]
                    pass_id = os.path.splitext(filename)[0]

                    if pass_id in triggered_passes:
                        continue

                    # 既に results/<satellite>/<pass_id>/summary.json が存在するか確認
                    summary_key = f"results/{satellite}/{pass_id}/summary.json"
                    try:
                        s3_client.head_object(Bucket=S3_BUCKET, Key=summary_key)
                        triggered_passes.add(pass_id)
                        continue
                    except Exception:
                        pass  # 未解析の生録音！

                    print(f"🚀 [Dispatcher] Found new raw recording: {key} ({satellite} / {pass_id})", flush=True)
                    print(f"⏳ [Dispatcher] Starting Temporal workflow for {pass_id}...", flush=True)

                    try:
                        import sys
                        if "/app/src" not in sys.path:
                            sys.path.insert(0, "/app/src")
                        from workflows import AnalyzeSatellitePassWorkflow, PassAnalysisParams
                        await temporal_client.start_workflow(
                            AnalyzeSatellitePassWorkflow.run,
                            PassAnalysisParams(
                                s3_key=key,
                                satellite=satellite,
                                pass_id=pass_id,
                                bucket_name=S3_BUCKET,
                                keep_raw=False
                            ),
                            id=f"analyze-{pass_id}",
                            task_queue=TASK_QUEUE
                        )
                        triggered_passes.add(pass_id)
                        print(f"🎉 [Dispatcher] Workflow started successfully for {pass_id}!", flush=True)
                    except Exception as wf_err:
                        if "already running" in str(wf_err).lower() or "already started" in str(wf_err).lower():
                            triggered_passes.add(pass_id)
                        print(f"⚠️ [Dispatcher] Failed to start workflow: {wf_err}", flush=True)

        except Exception as e:
            print(f"⚠️ [Dispatcher Error]: {e}", flush=True)

        await asyncio.sleep(8)


def start_background_dispatcher():
    if not ENABLE_AUTO_DISPATCH:
        print("ℹ️ [Dispatcher] Auto-dispatch is disabled by config.", flush=True)
        return

    def loop_runner():
        while True:
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(run_dispatcher())
            except Exception as e:
                print(f"❌ [Dispatcher Thread Crashed]: {e}", flush=True)
                import traceback
                traceback.print_exc()
                import time
                time.sleep(5)

    t = threading.Thread(target=loop_runner, daemon=True)
    t.start()


def warm_cache_background():
    """
    サーバー起動直後にバックグラウンドで S3 メタデータおよび直近パスの諸元を先行計算し、
    ユーザーの初回アクセス遅延（Cold Start Latency）をゼロにする。
    """
    try:
        print("🔥 [Pre-warming] Warming up PassDataCache in background...", flush=True)
        t0 = time.time()
        passes = pass_cache.get_all_passes()
        # 画面に即座に表示される上位24件の地上局テレメトリ諸元も先行算出
        for p in passes[:24]:
            resolve_pass_telemetry_metrics(p)
        # /api/stats で使用する 30日分の次回ベストパス予測も先行算出
        get_next_best_passes_cached(cache=pass_cache)
        print(f"✅ [Pre-warming] Cache warmed in {time.time() - t0:.2f}s ({len(passes)} passes)", flush=True)
    except Exception as e:
        print(f"⚠️ [Pre-warming] Error during cache warming: {e}", flush=True)


def start_cache_prewarming():
    t = threading.Thread(target=warm_cache_background, daemon=True)
    t.start()


if __name__ == "__main__":
    start_background_dispatcher()
    start_cache_prewarming()
    server_address = ("0.0.0.0", PORT)
    httpd = ThreadingHTTPServer(server_address, DashboardHandler)
    print(f"🚀 Satellite Viewer listening on http://0.0.0.0:{PORT} (Bucket: {S3_BUCKET})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
        httpd.server_close()
