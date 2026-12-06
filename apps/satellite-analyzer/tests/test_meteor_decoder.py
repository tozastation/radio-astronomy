import os
import pytest
from meteor_decoder import (
    CADU_FRAME_LEN,
    CADU_SYNC_MARKER,
    MeteorDecoder,
    MeteorDecodeResult,
    merge_cadu_files,
    parse_cadu_frames,
)


def test_meteor_decoder_satdump_not_found():
    decoder = MeteorDecoder(binary_path="/nonexistent/satdump")
    result = decoder.decode_baseband(
        input_path="/tmp/fake.u8",
        output_dir="/tmp/out",
    )
    assert result.status == "satdump_not_found"
    assert len(result.images) == 0
    assert len(result.cadu_files) == 0


def test_meteor_decode_result_to_dict():
    res = MeteorDecodeResult(
        satellite="METEOR-M2 4",
        pipeline="meteor_m2-x_lrpt_80k",
        status="success",
        images=["/tmp/msu_mr.png"],
        cadu_files=["/tmp/meteor.cadu"],
        summary_text="復調成功",
    )
    d = res.to_dict()
    assert d["satellite"] == "METEOR-M2 4"
    assert d["status"] == "success"
    assert len(d["images"]) == 1


def test_meteor_decoder_with_golden_cadu(tmp_path):
    cadu_asset = os.path.join(os.path.dirname(__file__), "../assets/meteor_m2_sample.cadu")
    if not os.path.exists(cadu_asset):
        pytest.skip("Golden CADU sample not found")

    decoder = MeteorDecoder()
    if not decoder.has_binary:
        pytest.skip("SatDump binary not found")

    out_dir = str(tmp_path / "satdump_test_out")
    result = decoder.decode_baseband(
        input_path=cadu_asset,
        output_dir=out_dir,
    )

    assert result.status == "success"
    assert len(result.images) > 0
    assert "気象画像復調成功" in result.summary_text
    # 実際に PNG が存在することを確認
    assert any(img.endswith(".png") for img in result.images)


def test_meteor_decoder_falls_back_between_72k_and_80k(tmp_path, monkeypatch):
    """生IQ (.raw) の復調時に 72k (meteor_m2-x_lrpt) と 80k (meteor_m2-x_lrpt_80k) の両パイプラインを試行することの検証"""
    raw_file = tmp_path / "pass.raw"
    raw_file.write_bytes(b"\x80\x80" * 2048)
    out_dir = tmp_path / "out"

    called_pipelines = []

    def fake_run(cmd, capture_output, text, timeout):
        pipeline_name = cmd[1]
        target_out_dir = cmd[4]
        called_pipelines.append(pipeline_name)
        os.makedirs(target_out_dir, exist_ok=True)
        # 1回目の 72k では画像が生成されず、2回目の 80k で画像が生成されるケースを模擬
        if pipeline_name == "meteor_m2-x_lrpt_80k":
            img_path = os.path.join(target_out_dir, "lrpt_msu_mr.png")
            with open(img_path, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 2048)

        class DummyCompletedProcess:
            returncode = 0
            stdout = ""
            stderr = ""

        return DummyCompletedProcess()

    monkeypatch.setattr("subprocess.run", fake_run)
    decoder = MeteorDecoder(binary_path="python3")
    res = decoder.decode_baseband(str(raw_file), str(out_dir))

    assert called_pipelines == ["meteor_m2-x_lrpt", "meteor_m2-x_lrpt_80k"]
    assert res.status == "success"
    assert res.pipeline == "meteor_m2-x_lrpt_80k"
    assert len(res.images) == 1


def test_meteor_decoder_enables_dc_block_and_filters_empty_images(tmp_path, monkeypatch):
    """RTL-SDR cu8 の DC オフセット除去 (--dc_block true) と 1KB 以下の空プレースホルダ画像除外の検証"""
    raw_file = tmp_path / "pass.raw"
    raw_file.write_bytes(b"\x7f\x7f" * 2048)
    out_dir = tmp_path / "out"

    recorded_cmds = []

    def fake_run(cmd, capture_output, text, timeout):
        recorded_cmds.append(cmd)
        target_out_dir = cmd[4]
        os.makedirs(target_out_dir, exist_ok=True)
        # 262 バイトの空プレースホルダ画像と 4KB の有効画像を作成
        with open(os.path.join(target_out_dir, "empty_mcir.png"), "wb") as f:
            f.write(b"\x89PNG" + b"\x00" * 258)
        with open(os.path.join(target_out_dir, "MSU-MR-1.png"), "wb") as f:
            f.write(b"\x89PNG" + b"\x00" * 4096)

        class DummyCompletedProcess:
            returncode = 0
            stdout = ""
            stderr = ""

        return DummyCompletedProcess()

    monkeypatch.setattr("subprocess.run", fake_run)
    decoder = MeteorDecoder(binary_path="python3")
    res = decoder.decode_baseband(str(raw_file), str(out_dir))

    assert "--dc_block" in recorded_cmds[0]
    dc_idx = recorded_cmds[0].index("--dc_block")
    assert recorded_cmds[0][dc_idx + 1] == "true"
    assert res.status == "success"
    assert len(res.images) == 1
    assert res.images[0].endswith("MSU-MR-1.png")


def _build_cadu_frame(vcid: int, vcfc: int, fill: int = 0x55) -> bytes:
    hdr = bytearray(10)
    hdr[0:4] = CADU_SYNC_MARKER
    hdr[4] = 0x40
    hdr[5] = vcid & 0x3F
    hdr[6] = (vcfc >> 16) & 0xFF
    hdr[7] = (vcfc >> 8) & 0xFF
    hdr[8] = vcfc & 0xFF
    return bytes(hdr) + bytes([fill]) * (CADU_FRAME_LEN - len(hdr))


def test_merge_cadu_files_dedup_and_wraparound(tmp_path):
    c1 = tmp_path / "base.cadu"
    c2 = tmp_path / "shift.cadu"
    f1 = _build_cadu_frame(5, (1 << 24) - 1, fill=0x11)
    f1_dup = _build_cadu_frame(5, (1 << 24) - 1, fill=0x99)
    f2 = _build_cadu_frame(5, 0, fill=0x22)
    c1.write_bytes(f1)
    c2.write_bytes(f1_dup + f2)

    merged = tmp_path / "merged.cadu"
    stats = merge_cadu_files([c1, c2], merged)
    assert stats == {"base_frames": 1, "merged_frames": 2, "net_gain_frames": 1}

    parsed = parse_cadu_frames(merged)
    assert [(vcid, vcfc) for vcid, vcfc, _ in parsed] == [(5, (1 << 24) - 1), (5, 0)]
    assert parsed[0][2][10] == 0x11  # 先勝ち (base.cadu 優先)


def test_adaptive_multipass_triggers_only_when_cadu_present(tmp_path, monkeypatch):
    """基準実行で CADU が得られた場合のみオフセット試行→統合→cadu 再画像化を行うことの検証"""
    raw_file = tmp_path / "pass.raw"
    raw_file.write_bytes(b"\x80\x80" * 8192)
    out_dir = tmp_path / "out"

    recorded_cmds = []

    def fake_run(cmd, capture_output, text, timeout):
        recorded_cmds.append(cmd)
        mode = cmd[2]
        in_arg = cmd[3]
        target_out = cmd[4]
        os.makedirs(target_out, exist_ok=True)
        if mode == "baseband":
            if "_multipass_shift_512" in in_arg:
                with open(os.path.join(target_out, "s512.cadu"), "wb") as f:
                    f.write(_build_cadu_frame(5, 10) + _build_cadu_frame(5, 11))
            elif "_multipass_shift_1024" in in_arg:
                with open(os.path.join(target_out, "s1024.cadu"), "wb") as f:
                    f.write(_build_cadu_frame(5, 12))
            else:
                with open(os.path.join(target_out, "base.cadu"), "wb") as f:
                    f.write(_build_cadu_frame(5, 10))
                with open(os.path.join(target_out, "MSU-MR-1.png"), "wb") as f:
                    f.write(b"\x89PNG" + b"\x00" * 2048)
        elif mode == "cadu":
            with open(os.path.join(target_out, "MSU-MR-1.png"), "wb") as f:
                f.write(b"\x89PNG" + b"\x00" * 4096)
            with open(os.path.join(target_out, "MSU-MR-2.png"), "wb") as f:
                f.write(b"\x89PNG" + b"\x00" * 4096)

        class DummyCompletedProcess:
            returncode = 0
            stdout = ""
            stderr = ""

        return DummyCompletedProcess()

    monkeypatch.setattr("subprocess.run", fake_run)
    decoder = MeteorDecoder(binary_path="python3")
    res = decoder.decode_baseband(str(raw_file), str(out_dir), enable_multipass=True)

    # 1回目 + shift_512 + shift_1024 + cadu再画像化 = 計 4 回呼び出し
    assert [c[2] for c in recorded_cmds] == ["baseband", "baseband", "baseband", "cadu"]
    assert res.status == "success"
    assert len(res.images) == 2
    assert "CADU統合 1->3f" in res.summary_text
    # 一時シフトファイルが残っていないこと
    assert not any("_multipass_shift_" in p for p in os.listdir(os.path.join(out_dir, "meteor_m2-x_lrpt")))


def test_adaptive_multipass_skips_when_no_base_cadu(tmp_path, monkeypatch):
    """未復調パス (CADU=0) では追加オフセット試行を実行しないことの検証"""
    raw_file = tmp_path / "weak.raw"
    raw_file.write_bytes(b"\x80\x80" * 8192)
    out_dir = tmp_path / "out"

    recorded_cmds = []

    def fake_run(cmd, capture_output, text, timeout):
        recorded_cmds.append(cmd)
        os.makedirs(cmd[4], exist_ok=True)

        class DummyCompletedProcess:
            returncode = 0
            stdout = ""
            stderr = ""

        return DummyCompletedProcess()

    monkeypatch.setattr("subprocess.run", fake_run)
    decoder = MeteorDecoder(binary_path="python3")
    res = decoder.decode_baseband(str(raw_file), str(out_dir), enable_multipass=True)

    assert len(recorded_cmds) == 2  # 72k と 80k の標準 2 回のみ
    assert res.status == "no_signal"



