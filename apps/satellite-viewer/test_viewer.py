#!/usr/bin/env python3
"""
Unit tests for satellite-viewer backend optimizations (caching, pagination, card rendering)
"""

import unittest
from unittest.mock import MagicMock
from datetime import datetime, timezone
import json
import io

from app import (
    HTML_TEMPLATE,
    PassDataCache,
    render_card_html,
    get_satellite_type,
    is_demod_successful,
    parse_pass_id,
    generate_trajectory_data,
    generate_future_passes_data,
    generate_s3_backup_stream,
    get_s3_backup_stats,
    fetch_analytics_report,
    fetch_ontology_report,
    fetch_meteor_observations,
    fetch_meteor_event_detail,
)


class TestViewerOptimizations(unittest.TestCase):
    def setUp(self):
        self.mock_s3 = MagicMock()
        self.cache = PassDataCache(s3_client=self.mock_s3, s3_bucket="test-bucket")

    def test_get_satellite_type(self):
        p_iss = {"satellite": "ISS (ZARYA)", "summary": {}}
        self.assertEqual(get_satellite_type(p_iss), "SpaceStation")

        p_meteor = {"satellite": "METEOR-M2 4", "summary": {}}
        self.assertEqual(get_satellite_type(p_meteor), "WeatherSatellite")

        p_cube = {"satellite": "FUNCUBE-1 (AO-73)", "summary": {}}
        self.assertEqual(get_satellite_type(p_cube), "CubeSat")

        p_custom = {"satellite": "MY-SAT", "summary": {"satellite_type": "CustomType"}}
        self.assertEqual(get_satellite_type(p_custom), "CustomType")

    def test_render_card_html_has_lazy_loading(self):
        p = {
            "satellite": "METEOR-M2 4",
            "pass_id": "pass_12345",
            "last_modified": "2026-10-22 10:00:00 UTC",
            "files": {
                "spectrogram.png": "results/METEOR-M2 4/pass_12345/spectrogram.png",
                "msu_mr_rgb.png": "results/METEOR-M2 4/pass_12345/msu_mr_rgb.png",
            },
            "summary": {
                "status": "completed",
                "packets_count": 0,
                "summary_text": "LRPT decoded",
            },
            "packets": None,
        }
        card_html = render_card_html(p)
        self.assertIn('loading="lazy"', card_html)
        self.assertIn("pass_12345", card_html)
        self.assertIn("WeatherSatellite", card_html)
        self.assertIn("spectrogram.png", card_html)
        self.assertIn("openReplayModal", card_html)
        self.assertIn("リプレイ", card_html)

    def test_mobile_responsive_template_and_card(self):
        # 1. Viewport & media queries
        self.assertIn("viewport-fit=cover", HTML_TEMPLATE)
        self.assertIn("@media (max-width: 640px)", HTML_TEMPLATE)
        self.assertIn("radar-canvas", HTML_TEMPLATE)
        self.assertIn("header-actions", HTML_TEMPLATE)
        self.assertIn("clipper-controls", HTML_TEMPLATE)

        # 2. Card header responsive classes
        p = {
            "satellite": "ISS (ZARYA)",
            "pass_id": "ISS_20261025_120000",
            "last_modified": "2026-10-25 12:00:00 UTC",
            "files": {},
            "summary": {"status": "completed", "packets_count": 5},
            "packets": None,
        }
        card_html = render_card_html(p)
        self.assertIn("sat-header-left", card_html)
        self.assertIn("sat-header-right", card_html)
        self.assertIn("btn-replay", card_html)

    def test_mobile_responsive_optimizations(self):
        # 1. Safe-area-insets for modern notch/hole-punch devices (Xiaomi 15 Ultra, Z Flip 7)
        self.assertIn("env(safe-area-inset-left", HTML_TEMPLATE)
        self.assertIn("env(safe-area-inset-right", HTML_TEMPLATE)
        self.assertIn("env(safe-area-inset-top", HTML_TEMPLATE)
        self.assertIn("env(safe-area-inset-bottom", HTML_TEMPLATE)

        # 2. Header actions responsive labels & workspace navigation
        self.assertIn("btn-label-long", HTML_TEMPLATE)
        self.assertIn("btn-label-short", HTML_TEMPLATE)
        self.assertIn("04 / バックアップ", HTML_TEMPLATE)
        self.assertIn("24時間予定", HTML_TEMPLATE)
        self.assertIn("更新", HTML_TEMPLATE)
        self.assertIn("grid-column: span 2", HTML_TEMPLATE)
        self.assertIn("modal-title-long", HTML_TEMPLATE)
        self.assertIn("modal-title-short", HTML_TEMPLATE)

        # 3. Filter chips mobile scrollable or wrap container
        self.assertIn("filter-chips-mobile", HTML_TEMPLATE)
        self.assertIn("-webkit-overflow-scrolling: touch", HTML_TEMPLATE)

        # 4. Telemetry grid 1-column layout on mobile without class collision
        self.assertIn(".telemetry-panel .telemetry-grid", HTML_TEMPLATE)
        self.assertIn(".replay-telemetry-grid", HTML_TEMPLATE)
        self.assertIn("width: 100% !important", HTML_TEMPLATE)  # Tooltip safe boundary

        # 5. File row responsive stacking for mobile
        self.assertIn(".file-row", HTML_TEMPLATE)
        self.assertIn("file-row-mobile", HTML_TEMPLATE)
        self.assertIn("overflow-wrap: anywhere", HTML_TEMPLATE)

        # 6. Card rendering output has all required responsive classes and collapsible files accordion
        p = {
            "satellite": "METEOR-M2 3",
            "pass_id": "METEOR-M2 3_20261025_005344",
            "last_modified": "2026-10-25 01:00:00 UTC",
            "files": {
                "spectrogram.png": "results/METEOR-M2 3/pass/spectrogram.png",
                "summary.json": "results/METEOR-M2 3/pass/summary.json",
                "audio.wav": "results/METEOR-M2 3/pass/audio.wav",
                "METEOR-M2 3_20261025_005344_msu_mr_rgb_color_corrected_highres.png": "results/METEOR-M2 3/pass/long.png",
            },
            "summary": {
                "status": "completed",
                "packets_count": 12,
                "max_elevation": 45.2,
            },
            "packets": None,
        }
        card_html = render_card_html(p)
        self.assertIn("files-accordion", card_html)
        self.assertIn("file-row", card_html)
        self.assertIn("file-name", card_html)
        self.assertIn("file-actions", card_html)
        self.assertIn("btn-replay", card_html)
        self.assertIn("btn-grafana", card_html)
        self.assertIn("badge-status", card_html)
        self.assertIn("telemetry-grid", card_html)
        self.assertIn("telemetry-item", card_html)

    def test_pass_data_cache_avoids_repeated_s3_calls(self):
        # 1回目の list_objects_v2 レスポンス
        paginator = MagicMock()
        self.mock_s3.get_paginator.return_value = paginator
        now_dt = datetime.now(timezone.utc)
        paginator.paginate.return_value = [
            {
                "Contents": [
                    {
                        "Key": "results/ISS (ZARYA)/pass_1/summary.json",
                        "LastModified": now_dt,
                    },
                    {
                        "Key": "results/ISS (ZARYA)/pass_1/packets.json",
                        "LastModified": now_dt,
                    },
                ]
            }
        ]

        def fake_get_object(Bucket, Key):
            if "summary.json" in Key:
                return {"Body": io.BytesIO(b'{"satellite_type":"SpaceStation","packets_count":1}')}
            elif "packets.json" in Key:
                return {"Body": io.BytesIO(b'{"packets":[]}')}
            raise FileNotFoundError(Key)

        self.mock_s3.get_object.side_effect = fake_get_object

        # 初回ロード
        passes_1 = self.cache.get_all_passes()
        self.assertEqual(len(passes_1), 1)
        self.assertEqual(self.mock_s3.get_object.call_count, 2)

        # 2回目ロード (S3の内容に変更がない場合、get_object は呼ばれずキャッシュを再利用)
        self.cache.last_sync_time = 0  # 強制チェック
        passes_2 = self.cache.get_all_passes()
        self.assertEqual(len(passes_2), 1)
        # get_object call_count が2のまま増えていないこと（キャッシュヒット）
        self.assertEqual(self.mock_s3.get_object.call_count, 2)

    def test_cache_sorts_descending_by_date(self):
        paginator = MagicMock()
        self.mock_s3.get_paginator.return_value = paginator
        dt_old = datetime(2026, 10, 20, 10, 0, 0, tzinfo=timezone.utc)
        dt_new = datetime(2026, 10, 22, 12, 0, 0, tzinfo=timezone.utc)

        paginator.paginate.return_value = [
            {
                "Contents": [
                    {"Key": "results/ISS (ZARYA)/pass_old/spectrogram.png", "LastModified": dt_old},
                    {"Key": "results/METEOR-M2 4/pass_new/spectrogram.png", "LastModified": dt_new},
                ]
            }
        ]
        self.cache.last_sync_time = 0
        passes = self.cache.get_all_passes()
        self.assertEqual(len(passes), 2)
        self.assertEqual(passes[0]["pass_id"], "pass_new")
        self.assertEqual(passes[1]["pass_id"], "pass_old")

    def test_parse_pass_id(self):
        sat, dt = parse_pass_id("METEOR-M2 3_20261025_005344")
        self.assertEqual(sat, "METEOR-M2 3")
        self.assertEqual(dt, datetime(2026, 10, 25, 0, 53, 44, tzinfo=timezone.utc))

        sat2, dt2 = parse_pass_id("20261025_005344")
        self.assertIsNone(sat2)
        self.assertEqual(dt2, datetime(2026, 10, 25, 0, 53, 44, tzinfo=timezone.utc))

    def test_generate_trajectory_data_success(self):
        # パスキャッシュに観測データをセット
        pass_id = "METEOR-M2 3_20261025_005344"
        self.cache._passes[pass_id] = {
            "satellite": "METEOR-M2 3",
            "pass_id": pass_id,
            "last_modified": "2026-10-25 01:00:00 UTC",
            "last_modified_dt": datetime(2026, 10, 25, 1, 0, 0, tzinfo=timezone.utc),
            "files": {
                "spectrogram.png": f"results/METEOR-M2 3/{pass_id}/spectrogram.png",
                "msu_mr_rgb.png": f"results/METEOR-M2 3/{pass_id}/msu_mr_rgb.png",
            },
            "summary": {
                "status": "completed",
                "packets_count": 11,
                "duration_seconds": 406.0,
            },
            "packets": {
                "packets": [{"images": ["msu_mr_rgb.png"]}]
            },
        }

        data = generate_trajectory_data(pass_id, self.cache)
        self.assertIsNotNone(data)
        self.assertEqual(data["pass_id"], pass_id)
        self.assertEqual(data["satellite"], "METEOR-M2 3")
        self.assertEqual(data["total_seconds"], 406)
        self.assertGreater(len(data["points"]), 100)
        p0 = data["points"][0]
        self.assertIn("az", p0)
        self.assertIn("el", p0)
        self.assertIn("in_window", p0)
        self.assertIn("has_image", p0)

        # 画像リストに msu_mr_rgb.png が含まれ、spectrogram.png は除外されること
        image_names = [img["name"] for img in data["images"]]
        self.assertIn("msu_mr_rgb.png", image_names)
        self.assertNotIn("spectrogram.png", image_names)

    def test_pass_data_cache_satellite_history_stats(self):
        # 過去パスデータを模擬
        self.cache._passes = {
            "p1": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261025_005344",
                "summary": {"packets_count": 10, "status": "completed"},
                "files": {"spectrogram.png": "...", "msu_mr.png": "..."},
            },
            "p2": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261026_010000",
                "summary": {"packets_count": 0, "status": "completed"},
                "files": {"spectrogram.png": "..."},
            },
            "p3": {
                "satellite": "ISS (ZARYA)",
                "pass_id": "ISS_20261025_120000",
                "summary": {"packets_count": 5, "status": "completed"},
                "files": {},
            }
        }
        stats = self.cache.get_satellite_history_stats()
        self.assertIn("METEOR-M2 3", stats)
        self.assertIn("ISS (ZARYA)", stats)

        meteor_stats = stats["METEOR-M2 3"]
        self.assertEqual(meteor_stats["total_passes"], 2)
        self.assertEqual(meteor_stats["successful_passes"], 1)
        self.assertAlmostEqual(meteor_stats["overall_success_rate"], 0.5)

        iss_stats = stats["ISS (ZARYA)"]
        self.assertEqual(iss_stats["total_passes"], 1)
        self.assertEqual(iss_stats["successful_passes"], 1)
        self.assertAlmostEqual(iss_stats["overall_success_rate"], 1.0)

    def test_pass_data_cache_compute_sky_heatmap(self):
        # 復調成功パスを模擬
        self.cache._passes = {
            "p1": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261025_005344",
                "summary": {"packets_count": 10, "status": "completed", "duration_seconds": 406.0},
                "files": {"spectrogram.png": "...", "msu_mr.png": "..."},
            }
        }
        heatmap_data = self.cache.compute_sky_heatmap()
        self.assertIn("cells", heatmap_data)
        self.assertIn("horizon_polygon", heatmap_data)
        self.assertIn("total_successful_passes", heatmap_data)
        self.assertEqual(heatmap_data["total_successful_passes"], 1)
        self.assertGreater(len(heatmap_data["cells"]), 0)
        c0 = heatmap_data["cells"][0]
        self.assertIn("az", c0)
        self.assertIn("el", c0)
        self.assertIn("count", c0)

    def test_pass_data_cache_compute_satellite_time_drifts(self):
        self.cache._passes = {
            "p1": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261025_005344",
                "summary": {"packets_count": 10, "status": "completed", "actual_tca_drift_seconds": 3.5},
                "files": {"spectrogram.png": "..."},
            }
        }
        drifts = self.cache.compute_satellite_time_drifts()
        self.assertIn("METEOR-M2 3", drifts)
        self.assertEqual(drifts["METEOR-M2 3"], 3.5)

    def test_pass_data_cache_compute_satellite_time_drifts_handles_none_and_fallback(self):
        # 1. actual_tca_drift_seconds が None (SNR不足等) の場合でも例外を出さずに空dictを返すこと
        self.cache._passes = {
            "p_none": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261104_002052",
                "last_modified_dt": datetime(2026, 11, 4, 0, 20, 52, tzinfo=timezone.utc),
                "summary": {"packets_count": 0, "status": "completed", "actual_tca_drift_seconds": None},
                "files": {},
            }
        }
        drifts = self.cache.compute_satellite_time_drifts()
        self.assertEqual(drifts, {})

        # 2. 最新パスが None でも、過去の有効なドリフト値を持つパスへとフォールバックできること
        self.cache._passes = {
            "p_latest": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261104_002052",
                "last_modified_dt": datetime(2026, 11, 4, 0, 20, 52, tzinfo=timezone.utc),
                "summary": {"packets_count": 0, "status": "completed", "actual_tca_drift_seconds": None},
                "files": {},
            },
            "p_earlier": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261103_120000",
                "last_modified_dt": datetime(2026, 11, 3, 12, 0, 0, tzinfo=timezone.utc),
                "summary": {"packets_count": 15, "status": "completed", "actual_tca_drift_seconds": 2.4},
                "files": {},
            },
        }
        drifts = self.cache.compute_satellite_time_drifts()
        self.assertIn("METEOR-M2 3", drifts)
        self.assertEqual(drifts["METEOR-M2 3"], 2.4)

    def test_generate_future_passes_data(self):
        now_dt = datetime(2026, 10, 25, 0, 0, 0, tzinfo=timezone.utc)
        result = generate_future_passes_data(now_dt=now_dt, horizon_hours=24)
        self.assertIn("generated_at", result)
        self.assertIn("passes", result)
        self.assertGreater(len(result["passes"]), 0)

        p = result["passes"][0]
        self.assertIn("satellite", p)
        self.assertIn("aos_time", p)
        self.assertIn("tca_time", p)
        self.assertIn("max_elevation", p)
        self.assertIn("max_elevation_azimuth", p)
        self.assertIn("window_duration_seconds", p)
        self.assertIn("quality_score", p)
        self.assertIn("success_probability", p)
        self.assertIn("history_summary", p)
        self.assertIn("time_drift_seconds", p)

    def test_generate_future_passes_data_with_none_drift_in_cache(self):
        self.cache._passes = {
            "p_none": {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261104_002052",
                "last_modified_dt": datetime(2026, 11, 4, 0, 20, 52, tzinfo=timezone.utc),
                "summary": {"packets_count": 0, "status": "completed", "actual_tca_drift_seconds": None},
                "files": {},
            }
        }
        now_dt = datetime(2026, 11, 4, 0, 0, 0, tzinfo=timezone.utc)
        result = generate_future_passes_data(now_dt=now_dt, horizon_hours=24, cache=self.cache)
        self.assertIn("passes", result)
        self.assertIsInstance(result["passes"], list)

    def test_static_gifenc_file_exists_and_valid(self):
        import os
        static_path = os.path.join(os.path.dirname(__file__), "static", "gifenc.js")
        self.assertTrue(os.path.isfile(static_path))
        with open(static_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("GIFEncoder", content)
        self.assertIn("quantize", content)
        self.assertIn("applyPalette", content)

    def test_get_s3_backup_stats(self):
        mock_s3 = MagicMock()
        mock_paginator = MagicMock()
        mock_s3.get_paginator.return_value = mock_paginator

        def fake_paginate(Bucket, Prefix):
            if Prefix == "results/":
                return [{"Contents": [{"Key": "results/p1/summary.json", "Size": 100}]}]
            elif Prefix == "golden/":
                return [{"Contents": [{"Key": "golden/p1/sample.raw", "Size": 500}]}]
            return [{"Contents": []}]

        mock_paginator.paginate.side_effect = fake_paginate

        stats = get_s3_backup_stats(mock_s3, "test-bucket")
        self.assertEqual(stats["total_count"], 2)
        self.assertEqual(stats["total_bytes"], 600)
        self.assertEqual(stats["results_count"], 1)
        self.assertEqual(stats["golden_count"], 1)

    def test_generate_s3_backup_stream_and_tar_integrity(self):
        import tarfile
        mock_s3 = MagicMock()
        mock_paginator = MagicMock()
        mock_s3.get_paginator.return_value = mock_paginator

        content_sample = b"hello satellite backup stream!"
        def fake_paginate(Bucket, Prefix):
            if Prefix == "results/":
                return [{"Contents": [{"Key": "results/test/sample.txt", "Size": len(content_sample), "LastModified": datetime.now(timezone.utc)}]}]
            return [{"Contents": []}]

        mock_paginator.paginate.side_effect = fake_paginate

        mock_s3.get_object.return_value = {
            "Body": io.BytesIO(content_sample)
        }

        stream_chunks = list(generate_s3_backup_stream(mock_s3, "test-bucket"))
        tar_bytes = b"".join(stream_chunks)

        self.assertGreater(len(tar_bytes), 1024)

        # Verify reading tar archive with standard tarfile
        tar_stream = io.BytesIO(tar_bytes)
        with tarfile.open(fileobj=tar_stream, mode="r:") as tf:
            members = tf.getmembers()
            self.assertEqual(len(members), 1)
            self.assertEqual(members[0].name, "results/test/sample.txt")
            self.assertEqual(members[0].size, len(content_sample))
            extracted_data = tf.extractfile(members[0]).read()
            self.assertEqual(extracted_data, content_sample)

    def test_is_demod_successful(self):
        # 1. WeatherSatellite with images -> True
        p_meteor_success = {
            "satellite": "METEOR-M2 3",
            "summary": {"status": "completed", "packets_count": 0},
            "files": {"spectrogram.png": "path/spec.png", "MSU-MR-1.png": "path/img.png"}
        }
        self.assertTrue(is_demod_successful(p_meteor_success))

        # 2. WeatherSatellite without images (only spectrogram) -> False
        p_meteor_fail = {
            "satellite": "METEOR-M2 3",
            "summary": {"status": "completed", "packets_count": 0, "summary_text": "信号微弱"},
            "files": {"spectrogram.png": "path/spec.png"}
        }
        self.assertFalse(is_demod_successful(p_meteor_fail))

        # 3. CubeSat with packets -> True
        p_cubesat_success = {
            "satellite": "FUNCUBE-1 (AO-73)",
            "summary": {"status": "completed", "packets_count": 3},
            "files": {"spectrogram.png": "path/spec.png"}
        }
        self.assertTrue(is_demod_successful(p_cubesat_success))

        # 4. CubeSat with 0 packets -> False
        p_cubesat_fail = {
            "satellite": "FUNCUBE-1 (AO-73)",
            "summary": {"status": "completed", "packets_count": 0},
            "files": {"spectrogram.png": "path/spec.png"}
        }
        self.assertFalse(is_demod_successful(p_cubesat_fail))

        # 5. Card html data-has-data reflects is_demod_successful
        card_html_success = render_card_html(p_meteor_success)
        self.assertIn('data-has-data="true"', card_html_success)

        card_html_fail = render_card_html(p_meteor_fail)
        self.assertIn('data-has-data="false"', card_html_fail)

    def test_html_template_has_demod_filter_button(self):
        self.assertIn('id="btnDemodOnly"', HTML_TEMPLATE)
        self.assertIn('id="count-demod-success"', HTML_TEMPLATE)


class TestPerformanceOptimizations(unittest.TestCase):
    def test_pass_cache_parallel_fetching(self):
        mock_s3 = MagicMock()
        cache = PassDataCache(s3_client=mock_s3, s3_bucket="test-bucket")

        # Mock list_objects_v2 with 3 passes
        paginator = MagicMock()
        mock_s3.get_paginator.return_value = paginator
        paginator.paginate.return_value = [{
            "Contents": [
                {"Key": "results/ISS (ZARYA)/ISS_01/summary.json", "LastModified": datetime.now(timezone.utc)},
                {"Key": "results/ISS (ZARYA)/ISS_01/packets.json", "LastModified": datetime.now(timezone.utc)},
                {"Key": "results/METEOR-M2 4/METEOR_02/summary.json", "LastModified": datetime.now(timezone.utc)},
            ]
        }]

        def mock_get_object(Bucket, Key):
            if "summary.json" in Key:
                return {"Body": io.BytesIO(b'{"status":"completed","packets_count":1}')}
            elif "packets.json" in Key:
                return {"Body": io.BytesIO(b'{"packets":[{"id":1}]}')}
            raise ValueError(f"Unknown key {Key}")

        mock_s3.get_object.side_effect = mock_get_object

        passes = cache.get_all_passes()
        self.assertEqual(len(passes), 2)
        iss_pass = next(p for p in passes if p["pass_id"] == "ISS_01")
        self.assertIsNotNone(iss_pass["summary"])
        self.assertEqual(iss_pass["summary"]["status"], "completed")
        self.assertIsNotNone(iss_pass["packets"])
        self.assertEqual(len(iss_pass["packets"]["packets"]), 1)

    def test_gzip_compression_helper(self):
        import gzip
        from app import compress_body_if_supported

        large_body = b"hello " * 500  # 3000 bytes > 1024
        compressed, is_gzip = compress_body_if_supported("gzip, deflate", large_body)
        self.assertTrue(is_gzip)
        self.assertLess(len(compressed), len(large_body))
        self.assertEqual(gzip.decompress(compressed), large_body)

        # Without gzip in accept-encoding
        uncompressed, is_gzip2 = compress_body_if_supported("identity", large_body)
        self.assertFalse(is_gzip2)
        self.assertEqual(uncompressed, large_body)

    def test_prewarm_cache_logic(self):
        from app import warm_cache_background
        # Should execute safely without uncaught exception
        try:
            warm_cache_background()
        except Exception as e:
            self.fail(f"warm_cache_background raised unexpected exception: {e}")

    def test_galactic_pointing_and_empty_s3_fallback(self):
        from orbit_calculator import compute_galactic_pointing, compute_galactic_24h_drift_curve
        from app import fetch_galactic_observations

        dt = datetime(2026, 10, 28, 12, 0, 0, tzinfo=timezone.utc)
        pt = compute_galactic_pointing(35.6895, 139.6917, 30.0, 35.0, dt)
        self.assertTrue(0.0 <= pt["gal_l_deg"] < 360.0)
        self.assertTrue(-90.0 <= pt["gal_b_deg"] <= 90.0)
        self.assertIn("region_label", pt)
        self.assertIn("lsr_correction_km_s", pt)

        curve = compute_galactic_24h_drift_curve(35.6895, 139.6917, 30.0, 35.0, dt, step_minutes=30)
        self.assertEqual(len(curve), 49)

        # S3 に galactic/ データが0件のときでも理論ポインティングと予測スペクトル・24hカーブが返ること
        mock_s3 = MagicMock()
        mock_s3.list_objects_v2.return_value = {"Contents": []}
        obs = fetch_galactic_observations(mock_s3, "test-bucket", now_dt=dt)
        self.assertEqual(obs["scan_count"], 0)
        self.assertIn("current_pointing", obs)
        self.assertIn("drift_curve_24h", obs)
        self.assertIn("latest_spectrum", obs)

    def test_galactic_monitor_ui_and_js_syntax(self):
        import subprocess
        import tempfile
        import re

        self.assertIn("openGalacticModal()", HTML_TEMPLATE)
        self.assertIn('id="galacticModal"', HTML_TEMPLATE)
        self.assertIn('id="galacticInsightCard"', HTML_TEMPLATE)
        self.assertIn('id="galacticSpectrumCanvas"', HTML_TEMPLATE)
        self.assertIn('id="galacticTopDownCanvas"', HTML_TEMPLATE)
        self.assertIn('id="galacticDarkMatterPanel"', HTML_TEMPLATE)
        self.assertIn('id="galacticDriftCanvas"', HTML_TEMPLATE)
        self.assertIn("/api/galactic-observations", HTML_TEMPLATE)
        self.assertIn("galacticRenderTopDownMap", HTML_TEMPLATE)
        self.assertIn("galacticUpdateInsights", HTML_TEMPLATE)
        self.assertIn('id="galacticScienceGuide"', HTML_TEMPLATE)
        self.assertIn("galacticToggleGuide", HTML_TEMPLATE)

        # node -c によるテンプレート内全 JavaScript 構文解析
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", HTML_TEMPLATE, flags=re.DOTALL)
        self.assertTrue(len(scripts) > 0)
        combined_js = "\n".join(scripts)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(combined_js)
            js_path = f.name
        res = subprocess.run(["node", "-c", js_path], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"JS syntax error: {res.stderr}")


    def test_galactic_modal_responsive_grid(self):
        # minmax(420px, 1fr) の直接インライン指定が排除され、.galactic-viz-grid クラス化されていること
        self.assertNotIn('style="display:grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr));', HTML_TEMPLATE)
        self.assertIn('class="galactic-viz-grid"', HTML_TEMPLATE)
        self.assertIn('.galactic-viz-grid {', HTML_TEMPLATE)
        # @media (max-width: 640px) 内で 1 カラムに折り返されること
        self.assertIn('.galactic-viz-grid {', HTML_TEMPLATE)
        self.assertIn('grid-template-columns: 1fr;', HTML_TEMPLATE)

    def test_dark_matter_kepler_velocity_consistency(self):
        # ペルセウス腕（R=10.3 kpc）でのケプラー速度が 196.3 km/s と計算・表示されていること
        self.assertIn('id="galacticDmKeplerV" style="color:var(--status-err); font-weight:bold;">196.3 km/s</div>', HTML_TEMPLATE)
        # JS側でも V_kepler = 196.3 が定義されていること
        self.assertIn('const V_kepler = 196.3;', HTML_TEMPLATE)
        # 解説文でペルセウス腕（10.3 kpc）の 196.3 km/s と、銀河外縁部（約 20 kpc）の 141.2 km/s / 2.43倍の比較が両立していること
        self.assertIn('196.3 km/s', HTML_TEMPLATE)
        self.assertIn('141.2 km/s', HTML_TEMPLATE)
        self.assertIn('2.43', HTML_TEMPLATE)

    def test_galactic_fetch_error_handling_ui(self):
        # galacticErrorBanner がテンプレートに存在し、再試行ボタンがあること
        self.assertIn('id="galacticErrorBanner"', HTML_TEMPLATE)
        self.assertIn('galacticFetchObservations()', HTML_TEMPLATE)
        # JSでエラー時に表示、成功時に非表示のハンドリングがあること
        self.assertIn('galacticErrorBanner', HTML_TEMPLATE)
        self.assertIn('errBanner.style.display', HTML_TEMPLATE)

    def test_files_accordion_collapsed_by_default(self):
        p = {
            "satellite": "METEOR-M2 4",
            "pass_id": "pass_99999",
            "files": {"file1.txt": "key1", "file2.json": "key2"},
            "summary": {"status": "completed"},
        }
        card_html = render_card_html(p)
        # 生成ファイル一覧アコーディオンが open 属性を持たず、初期状態で折りたたまれていること
        self.assertIn('<details class="data-accordion files-accordion">', card_html)
        self.assertNotIn('<details class="data-accordion files-accordion" open>', card_html)

    def test_font_size_and_drift_axis_indicator(self):
        # 1. 極小フォント (0.65rem, 0.68rem) が排除され、0.72rem / 0.75rem 以上に底上げされていること
        self.assertNotIn('font-size:0.65rem;', HTML_TEMPLATE)
        self.assertNotIn('font-size:0.68rem;', HTML_TEMPLATE)

        # 2. galacticDriftCanvas の Y 軸に銀河面中心とハローの方向インジケータが描画されていること
        self.assertIn('銀河面中心 ↑', HTML_TEMPLATE)
        self.assertIn('深宇宙ハロー ↓', HTML_TEMPLATE)

    def test_canvas_high_dpi_helper(self):
        # galacticSetupCanvasDpi が定義され、devicePixelRatio に応じた高DPIスケーリングが行われていること
        self.assertIn('function galacticSetupCanvasDpi(', HTML_TEMPLATE)
        self.assertIn('window.devicePixelRatio', HTML_TEMPLATE)
        self.assertIn('ctx.scale(dpr, dpr)', HTML_TEMPLATE)
        # 主要Canvas描画関数で galacticSetupCanvasDpi が使用されていること
        self.assertIn('galacticSetupCanvasDpi(canvas, 600, 600)', HTML_TEMPLATE)
        self.assertIn('galacticSetupCanvasDpi(canvas, 900, 420)', HTML_TEMPLATE)
        self.assertIn('galacticSetupCanvasDpi(canvas, 900, 260)', HTML_TEMPLATE)

    def test_js_variable_namespace_prefixed(self):
        # カレンダー関連のグローバル変数が orbit* プレフィックスで統一されていること
        self.assertNotIn('let currentCalYear =', HTML_TEMPLATE)
        self.assertNotIn('let currentCalMonth =', HTML_TEMPLATE)
        self.assertNotIn('let calendarMonthData =', HTML_TEMPLATE)
        self.assertNotIn('let selectedCalDate =', HTML_TEMPLATE)
        self.assertIn('let orbitCalYear =', HTML_TEMPLATE)
        self.assertIn('let orbitCalMonth =', HTML_TEMPLATE)
        self.assertIn('let orbitCalendarMonthData =', HTML_TEMPLATE)
        self.assertIn('let orbitSelectedCalDate =', HTML_TEMPLATE)


    def test_extract_telemetry_fields_cubesat(self):
        from app import extract_telemetry_fields

        pkt = {
            "timestamp": "2026-11-03T01:50:58+00:00",
            "telemetry": {
                "batteryvoltage": 7886,
                "batterytemp": 23,
                "photocurrent": 261,
                "systemcurrent": 224,
                "fwdpwr": 324.0,
                "eclipse": "False",
                "seqnumber": 1001931,
                "safemode": "False",
                "rebootcount": 1475,
            }
        }
        res = extract_telemetry_fields(pkt)
        self.assertEqual(res["battery_voltage"], "7.89 V")
        self.assertEqual(res["battery_temp"], "23.0 ℃")
        self.assertEqual(res["solar_current"], "261 mA")
        self.assertEqual(res["system_current"], "224 mA")
        self.assertEqual(res["tx_power"], "324 mW")
        self.assertIn("日照中", res["orbit_sunlight"])
        self.assertEqual(res["sequence_number"], "#1001931")
        self.assertEqual(res["safe_mode"], "NORMAL")
        self.assertEqual(res["reboot_count"], "1,475")

    def test_render_packet_preview_html_cubesat_hud(self):
        from app import render_packet_preview_html

        packets = [{
            "timestamp": "2026-11-03T01:50:58+00:00",
            "frame_type": "AO-73 Telemetry",
            "telemetry": {
                "batteryvoltage": 7886,
                "batterytemp": 23,
                "photocurrent": 261,
                "systemcurrent": 224,
                "fwdpwr": 324.0,
                "eclipse": "False",
                "seqnumber": 1001931,
                "safemode": "False",
            }
        }]
        html_out = render_packet_preview_html(packets, sat_type="CubeSat")
        self.assertIn("cubesat-telemetry-hud", html_out)
        self.assertIn("Batt Voltage", html_out)
        self.assertIn("7.89 V", html_out)
        self.assertIn("Solar Gen", html_out)
        self.assertIn("261 mA", html_out)
        self.assertIn("Orbit Illum", html_out)
        self.assertIn("#1001931", html_out)
        # 空の > SRC>DST: 表記が含まれないこと
        self.assertNotIn("&gt; SRC&gt;DST:", html_out)

    def test_render_packet_preview_html_aprs(self):
        from app import render_packet_preview_html

        packets = [{
            "from": "RS0ISS",
            "to": "CQ",
            "route": ["WIDE1-1"],
            "comment": "Hello from ISS",
        }]
        html_out = render_packet_preview_html(packets, sat_type="SpaceStation")
        self.assertIn("RS0ISS", html_out)
        self.assertIn("CQ", html_out)
        self.assertIn("Hello from ISS", html_out)
        self.assertIn("WIDE1-1", html_out)

    def test_render_card_html_packets_accordion_open_on_success(self):
        from app import render_card_html

        # 1. 復調成功（packetあり）のパス -> details open が付与されること
        p_success = {
            "satellite": "FUNCUBE-1 (AO-73)",
            "pass_id": "FUNCUBE-1 (AO-73)_20261025_191231",
            "summary": {"status": "completed", "packets_count": 12},
            "packets": [{"seqnumber": 1001931}],
            "files": {"summary.json": "key1", "packets.json": "key2"},
        }
        card_html_success = render_card_html(p_success)
        self.assertIn('<details class="data-accordion" open>', card_html_success)
        self.assertIn('テレメトリフレーム (1 件)', card_html_success)

        # 2. 未復調（0件）のパス -> details open が付与されないこと
        p_failure = {
            "satellite": "FUNCUBE-1 (AO-73)",
            "pass_id": "FUNCUBE-1 (AO-73)_20261025_000000",
            "summary": {"status": "completed", "packets_count": 0},
            "packets": [],
            "files": {"summary.json": "key1"},
        }
        card_html_failure = render_card_html(p_failure)
        self.assertNotIn('<details class="data-accordion" open>', card_html_failure)
        self.assertIn('BPSK テレメトリフレーム (0 件)', card_html_failure)

    def test_pass_data_cache_exponential_decay_stats(self):
        from datetime import datetime, timezone, timedelta
        from app import PassDataCache
        cache = PassDataCache(s3_client=None, s3_bucket="test")
        now_utc = datetime.now(timezone.utc)
        
        # 14日前のパス (重み 2^(-2) = 0.25)
        old_time = now_utc - timedelta(days=14)
        # 本日のパス (重み 1.0)
        recent_time = now_utc

        cache._passes = {
            "p_old_fail": {
                "satellite": "FUNCUBE-1 (AO-73)",
                "pass_id": "FUNCUBE-1 (AO-73)_" + old_time.strftime("%Y%m%d_%H%M%S"),
                "summary": {"packets_count": 0, "max_elevation": 45.0},
                "last_modified_dt": old_time,
                "files": {},
            },
            "p_new_succ": {
                "satellite": "FUNCUBE-1 (AO-73)",
                "pass_id": "FUNCUBE-1 (AO-73)_" + recent_time.strftime("%Y%m%d_%H%M%S"),
                "summary": {"packets_count": 10, "max_elevation": 45.0},
                "last_modified_dt": recent_time,
                "files": {},
            },
        }

        stats = cache.get_satellite_history_stats()
        sat_stats = stats.get("FUNCUBE-1 (AO-73)")
        self.assertIsNotNone(sat_stats)
        self.assertEqual(sat_stats["total_passes"], 2)
        self.assertEqual(sat_stats["successful_passes"], 1)

        # 指数時間減衰重み: weighted_total = 1.0 + 0.25 = 1.25, weighted_success = 1.0
        self.assertAlmostEqual(sat_stats["weighted_total"], 1.25, delta=0.05)
        self.assertAlmostEqual(sat_stats["weighted_success"], 1.0, delta=0.05)
        # 高仰角帯の直近14日内成功数
        b_high = sat_stats["elevation_bands"]["high"]
        self.assertEqual(b_high["recent_total"], 1)
        self.assertEqual(b_high["recent_success"], 1)

    def test_compute_sky_heatmap_excludes_south_wall_ghosts(self):
        from app import PassDataCache
        cache = PassDataCache(s3_client=None, s3_bucket="test")
        start_dt = datetime(2026, 10, 25, 12, 0, 0, tzinfo=timezone.utc)

        # 成功パスをモック登録
        cache._passes = {
            "succ_pass": {
                "satellite": "METEOR-M2 4",
                "pass_id": "METEOR-M2 4_20261025_120000",
                "summary": {"packets_count": 5, "duration_seconds": 200},
                "last_modified_dt": start_dt,
                "files": {"decoded.png": "results/METEOR-M2 4/pass/decoded.png"},
            }
        }

        heatmap = cache.compute_sky_heatmap()
        self.assertIn("horizon_polygon", heatmap)
        self.assertIn("cells", heatmap)

        # 南側鉄筋コンクリート壁方向 (Az 130°〜230°) に点群やポリゴンが存在しないこと
        south_cells = [c for c in heatmap["cells"] if 130 <= c["az"] <= 230]
        self.assertEqual(len(south_cells), 0)
        south_polys = [p for p in heatmap["horizon_polygon"] if 130 <= p["az"] <= 230]
        self.assertEqual(len(south_polys), 0)

    def test_filter_and_sort_passes_all_features(self):
        from app import filter_and_sort_passes
        now_dt = datetime(2026, 11, 13, 3, 0, 0, tzinfo=timezone.utc)
        passes = [
            {
                "satellite": "ISS (ZARYA)",
                "pass_id": "ISS (ZARYA)_20261113_010000",
                "last_modified_dt": datetime(2026, 11, 13, 1, 0, 0, tzinfo=timezone.utc),
                "max_elevation": 52.0,
                "summary": {"packets_count": 12, "duration_seconds": 360, "summary_text": "APRS Beacon"},
                "packets": [{"src": "JA1XYZ-1", "info": "Hello from ISS"}],
                "files": {"spectrogram.png": "k1"},
            },
            {
                "satellite": "METEOR-M2 4",
                "pass_id": "METEOR-M2 4_20261110_010000",
                "last_modified_dt": datetime(2026, 11, 10, 1, 0, 0, tzinfo=timezone.utc),
                "max_elevation": 35.0,
                "summary": {"packets_count": 0, "duration_seconds": 420, "summary_text": "LRPT image"},
                "packets": None,
                "files": {"spectrogram.png": "k2", "msu_mr_rgb.png": "k3"},
            },
            {
                "satellite": "FUNCUBE-1 (AO-73)",
                "pass_id": "FUNCUBE-1 (AO-73)_20261001_010000",
                "last_modified_dt": datetime(2026, 10, 1, 1, 0, 0, tzinfo=timezone.utc),
                "max_elevation": 15.0,
                "summary": {"packets_count": 2, "duration_seconds": 180},
                "packets": [{"msg": "telemetry"}],
                "files": {},
            },
            {
                "satellite": "NOAA-19",
                "pass_id": "NOAA-19_20261112_120000",
                "last_modified_dt": datetime(2026, 11, 12, 12, 0, 0, tzinfo=timezone.utc),
                "max_elevation": 25.0,
                "summary": {"packets_count": 0, "duration_seconds": 300},
                "packets": None,
                "files": {"spectrogram.png": "k4"},
            },
        ]

        # 全件 & counts 確認
        matched, counts = filter_and_sort_passes(passes, now_dt=now_dt)
        self.assertEqual(len(matched), 4)
        self.assertEqual(counts["all"], 4)
        self.assertEqual(counts["spacestation"], 1)
        self.assertEqual(counts["weathersatellite"], 1)
        self.assertEqual(counts["cubesat"], 1)
        self.assertEqual(counts["genericsatellite"], 1)
        self.assertEqual(counts["demod_success"], 3)
        self.assertEqual(counts["has_image"], 1)
        self.assertEqual(len(counts["satellites"]), 4)
        # デフォルトは新しい順
        self.assertEqual(matched[0]["satellite"], "ISS (ZARYA)")

        # キーワード検索（パケット内のコールサイン）
        matched_q, _ = filter_and_sort_passes(passes, q="JA1XYZ", now_dt=now_dt)
        self.assertEqual(len(matched_q), 1)
        self.assertEqual(matched_q[0]["satellite"], "ISS (ZARYA)")

        # 画像ありのみ
        matched_img, _ = filter_and_sort_passes(passes, has_image=True, now_dt=now_dt)
        self.assertEqual([p["satellite"] for p in matched_img], ["METEOR-M2 4"])

        # 仰角 30° 以上 & 仰角降順ソート
        matched_el, _ = filter_and_sort_passes(passes, min_el=30.0, sort_by="max_el_desc", now_dt=now_dt)
        self.assertEqual([p["satellite"] for p in matched_el], ["ISS (ZARYA)", "METEOR-M2 4"])

        # 期間フィルタ (24h, 7d)
        matched_24h, _ = filter_and_sort_passes(passes, period="24h", now_dt=now_dt)
        self.assertEqual([p["satellite"] for p in matched_24h], ["ISS (ZARYA)", "NOAA-19"])
        matched_7d, _ = filter_and_sort_passes(passes, period="7d", now_dt=now_dt)
        self.assertEqual(len(matched_7d), 3)

        # パケット数降順ソート
        matched_pkt, _ = filter_and_sort_passes(passes, sort_by="packets_desc", now_dt=now_dt)
        self.assertEqual(matched_pkt[0]["satellite"], "ISS (ZARYA)")
        self.assertEqual(matched_pkt[1]["satellite"], "FUNCUBE-1 (AO-73)")

    def test_compute_observation_stats(self):
        from app import compute_observation_stats
        now_dt = datetime(2026, 11, 13, 3, 0, 0, tzinfo=timezone.utc)
        passes = [
            {
                "satellite": "ISS (ZARYA)",
                "pass_id": "ISS (ZARYA)_20261113_010000",
                "last_modified_dt": datetime(2026, 11, 13, 1, 0, 0, tzinfo=timezone.utc),
                "max_elevation": 50.0,
                "summary": {"packets_count": 10, "duration_seconds": 1800},
                "files": {},
            },
            {
                "satellite": "METEOR-M2 4",
                "pass_id": "METEOR-M2 4_20261112_010000",
                "last_modified_dt": datetime(2026, 11, 12, 1, 0, 0, tzinfo=timezone.utc),
                "max_elevation": 15.0,
                "summary": {"packets_count": 0, "duration_seconds": 1800},
                "files": {"spectrogram.png": "s1", "img1.png": "i1", "img2.png": "i2"},
            },
        ]

        stats = compute_observation_stats(passes, now_dt=now_dt)
        self.assertEqual(stats["total_passes"], 2)
        self.assertEqual(stats["demod_success_passes"], 2)
        self.assertEqual(stats["success_rate_pct"], 100.0)
        self.assertEqual(stats["total_packets"], 10)
        self.assertEqual(stats["total_images"], 2)
        self.assertEqual(stats["total_duration_hours"], 1.0)
        self.assertEqual(stats["by_elevation_band"]["high"]["total"], 1)
        self.assertEqual(stats["by_elevation_band"]["low"]["total"], 1)
        self.assertEqual(len(stats["by_satellite"]), 2)
        self.assertEqual(len(stats["daily_trend"]), 7)

    def test_html_template_has_enhanced_filter_and_stats_minibar(self):
        for elem_id in (
            "statsMinibar",
            "statsToggleBtn",
            "statsDetailsPanel",
            "btnHasImage",
            "btnHighEl",
            "filterSearchInput",
            "filterSatellite",
            "filterPeriod",
            "filterSort",
            "filterResetBtn",
        ):
            self.assertIn(f'id="{elem_id}"', HTML_TEMPLATE)
        self.assertIn("/api/stats", HTML_TEMPLATE)

    def test_get_next_best_passes_cached_and_stats_integration(self):
        from app import get_next_best_passes_cached, compute_observation_stats
        now_dt = datetime(2026, 10, 15, 0, 0, 0, tzinfo=timezone.utc)
        best_map = get_next_best_passes_cached(now_dt=now_dt, horizon_days=7, cache=None)
        self.assertIsInstance(best_map, dict)
        self.assertGreater(len(best_map), 0)
        sample_sat, sample_best = next(iter(best_map.items()))
        for key in ("aos_time_jst", "aos_date_jst", "tca_time_jst", "max_elevation", "success_probability_pct", "quality_score"):
            self.assertIn(key, sample_best)
        self.assertRegex(sample_best["aos_date_jst"], r"^\d{4}-\d{2}-\d{2}$")

        passes = [
            {
                "satellite": sample_sat,
                "pass_id": f"{sample_sat}_20261014_120000",
                "last_modified_dt": datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc),
                "max_elevation": 42.0,
                "summary": {"packets_count": 5, "duration_seconds": 600},
                "files": {},
            }
        ]
        stats = compute_observation_stats(passes, now_dt=now_dt, next_best_passes=best_map)
        self.assertEqual(stats["by_satellite"][0]["next_best_pass"], sample_best)

    def test_build_timeline_buckets_and_card_date_attrs(self):
        from app import build_timeline_buckets, render_card_html
        passes = [
            {
                "satellite": "ISS (ZARYA)",
                "pass_id": "ISS (ZARYA)_20261113_020000",  # JST 11:00
                "last_modified_dt": datetime(2026, 11, 13, 2, 0, 0, tzinfo=timezone.utc),
                "summary": {"packets_count": 3},
                "files": {},
            },
            {
                "satellite": "METEOR-M2 4",
                "pass_id": "METEOR-M2 4_20261113_010000",  # JST 10:00
                "last_modified_dt": datetime(2026, 11, 13, 1, 0, 0, tzinfo=timezone.utc),
                "summary": {"packets_count": 1},
                "files": {},
            },
            {
                "satellite": "FUNCUBE-1 (AO-73)",
                "pass_id": "FUNCUBE-1 (AO-73)_20261028_100000",  # JST 19:00
                "last_modified_dt": datetime(2026, 10, 28, 10, 0, 0, tzinfo=timezone.utc),
                "summary": {"packets_count": 2},
                "files": {},
            },
        ]
        buckets = build_timeline_buckets(passes, sort_by="newest")
        self.assertEqual(len(buckets), 2)
        self.assertEqual(buckets[0]["date"], "2026-11-13")
        self.assertEqual(buckets[0]["label"], "2026年11月13日")
        self.assertEqual(buckets[0]["offset"], 0)
        self.assertEqual(buckets[0]["count"], 2)
        self.assertEqual(buckets[1]["date"], "2026-10-28")
        self.assertEqual(buckets[1]["offset"], 2)
        self.assertEqual(buckets[1]["count"], 1)

        self.assertEqual(build_timeline_buckets(passes, sort_by="max_el_desc"), [])

        card_html = render_card_html(passes[0])
        self.assertIn('data-pass-date="2026-11-13"', card_html)
        self.assertIn('data-pass-date-label="2026年11月13日"', card_html)

    def test_html_template_has_timeline_scrubber_and_next_best_pass(self):
        for elem_id in (
            "timelineJumpBanner",
            "timelineJumpLabel",
            "timelineScrubber",
            "timelineTrack",
            "timelineTicks",
            "timelineThumb",
            "timelineFloatingPill",
        ):
            self.assertIn(f'id="{elem_id}"', HTML_TEMPLATE)
        self.assertIn("openOrbitCalendarOnDate", HTML_TEMPLATE)
        self.assertIn("次のベスト狙い目", HTML_TEMPLATE)

    def test_mobile_xiaomi_15_ultra_responsive_polish(self):
        # ピンチズームを阻害する user-scalable=no / maximum-scale=1.0 が除去されていること
        self.assertNotIn("user-scalable=no", HTML_TEMPLATE)
        self.assertNotIn("maximum-scale=1.0", HTML_TEMPLATE)
        self.assertIn("viewport-fit=cover", HTML_TEMPLATE)

        # 横はみ出し・ツールチップ切り欠き・タッチターゲット・スワイプ領域の保護
        self.assertIn("overflow-x: clip;", HTML_TEMPLATE)
        self.assertIn("minmax(min(100%, 420px), 1fr)", HTML_TEMPLATE)
        self.assertIn("minmax(min(100%, 280px), 1fr)", HTML_TEMPLATE)
        self.assertIn("@media (hover: hover) and (pointer: fine)", HTML_TEMPLATE)
        self.assertIn("geek-tooltip-close", HTML_TEMPLATE)
        self.assertIn("closeAllGeekTooltips", HTML_TEMPLATE)
        self.assertIn("touch-action: none;", HTML_TEMPLATE)
        self.assertIn("touch-action:pan-y;", HTML_TEMPLATE)
        self.assertIn('ontouchstart="galacticHandleSpectrumTouch(event)"', HTML_TEMPLATE)
        self.assertIn("orbit-map-stage", HTML_TEMPLATE)
        self.assertIn("orbit-map-canvas-frame", HTML_TEMPLATE)
        self.assertIn("max-height: 92dvh;", HTML_TEMPLATE)
        self.assertIn("min-width: 44px;", HTML_TEMPLATE)
        self.assertIn(".replay-telemetry-grid .telemetry-item", HTML_TEMPLATE)
        self.assertIn(".workspace-nav::-webkit-scrollbar", HTML_TEMPLATE)
        self.assertIn(".stats-sat-table", HTML_TEMPLATE)

    def test_unslop_design_compliance(self):
        # 1. 旧スレートブルー / 紫 / シアン / 汎用グラデーション / transition: all の排除
        for forbidden in (
            "#0f172a",
            "rgba(15, 23, 42",
            "rgba(15,23,42",
            "#080d1a",
            "#081024",
            "#020617",
            "#38bdf8",
            "#06b6d4",
            "#a855f7",
            "linear-gradient(",
            "transition: all",
        ):
            self.assertNotIn(forbidden, HTML_TEMPLATE)

        # 2. UI テンプレート内に装飾絵文字が含まれないこと
        for line_no, line in enumerate(HTML_TEMPLATE.splitlines(), 1):
            has_emoji = any(ord(c) > 0x1F000 or (0x2600 <= ord(c) <= 0x27BF) for c in line)
            self.assertFalse(has_emoji, f"Emoji found in HTML_TEMPLATE line {line_no}: {line.strip()}")

        # 3. レイアウト重なり防止・統一クラスの存在
        for cls_name in (
            "replay-telemetry-header",
            "window-status-badge",
            "archive-actions-grid",
            "galactic-panel-card",
            "galactic-insight-card",
        ):
            self.assertIn(cls_name, HTML_TEMPLATE)

        # 4. 古い summary.json が display_icon に絵文字を持っていてもカード描画に出力しないこと
        p_legacy = {
            "satellite": "METEOR-M2 3",
            "pass_id": "METEOR-M2 3_20261103_004421",
            "files": {},
            "summary": {
                "status": "completed",
                "display_icon": "🛰️",
                "packets_count": 1,
            },
            "packets": None,
        }
        card_html = render_card_html(p_legacy)
        self.assertIn('<div class="sat-name"><span class="sat-code-tag">[METEOR]</span>METEOR-M2 3</div>', card_html)

    def test_mobile_stats_and_overflow_guards(self):
        # 統計詳細パネル・各ワークスペースパネルがモバイル幅で横はみ出ししないための CSS ガード検証
        self.assertIn("grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr) minmax(0, 1fr);", HTML_TEMPLATE)
        self.assertIn(".stats-sat-table tr.stats-sat-row", HTML_TEMPLATE)
        self.assertIn("#restoreFileInput", HTML_TEMPLATE)
        self.assertIn(".replay-layout > *", HTML_TEMPLATE)
        self.assertIn("overflow-wrap:anywhere;", HTML_TEMPLATE)

    def test_inpainted_helpers_and_decoded_count_isolation(self):
        from app import count_decoded_images, has_decoded_images, has_inpainted_images, is_inpainted_file

        self.assertTrue(is_inpainted_file("ml_inpainted/avhrr_221_inpainted.png"))
        self.assertFalse(is_inpainted_file("msu_mr_rgb_AVHRR_221_False_Color.png"))

        p_only_ai = {
            "satellite": "METEOR-M2 3",
            "pass_id": "METEOR-M2 3_20261122_000222",
            "files": {
                "spectrogram.png": "results/METEOR-M2 3/p/spectrogram.png",
                "ml_inpainted/avhrr_221_inpainted.png": "results/METEOR-M2 3/p/ml_inpainted/avhrr_221_inpainted.png",
                "ml_inpainted/metadata.json": "results/METEOR-M2 3/p/ml_inpainted/metadata.json",
            },
            "summary": {"packets_count": 0},
        }
        self.assertTrue(has_inpainted_images(p_only_ai))
        self.assertFalse(has_decoded_images(p_only_ai))
        self.assertEqual(count_decoded_images(p_only_ai), 0)

    def test_pass_cache_fetches_inpaint_meta_and_preserves_mtime(self):
        mock_s3 = MagicMock()
        cache = PassDataCache(s3_client=mock_s3, s3_bucket="test-bucket")

        orig_dt = datetime(2026, 10, 26, 1, 0, 0, tzinfo=timezone.utc)
        later_dt = datetime(2026, 11, 22, 3, 30, 0, tzinfo=timezone.utc)

        paginator = MagicMock()
        mock_s3.get_paginator.return_value = paginator
        paginator.paginate.return_value = [{
            "Contents": [
                {"Key": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/summary.json", "LastModified": orig_dt},
                {"Key": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/ml_inpainted/avhrr_221_inpainted.png", "LastModified": later_dt},
                {"Key": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/ml_inpainted/metadata.json", "LastModified": later_dt},
            ]
        }]

        def mock_get_object(Bucket, Key):
            if Key.endswith("summary.json"):
                return {"Body": io.BytesIO(b'{"status":"completed","packets_count":0}')}
            if Key.endswith("ml_inpainted/metadata.json"):
                return {"Body": io.BytesIO(b'{"schema_version":1,"model":{"mode":"temporal_prev_11ch"},"quality":{"tier":"Tier B"}}')}
            raise ValueError(f"Unexpected key: {Key}")

        mock_s3.get_object.side_effect = mock_get_object
        passes = cache.get_all_passes()
        self.assertEqual(len(passes), 1)
        p = passes[0]
        self.assertIsNotNone(p["inpaint_meta"])
        self.assertEqual(p["inpaint_meta"]["model"]["mode"], "temporal_prev_11ch")
        # 補完成果物の時刻によって元観測時刻が上書きされないこと
        self.assertEqual(p["last_modified_dt"], orig_dt)

    def test_filter_and_sort_passes_inpainted_only(self):
        from app import filter_and_sort_passes

        now_dt = datetime(2026, 11, 22, 4, 0, 0, tzinfo=timezone.utc)
        passes = [
            {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261122_000222",
                "last_modified_dt": datetime(2026, 11, 22, 0, 2, 22, tzinfo=timezone.utc),
                "summary": {"packets_count": 0},
                "files": {
                    "MSU-MR-1.png": "k1",
                    "ml_inpainted/avhrr_221_inpainted.png": "k2",
                },
            },
            {
                "satellite": "METEOR-M2 3",
                "pass_id": "METEOR-M2 3_20261121_002540",
                "last_modified_dt": datetime(2026, 11, 21, 0, 25, 40, tzinfo=timezone.utc),
                "summary": {"packets_count": 0},
                "files": {"MSU-MR-2.png": "k3"},
            },
        ]
        matched, counts = filter_and_sort_passes(passes, inpainted_only=True, now_dt=now_dt)
        self.assertEqual(counts["inpainted"], 1)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["pass_id"], "METEOR-M2 3_20261122_000222")

    def test_render_card_html_with_inpainted_panel(self):
        p = {
            "satellite": "METEOR-M2 3",
            "pass_id": "METEOR-M2 3_20261026_003009",
            "last_modified": "2026-10-26 00:45:00 UTC",
            "files": {
                "spectrogram.png": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/spectrogram.png",
                "msu_mr_rgb_AVHRR_221_False_Color.png": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/msu_mr_rgb_AVHRR_221_False_Color.png",
                "ml_inpainted/avhrr_221_inpainted.png": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/ml_inpainted/avhrr_221_inpainted.png",
                "ml_inpainted/msu_mr_124_inpainted.png": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/ml_inpainted/msu_mr_124_inpainted.png",
                "ml_inpainted/raw_avhrr_221_aligned.png": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/ml_inpainted/raw_avhrr_221_aligned.png",
                "ml_inpainted/inpaint_mask_overlay.png": "results/METEOR-M2 3/METEOR-M2 3_20261026_003009/ml_inpainted/inpaint_mask_overlay.png",
            },
            "inpaint_meta": {
                "schema_version": 1,
                "generated_at_utc": "2026-11-22T03:30:00Z",
                "model": {"mode": "temporal_prev_11ch", "config_hash": "a84ae13587fa7d7a"},
                "input_stats": {"any_valid_pct": 51.3, "missing_pct": 48.7, "max_gap_px": 96},
                "registration": {"mode": "clear_orbital_tps", "clear_agree_pct": 92.0},
                "quality": {"tier": "Tier B", "note": "テスト補完ノート"},
            },
            "summary": {"status": "completed", "packets_count": 0},
            "packets": None,
        }
        card_html = render_card_html(p)
        self.assertIn("AI補完済み", card_html)
        self.assertIn("inpaint-panel", card_html)
        self.assertIn("PREV-GUIDED 11CH", card_html)
        self.assertIn("inpaintSwitchTab", card_html)
        self.assertIn("inpaintUpdateSlider", card_html)
        self.assertIn("51.3%", card_html)
        self.assertIn("48.7%", card_html)
        self.assertIn("96 px", card_html)
        self.assertIn("clear_orbital_tps (92.0%)", card_html)
        # AI 補完画像が Raw 復調画像ブロックに重複出力されないこと
        self.assertNotIn("[IMG] 復調気象画像: ml_inpainted/avhrr_221_inpainted.png", card_html)
        self.assertIn("[IMG] 復調気象画像: msu_mr_rgb_AVHRR_221_False_Color.png", card_html)

    def test_html_template_has_inpainted_filter_and_prefixed_js(self):
        for token in (
            'id="btnInpaintedOnly"',
            'id="count-inpainted"',
            "inpaintFilterOnly",
            "inpaintToggleFilter",
            "inpaintSwitchTab",
            "inpaintUpdateSlider",
            "inpaintZoomCurrent",
        ):
            self.assertIn(token, HTML_TEMPLATE)

    def test_analytics_tab_and_fetch_report(self):
        for token in (
            'id="wsTabAnalytics"',
            'id="wsAnalytics"',
            "05 / 分析・診断",
            "analyticsLoadReport",
            "analyticsQorCanvas",
            "analyticsCauseCanvas",
            "analyticsGalacticCanvas",
            "analyticsRevisionCanvas",
            "analyticsLineageSvg",
            "analyticsLineageDetail",
            "analyticsRenderLineage",
        ):
            self.assertIn(token, HTML_TEMPLATE)

        mock_s3 = MagicMock()
        sample_payload = {"available": True, "window_days": 7, "tuning_signals": []}
        mock_s3.get_object.return_value = {
            "Body": io.BytesIO(json.dumps(sample_payload).encode("utf-8"))
        }
        res_ok = fetch_analytics_report(mock_s3, "test-bucket")
        self.assertTrue(res_ok["available"])
        self.assertEqual(res_ok["window_days"], 7)

        mock_s3.get_object.side_effect = RuntimeError("NoSuchKey")
        res_err = fetch_analytics_report(mock_s3, "test-bucket")
        self.assertFalse(res_err["available"])
        self.assertIn("NoSuchKey", res_err["error"])

    def test_ontology_tab_and_fetch_report(self):
        for token in (
            'id="wsTabOntology"',
            'id="wsOntology"',
            "07 / オントロジー",
            "ontLoadReport",
            "ontGraphSvg",
            "ontNodeInspector",
            "ontVvContainer",
            "ontSosaContainer",
            "/api/analytics/ontology",
        ):
            self.assertIn(token, HTML_TEMPLATE)

        mock_s3 = MagicMock()
        sample_payload = {
            "schema_version": 1,
            "oml_reasoning": {"status": "CONSISTENT", "satisfiable_count": 22},
            "vv_summary": {"total": 4, "pass": 3, "fail": 1, "no_data": 0},
        }
        mock_s3.get_object.return_value = {
            "Body": io.BytesIO(json.dumps(sample_payload).encode("utf-8"))
        }
        res_ok = fetch_ontology_report(mock_s3, "test-bucket")
        self.assertTrue(res_ok["available"])
        self.assertEqual(res_ok["oml_reasoning"]["status"], "CONSISTENT")
        mock_s3.get_object.assert_called_with(Bucket="test-bucket", Key="analytics/ontology_report.json")

        mock_s3.get_object.side_effect = RuntimeError("NoSuchKey")
        res_err = fetch_ontology_report(mock_s3, "test-bucket")
        self.assertFalse(res_err["available"])
        self.assertIn("NoSuchKey", res_err["error"])

    def test_meteor_tab_and_fetch_observations(self):
        for token in (
            'id="wsTabMeteor"',
            'id="wsMeteor"',
            "06 / 流星 HRO",
            "meteorFetchObservations",
            "meteorFluxCanvas",
            "meteorRollingCanvas",
            "meteorDetailWfCanvas",
            "meteorDetailEnvCanvas",
            "meteorMapCanvas",
            "meteorSkyCanvas",
            "meteorComputeGeminidsRadiant",
            "meteorTriggerStageAnimation",
            "meteorReplayActiveEvent",
            "meteorToggleReplaySpeed",
            "meteorToggleReplayLoop",
            "meteorStepEvent",
            "meteorToggleAutoSound",
            "meteorGlobalInsight",
            "meteorEventInsight",
            "meteorSequenceSection",
            "meteorBackgroundCards",
            "meteorSequenceSvg",
            "meteorGeometrySvg",
            "meteorEchoTypesSvg",
            "meteorPhysicsSvg",
            "meteorTriviaSection",
            "meteorUpdateGlobalInsight",
            "meteorUpdateEventInsight",
            "meteorEventAudio",
            "meteorAudioGuide",
            "meteorGifExportBtn",
            "meteorGenerateDigestGif",
            "meteorSelectTopForGif",
            "meteorSelectAllForGif",
            "meteorClearGifSelection",
            "meteorToggleGifSelect",
            "meteorDateSelect",
            "meteorStartHourSelect",
            "meteorEndHourSelect",
            "meteorRecommendedBar",
            "meteorApplyRecommendedSet",
            "meteorGifQualitySelect",
            "meteorResolveGifProfile",
            "meteorCancelDigestGif",
            "METEOR_GIF_MAX_EVENTS",
            "/api/meteor-observations",
            "/api/meteor-event",
            "/api/meteor-audio",
        ):
            self.assertIn(token, HTML_TEMPLATE)

        mock_s3 = MagicMock()
        ev_key = "meteor/2026-12-14/events/meteor_otsu_20261214_140000_000.json"
        sum_key = "meteor/2026-12-14/summaries/summary_20261214_140500.json"
        mock_s3.list_objects_v2.return_value = {
            "IsTruncated": False,
            "Contents": [
                {"Key": ev_key, "LastModified": datetime(2026, 12, 14, 14, 0, 1, tzinfo=timezone.utc)},
                {"Key": sum_key, "LastModified": datetime(2026, 12, 14, 14, 5, 0, tzinfo=timezone.utc)},
            ],
        }
        ev_payload = {
            "event_id": "meteor_otsu_20261214_140000_000",
            "detected_at_utc": "2026-12-14T14:00:00Z",
            "station_id": "otsu",
            "station_name": "大津 (滋賀)",
            "callsign": "JE3AKE",
            "nominal_freq_hz": 53372000.0,
            "echo_class": "LONG_OVERDENSE",
            "duration_sec": 2.4,
            "max_snr_db": 22.5,
            "max_excess_snr_db": 13.1,
            "peak_offset_hz": -15.6,
            "doppler_span_hz": 31.2,
            "doppler_drift_hz_per_sec": -12.0,
            "audio_s3_key": "meteor/2026-12-14/audio/meteor_otsu_20261214_140000_000.wav",
            "waterfall": {"t_rel_sec": [0.0], "freq_offset_hz": [0.0], "snr_grid_db": [[18.0]]},
            "envelope": {"t_rel_sec": [0.0], "snr_db": [18.0], "excess_snr_db": [9.0], "peak_offset_hz": [0.0]},
        }
        sum_payload = {
            "summary_id": "summary_20261214_140500",
            "window_start_utc": "2026-12-14T13:55:00Z",
            "window_end_utc": "2026-12-14T14:05:00Z",
            "stations": [{"station_id": "otsu", "callsign": "JE3AKE", "total_events": 1}],
        }

        def fake_get_object(Bucket, Key):
            if Key == ev_key:
                return {"Body": io.BytesIO(json.dumps(ev_payload).encode("utf-8"))}
            if Key == sum_key:
                return {"Body": io.BytesIO(json.dumps(sum_payload).encode("utf-8"))}
            raise RuntimeError("NoSuchKey")

        mock_s3.get_object.side_effect = fake_get_object

        obs = fetch_meteor_observations(mock_s3, "test-bucket")
        self.assertEqual(obs["counts"]["total"], 1)
        self.assertEqual(obs["counts"]["long_overdense"], 1)
        self.assertEqual(len(obs["hourly_flux"]), 1)
        self.assertEqual(obs["hourly_flux"][0]["hour_jst"], "2026-12-14 23:00")
        self.assertIsNotNone(obs["latest_summary"])
        self.assertIsNotNone(obs["latest_event"])
        self.assertNotIn("waterfall", obs["events"][0])

        detail = fetch_meteor_event_detail(mock_s3, "test-bucket", ev_key)
        self.assertIsNotNone(detail)
        self.assertIn("waterfall", detail)
        self.assertIsNone(fetch_meteor_event_detail(mock_s3, "test-bucket", "../etc/passwd"))

    def test_meteor_date_hour_filter_and_recommended_sets(self):
        mock_s3 = MagicMock()
        # 2026-12-14 14:xx UTC = 2026-12-14 23:xx JST (3件)
        # 2026-12-14 17:xx UTC = 2026-12-15 02:xx JST (2件)
        # 2026-12-18 03:xx UTC = 2026-12-18 12:xx JST (1件)
        keys = [
            ("meteor/2026-12-14/events/meteor_otsu_20261214_140500_000.json", "2026-12-14T14:05:00Z", datetime(2026, 12, 14, 14, 5, 1, tzinfo=timezone.utc)),
            ("meteor/2026-12-14/events/meteor_otsu_20261214_141500_000.json", "2026-12-14T14:15:00Z", datetime(2026, 12, 14, 14, 15, 1, tzinfo=timezone.utc)),
            ("meteor/2026-12-14/events/meteor_otsu_20261214_142500_000.json", "2026-12-14T14:25:00Z", datetime(2026, 12, 14, 14, 25, 1, tzinfo=timezone.utc)),
            ("meteor/2026-12-14/events/meteor_otsu_20261214_170500_000.json", "2026-12-14T17:05:00Z", datetime(2026, 12, 14, 17, 5, 1, tzinfo=timezone.utc)),
            ("meteor/2026-12-14/events/meteor_otsu_20261214_172000_000.json", "2026-12-14T17:20:00Z", datetime(2026, 12, 14, 17, 20, 1, tzinfo=timezone.utc)),
            ("meteor/2026-12-18/events/meteor_otsu_20261218_031000_000.json", "2026-12-18T03:10:00Z", datetime(2026, 12, 18, 3, 10, 1, tzinfo=timezone.utc)),
        ]
        mock_s3.list_objects_v2.return_value = {
            "IsTruncated": False,
            "Contents": [{"Key": k, "LastModified": lm} for k, _, lm in keys],
        }
        payloads = {
            k: {
                "event_id": k.split("/")[-1].replace(".json", ""),
                "detected_at_utc": iso,
                "station_id": "otsu",
                "station_name": "大津 (滋賀)",
                "callsign": "JE3AKE",
                "nominal_freq_hz": 53372000.0,
                "echo_class": "LONG_OVERDENSE",
                "duration_sec": 1.2,
                "max_snr_db": 18.0,
                "max_excess_snr_db": 9.0,
                "peak_offset_hz": -10.0,
                "doppler_span_hz": 20.0,
                "doppler_drift_hz_per_sec": -5.0,
            }
            for k, iso, _ in keys
        }
        mock_s3.get_object.side_effect = lambda Bucket, Key: {
            "Body": io.BytesIO(json.dumps(payloads[Key]).encode("utf-8"))
        }

        obs_all = fetch_meteor_observations(mock_s3, "test-bucket")
        self.assertEqual(
            obs_all["available_dates"],
            [
                {"date_jst": "2026-12-18", "count": 1},
                {"date_jst": "2026-12-15", "count": 2},
                {"date_jst": "2026-12-14", "count": 3},
            ],
        )
        self.assertGreaterEqual(len(obs_all["recommended_sets"]), 3)
        top_rec = obs_all["recommended_sets"][0]
        self.assertEqual(top_rec["date_jst"], "2026-12-14")
        self.assertEqual(top_rec["start_hour"], 23)
        self.assertEqual(top_rec["end_hour"], 24)
        self.assertEqual(top_rec["event_count"], 3)
        self.assertEqual(top_rec["tag"], "最多ピーク")

        obs_filtered = fetch_meteor_observations(
            mock_s3,
            "test-bucket",
            date_jst="2026-12-15",
            start_hour=2,
            end_hour=3,
        )
        self.assertEqual(obs_filtered["counts"]["total"], 2)
        self.assertEqual(obs_filtered["applied_filter"]["matched_total"], 2)
        self.assertFalse(obs_filtered["applied_filter"]["truncated"])

    def test_mobile_oppo_find_x9_responsive_guards(self):
        # OPPO Find X9 (360-418px CSS viewport) で 01-06 全ワークスペースが横はみ出し・右端切れしないための CSS ガード
        for token in (
            "#wsConsole {\n      padding-right: 16px;\n    }",
            ".analytics-grid-2 {\n        grid-template-columns: minmax(0, 1fr);\n      }",
            ".analytics-signal-row > div",
            "aspect-ratio: 520 / 240;",
            ".meteor-workbench-grid { grid-template-columns: minmax(0, 1fr); }",
            ".meteor-stage-grid, .meteor-grid-2, .meteor-detail-charts-grid, .meteor-event-insight, .meteor-trivia-grid, .meteor-station-guide, .meteor-bg-grid { grid-template-columns: minmax(0, 1fr); }",
            ".meteor-workbench-grid > *,",
            ".meteor-audio-seek { flex: 1 1 100%; order: 10; height: 8px; margin-top: 2px; }",
            ".inpaint-slider-bar > span",
        ):
            self.assertIn(token, HTML_TEMPLATE)

        # 長い復調気象画像ファイル名がカード枠内で折り返されること
        p_long_img = {
            "satellite": "METEOR-M2 3",
            "pass_id": "METEOR-M2 3_20261209_001122",
            "files": {
                "msu_mr_rgb_3.9_um_Cloud_Tops_(Transparent)_corrected_map.png": "results/METEOR-M2 3/p/msu_mr_rgb_3.9_um_Cloud_Tops_(Transparent)_corrected_map.png",
            },
            "summary": {"status": "completed", "packets_count": 1},
            "packets": None,
        }
        card_html = render_card_html(p_long_img)
        self.assertIn("overflow-wrap: anywhere; word-break: break-word;", card_html)


if __name__ == "__main__":
    unittest.main()


