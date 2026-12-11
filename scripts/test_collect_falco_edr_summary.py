#!/usr/bin/env python3
"""collect_falco_edr_summary.py の単体テスト。"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect_falco_edr_summary as edr  # noqa: E402


class TestCollectFalcoEdrSummary(unittest.TestCase):
    def test_parse_falco_timestamp_nanoseconds(self) -> None:
        dt = edr.parse_falco_timestamp("2026-12-06T07:34:02.336901769Z")
        self.assertIsNotNone(dt)
        assert dt is not None
        self.assertEqual(dt.year, 2026)
        self.assertEqual(dt.microsecond, 336901)
        self.assertEqual(dt.tzinfo, timezone.utc)

    def test_fetch_falco_events_since_hours_filter(self) -> None:
        sample_payload = {
            "results": [
                {"time": "2026-12-06T07:30:00.123456789Z", "rule": "RecentRule", "priority": "Warning"},
                {"time": "2026-12-04T07:30:00.000000000Z", "rule": "OldRule", "priority": "Notice"},
            ]
        }

        class _DummyResp:
            def read(self) -> bytes:
                return json.dumps(sample_payload).encode("utf-8")

            def __enter__(self) -> "_DummyResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        now = datetime(2026, 12, 6, 8, 0, 0, tzinfo=timezone.utc)
        with mock.patch("urllib.request.urlopen", return_value=_DummyResp()):
            events = edr.fetch_falco_events("http://127.0.0.1:30282", since_hours=24, now_utc=now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["rule"], "RecentRule")

    def test_extract_rdap_org(self) -> None:
        rdap_json = {
            "name": "APNIC-LABS",
            "entities": [
                {
                    "roles": ["registrant"],
                    "vcardArray": [
                        "vcard",
                        [["version", {}, "text", "4.0"], ["fn", {}, "text", "Cloudflare Research"]],
                    ],
                }
            ],
        }
        self.assertEqual(edr.extract_rdap_org(rdap_json), "APNIC-LABS (Cloudflare Research)")

    def test_cache_ttl_and_enrich_ips(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = os.path.join(tmpdir, "cache.json")
            edr.save_ip_cache(
                cache_file,
                {
                    "8.8.8.8": {"ptr": "dns.google", "org": "LVLT-GOGL-8-8-8", "ts": 5000.0},
                    "9.9.9.9": {"ptr": "old.example", "org": "OLD", "ts": 0.0},
                },
            )
            loaded = edr.load_ip_cache(cache_file, now_ts=5100.0, ttl=3600)
            self.assertIn("8.8.8.8", loaded)
            self.assertNotIn("9.9.9.9", loaded)

            with (
                mock.patch.object(edr, "lookup_ptr", return_value="one.one.one.one") as m_ptr,
                mock.patch.object(edr, "lookup_rdap", return_value="APNIC-LABS") as m_rdap,
            ):
                enriched = edr.enrich_ips(
                    ["8.8.8.8", "1.1.1.1", "192.168.1.10"],
                    cache_path=cache_file,
                    enable_rdap=True,
                    now_ts=5100.0,
                )
            self.assertEqual(enriched["8.8.8.8"]["ptr"], "dns.google")
            self.assertEqual(enriched["1.1.1.1"]["ptr"], "one.one.one.one")
            self.assertEqual(enriched["1.1.1.1"]["org"], "APNIC-LABS")
            self.assertEqual(enriched["192.168.1.10"]["org"], "local/private")
            self.assertEqual(m_rdap.call_count, 1)
            self.assertGreaterEqual(m_ptr.call_count, 1)

    def test_format_falco_edr_markdown(self) -> None:
        events = [
            {
                "time": "2026-12-06T07:34:02.336901769Z",
                "priority": "Warning",
                "rule": "Outbound Connection to Non-Standard Public Port",
                "output_fields": {
                    "fd.sip": "1.1.1.1",
                    "fd.sport": 8443,
                    "proc.name": "python3",
                    "proc.cmdline": "python3 test.py",
                    "k8s.pod.name": None,
                },
            },
            {
                "time": "2026-12-06T07:34:02.309357038Z",
                "priority": "Notice",
                "rule": "Host Process Outbound Public Connection",
                "output_fields": {
                    "fd.sip": "1.1.1.1",
                    "fd.sport": 80,
                    "proc.name": "curl",
                    "proc.cmdline": "curl http://1.1.1.1",
                    "k8s.pod.name": None,
                },
            },
        ]
        ip_info = {"1.1.1.1": {"ptr": "one.one.one.one", "org": "APNIC-LABS"}}
        md = edr.format_falco_edr_markdown(
            events, ip_info, since_hours=24, base_url="http://192.168.68.66:30282"
        )
        self.assertIn("`Warning`: 1, `Notice`: 1", md)
        self.assertIn("| `1.1.1.1` | `one.one.one.one` | APNIC-LABS | `80, 8443` | 2 |", md)
        self.assertIn("[Warning] **Outbound Connection to Non-Standard Public Port**", md)
        self.assertNotIn("[Notice]", md)

    def test_resolve_falco_ui_url_probes_healthz(self) -> None:
        captured: list[str] = []

        class _DummyHealthResp:
            status = 200

            def __enter__(self) -> "_DummyHealthResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        def _fake_urlopen(req: object, timeout: float = 1.5) -> _DummyHealthResp:
            captured.append(getattr(req, "full_url", ""))
            return _DummyHealthResp()

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FALCO_UI_URL", None)
            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                url = edr.resolve_falco_ui_url()

        self.assertEqual(url, edr.DEFAULT_LOCAL_URL)
        self.assertEqual(captured, [f"{edr.DEFAULT_LOCAL_URL}/api/v1/healthz"])

    def test_fetch_falco_events_includes_json_error_message(self) -> None:
        err = urllib.error.HTTPError(
            url="http://127.0.0.1:30282/api/v1/events/search?limit=500",
            code=400,
            msg="Bad Request",
            hdrs=None,
            fp=io.BytesIO(b'{"message":"eventIndex: no such index"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                edr.fetch_falco_events("http://127.0.0.1:30282")
        self.assertIn("HTTP Error 400: Bad Request", str(ctx.exception))
        self.assertIn("eventIndex: no such index", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
