#!/usr/bin/env python3
"""Falcosidekick UI API から EDR イベントを取得し、宛先 IP を PTR/RDAP でエンリッチするスクリプト。

外部パッケージに依存せず Python 標準ライブラリのみで動作する。
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_FALLBACK_URL = "http://192.168.68.66:30282"
DEFAULT_LOCAL_URL = "http://127.0.0.1:30282"
DEFAULT_USER = "admin:admin"
DEFAULT_CACHE_PATH = os.path.expanduser("~/.cache/falco-edr-ip-cache.json")
CACHE_TTL_SECONDS = 24 * 3600

PRIORITY_ORDER = {
    "Emergency": 0,
    "Alert": 1,
    "Critical": 2,
    "Error": 3,
    "Warning": 4,
    "Notice": 5,
    "Informational": 6,
    "Debug": 7,
}
HIGH_PRIORITY_LEVELS = {"Emergency", "Alert", "Critical", "Error", "Warning"}


def _basic_auth_header(user_pass: str) -> str:
    token = base64.b64encode(user_pass.encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def resolve_falco_ui_url(explicit_url: str | None = None, user_pass: str = DEFAULT_USER) -> str:
    """Falcosidekick UI のベース URL を解決する。"""
    candidate = (explicit_url or os.environ.get("FALCO_UI_URL", "")).strip()
    if candidate:
        return candidate.rstrip("/")

    req = urllib.request.Request(
        f"{DEFAULT_LOCAL_URL}/api/v1/healthz",
        headers={"Authorization": _basic_auth_header(user_pass)},
    )
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if resp.status < 500:
                return DEFAULT_LOCAL_URL
    except Exception:
        pass
    return DEFAULT_FALLBACK_URL


def parse_falco_timestamp(raw: str) -> datetime | None:
    """ナノ秒精度を含む ISO8601 タイムスタンプを UTC datetime に変換する。"""
    if not raw:
        return None
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    normalized = re.sub(r"\.(\d{6})\d+", r".\1", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fetch_falco_events(
    base_url: str,
    user_pass: str = DEFAULT_USER,
    limit: int = 500,
    since_hours: float = 24.0,
    now_utc: datetime | None = None,
    timeout: int = 10,
) -> list[dict[str, Any]]:
    """Falcosidekick UI API から直近イベントを取得し、期間で絞り込む。"""
    qs = urllib.parse.urlencode({"limit": str(limit)})
    url = f"{base_url.rstrip('/')}/api/v1/events/search?{qs}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": _basic_auth_header(user_pass),
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw_body = exc.read().decode("utf-8", errors="replace").strip()
            if raw_body:
                try:
                    parsed = json.loads(raw_body)
                    if isinstance(parsed, dict) and parsed.get("message"):
                        detail = str(parsed["message"]).strip()
                    else:
                        detail = raw_body[:200]
                except json.JSONDecodeError:
                    detail = raw_body[:200]
        except Exception:
            detail = ""
        if detail:
            raise RuntimeError(f"HTTP Error {exc.code}: {exc.reason} ({detail})") from exc
        raise

    results = payload.get("results") or []
    if since_hours <= 0:
        return results

    ref_now = now_utc or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(hours=since_hours)
    filtered: list[dict[str, Any]] = []
    for ev in results:
        dt = parse_falco_timestamp(str(ev.get("time", "")))
        if dt is None or dt >= cutoff:
            filtered.append(ev)
    return filtered


def _extract_vcard_fn(entity: dict[str, Any]) -> str | None:
    vcard = entity.get("vcardArray")
    if not isinstance(vcard, list) or len(vcard) < 2 or not isinstance(vcard[1], list):
        return None
    for prop in vcard[1]:
        if isinstance(prop, list) and len(prop) >= 4 and prop[0] == "fn" and isinstance(prop[3], str):
            val = prop[3].strip()
            if val:
                return val
    return None


def extract_rdap_org(data: dict[str, Any]) -> str:
    """RDAP JSON からネットワーク名・所有組織名を抽出して整形する。"""
    net_name = str(data.get("name") or "").strip()
    org_name = ""
    entities = data.get("entities") or []
    preferred_roles = ("registrant", "administrative", "technical", "abuse")

    for target_role in preferred_roles:
        for ent in entities:
            if not isinstance(ent, dict):
                continue
            roles = ent.get("roles") or []
            if target_role in roles:
                fn = _extract_vcard_fn(ent)
                if fn:
                    org_name = fn
                    break
        if org_name:
            break

    if not org_name:
        for ent in entities:
            if isinstance(ent, dict):
                fn = _extract_vcard_fn(ent)
                if fn:
                    org_name = fn
                    break

    if net_name and org_name and org_name.lower() != net_name.lower():
        return f"{net_name} ({org_name})"
    return net_name or org_name or "-"


def lookup_ptr(ip: str, timeout: float = 2.0) -> str:
    """IP アドレスの DNS PTR 逆引きを行う。"""
    old_timeout = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(timeout)
        host, _, _ = socket.gethostbyaddr(ip)
        return host or "-"
    except Exception:
        return "-"
    finally:
        socket.setdefaulttimeout(old_timeout)


def lookup_rdap(ip: str, timeout: float = 4.0) -> str:
    """RDAP API からパブリック IP の所有組織情報を取得する。"""
    url = f"https://rdap.org/ip/{urllib.parse.quote(ip, safe='')}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "radio-astronomy-falco-edr/1.0",
            "Accept": "application/rdap+json, application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return extract_rdap_org(data)
    except Exception:
        return "-"


def load_ip_cache(cache_path: str, now_ts: float | None = None, ttl: int = CACHE_TTL_SECONDS) -> dict[str, dict[str, Any]]:
    """期限内の IP 解決キャッシュを読み込む。"""
    path = Path(cache_path)
    if not path.exists():
        return {}
    ref_ts = time.time() if now_ts is None else now_ts
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for ip, entry in raw.items():
        if isinstance(entry, dict) and (ref_ts - float(entry.get("ts", 0))) < ttl:
            valid[ip] = entry
    return valid


def save_ip_cache(cache_path: str, cache: dict[str, dict[str, Any]]) -> None:
    """IP 解決キャッシュを JSON ファイルへ保存する。"""
    path = Path(cache_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def enrich_ips(
    ips: list[str],
    cache_path: str = DEFAULT_CACHE_PATH,
    enable_rdap: bool = True,
    now_ts: float | None = None,
) -> dict[str, dict[str, str]]:
    """宛先 IP リストに対して PTR 逆引きと RDAP 組織名を並列解決する。"""
    ref_ts = time.time() if now_ts is None else now_ts
    cache = load_ip_cache(cache_path, now_ts=ref_ts)
    result: dict[str, dict[str, str]] = {}
    pending: list[str] = []

    for ip in sorted(set(ips)):
        if not ip:
            continue
        try:
            addr = ipaddress.ip_address(ip)
            if not addr.is_global:
                result[ip] = {"ptr": lookup_ptr(ip, timeout=1.0), "org": "local/private"}
                continue
        except ValueError:
            continue

        cached = cache.get(ip)
        if cached and (not enable_rdap or cached.get("org") not in (None, "")):
            result[ip] = {"ptr": str(cached.get("ptr", "-")), "org": str(cached.get("org", "-"))}
        else:
            pending.append(ip)

    if pending:
        def _resolve_one(target_ip: str) -> tuple[str, dict[str, Any]]:
            ptr = lookup_ptr(target_ip)
            org = lookup_rdap(target_ip) if enable_rdap else "-"
            return target_ip, {"ptr": ptr, "org": org, "ts": ref_ts}

        with ThreadPoolExecutor(max_workers=min(8, len(pending))) as pool:
            for ip, entry in pool.map(_resolve_one, pending):
                cache[ip] = entry
                result[ip] = {"ptr": entry["ptr"], "org": entry["org"]}

        save_ip_cache(cache_path, cache)

    return result


def _sanitize_cell(text: str, max_len: int = 64) -> str:
    cleaned = " ".join(str(text or "-").split()).replace("|", "\\|")
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned or "-"


def format_falco_edr_markdown(
    events: list[dict[str, Any]],
    ip_info: dict[str, dict[str, str]],
    since_hours: float = 24.0,
    base_url: str = "",
) -> str:
    """Falco EDR イベントと IP エンリッチ結果を Markdown 文字列へ整形する。"""
    lines: list[str] = []
    if base_url:
        lines.append(f"- Falcosidekick UI: `{base_url}` (直近 {since_hours:g} 時間 / 取得件数: {len(events)} 件)")
    else:
        lines.append(f"- 対象期間: 直近 {since_hours:g} 時間 / 取得件数: {len(events)} 件")
    lines.append("")

    if not events:
        lines.append("- 対象期間内の検知イベントはありません。")
        return "\n".join(lines)

    # 1. 優先度別 & ルール別集計
    prio_counts: Counter[str] = Counter()
    rule_counts: Counter[tuple[str, str]] = Counter()
    for ev in events:
        prio = str(ev.get("priority") or "Unknown")
        rule = str(ev.get("rule") or "Unknown")
        prio_counts[prio] += 1
        rule_counts[(prio, rule)] += 1

    sorted_prios = sorted(prio_counts.items(), key=lambda x: (PRIORITY_ORDER.get(x[0], 99), x[0]))
    prio_summary = ", ".join(f"`{k}`: {v}" for k, v in sorted_prios)
    lines.append(f"- 優先度別件数: {prio_summary}")
    lines.append("")
    lines.append("### ルール別検知件数")
    lines.append("")
    lines.append("| 優先度 | ルール名 | 件数 |")
    lines.append("| :--- | :--- | ---: |")
    for (prio, rule), cnt in sorted(
        rule_counts.items(), key=lambda x: (PRIORITY_ORDER.get(x[0][0], 99), -x[1], x[0][1])
    ):
        lines.append(f"| {_sanitize_cell(prio, 16)} | {_sanitize_cell(rule, 64)} | {cnt} |")
    lines.append("")

    # 2. アウトバウンド宛先 IP 一覧
    ip_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "ports": set(), "actors": Counter()}
    )
    for ev in events:
        fields = ev.get("output_fields") or {}
        sip = str(fields.get("fd.sip") or "").strip()
        if not sip:
            continue
        st = ip_stats[sip]
        st["count"] += 1
        sport = fields.get("fd.sport")
        if sport not in (None, ""):
            st["ports"].add(str(sport))
        proc = str(fields.get("proc.name") or "-")
        pod = str(fields.get("k8s.pod.name") or "").strip()
        actor = f"{proc} ({pod})" if pod else f"{proc} (host)"
        st["actors"][actor] += 1

    lines.append("### アウトバウンド宛先 IP 一覧 (PTR / RDAP 逆引き)")
    lines.append("")
    if not ip_stats:
        lines.append("- 宛先 IP (`fd.sip`) を含むアウトバウンドイベントはありません。")
    else:
        lines.append("| 接続先 IP | 逆引き (PTR) | 組織 / ネットワーク (RDAP) | ポート | 件数 | 主なプロセス / Pod |")
        lines.append("| :--- | :--- | :--- | :--- | ---: | :--- |")
        for sip, st in sorted(ip_stats.items(), key=lambda x: (-x[1]["count"], x[0])):
            meta = ip_info.get(sip, {})
            ptr = _sanitize_cell(meta.get("ptr", "-"), 48)
            org = _sanitize_cell(meta.get("org", "-"), 48)
            ports = ", ".join(sorted(st["ports"], key=lambda p: (len(p), p))) or "-"
            top_actors = ", ".join(f"{a}x{c}" for a, c in st["actors"].most_common(3))
            lines.append(
                f"| `{sip}` | `{ptr}` | {_sanitize_cell(org, 48)} | `{_sanitize_cell(ports, 24)}` | {st['count']} | {_sanitize_cell(top_actors, 48)} |"
            )
    lines.append("")

    # 3. Warning 以上の重要イベント抜粋
    high_events = [
        ev for ev in events if str(ev.get("priority") or "") in HIGH_PRIORITY_LEVELS
    ]
    if high_events:
        lines.append("### Warning 以上の重要イベント抜粋 (最大 10 件)")
        lines.append("")
        for ev in high_events[:10]:
            ts = str(ev.get("time") or "-")[:19].replace("T", " ")
            prio = str(ev.get("priority") or "-")
            rule = str(ev.get("rule") or "-")
            fields = ev.get("output_fields") or {}
            proc = str(fields.get("proc.name") or "-")
            cmd = _sanitize_cell(str(fields.get("proc.cmdline") or "-"), 72)
            pod = str(fields.get("k8s.pod.name") or "host")
            sip = str(fields.get("fd.sip") or "").strip()
            sport = fields.get("fd.sport")
            dst = f" -> `{sip}:{sport}`" if sip else ""
            lines.append(f"- `{ts}Z` [{prio}] **{rule}** | `{pod}` / `{proc}` (`{cmd}`){dst}")
        lines.append("")

    return "\n".join(lines).rstrip()


def collect_falco_edr_section(
    url: str | None = None,
    user_pass: str | None = None,
    since_hours: float = 24.0,
    limit: int = 500,
    enable_rdap: bool = True,
    cache_path: str = DEFAULT_CACHE_PATH,
) -> str:
    """健全性レポートへ埋め込む Falco EDR セクションを安全に生成する。"""
    resolved_user = (user_pass or os.environ.get("FALCO_UI_USER", "") or DEFAULT_USER).strip()
    resolved_url = resolve_falco_ui_url(url, user_pass=resolved_user)
    try:
        events = fetch_falco_events(
            resolved_url,
            user_pass=resolved_user,
            limit=limit,
            since_hours=since_hours,
        )
        ips = [
            str((ev.get("output_fields") or {}).get("fd.sip") or "").strip()
            for ev in events
        ]
        ip_info = enrich_ips(ips, cache_path=cache_path, enable_rdap=enable_rdap)
        return format_falco_edr_markdown(events, ip_info, since_hours=since_hours, base_url=resolved_url)
    except Exception as exc:
        return f"- Falcosidekick UI (`{resolved_url}`) からの取得に失敗しました: `{exc}`"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Collect Falco EDR events from Falcosidekick UI and enrich destination IPs with PTR/RDAP."
    )
    parser.add_argument("--url", default=None, help="Falcosidekick UI base URL (default: auto-detect)")
    parser.add_argument("--user", default=None, help="Basic auth credentials in user:password format")
    parser.add_argument("--since-hours", type=float, default=24.0, help="Lookback window in hours (0 for all)")
    parser.add_argument("--limit", type=int, default=500, help="Maximum events to fetch from API")
    parser.add_argument("--cache-file", default=DEFAULT_CACHE_PATH, help="IP enrichment cache JSON path")
    parser.add_argument("--no-rdap", action="store_true", help="Disable RDAP lookup (PTR reverse DNS only)")
    args = parser.parse_args()

    print("# Falco EDR セキュリティ・アウトバウンド通信サマリ")
    print("")
    print(
        collect_falco_edr_section(
            url=args.url,
            user_pass=args.user,
            since_hours=args.since_hours,
            limit=args.limit,
            enable_rdap=not args.no_rdap,
            cache_path=args.cache_file,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
