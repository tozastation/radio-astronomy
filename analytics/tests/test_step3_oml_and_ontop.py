from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ANALYTICS_DIR = Path(__file__).resolve().parents[1]
ONTOLOGY_DIR = ANALYTICS_DIR / "ontology"
DBT_DIR = ANALYTICS_DIR / "dbt_observatory"
OML_DIR = ANALYTICS_DIR / "oml"
ONTOP_DIR = ANALYTICS_DIR / "ontop"
SCRIPTS_DIR = ANALYTICS_DIR / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import generate_ontology_report as ont_mod  # noqa: E402
import generate_review_context as rev_mod  # noqa: E402
import sync_s3_to_duckdb as sync_mod  # noqa: E402


class FakeS3Client:
    def __init__(self, objects: list[dict], payloads: dict[str, dict]) -> None:
        self.objects = objects
        self.payloads = payloads

    def list_objects(self, prefix: str) -> list[dict]:
        return [o for o in self.objects if o["key"].startswith(prefix)]

    def get_json(self, key: str) -> dict:
        return self.payloads[key]


def _make_pass(
    objects: list[dict],
    payloads: dict[str, dict],
    sat_dir: str,
    sat_name: str,
    pass_id: str,
    dt: datetime,
    *,
    packets: int = 0,
    snr_db: float | None = None,
    tca_drift: float | None = None,
    has_img: bool = False,
    signal_type: str = "LRPT (QPSK 72kbps)",
    inpaint_meta: dict | None = None,
) -> None:
    prefix = f"results/{sat_dir}/{pass_id}"
    sum_key = f"{prefix}/summary.json"
    objects.append({"key": sum_key, "last_modified": dt, "size": 100})
    payloads[sum_key] = {
        "satellite": sat_name,
        "pass_id": pass_id,
        "signal_type": signal_type,
        "packets_count": packets,
        "snr_db": snr_db,
        "actual_tca_drift_seconds": tca_drift,
        "status": "completed",
    }
    if has_img:
        objects.append({"key": f"{prefix}/MSU-MR-1.png", "last_modified": dt, "size": 100})
    if inpaint_meta is not None:
        mkey = f"{prefix}/ml_inpainted/metadata.json"
        objects.append({"key": mkey, "last_modified": dt, "size": 100})
        payloads[mkey] = inpaint_meta


def test_oml_graph_and_reasoning_report() -> None:
    graph = ont_mod.parse_oml_graph(OML_DIR)
    node_types = {n["oml_type"] for n in graph["nodes"]}
    assert "GroundStation" in node_types
    assert "WeatherSatellite" in node_types
    assert "CubeSat" in node_types
    assert "SpaceStation" in node_types
    assert "MLInpaintModel" in node_types
    assert "Requirement" in node_types
    assert "VerificationCase" in node_types

    req_ids = {n["canonical_id"] for n in graph["nodes"] if n["oml_type"] == "Requirement"}
    assert {"REQ-RF-01", "REQ-ORB-01", "REQ-ML-01", "REQ-ML-02"}.issubset(req_ids)
    assert len(graph["edges"]) >= 15

    reasoning = ont_mod.parse_reasoning_report(OML_DIR)
    if reasoning["status"] != "NOT_RUN":
        assert reasoning["status"] == "CONSISTENT"
        assert reasoning["consistent"] is True
        assert reasoning["satisfiable_count"] >= 20


def test_ontop_vkg_vv_queries_on_duckdb(tmp_path: Path) -> None:
    if ont_mod.find_ontop_binary(ONTOP_DIR) is None:
        pytest.skip("Ontop CLI not installed (run analytics/ontop/setup_ontop.sh)")

    base_dt = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    objects: list[dict] = []
    payloads: dict[str, dict] = {}

    # 1. 成功 + ML 補完 (seam_jump_l1=0.0411 > 0.035, max_gap_px=128 > patch_size=64)
    _make_pass(
        objects,
        payloads,
        "METEOR-M2 3",
        "METEOR-M2 3",
        "METEOR-M2 3_20261210_003000",
        base_dt - timedelta(hours=2),
        packets=5,
        snr_db=14.0,
        tca_drift=1.5,
        has_img=True,
        inpaint_meta={
            "schema_version": 1,
            "pass_id": "METEOR-M2 3_20261210_003000",
            "satellite": "METEOR-M2 3",
            "generated_at_utc": "2026-12-10T11:00:00Z",
            "model": {"name": "PrevImageGuidedResSEUNet", "mode": "temporal_prev_11ch", "config_hash": "a84ae13587fa7d7a"},
            "input_stats": {"height": 168, "width": 1568, "available_channels": "14", "missing_pct": 88.6, "partial_valid_pct": 5.0, "max_gap_px": 128},
            "registration": {"mode": "utc_track_scan_match", "clear_agree_pct": 0.0, "used_prev_atlas": True, "prev_source_passes": ["p0"]},
            "quality": {"tier": "Tier C", "seam_jump_l1": 0.0411, "processing_sec": 12.8},
        },
    )
    # 2. HighSNRDecodeFailure x 2 (REQ-RF-01 を FAIL させる)
    _make_pass(
        objects,
        payloads,
        "METEOR-M2 3",
        "METEOR-M2 3",
        "METEOR-M2 3_20261209_003000",
        base_dt - timedelta(days=1),
        packets=0,
        snr_db=11.5,
        tca_drift=2.0,
    )
    _make_pass(
        objects,
        payloads,
        "FUNCUBE-1",
        "FUNCUBE-1 (AO-73)",
        "FUNCUBE-1_20261208_003000",
        base_dt - timedelta(days=2),
        packets=0,
        snr_db=10.2,
        tca_drift=3.1,
        signal_type="BPSK (1200bps Telemetry)",
    )

    db_path = tmp_path / "observatory.duckdb"
    s3 = FakeS3Client(objects, payloads)
    sync_mod.sync_all(db_path, ONTOLOGY_DIR, ANALYTICS_DIR.parent, s3)
    rev_mod.run_dbt_build(DBT_DIR, db_path, ONTOLOGY_DIR)

    report = ont_mod.build_ontology_report(
        oml_dir=OML_DIR,
        ontop_dir=ONTOP_DIR,
        db_path=db_path,
        run_oml=False,
    )

    assert report["ontop_engine"]["available"] is True
    assert report["ontop_engine"]["errors"] == {}
    assert report["ontop_engine"]["queries_executed"] == 5

    vv_by_id = {r["requirement_id"]: r for r in report["vv_requirements"]}
    assert vv_by_id["REQ-RF-01"]["status"] == "FAIL"
    assert vv_by_id["REQ-RF-01"]["observed_value"] == 2
    assert vv_by_id["REQ-ORB-01"]["status"] == "PASS"
    assert vv_by_id["REQ-ML-01"]["status"] == "FAIL"
    assert vv_by_id["REQ-ML-02"]["status"] == "FAIL"

    # W3C SOSA + WeatherSatellite サブクラス推論が METEOR-M2-3 のみを返し FUNCUBE-1 を除外すること
    sosa_rows = report["sosa_provenance_sample"]
    assert len(sosa_rows) >= 2
    assert all(row["satId"] == "METEOR-M2-3" for row in sosa_rows)
