from dataclasses import dataclass, asdict
import os
import glob
import logging
import shutil
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)

CADU_SYNC_MARKER = b"\x1a\xcf\xfc\x1d"
CADU_FRAME_LEN = 1024


def parse_cadu_frames(cadu_path: Path) -> List[Tuple[int, int, bytes]]:
    """CCSDS CADU ファイルから (vcid, vcfc, 1024-byte frame) の列を抽出する。"""
    if not cadu_path.exists() or cadu_path.stat().st_size == 0:
        return []
    data = cadu_path.read_bytes()
    frames: List[Tuple[int, int, bytes]] = []
    pos = 0
    n = len(data)
    while pos + CADU_FRAME_LEN <= n:
        if data[pos : pos + 4] != CADU_SYNC_MARKER:
            idx = data.find(CADU_SYNC_MARKER, pos)
            if idx < 0 or idx + CADU_FRAME_LEN > n:
                break
            pos = idx
        frame = data[pos : pos + CADU_FRAME_LEN]
        vcid = frame[5] & 0x3F
        vcfc = (frame[6] << 16) | (frame[7] << 8) | frame[8]
        frames.append((vcid, vcfc, frame))
        pos += CADU_FRAME_LEN
    return frames


def merge_cadu_files(cadu_paths: List[Path], out_path: Path) -> Dict[str, int]:
    """複数 CADU ファイルを (vcid, vcfc) キーで先勝ち重複排除・昇順ソートして結合する。"""
    union_frames: Dict[Tuple[int, int], bytes] = {}
    base_keys = set()

    for idx, cpath in enumerate(cadu_paths):
        for vcid, vcfc, raw_frame in parse_cadu_frames(Path(cpath)):
            key = (vcid, vcfc)
            if idx == 0:
                base_keys.add(key)
            if key not in union_frames:
                union_frames[key] = raw_frame

    if not union_frames:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"")
        return {"base_frames": 0, "merged_frames": 0, "net_gain_frames": 0}

    all_vcfc = [k[1] for k in union_frames]
    has_wrap = (max(all_vcfc) - min(all_vcfc)) > (1 << 23)
    if has_wrap:
        sorted_items = sorted(
            union_frames.items(),
            key=lambda kv: ((kv[0][1] + (1 << 23)) % (1 << 24), kv[0][0]),
        )
    else:
        sorted_items = sorted(union_frames.items(), key=lambda kv: (kv[0][1], kv[0][0]))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as fout:
        for _, frame in sorted_items:
            fout.write(frame)

    base_n = len(base_keys)
    merged_n = len(sorted_items)
    return {
        "base_frames": base_n,
        "merged_frames": merged_n,
        "net_gain_frames": merged_n - base_n,
    }


@dataclass
class MeteorDecodeResult:
    satellite: str
    pipeline: str
    status: str
    images: List[str]
    cadu_files: List[str]
    summary_text: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class MeteorDecoder:
    """SatDump CLI による METEOR-M2 LRPT (QPSK 72k/80k) 気象衛星画像・CADU デコーダー"""

    def __init__(self, binary_path: Optional[str] = None):
        candidate = binary_path or os.getenv("SATDUMP_BINARY") or "satdump"
        self.binary_path = candidate
        self.has_binary = shutil.which(self.binary_path) is not None

    DEFAULT_PIPELINES = ("meteor_m2-x_lrpt", "meteor_m2-x_lrpt_80k")
    MULTIPASS_SAMPLE_SHIFTS = (512, 1024)

    @staticmethod
    def _collect_outputs(target_dir: str) -> Tuple[List[str], List[str]]:
        images: List[str] = []
        for ext in ("*.png", "*.jpg", "*.jpeg", "*.bmp"):
            for candidate_img in glob.glob(os.path.join(target_dir, "**", ext), recursive=True):
                if os.path.exists(candidate_img) and os.path.getsize(candidate_img) > 1024:
                    images.append(candidate_img)
        cadu_files = glob.glob(os.path.join(target_dir, "**", "*.cadu"), recursive=True)
        non_empty_cadus = [c for c in cadu_files if os.path.exists(c) and os.path.getsize(c) > 0]
        return images, non_empty_cadus

    def _try_multipass_cadu_merge(
        self,
        input_path: str,
        pipe: str,
        pipe_out_dir: str,
        samplerate: int,
        baseband_format: str,
        timeout: int,
        base_images: List[str],
        base_cadus: List[str],
    ) -> Tuple[List[str], List[str], Optional[Dict[str, int]]]:
        """基準 CADU が 1 フレーム以上取れた場合のみ、開始オフセットをずらして追加復調しユニオン統合する。"""
        base_frames = sum(len(parse_cadu_frames(Path(c))) for c in base_cadus)
        if base_frames <= 0:
            return base_images, base_cadus, None

        bytes_per_sample = {
            "cu8": 2,
            "u8": 2,
            "cs8": 2,
            "s8": 2,
            "cs16": 4,
            "s16": 4,
            "cf32": 8,
        }.get(baseband_format.lower(), 2)

        in_size = os.path.getsize(input_path)
        all_cadu_paths: List[Path] = [Path(c) for c in base_cadus]

        for shift_samples in self.MULTIPASS_SAMPLE_SHIFTS:
            skip_bytes = shift_samples * bytes_per_sample
            if in_size <= skip_bytes + 4096:
                continue

            ext = os.path.splitext(input_path)[1] or ".raw"
            shift_in = os.path.join(pipe_out_dir, f"_multipass_shift_{shift_samples}{ext}")
            shift_out = os.path.join(pipe_out_dir, f"_multipass_out_{shift_samples}")
            os.makedirs(shift_out, exist_ok=True)
            try:
                with open(input_path, "rb") as fin, open(shift_in, "wb") as fout:
                    fin.seek(skip_bytes)
                    shutil.copyfileobj(fin, fout, length=4 * 1024 * 1024)
                cmd = [
                    self.binary_path,
                    pipe,
                    "baseband",
                    shift_in,
                    shift_out,
                    "--samplerate", str(samplerate),
                    "--baseband_format", baseband_format,
                    "--dc_block", "true",
                ]
                subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
                _, shift_cadus = self._collect_outputs(shift_out)
                all_cadu_paths.extend(Path(c) for c in shift_cadus)
            except Exception as exc:
                logger.warning(f"Multipass shift ({shift_samples}) failed on {input_path}: {exc}")
            finally:
                if os.path.exists(shift_in):
                    try:
                        os.remove(shift_in)
                    except OSError:
                        pass

        merged_cadu = Path(pipe_out_dir) / "merged_multipass.cadu"
        merge_stats = merge_cadu_files(all_cadu_paths, merged_cadu)
        if merge_stats["merged_frames"] <= merge_stats["base_frames"]:
            if merged_cadu.exists():
                try:
                    merged_cadu.unlink()
                except OSError:
                    pass
            return base_images, base_cadus, None

        merged_out_dir = os.path.join(pipe_out_dir, "_multipass_merged_out")
        os.makedirs(merged_out_dir, exist_ok=True)
        try:
            cmd_cadu = [self.binary_path, pipe, "cadu", str(merged_cadu), merged_out_dir]
            subprocess.run(cmd_cadu, capture_output=True, text=True, timeout=timeout)
            merged_images, _ = self._collect_outputs(merged_out_dir)
            if merged_images:
                return merged_images, [str(merged_cadu)], merge_stats
        except Exception as exc:
            logger.warning(f"SatDump cadu re-imaging failed on {merged_cadu}: {exc}")

        return base_images, base_cadus, None

    def decode_baseband(
        self,
        input_path: str,
        output_dir: str,
        pipeline: Optional[str] = None,
        samplerate: int = 240000,
        baseband_format: str = "cu8",
        timeout: int = 120,
        enable_multipass: Optional[bool] = None,
    ) -> MeteorDecodeResult:
        """生 IQ ベースバンドファイル (cu8 / u8) から SatDump で MSU-MR 気象画像・CADU を復調・生成する。
        pipeline 未指定時は標準運用の 72k (meteor_m2-x_lrpt) と 80k (meteor_m2-x_lrpt_80k) を順に試行する。
        """
        candidate_pipelines = [pipeline] if pipeline else list(self.DEFAULT_PIPELINES)
        primary_pipeline = candidate_pipelines[0]

        if not self.has_binary:
            logger.warning(
                f"SatDump command ('{self.binary_path}') not found. Skipping METEOR decoding for {input_path}."
            )
            return MeteorDecodeResult(
                satellite="METEOR-M2",
                pipeline=primary_pipeline,
                status="satdump_not_found",
                images=[],
                cadu_files=[],
                summary_text="SatDump がシステムに未導入のためスキップされました",
            )

        if not os.path.exists(input_path) or os.path.getsize(input_path) < 1024:
            logger.warning(f"Input file too small or missing for SatDump: {input_path}")
            return MeteorDecodeResult(
                satellite="METEOR-M2",
                pipeline=primary_pipeline,
                status="no_signal",
                images=[],
                cadu_files=[],
                summary_text="METEOR-M2 信号微弱 (有効なIQデータなし)",
            )

        os.makedirs(output_dir, exist_ok=True)

        # 外部ネットワーク (celestrak.org) への TLE ダウンロード試行によるタイムアウトを防止
        satdump_cfg_dir = os.path.expanduser("~/.config/satdump")
        satdump_tle_path = os.path.join(satdump_cfg_dir, "satdump_tles.txt")
        satdump_settings_path = os.path.join(satdump_cfg_dir, "settings.json")
        try:
            os.makedirs(satdump_cfg_dir, exist_ok=True)
            if not os.path.exists(satdump_tle_path):
                default_tle_content = (
                    "METEOR-M2 3\n"
                    "1 57166U 23091A   26320.21578751 -.00000010  00000+0  14340-4 0  9996\n"
                    "2 57166  98.5893  11.9287 0005071  89.8347 270.3413 14.24056598176153\n"
                    "METEOR-M2 4\n"
                    "1 59051U 24039A   26320.19173317  .00000028  00000+0  32366-4 0  9996\n"
                    "2 59051  98.7248 277.7315 0008145  89.7937 270.4174 14.22443462140870\n"
                )
                with open(satdump_tle_path, "w", encoding="utf-8") as f:
                    f.write(default_tle_content)

            # TLE 自動更新を確実に Never に設定して外部ネットワーク接続待ちを完全に抑止
            settings_data = {
                "user_interface": {
                    "tle_update_interval": {
                        "value": "Never"
                    }
                },
                "user": {
                    "tles_last_updated": 2147483647
                }
            }
            import json
            with open(satdump_settings_path, "w", encoding="utf-8") as f:
                json.dump(settings_data, f, indent=4)
        except Exception as e:
            logger.warning(f"Could not initialize satdump settings/TLEs: {e}")

        best_result: Optional[MeteorDecodeResult] = None
        for idx, pipe in enumerate(candidate_pipelines):
            pipe_out_dir = output_dir if len(candidate_pipelines) == 1 else os.path.join(output_dir, pipe)
            os.makedirs(pipe_out_dir, exist_ok=True)
            try:
                if input_path.lower().endswith(".cadu"):
                    cmd = [
                        self.binary_path,
                        pipe,
                        "cadu",
                        input_path,
                        pipe_out_dir,
                    ]
                else:
                    cmd = [
                        self.binary_path,
                        pipe,
                        "baseband",
                        input_path,
                        pipe_out_dir,
                        "--samplerate", str(samplerate),
                        "--baseband_format", baseband_format,
                        "--dc_block", "true",
                    ]
                logger.info(f"Running SatDump ({idx + 1}/{len(candidate_pipelines)}): {' '.join(cmd)}")
                subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )

                images, non_empty_cadus = self._collect_outputs(pipe_out_dir)

                use_multipass = (
                    enable_multipass
                    if enable_multipass is not None
                    else os.getenv("METEOR_MULTIPASS_CADU_MERGE", "true").lower() in ("1", "true", "yes")
                )
                merge_stats: Optional[Dict[str, int]] = None
                if (
                    use_multipass
                    and not input_path.lower().endswith(".cadu")
                    and non_empty_cadus
                ):
                    images, non_empty_cadus, merge_stats = self._try_multipass_cadu_merge(
                        input_path=input_path,
                        pipe=pipe,
                        pipe_out_dir=pipe_out_dir,
                        samplerate=samplerate,
                        baseband_format=baseband_format,
                        timeout=timeout,
                        base_images=images,
                        base_cadus=non_empty_cadus,
                    )

                if images:
                    cadu_note = (
                        f", CADU統合 {merge_stats['base_frames']}->{merge_stats['merged_frames']}f"
                        if merge_stats
                        else ""
                    )
                    return MeteorDecodeResult(
                        satellite="METEOR-M2",
                        pipeline=pipe,
                        status="success",
                        images=images,
                        cadu_files=non_empty_cadus,
                        summary_text=f"METEOR-M2 LRPT ({pipe}) 気象画像復調成功 ({len(images)} 枚の画像を生成{cadu_note})",
                    )
                elif non_empty_cadus:
                    candidate_res = MeteorDecodeResult(
                        satellite="METEOR-M2",
                        pipeline=pipe,
                        status="cadu_only",
                        images=[],
                        cadu_files=non_empty_cadus,
                        summary_text=f"METEOR-M2 CADU フレーム検出完了 ({len(non_empty_cadus)} ファイル)",
                    )
                    if best_result is None or best_result.status != "cadu_only":
                        best_result = candidate_res
                else:
                    if best_result is None:
                        best_result = MeteorDecodeResult(
                            satellite="METEOR-M2",
                            pipeline=pipe,
                            status="no_signal",
                            images=[],
                            cadu_files=[],
                            summary_text="METEOR-M2 信号微弱 (QPSK シンボル同期未確立)",
                        )
            except subprocess.TimeoutExpired:
                logger.error(f"SatDump ({pipe}) timed out ({timeout}s) on {input_path}")
                if best_result is None:
                    best_result = MeteorDecodeResult(
                        satellite="METEOR-M2",
                        pipeline=pipe,
                        status="timeout",
                        images=[],
                        cadu_files=[],
                        summary_text=f"SatDump 処理がタイムアウトしました ({timeout}秒)",
                    )
            except Exception as e:
                logger.error(f"Error running SatDump ({pipe}) on {input_path}: {e}")
                if best_result is None:
                    best_result = MeteorDecodeResult(
                        satellite="METEOR-M2",
                        pipeline=pipe,
                        status="error",
                        images=[],
                        cadu_files=[],
                        summary_text=f"SatDump 実行エラー: {e}",
                    )

        assert best_result is not None
        return best_result
