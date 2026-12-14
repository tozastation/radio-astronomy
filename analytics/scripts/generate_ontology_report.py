#!/usr/bin/env python3
"""openCAESAR (OML) モデルと Ontop (VKG / DuckDB) の SPARQL V&V 結果を統合して
satellite-viewer 用の ontology_report.json を生成するスクリプト。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ANALYTICS_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ANALYTICS_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import generate_review_context as rev_mod  # noqa: E402
import sync_s3_to_duckdb as sync_mod  # noqa: E402

DEFAULT_DB_PATH = ANALYTICS_DIR / "state" / "observatory.duckdb"
DEFAULT_OML_DIR = ANALYTICS_DIR / "oml"
DEFAULT_ONTOP_DIR = ANALYTICS_DIR / "ontop"
DEFAULT_JSON_OUT = ANALYTICS_DIR / "state" / "ontology_report.json"

_RELATION_PREDS = {
    "mission:observes": "observes",
    "mission:transmits": "transmits",
    "mission:targetsSignal": "targetsSignal",
    "mission:supportsSpacecraft": "supportsSpacecraft",
    "mission:producesStatus": "producesStatus",
    "verification:appliesTo": "appliesTo",
    "verification:verifiedBy": "verifiedBy",
}

_TYPE_TO_LAYER = {
    "GroundStation": "ground",
    "WeatherSatellite": "spacecraft",
    "CubeSat": "spacecraft",
    "SpaceStation": "spacecraft",
    "SignalProfile": "signal",
    "MLInpaintModel": "ml",
    "ObservedStatus": "epistemic",
    "PartiallyRecoveredStatus": "epistemic",
    "ModelEstimatedStatus": "epistemic",
    "Requirement": "requirement",
    "VerificationCase": "verification",
}


def run_oml_build(oml_dir: Path) -> None:
    """openCAESAR Gradle ビルド (oml2owl + Openllet reason) を実行する。"""
    gradlew = oml_dir / "gradlew"
    if not gradlew.exists():
        raise FileNotFoundError(f"gradlew not found: {gradlew}")
    subprocess.run(
        [str(gradlew), "build", "--no-daemon"],
        cwd=str(oml_dir),
        check=True,
    )


def parse_reasoning_report(oml_dir: Path) -> dict[str, Any]:
    """Openllet が出力した reasoning.xml (JUnit XML) を解析する。"""
    report_path = oml_dir / "build" / "logs" / "observatory" / "reasoning.xml"
    if not report_path.exists():
        return {
            "status": "NOT_RUN",
            "consistent": None,
            "satisfiable_classes": [],
            "satisfiable_count": 0,
            "failures": [],
        }

    tree = ET.parse(report_path)
    root = tree.getroot()
    consistent = True
    satisfiable_classes: list[str] = []
    failures: list[dict[str, str]] = []

    for suite in root.findall("testsuite"):
        suite_name = suite.attrib.get("name", "")
        for tc in suite.findall("testcase"):
            tc_name = tc.attrib.get("name", "")
            failure_el = tc.find("failure")
            if failure_el is not None:
                if suite_name == "Consistency":
                    consistent = False
                failures.append(
                    {
                        "suite": suite_name,
                        "target": tc_name,
                        "message": failure_el.attrib.get("message", "Unknown reasoning failure"),
                    }
                )
            elif suite_name == "Satisfiability":
                short_name = tc_name.split("#")[-1] if "#" in tc_name else tc_name
                satisfiable_classes.append(short_name)

    return {
        "status": "CONSISTENT" if consistent and not failures else "INCONSISTENT",
        "consistent": consistent,
        "satisfiable_classes": sorted(satisfiable_classes),
        "satisfiable_count": len(satisfiable_classes),
        "failures": failures,
    }


def _parse_oml_value(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith('"') and raw.endswith('"'):
        return raw[1:-1]
    try:
        if "." in raw:
            return float(raw)
        return int(raw)
    except ValueError:
        return raw


def parse_oml_graph(oml_dir: Path) -> dict[str, Any]:
    """description/*.oml からインスタンスノード・関係エッジ・要件定義を抽出する。"""
    desc_dir = oml_dir / "src" / "oml" / "radio-astronomy.local" / "observatory" / "description"
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []

    instance_re = re.compile(
        r"instance\s+([A-Za-z0-9_]+)\s*:\s*([A-Za-z0-9_]+:[A-Za-z0-9_]+)\s*\[(.*?)\]",
        re.DOTALL,
    )
    prop_re = re.compile(r"^\s*([A-Za-z0-9_]+:[A-Za-z0-9_]+)\s+(.+?)\s*$")

    for oml_file in sorted(desc_dir.glob("*.oml")):
        if oml_file.name == "bundle.oml":
            continue
        desc_ns = oml_file.stem
        text = oml_file.read_text(encoding="utf-8")
        for match in instance_re.finditer(text):
            inst_name, full_type, body = match.groups()
            short_type = full_type.split(":")[-1]
            node_id = f"{desc_ns}:{inst_name}"
            props: dict[str, Any] = {}

            for line in body.splitlines():
                line = line.strip()
                if not line or line.startswith("//"):
                    continue
                pm = prop_re.match(line)
                if not pm:
                    continue
                pred, val_str = pm.groups()
                if pred in _RELATION_PREDS:
                    target_ref = val_str.strip()
                    if ":" not in target_ref:
                        target_ref = f"{desc_ns}:{target_ref}"
                    edges.append(
                        {
                            "source": node_id,
                            "target": target_ref,
                            "relation": _RELATION_PREDS[pred],
                        }
                    )
                else:
                    short_pred = pred.split(":")[-1]
                    props[short_pred] = _parse_oml_value(val_str)

            nodes[node_id] = {
                "id": node_id,
                "oml_name": inst_name,
                "oml_type": short_type,
                "layer": _TYPE_TO_LAYER.get(short_type, "other"),
                "canonical_id": str(props.get("hasCanonicalId", inst_name)),
                "label": str(props.get("hasLabel", inst_name)),
                "description": str(props.get("hasDescription", "")),
                "source_file": str(oml_file.relative_to(ANALYTICS_DIR.parent)),
                "properties": props,
            }

    return {
        "nodes": list(nodes.values()),
        "edges": edges,
    }


def find_ontop_binary(ontop_dir: Path) -> Path | None:
    candidate = ontop_dir / ".tools" / "ontop" / "ontop"
    if candidate.exists() and os.access(candidate, os.X_OK):
        return candidate
    return None


def get_ontop_version(ontop_bin: Path) -> str | None:
    try:
        res = subprocess.run(
            [str(ontop_bin), "--version"],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        return res.stdout.strip()
    except Exception:
        return None


def run_ontop_sparql(
    ontop_bin: Path,
    ontop_dir: Path,
    db_path: Path,
    query_file: Path,
) -> list[dict[str, str]]:
    """Ontop CLI で DuckDB に対して SPARQL クエリを実行し、結果行を辞書のリストで返す。"""
    ontology_ttl = ontop_dir / "observatory-vkg.ttl"
    mapping_obda = ontop_dir / "observatory.obda"

    with tempfile.NamedTemporaryFile("w", suffix=".properties", delete=False, encoding="utf-8") as prop_f:
        prop_path = Path(prop_f.name)
        prop_f.write(f"jdbc.url = jdbc:duckdb:{db_path.resolve()}\n")
        prop_f.write("jdbc.driver = org.duckdb.DuckDBDriver\n")
        prop_f.write("jdbc.user =\n")
        prop_f.write("jdbc.password =\n")

    with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as out_f:
        out_path = Path(out_f.name)

    try:
        subprocess.run(
            [
                str(ontop_bin),
                "query",
                "-m",
                str(mapping_obda),
                "-t",
                str(ontology_ttl),
                "-p",
                str(prop_path),
                "-q",
                str(query_file),
                "-o",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        csv_text = out_path.read_text(encoding="utf-8")
    finally:
        prop_path.unlink(missing_ok=True)
        out_path.unlink(missing_ok=True)

    reader = csv.DictReader(io.StringIO(csv_text))
    rows: list[dict[str, str]] = []
    for row in reader:
        cleaned = {k.strip(): (v.strip() if v is not None else "") for k, v in row.items() if k}
        if any(cleaned.values()):
            rows.append(cleaned)
    return rows


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def evaluate_requirement(
    req_node: dict[str, Any],
    vc_node: dict[str, Any] | None,
    sparql_rows: list[dict[str, str]] | None,
) -> dict[str, Any]:
    """OML Requirement 定義と Ontop SPARQL 結果から V&V 判定 (PASS / FAIL / NO_DATA) を行う。"""
    props = req_node.get("properties", {})
    req_id = req_node["canonical_id"]
    threshold = _to_float(props.get("hasThresholdValue"))
    operator = str(props.get("hasThresholdOperator", "<="))
    unit = str(props.get("hasThresholdUnit", ""))
    sparql_file = vc_node.get("properties", {}).get("hasSparqlFile") if vc_node else None

    result: dict[str, Any] = {
        "requirement_id": req_id,
        "node_id": req_node["id"],
        "label": req_node["label"],
        "description": req_node["description"],
        "severity": str(props.get("hasSeverity", "medium")),
        "threshold_value": threshold,
        "threshold_operator": operator,
        "threshold_unit": unit,
        "recommended_action": str(props.get("hasRecommendedAction", "")),
        "verification_case_id": vc_node["canonical_id"] if vc_node else None,
        "sparql_file": sparql_file,
        "status": "NO_DATA",
        "observed_value": None,
        "summary": "データなし",
        "evidence_rows": [],
    }

    if sparql_rows is None:
        result["summary"] = "Ontop クエリ未実行"
        return result

    if req_id == "REQ-RF-01":
        count = len(sparql_rows)
        result["observed_value"] = count
        result["evidence_rows"] = sparql_rows[:10]
        if threshold is not None and count < threshold:
            result["status"] = "PASS"
            result["summary"] = f"高SNR復号失敗は {count} 件（閾値 < {int(threshold)} 件）"
        else:
            result["status"] = "FAIL"
            result["summary"] = f"高SNR復号失敗が {count} 件発生（閾値 < {int(threshold or 2)} 件を超過）"
        return result

    if req_id == "REQ-ORB-01":
        vals = [
            (r.get("satId", "?"), _to_float(r.get("p95TcaDriftSec")))
            for r in sparql_rows
            if _to_float(r.get("p95TcaDriftSec")) is not None
        ]
        if not vals:
            result["status"] = "NO_DATA"
            result["summary"] = "直近7日間の TCA ドリフト計測データなし"
            return result
        worst_sat, worst_val = max(vals, key=lambda x: x[1] or 0.0)
        result["observed_value"] = round(worst_val or 0.0, 2)
        result["evidence_rows"] = sparql_rows[:10]
        if threshold is not None and (worst_val or 0.0) <= threshold:
            result["status"] = "PASS"
            result["summary"] = f"最大 p95 TCA ドリフト {worst_val:.2f}s ({worst_sat}) ≤ {threshold:.1f}s"
        else:
            result["status"] = "FAIL"
            result["summary"] = f"最大 p95 TCA ドリフト {worst_val:.2f}s ({worst_sat}) > {threshold:.1f}s"
        return result

    if req_id == "REQ-ML-01":
        vals = [
            (r.get("notebookRef", r.get("configHash", "?")), _to_float(r.get("meanSeamJumpL1")))
            for r in sparql_rows
            if _to_float(r.get("meanSeamJumpL1")) is not None
        ]
        if not vals:
            result["status"] = "NO_DATA"
            result["summary"] = "ML 補完実行データなし"
            return result
        worst_model, worst_val = max(vals, key=lambda x: x[1] or 0.0)
        result["observed_value"] = round(worst_val or 0.0, 4)
        result["evidence_rows"] = sparql_rows[:10]
        if threshold is not None and (worst_val or 0.0) <= threshold:
            result["status"] = "PASS"
            result["summary"] = f"最大平均 Seam L1 = {worst_val:.4f} ({worst_model}) ≤ {threshold:.3f}"
        else:
            result["status"] = "FAIL"
            result["summary"] = f"最大平均 Seam L1 = {worst_val:.4f} ({worst_model}) > {threshold:.3f}"
        return result

    if req_id == "REQ-ML-02":
        vals = [
            (r.get("notebookRef", r.get("configHash", "?")), _to_float(r.get("largeGapRatePct")))
            for r in sparql_rows
            if _to_float(r.get("largeGapRatePct")) is not None
        ]
        if not vals:
            result["status"] = "NO_DATA"
            result["summary"] = "ML 補完実行データなし"
            return result
        worst_model, worst_val = max(vals, key=lambda x: x[1] or 0.0)
        result["observed_value"] = round(worst_val or 0.0, 2)
        result["evidence_rows"] = sparql_rows[:10]
        if threshold is not None and (worst_val or 0.0) <= threshold:
            result["status"] = "PASS"
            result["summary"] = f"パッチ超過欠損率 {worst_val:.1f}% ({worst_model}) ≤ {threshold:.1f}%"
        else:
            result["status"] = "FAIL"
            result["summary"] = f"パッチ超過欠損率 {worst_val:.1f}% ({worst_model}) > {threshold:.1f}%"
        return result

    return result


def build_ontology_report(
    oml_dir: Path = DEFAULT_OML_DIR,
    ontop_dir: Path = DEFAULT_ONTOP_DIR,
    db_path: Path = DEFAULT_DB_PATH,
    run_oml: bool = False,
) -> dict[str, Any]:
    """openCAESAR OML モデルと Ontop VKG クエリ結果をまとめたレポート辞書を生成する。"""
    if run_oml:
        run_oml_build(oml_dir)

    reasoning = parse_reasoning_report(oml_dir)
    graph = parse_oml_graph(oml_dir)
    nodes_by_id = {n["id"]: n for n in graph["nodes"]}

    # Requirement -> VerificationCase マッピング
    req_to_vc: dict[str, dict[str, Any]] = {}
    for edge in graph["edges"]:
        if edge["relation"] == "verifiedBy":
            target_node = nodes_by_id.get(edge["target"])
            if target_node:
                req_to_vc[edge["source"]] = target_node

    ontop_bin = find_ontop_binary(ontop_dir)
    ontop_version = get_ontop_version(ontop_bin) if ontop_bin else None
    can_query = ontop_bin is not None and db_path.exists()

    queries_dir = ontop_dir / "queries"
    query_cache: dict[str, list[dict[str, str]] | None] = {}
    query_errors: dict[str, str] = {}
    queries_executed = 0

    def _exec_query(filename: str) -> list[dict[str, str]] | None:
        nonlocal queries_executed
        if filename in query_cache:
            return query_cache[filename]
        qpath = queries_dir / filename
        if not can_query or not qpath.exists() or ontop_bin is None:
            query_cache[filename] = None
            return None
        try:
            rows = run_ontop_sparql(ontop_bin, ontop_dir, db_path, qpath)
            queries_executed += 1
            query_cache[filename] = rows
            return rows
        except Exception as exc:
            query_errors[filename] = str(exc)
            query_cache[filename] = None
            return None

    vv_requirements: list[dict[str, Any]] = []
    for node in graph["nodes"]:
        if node["oml_type"] != "Requirement":
            continue
        vc_node = req_to_vc.get(node["id"])
        sparql_file = vc_node.get("properties", {}).get("hasSparqlFile") if vc_node else None
        rows = _exec_query(str(sparql_file)) if sparql_file else None
        vv_requirements.append(evaluate_requirement(node, vc_node, rows))

    # SOSA / PROV-O 来歴クエリ (WeatherSatellite サブクラス推論 + sosa:Observation 推論)
    sosa_rows = _exec_query("provenance_weather_passes.rq") or []

    # ノードに V&V ステータスを付与 (UI 色分け用)
    vv_by_node_id = {r["node_id"]: r["status"] for r in vv_requirements}
    for node in graph["nodes"]:
        if node["id"] in vv_by_node_id:
            node["vv_status"] = vv_by_node_id[node["id"]]

    pass_count = sum(1 for r in vv_requirements if r["status"] == "PASS")
    fail_count = sum(1 for r in vv_requirements if r["status"] == "FAIL")
    nodata_count = sum(1 for r in vv_requirements if r["status"] == "NO_DATA")

    return {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "oml_reasoning": reasoning,
        "ontop_engine": {
            "available": ontop_bin is not None,
            "version": ontop_version,
            "db_exists": db_path.exists(),
            "queries_executed": queries_executed,
            "errors": query_errors,
        },
        "vv_summary": {
            "total": len(vv_requirements),
            "pass": pass_count,
            "fail": fail_count,
            "no_data": nodata_count,
        },
        "vv_requirements": vv_requirements,
        "sosa_provenance_sample": sosa_rows[:15],
        "graph": graph,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate openCAESAR + Ontop ontology V&V report JSON.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="DuckDB file path")
    parser.add_argument("--oml-dir", type=Path, default=DEFAULT_OML_DIR, help="openCAESAR OML dir")
    parser.add_argument("--ontop-dir", type=Path, default=DEFAULT_ONTOP_DIR, help="Ontop VKG dir")
    parser.add_argument("--run-oml-build", action="store_true", help="Run ./gradlew build in analytics/oml first")
    parser.add_argument("--json-out", type=Path, default=DEFAULT_JSON_OUT, help="Output JSON file path")
    parser.add_argument("--publish-s3", action="store_true", help="Upload ontology_report.json to Garage S3")
    parser.add_argument(
        "--endpoint",
        default=os.environ.get("GARAGE_S3_ENDPOINT", "http://localhost:30900"),
        help="Garage S3 endpoint URL",
    )
    parser.add_argument(
        "--bucket",
        default=os.environ.get("GARAGE_BUCKET", "satellite-recordings"),
        help="Garage S3 bucket name",
    )
    parser.add_argument("--s3-key", default="analytics/ontology_report.json", help="Target S3 key")
    args = parser.parse_args()

    report = build_ontology_report(
        oml_dir=args.oml_dir,
        ontop_dir=args.ontop_dir,
        db_path=args.db,
        run_oml=args.run_oml_build,
    )

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[info] Saved ontology report to {args.json_out}", file=sys.stderr)

    if args.publish_s3:
        ak = os.environ.get("GARAGE_ACCESS_KEY", "")
        sk = os.environ.get("GARAGE_SECRET_KEY", "")
        if not ak or not sk:
            ak, sk = sync_mod.load_credentials_from_k8s()
        if not ak or not sk:
            print(
                "[warn] --publish-s3 skipped: GARAGE_ACCESS_KEY / GARAGE_SECRET_KEY unavailable.",
                file=sys.stderr,
            )
        else:
            rev_mod.put_json_to_s3(
                endpoint_url=args.endpoint,
                bucket=args.bucket,
                s3_key=args.s3_key,
                payload=report,
                access_key=ak,
                secret_key=sk,
                region=os.environ.get("GARAGE_REGION", "garage"),
            )
            print(f"[info] Published ontology report to s3://{args.bucket}/{args.s3_key}", file=sys.stderr)

    print(
        json.dumps(
            {
                "oml_reasoning": report["oml_reasoning"]["status"],
                "satisfiable_classes": report["oml_reasoning"]["satisfiable_count"],
                "ontop_queries_executed": report["ontop_engine"]["queries_executed"],
                "ontop_errors": report["ontop_engine"]["errors"],
                "vv_summary": report["vv_summary"],
                "sosa_provenance_rows": len(report["sosa_provenance_sample"]),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
