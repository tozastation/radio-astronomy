use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use rustfft::{num_complex::Complex32, Fft, FftPlanner};
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;
use std::f32::consts::PI;
use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use crate::receiver::create_wav_header;

/// 広帯域 FFT サイズ (Fs = 1,024,000 Hz に対して df = 15.625 Hz)
pub const METEOR_FFT_SIZE: usize = 65_536;
/// 50% オーバーラップホップ (dt = 32.0 ms)
pub const METEOR_HOP_SIZE: usize = METEOR_FFT_SIZE / 2;
/// 標準サンプリングレート (1.024 MSPS: 52.838〜53.862 MHz を一括カバー)
pub const METEOR_DEFAULT_SAMPLE_RATE: u32 = 1_024_000;
/// 標準中心周波数 (53.350 MHz: 大津・豊川・東村山・柏を同時カバー)
pub const METEOR_DEFAULT_CENTER_FREQ_HZ: f64 = 53_350_000.0;

/// 可聴化オーディオ用 IFFT サイズ (512 * 15.625 Hz = 8,000 Hz)
pub const AUDIO_FFT_SIZE: usize = 512;
pub const AUDIO_HOP_SIZE: usize = AUDIO_FFT_SIZE / 2;
pub const AUDIO_SAMPLE_RATE: u32 = 8_000;
/// 名目キャリアをマップする可聴トーンビン (52 * 15.625 Hz = 812.5 Hz)
const AUDIO_CARRIER_BIN: usize = 52;

/// 検出窓幅 (±96 ビン = ±1,500 Hz, 合計 193 ビン)
const DETECT_HALF_BINS: usize = 96;
/// イベント拡大ウォーターフォール幅 (±64 ビン = ±1,000 Hz, 合計 129 ビン)
const EVENT_WF_HALF_BINS: usize = 64;
/// 10 分サマリ連続ウォーターフォール幅 (±38 ビン = ±593.75 Hz, 合計 77 ビン)
const SUMMARY_WF_HALF_BINS: usize = 38;
/// 10 分サマリで 1 列に Max-Hold 集約するフレーム数 (31 * 32ms ≈ 0.992s)
const SUMMARY_FRAMES_PER_COL: usize = 31;

/// 監視対象の HRO 送信局定義
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MeteorStationConfig {
    pub id: String,
    pub name: String,
    pub callsign: String,
    pub freq_hz: f64,
    pub distance_km: f64,
    pub azimuth_deg: f64,
}

/// 流星監視パラメータ設定
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MeteorMonitorConfig {
    pub center_freq_hz: f64,
    pub sample_rate: u32,
    pub rtl_gain: f64,
    pub trigger_excess_db: f32,
    pub release_excess_db: f32,
    pub max_floor_jump_db: f32,
    pub min_active_frames: usize,
    pub pre_buffer_frames: usize,
    pub post_release_frames: usize,
    pub max_event_frames: usize,
    pub summary_interval_sec: f64,
    pub stations: Vec<MeteorStationConfig>,
}

impl Default for MeteorMonitorConfig {
    fn default() -> Self {
        Self {
            center_freq_hz: METEOR_DEFAULT_CENTER_FREQ_HZ,
            sample_rate: METEOR_DEFAULT_SAMPLE_RATE,
            rtl_gain: 40.2,
            trigger_excess_db: 6.0,
            release_excess_db: 3.0,
            max_floor_jump_db: 4.5,
            min_active_frames: 3,
            pre_buffer_frames: 62,      // 約 2.0 秒
            post_release_frames: 38,    // 約 1.2 秒
            max_event_frames: 938,      // 約 30.0 秒
            summary_interval_sec: 600.0, // 10 分
            stations: default_53mhz_stations(),
        }
    }
}

/// 東京・北向きベランダ向けの標準 53 MHz 帯 4 局プリセット
pub fn default_53mhz_stations() -> Vec<MeteorStationConfig> {
    vec![
        MeteorStationConfig {
            id: "otsu".to_string(),
            name: "大津 (滋賀)".to_string(),
            callsign: "JE3AKE".to_string(),
            freq_hz: 53_372_000.0,
            distance_km: 360.0,
            azimuth_deg: 262.0,
        },
        MeteorStationConfig {
            id: "toyokawa".to_string(),
            name: "豊川 (愛知)".to_string(),
            callsign: "JA2SDA".to_string(),
            freq_hz: 53_100_000.0,
            distance_km: 220.0,
            azimuth_deg: 245.0,
        },
        MeteorStationConfig {
            id: "higashimurayama".to_string(),
            name: "東村山 (東京)".to_string(),
            callsign: "JJ1RLQ".to_string(),
            freq_hz: 52_905_000.0,
            distance_km: 25.0,
            azimuth_deg: 280.0,
        },
        MeteorStationConfig {
            id: "kashiwa".to_string(),
            name: "柏 (千葉)".to_string(),
            callsign: "JS1TYO/1".to_string(),
            freq_hz: 53_745_800.0,
            distance_km: 30.0,
            azimuth_deg: 55.0,
        },
    ]
}

/// 環境変数 `METEOR_STATIONS` から監視局をパース
/// 形式: `id:name:callsign:freq_hz:dist_km:az_deg,...` (簡易形式 `id:name:freq_hz` も許容)
pub fn parse_stations_env(raw: &str) -> Vec<MeteorStationConfig> {
    let mut out = Vec::new();
    for entry in raw.split(',') {
        let parts: Vec<&str> = entry.trim().split(':').collect();
        if parts.len() >= 6 {
            if let (Ok(freq_hz), Ok(distance_km), Ok(azimuth_deg)) = (
                parts[3].trim().parse::<f64>(),
                parts[4].trim().parse::<f64>(),
                parts[5].trim().parse::<f64>(),
            ) {
                out.push(MeteorStationConfig {
                    id: parts[0].trim().to_string(),
                    name: parts[1].trim().to_string(),
                    callsign: parts[2].trim().to_string(),
                    freq_hz,
                    distance_km,
                    azimuth_deg,
                });
            }
        } else if parts.len() == 3 {
            if let Ok(freq_hz) = parts[2].trim().parse::<f64>() {
                out.push(MeteorStationConfig {
                    id: parts[0].trim().to_string(),
                    name: parts[1].trim().to_string(),
                    callsign: parts[0].trim().to_uppercase(),
                    freq_hz,
                    distance_km: 0.0,
                    azimuth_deg: 0.0,
                });
            }
        }
    }
    if out.is_empty() {
        default_53mhz_stations()
    } else {
        out
    }
}

impl MeteorMonitorConfig {
    /// 環境変数から設定を構築
    pub fn from_env() -> Self {
        let mut cfg = Self::default();
        if let Ok(v) = std::env::var("METEOR_CENTER_FREQ_HZ") {
            if let Ok(f) = v.trim().parse::<f64>() {
                if f.is_finite() && f > 1_000_000.0 {
                    cfg.center_freq_hz = f;
                }
            }
        }
        if let Ok(v) = std::env::var("METEOR_SAMPLE_RATE") {
            if let Ok(s) = v.trim().parse::<u32>() {
                if s >= 256_000 {
                    cfg.sample_rate = s;
                }
            }
        }
        if let Ok(v) = std::env::var("METEOR_RTL_GAIN").or_else(|_| std::env::var("RTL_SDR_GAIN")) {
            if let Ok(g) = v.trim().parse::<f64>() {
                if g.is_finite() && (0.0..=50.0).contains(&g) {
                    cfg.rtl_gain = g;
                }
            }
        }
        if let Ok(v) = std::env::var("METEOR_TRIGGER_EXCESS_DB") {
            if let Ok(t) = v.trim().parse::<f32>() {
                if t.is_finite() && (3.0..=30.0).contains(&t) {
                    cfg.trigger_excess_db = t;
                }
            }
        }
        if let Ok(v) = std::env::var("METEOR_MIN_ACTIVE_FRAMES") {
            if let Ok(m) = v.trim().parse::<usize>() {
                if (1..=100).contains(&m) {
                    cfg.min_active_frames = m;
                }
            }
        }
        if let Ok(v) = std::env::var("METEOR_SUMMARY_INTERVAL_SEC") {
            if let Ok(s) = v.trim().parse::<f64>() {
                if s.is_finite() && s >= 30.0 {
                    cfg.summary_interval_sec = s;
                }
            }
        }
        if let Ok(v) = std::env::var("METEOR_STATIONS") {
            if !v.trim().is_empty() {
                cfg.stations = parse_stations_env(&v);
            }
        }
        cfg
    }

    /// 周波数分解能 (Hz/bin)
    pub fn df_hz(&self) -> f64 {
        self.sample_rate as f64 / METEOR_FFT_SIZE as f64
    }

    /// 1 フレームあたりの時間ステップ (秒)
    pub fn dt_sec(&self) -> f64 {
        METEOR_HOP_SIZE as f64 / self.sample_rate as f64
    }

    /// 指定局の中心周波数がカバー帯域内に収まっているか検証し、FFT ビン位置を返す
    /// (fftshift 後の配列 [0..METEOR_FFT_SIZE] におけるインデックス)
    pub fn station_shifted_bin(&self, freq_hz: f64) -> Option<usize> {
        let df = self.df_hz();
        let offset_bins = ((freq_hz - self.center_freq_hz) / df).round() as isize;
        let shifted = (METEOR_FFT_SIZE as isize / 2) + offset_bins;
        let margin = (AUDIO_FFT_SIZE / 2) as isize + 4;
        if shifted >= margin && shifted < (METEOR_FFT_SIZE as isize - margin) {
            Some(shifted as usize)
        } else {
            None
        }
    }
}

/// 流星エコーの物理分類
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum EchoClass {
    ShortUnderdense,
    LongOverdense,
    HeadEchoCandidate,
}

impl EchoClass {
    pub fn as_str(&self) -> &'static str {
        match self {
            EchoClass::ShortUnderdense => "SHORT_UNDERDENSE",
            EchoClass::LongOverdense => "LONG_OVERDENSE",
            EchoClass::HeadEchoCandidate => "HEAD_ECHO_CANDIDATE",
        }
    }
}

/// イベントのエンベロープ時系列 (フレネル振動・減衰曲線・ドップラー軌跡)
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MeteorEnvelope {
    pub t_rel_sec: Vec<f32>,
    pub snr_db: Vec<f32>,
    pub excess_snr_db: Vec<f32>,
    pub peak_offset_hz: Vec<f32>,
}

/// イベントの拡大ウォーターフォール (時間 × 周波数)
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MeteorWaterfall {
    pub t_rel_sec: Vec<f32>,
    pub freq_offset_hz: Vec<f32>,
    /// 行=時間フレーム, 列=周波数ビン (背景ノイズフロア基準の相対 dB)
    pub snr_grid_db: Vec<Vec<f32>>,
}

/// 検出された 1 流星エコーの完全記録
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MeteorEventRecord {
    pub event_id: String,
    pub detected_at_utc: String,
    pub peak_at_utc: String,
    pub station_id: String,
    pub station_name: String,
    pub callsign: String,
    pub nominal_freq_hz: f64,
    pub echo_class: EchoClass,
    pub duration_sec: f32,
    pub max_snr_db: f32,
    pub max_excess_snr_db: f32,
    pub baseline_floor_db: f32,
    pub peak_freq_hz: f64,
    pub peak_offset_hz: f32,
    pub doppler_span_hz: f32,
    pub doppler_drift_hz_per_sec: f32,
    pub audio_s3_key: String,
    pub audio_sample_rate: u32,
    pub audio_carrier_hz: f32,
    pub envelope: MeteorEnvelope,
    pub waterfall: MeteorWaterfall,
}

/// 10 分サマリ内の局別統計
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StationSummaryStats {
    pub station_id: String,
    pub station_name: String,
    pub callsign: String,
    pub nominal_freq_hz: f64,
    pub total_events: u32,
    pub short_underdense: u32,
    pub long_overdense: u32,
    pub head_echo_candidate: u32,
    pub avg_noise_floor_db: f32,
    pub max_snr_db: f32,
    pub freq_offset_hz: Vec<f32>,
    /// 1 秒ごとの Max-Hold 相対 SNR スペクトル (行=時刻, 列=周波数)
    pub rolling_waterfall_db: Vec<Vec<f32>>,
}

/// 10 分ごとの定期サマリ JSON
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MeteorSummaryRecord {
    pub summary_id: String,
    pub window_start_utc: String,
    pub window_end_utc: String,
    pub duration_sec: f64,
    pub center_freq_hz: f64,
    pub sample_rate: u32,
    pub total_frames: u64,
    pub t_rel_sec: Vec<f32>,
    pub stations: Vec<StationSummaryStats>,
}

/// 検出器から上位ランナーへ返す出力アーティファクト
#[derive(Debug)]
pub struct CompletedMeteorEvent {
    pub record: MeteorEventRecord,
    pub audio_pcm_i16: Vec<i16>,
    pub json_s3_key: String,
    pub audio_s3_key: String,
}

#[derive(Debug)]
pub struct CompletedMeteorSummary {
    pub record: MeteorSummaryRecord,
    pub json_s3_key: String,
}

#[derive(Debug, Default)]
pub struct FrameProcessOutput {
    pub events: Vec<CompletedMeteorEvent>,
    pub summary: Option<CompletedMeteorSummary>,
    pub station_floors: Vec<(String, f32)>,
}

/// 1 フレーム分の局内スライス情報
#[derive(Clone)]
struct BufferedFrame {
    timestamp: DateTime<Utc>,
    peak_snr_db: f32,
    excess_snr_db: f32,
    peak_offset_hz: f32,
    /// EVENT_WF_HALF_BINS*2+1 長の相対 SNR (dB)
    wf_row_db: Vec<f32>,
    /// 8 kHz オーディオホップ分 (AUDIO_HOP_SIZE サンプル)
    audio_samples: Vec<f32>,
    is_active: bool,
}

struct ActiveEventState {
    frames: Vec<BufferedFrame>,
    active_frame_count: usize,
    first_active_idx: usize,
    last_active_idx: usize,
    below_release_streak: usize,
}

/// 1 送信局分のステートフル検出器
struct StationDetector {
    station: MeteorStationConfig,
    shifted_center_bin: usize,
    unshifted_center_bin: isize,
    df_hz: f32,
    dt_sec: f32,

    // ベースライン推定リングバッファ
    baseline_peak_snrs: VecDeque<f32>,
    baseline_floors: VecDeque<f32>,
    frames_seen: u64,

    // オーディオ 50% オーバーラップ加算バッファ
    audio_overlap_tail: [f32; AUDIO_HOP_SIZE],

    // プリバッファ & アクティブイベント状態
    pre_buffer: VecDeque<BufferedFrame>,
    active_event: Option<ActiveEventState>,

    // 10 分サマリ集計用
    summary_total: u32,
    summary_short: u32,
    summary_long: u32,
    summary_head: u32,
    summary_floor_sum: f64,
    summary_floor_count: u64,
    summary_max_snr: f32,
    summary_col_max_buf: Vec<f32>,
    summary_col_frames: usize,
    summary_wf_cols: Vec<Vec<f32>>,
}

impl StationDetector {
    fn new(station: MeteorStationConfig, shifted_center_bin: usize, df_hz: f32, dt_sec: f32) -> Self {
        // fftshift 前の unshifted インデックス (0..N)
        let half = (METEOR_FFT_SIZE / 2) as isize;
        let unshifted_center_bin = (shifted_center_bin as isize - half).rem_euclid(METEOR_FFT_SIZE as isize);
        let summary_bins = SUMMARY_WF_HALF_BINS * 2 + 1;
        Self {
            station,
            shifted_center_bin,
            unshifted_center_bin,
            df_hz,
            dt_sec,
            baseline_peak_snrs: VecDeque::with_capacity(256),
            baseline_floors: VecDeque::with_capacity(256),
            frames_seen: 0,
            audio_overlap_tail: [0.0; AUDIO_HOP_SIZE],
            pre_buffer: VecDeque::with_capacity(96),
            active_event: None,
            summary_total: 0,
            summary_short: 0,
            summary_long: 0,
            summary_head: 0,
            summary_floor_sum: 0.0,
            summary_floor_count: 0,
            summary_max_snr: 0.0,
            summary_col_max_buf: vec![f32::NEG_INFINITY; summary_bins],
            summary_col_frames: 0,
            summary_wf_cols: Vec::with_capacity(640),
        }
    }

    fn reset_summary(&mut self) {
        self.summary_total = 0;
        self.summary_short = 0;
        self.summary_long = 0;
        self.summary_head = 0;
        self.summary_floor_sum = 0.0;
        self.summary_floor_count = 0;
        self.summary_max_snr = 0.0;
        for v in &mut self.summary_col_max_buf {
            *v = f32::NEG_INFINITY;
        }
        self.summary_col_frames = 0;
        self.summary_wf_cols.clear();
    }

    fn synthesize_audio_hop(
        &mut self,
        unshifted_spec: &[Complex32],
        audio_ifft: &Arc<dyn Fft<f32>>,
        frame_index: u64,
    ) -> Vec<f32> {
        let mut small = vec![Complex32::new(0.0, 0.0); AUDIO_FFT_SIZE];
        let half_audio = (AUDIO_FFT_SIZE / 2) as isize;

        // 周波数シフト量 (unshifted ビン単位)
        // src[unshifted_center + k] -> dst[(AUDIO_CARRIER_BIN + k) mod AUDIO_FFT_SIZE]
        let shift_bins = AUDIO_CARRIER_BIN as isize - self.unshifted_center_bin;
        // 50% オーバーラップ (H = N/2) における厳密位相連続化係数: (-1)^(frame_index * shift_bins)
        let phase_sign: f32 = if (frame_index & 1) == 1 && (shift_bins.abs() & 1) == 1 {
            -1.0
        } else {
            1.0
        };

        // 低域通過的に ±1.8 kHz (±115 ビン) だけ通すことで帯域外雑音を大幅に低減
        let pass_half: isize = 115;
        let n_big = METEOR_FFT_SIZE as isize;
        let n_small = AUDIO_FFT_SIZE as isize;
        for k in -pass_half..=pass_half {
            if k < -half_audio || k >= half_audio {
                continue;
            }
            let src_idx = (self.unshifted_center_bin + k).rem_euclid(n_big) as usize;
            let dst_idx = (AUDIO_CARRIER_BIN as isize + k).rem_euclid(n_small) as usize;
            small[dst_idx] = unshifted_spec[src_idx] * phase_sign;
        }

        audio_ifft.process(&mut small);

        // IFFT 正規化と 50% オーバーラップ加算 (Hann 窓 COLA: w[n] + w[n+H] = 1.0)
        let scale = 1.0 / (METEOR_FFT_SIZE as f32);
        let mut hop_out = Vec::with_capacity(AUDIO_HOP_SIZE);
        for i in 0..AUDIO_HOP_SIZE {
            let cur = small[i].re * scale;
            hop_out.push(self.audio_overlap_tail[i] + cur);
            self.audio_overlap_tail[i] = small[i + AUDIO_HOP_SIZE].re * scale;
        }
        hop_out
    }

    fn process_frame(
        &mut self,
        timestamp: DateTime<Utc>,
        frame_index: u64,
        shifted_psd_db: &[f32],
        unshifted_spec: &[Complex32],
        audio_ifft: &Arc<dyn Fft<f32>>,
        cfg: &MeteorMonitorConfig,
    ) -> (f32, Option<CompletedMeteorEvent>) {
        self.frames_seen += 1;

        // 1. 検出窓 (±1.5 kHz) からフロアとピークを算出
        let lo = self.shifted_center_bin - DETECT_HALF_BINS;
        let hi = self.shifted_center_bin + DETECT_HALF_BINS;
        let slice = &shifted_psd_db[lo..=hi];

        let floor_db = median_f32(slice);
        let mut peak_db = f32::NEG_INFINITY;
        let mut peak_rel_idx = DETECT_HALF_BINS;
        for (i, &val) in slice.iter().enumerate() {
            if val > peak_db {
                peak_db = val;
                peak_rel_idx = i;
            }
        }
        let peak_snr_db = peak_db - floor_db;
        let peak_offset_hz = (peak_rel_idx as isize - DETECT_HALF_BINS as isize) as f32 * self.df_hz;

        // 2. ベースライン超過 SNR と広帯域フロア跳ね上がり判定
        let baseline_peak_snr = if self.baseline_peak_snrs.len() >= 16 {
            median_deque(&self.baseline_peak_snrs)
        } else {
            9.2 // 193 ビン指数分布最大値の理論的中央値近傍
        };
        let baseline_floor = if self.baseline_floors.len() >= 16 {
            median_deque(&self.baseline_floors)
        } else {
            floor_db
        };

        let excess_snr_db = peak_snr_db - baseline_peak_snr;
        let floor_jump_db = floor_db - baseline_floor;

        // 3. 拡大ウォーターフォール行 (±1.0 kHz, 背景フロア基準相対 dB)
        let wf_lo = self.shifted_center_bin - EVENT_WF_HALF_BINS;
        let wf_hi = self.shifted_center_bin + EVENT_WF_HALF_BINS;
        let wf_row_db: Vec<f32> = shifted_psd_db[wf_lo..=wf_hi]
            .iter()
            .map(|&v| round1(v - floor_db))
            .collect();

        // 4. 10 分サマリ用 1 秒 Max-Hold 集約 (±593.75 Hz)
        let sum_lo = self.shifted_center_bin - SUMMARY_WF_HALF_BINS;
        let sum_hi = self.shifted_center_bin + SUMMARY_WF_HALF_BINS;
        for (dst, &val) in self
            .summary_col_max_buf
            .iter_mut()
            .zip(shifted_psd_db[sum_lo..=sum_hi].iter())
        {
            let rel = val - floor_db;
            if rel > *dst {
                *dst = rel;
            }
        }
        self.summary_col_frames += 1;
        if self.summary_col_frames >= SUMMARY_FRAMES_PER_COL {
            let col: Vec<f32> = self.summary_col_max_buf.iter().map(|&v| round1(v)).collect();
            self.summary_wf_cols.push(col);
            for v in &mut self.summary_col_max_buf {
                *v = f32::NEG_INFINITY;
            }
            self.summary_col_frames = 0;
        }
        self.summary_floor_sum += floor_db as f64;
        self.summary_floor_count += 1;
        if peak_snr_db > self.summary_max_snr {
            self.summary_max_snr = peak_snr_db;
        }

        // 5. 可聴化オーディオ 1 ホップ合成 (8 kHz)
        let audio_samples = self.synthesize_audio_hop(unshifted_spec, audio_ifft, frame_index);

        // 6. 検出ステートマシン (ウォームアップ 32 フレーム ≈ 1.0 秒以降で発火)
        let warmed_up = self.frames_seen > 32;
        let narrowband_ok = floor_jump_db < cfg.max_floor_jump_db;
        let is_trigger = warmed_up && narrowband_ok && excess_snr_db >= cfg.trigger_excess_db;
        let is_hold = warmed_up && narrowband_ok && excess_snr_db >= cfg.release_excess_db;

        let frame = BufferedFrame {
            timestamp,
            peak_snr_db,
            excess_snr_db,
            peak_offset_hz,
            wf_row_db,
            audio_samples,
            is_active: is_trigger || (self.active_event.is_some() && is_hold),
        };

        let mut completed: Option<CompletedMeteorEvent> = None;

        if let Some(mut ev) = self.active_event.take() {
            let cur_idx = ev.frames.len();
            if is_hold {
                ev.active_frame_count += 1;
                ev.last_active_idx = cur_idx;
                ev.below_release_streak = 0;
            } else {
                ev.below_release_streak += 1;
            }
            ev.frames.push(frame);

            let finished = ev.below_release_streak >= cfg.post_release_frames
                || ev.frames.len() >= cfg.max_event_frames;

            if finished {
                if ev.active_frame_count >= cfg.min_active_frames {
                    let event = self.finalize_event(ev, baseline_floor);
                    match event.record.echo_class {
                        EchoClass::ShortUnderdense => self.summary_short += 1,
                        EchoClass::LongOverdense => self.summary_long += 1,
                        EchoClass::HeadEchoCandidate => self.summary_head += 1,
                    }
                    self.summary_total += 1;
                    completed = Some(event);
                }
            } else {
                self.active_event = Some(ev);
            }
        } else {
            // 非アクティブ時はベースライン更新 (ただし明らかな単発スパイクは除外)
            if excess_snr_db < cfg.trigger_excess_db {
                if self.baseline_peak_snrs.len() >= 256 {
                    self.baseline_peak_snrs.pop_front();
                }
                self.baseline_peak_snrs.push_back(peak_snr_db);
                if self.baseline_floors.len() >= 256 {
                    self.baseline_floors.pop_front();
                }
                self.baseline_floors.push_back(floor_db);
            }

            if is_trigger {
                let mut frames: Vec<BufferedFrame> = self.pre_buffer.drain(..).collect();
                let first_idx = frames.len();
                frames.push(frame);
                self.active_event = Some(ActiveEventState {
                    frames,
                    active_frame_count: 1,
                    first_active_idx: first_idx,
                    last_active_idx: first_idx,
                    below_release_streak: 0,
                });
            } else {
                if self.pre_buffer.len() >= cfg.pre_buffer_frames {
                    self.pre_buffer.pop_front();
                }
                self.pre_buffer.push_back(frame);
            }
        }

        (floor_db, completed)
    }

    fn finalize_event(&self, ev: ActiveEventState, baseline_floor_db: f32) -> CompletedMeteorEvent {
        let t0 = ev.frames[ev.first_active_idx].timestamp;
        let active_slice = &ev.frames[ev.first_active_idx..=ev.last_active_idx];
        let duration_sec = ((ev.last_active_idx - ev.first_active_idx + 1) as f32) * self.dt_sec;

        let mut max_snr_db = f32::NEG_INFINITY;
        let mut max_excess_snr_db = f32::NEG_INFINITY;
        let mut peak_frame_idx = ev.first_active_idx;
        let mut peak_offset_hz = 0.0f32;

        // ドップラー偏移量と傾き (アクティブフレーム中で SNR が十分高い点から推定)
        let mut active_offsets: Vec<(f32, f32)> = Vec::new();
        for (rel_i, f) in active_slice.iter().enumerate() {
            if f.peak_snr_db > max_snr_db {
                max_snr_db = f.peak_snr_db;
                max_excess_snr_db = f.excess_snr_db;
                peak_frame_idx = ev.first_active_idx + rel_i;
                peak_offset_hz = f.peak_offset_hz;
            }
            if f.is_active {
                active_offsets.push((rel_i as f32 * self.dt_sec, f.peak_offset_hz));
            }
        }

        let (doppler_span_hz, doppler_drift_hz_per_sec) = compute_doppler_stats(&active_offsets);
        let echo_class = classify_echo(duration_sec, doppler_span_hz, doppler_drift_hz_per_sec);

        let peak_ts = ev.frames[peak_frame_idx].timestamp;
        let date_str = t0.format("%Y-%m-%d").to_string();
        let stamp_str = t0.format("%Y%m%d_%H%M%S_%3f").to_string();
        let event_id = format!("meteor_{}_{}", self.station.id, stamp_str);
        let json_s3_key = format!("meteor/{}/events/{}.json", date_str, event_id);
        let audio_s3_key = format!("meteor/{}/audio/{}.wav", date_str, event_id);

        // エンベロープ生成 (基準時刻 t = 0 は検出開始フレーム)
        let mut env_t = Vec::with_capacity(ev.frames.len());
        let mut env_snr = Vec::with_capacity(ev.frames.len());
        let mut env_excess = Vec::with_capacity(ev.frames.len());
        let mut env_offset = Vec::with_capacity(ev.frames.len());
        for (i, f) in ev.frames.iter().enumerate() {
            let t_rel = (i as isize - ev.first_active_idx as isize) as f32 * self.dt_sec;
            env_t.push(round3(t_rel));
            env_snr.push(round1(f.peak_snr_db));
            env_excess.push(round1(f.excess_snr_db));
            env_offset.push(round1(f.peak_offset_hz));
        }

        // ウォーターフォール生成 (長大イベントは最大 240 フレームへ Max-Hold 間引き)
        let max_wf_rows = 240usize;
        let step = ((ev.frames.len() + max_wf_rows - 1) / max_wf_rows).max(1);
        let mut wf_t = Vec::new();
        let mut wf_grid = Vec::new();
        let n_bins = EVENT_WF_HALF_BINS * 2 + 1;
        for chunk_start in (0..ev.frames.len()).step_by(step) {
            let chunk_end = (chunk_start + step).min(ev.frames.len());
            let t_rel = (chunk_start as isize - ev.first_active_idx as isize) as f32 * self.dt_sec;
            wf_t.push(round3(t_rel));
            let mut merged = vec![f32::NEG_INFINITY; n_bins];
            for f in &ev.frames[chunk_start..chunk_end] {
                for (dst, &src) in merged.iter_mut().zip(f.wf_row_db.iter()) {
                    if src > *dst {
                        *dst = src;
                    }
                }
            }
            wf_grid.push(merged);
        }
        let wf_freqs: Vec<f32> = (-(EVENT_WF_HALF_BINS as isize)..=(EVENT_WF_HALF_BINS as isize))
            .map(|k| round1(k as f32 * self.df_hz))
            .collect();

        // 可聴化 PCM オーディオ結合 & ノーマライズ (i16)
        let total_audio = ev.frames.len() * AUDIO_HOP_SIZE;
        let mut raw_audio = Vec::with_capacity(total_audio);
        let mut peak_abs = 1e-6f32;
        for f in &ev.frames {
            for &s in &f.audio_samples {
                let a = s.abs();
                if a > peak_abs {
                    peak_abs = a;
                }
                raw_audio.push(s);
            }
        }
        let norm_gain = (0.85 * i16::MAX as f32) / peak_abs;
        let audio_pcm_i16: Vec<i16> = raw_audio
            .into_iter()
            .map(|s| (s * norm_gain).clamp(i16::MIN as f32, i16::MAX as f32) as i16)
            .collect();

        let record = MeteorEventRecord {
            event_id,
            detected_at_utc: t0.to_rfc3339(),
            peak_at_utc: peak_ts.to_rfc3339(),
            station_id: self.station.id.clone(),
            station_name: self.station.name.clone(),
            callsign: self.station.callsign.clone(),
            nominal_freq_hz: self.station.freq_hz,
            echo_class,
            duration_sec: round3(duration_sec),
            max_snr_db: round1(max_snr_db),
            max_excess_snr_db: round1(max_excess_snr_db),
            baseline_floor_db: round1(baseline_floor_db),
            peak_freq_hz: self.station.freq_hz + peak_offset_hz as f64,
            peak_offset_hz: round1(peak_offset_hz),
            doppler_span_hz: round1(doppler_span_hz),
            doppler_drift_hz_per_sec: round1(doppler_drift_hz_per_sec),
            audio_s3_key: audio_s3_key.clone(),
            audio_sample_rate: AUDIO_SAMPLE_RATE,
            audio_carrier_hz: round1(AUDIO_CARRIER_BIN as f32 * self.df_hz),
            envelope: MeteorEnvelope {
                t_rel_sec: env_t,
                snr_db: env_snr,
                excess_snr_db: env_excess,
                peak_offset_hz: env_offset,
            },
            waterfall: MeteorWaterfall {
                t_rel_sec: wf_t,
                freq_offset_hz: wf_freqs,
                snr_grid_db: wf_grid,
            },
        };

        CompletedMeteorEvent {
            record,
            audio_pcm_i16,
            json_s3_key,
            audio_s3_key,
        }
    }

    fn build_summary_stats(&self) -> StationSummaryStats {
        let avg_floor = if self.summary_floor_count > 0 {
            (self.summary_floor_sum / self.summary_floor_count as f64) as f32
        } else {
            -50.0
        };
        let freq_offset_hz: Vec<f32> =
            (-(SUMMARY_WF_HALF_BINS as isize)..=(SUMMARY_WF_HALF_BINS as isize))
                .map(|k| round1(k as f32 * self.df_hz))
                .collect();

        StationSummaryStats {
            station_id: self.station.id.clone(),
            station_name: self.station.name.clone(),
            callsign: self.station.callsign.clone(),
            nominal_freq_hz: self.station.freq_hz,
            total_events: self.summary_total,
            short_underdense: self.summary_short,
            long_overdense: self.summary_long,
            head_echo_candidate: self.summary_head,
            avg_noise_floor_db: round1(avg_floor),
            max_snr_db: round1(self.summary_max_snr),
            freq_offset_hz,
            rolling_waterfall_db: self.summary_wf_cols.clone(),
        }
    }
}

/// 複数局を同時並列監視する流星 HRO DSP エンジン
pub struct MeteorDetectorEngine {
    pub config: MeteorMonitorConfig,
    fft_fwd: Arc<dyn Fft<f32>>,
    audio_ifft: Arc<dyn Fft<f32>>,
    hann_win: Vec<f32>,
    win_power_norm: f32,
    prev_half: Vec<Complex32>,
    has_prev_half: bool,
    frame_index: u64,
    detectors: Vec<StationDetector>,
    window_start_utc: Option<DateTime<Utc>>,
    window_frames: u64,
}

impl MeteorDetectorEngine {
    pub fn new(config: MeteorMonitorConfig) -> Self {
        let mut planner = FftPlanner::<f32>::new();
        let fft_fwd = planner.plan_fft_forward(METEOR_FFT_SIZE);
        let audio_ifft = planner.plan_fft_inverse(AUDIO_FFT_SIZE);

        let hann_win: Vec<f32> = (0..METEOR_FFT_SIZE)
            .map(|i| 0.5 * (1.0 - (2.0 * PI * i as f32 / METEOR_FFT_SIZE as f32).cos()))
            .collect();
        let win_power_norm: f32 = hann_win.iter().map(|w| w * w).sum::<f32>() * METEOR_FFT_SIZE as f32;

        let df_hz = config.df_hz() as f32;
        let dt_sec = config.dt_sec() as f32;
        let mut detectors = Vec::new();
        for st in &config.stations {
            if let Some(bin) = config.station_shifted_bin(st.freq_hz) {
                detectors.push(StationDetector::new(st.clone(), bin, df_hz, dt_sec));
            }
        }

        Self {
            config,
            fft_fwd,
            audio_ifft,
            hann_win,
            win_power_norm,
            prev_half: vec![Complex32::new(0.0, 0.0); METEOR_HOP_SIZE],
            has_prev_half: false,
            frame_index: 0,
            detectors,
            window_start_utc: None,
            window_frames: 0,
        }
    }

    pub fn active_station_count(&self) -> usize {
        self.detectors.len()
    }

    /// `rtl_sdr` からの生 uint8 I/Q バイト列 (`METEOR_HOP_SIZE * 2` = 65,536 バイト = 32ms) を処理
    pub fn process_raw_u8_hop(
        &mut self,
        raw_bytes: &[u8],
        timestamp: DateTime<Utc>,
    ) -> FrameProcessOutput {
        debug_assert_eq!(raw_bytes.len(), METEOR_HOP_SIZE * 2);
        let mut iq_hop = Vec::with_capacity(METEOR_HOP_SIZE);
        for pair in raw_bytes.chunks_exact(2) {
            let i = (pair[0] as f32 - 127.5) / 127.5;
            let q = (pair[1] as f32 - 127.5) / 127.5;
            iq_hop.push(Complex32::new(i, q));
        }
        self.process_complex_hop(&iq_hop, timestamp)
    }

    /// 複素 I/Q 1 ホップ (`METEOR_HOP_SIZE` サンプル) を 50% オーバーラップ FFT で解析
    pub fn process_complex_hop(
        &mut self,
        iq_hop: &[Complex32],
        timestamp: DateTime<Utc>,
    ) -> FrameProcessOutput {
        let mut out = FrameProcessOutput::default();
        if iq_hop.len() != METEOR_HOP_SIZE {
            return out;
        }
        if !self.has_prev_half {
            self.prev_half.copy_from_slice(iq_hop);
            self.has_prev_half = true;
            self.window_start_utc = Some(timestamp);
            return out;
        }

        if self.window_start_utc.is_none() {
            self.window_start_utc = Some(timestamp);
        }

        // DC オフセット除去 + Hann 窓適用 (prev_half + iq_hop の 65,536 サンプル)
        let mut mean_re = 0.0f32;
        let mut mean_im = 0.0f32;
        for c in self.prev_half.iter().chain(iq_hop.iter()) {
            mean_re += c.re;
            mean_im += c.im;
        }
        let inv_n = 1.0 / METEOR_FFT_SIZE as f32;
        let dc = Complex32::new(mean_re * inv_n, mean_im * inv_n);

        let mut buf = Vec::with_capacity(METEOR_FFT_SIZE);
        for (i, &c) in self.prev_half.iter().enumerate() {
            buf.push((c - dc) * self.hann_win[i]);
        }
        for (i, &c) in iq_hop.iter().enumerate() {
            buf.push((c - dc) * self.hann_win[METEOR_HOP_SIZE + i]);
        }
        self.prev_half.copy_from_slice(iq_hop);

        // 65536 点 FFT (unshifted)
        self.fft_fwd.process(&mut buf);

        // fftshift 済み PSD (dB) を構築
        let half = METEOR_FFT_SIZE / 2;
        let mut shifted_psd_db = vec![0.0f32; METEOR_FFT_SIZE];
        let norm = self.win_power_norm;
        for i in 0..METEOR_FFT_SIZE {
            let src = (i + half) % METEOR_FFT_SIZE;
            let p = buf[src].norm_sqr() / norm + 1e-20;
            shifted_psd_db[i] = 10.0 * p.log10();
        }

        let frame_idx = self.frame_index;
        self.frame_index += 1;
        self.window_frames += 1;

        for det in &mut self.detectors {
            let (floor_db, maybe_event) = det.process_frame(
                timestamp,
                frame_idx,
                &shifted_psd_db,
                &buf,
                &self.audio_ifft,
                &self.config,
            );
            out.station_floors.push((det.station.id.clone(), floor_db));
            if let Some(ev) = maybe_event {
                out.events.push(ev);
            }
        }

        // 定期サマリ (デフォルト 10 分) のフラッシュ判定
        if let Some(start_utc) = self.window_start_utc {
            let elapsed = (timestamp - start_utc).num_milliseconds() as f64 / 1000.0;
            if elapsed >= self.config.summary_interval_sec {
                out.summary = Some(self.flush_summary(timestamp));
            }
        }

        out
    }

    /// 現在の 10 分集計ウィンドウをサマリ JSON として確定しリセット
    pub fn flush_summary(&mut self, now_utc: DateTime<Utc>) -> CompletedMeteorSummary {
        let start_utc = self.window_start_utc.unwrap_or(now_utc);
        let duration_sec = ((now_utc - start_utc).num_milliseconds() as f64 / 1000.0).max(0.0);
        let date_str = now_utc.format("%Y-%m-%d").to_string();
        let stamp_str = now_utc.format("%Y%m%d_%H%M%S").to_string();
        let summary_id = format!("summary_{}", stamp_str);
        let json_s3_key = format!("meteor/{}/summaries/{}.json", date_str, summary_id);

        let stations: Vec<StationSummaryStats> = self
            .detectors
            .iter()
            .map(|d| d.build_summary_stats())
            .collect();
        let col_count = stations
            .first()
            .map(|s| s.rolling_waterfall_db.len())
            .unwrap_or(0);
        let col_dt = (SUMMARY_FRAMES_PER_COL as f32) * (self.config.dt_sec() as f32);
        let t_rel_sec: Vec<f32> = (0..col_count).map(|i| round1(i as f32 * col_dt)).collect();

        let record = MeteorSummaryRecord {
            summary_id,
            window_start_utc: start_utc.to_rfc3339(),
            window_end_utc: now_utc.to_rfc3339(),
            duration_sec: (duration_sec * 10.0).round() / 10.0,
            center_freq_hz: self.config.center_freq_hz,
            sample_rate: self.config.sample_rate,
            total_frames: self.window_frames,
            t_rel_sec,
            stations,
        };

        for d in &mut self.detectors {
            d.reset_summary();
        }
        self.window_start_utc = Some(now_utc);
        self.window_frames = 0;

        CompletedMeteorSummary {
            record,
            json_s3_key,
        }
    }
}

/// イベントの JSON と可聴 WAV をローカル一時ディレクトリへ書き出す
pub fn write_event_artifacts(
    meteor_spool_dir: &Path,
    event: &CompletedMeteorEvent,
) -> Result<(PathBuf, PathBuf)> {
    fs::create_dir_all(meteor_spool_dir)?;
    let json_path = meteor_spool_dir.join(format!("{}.json", event.record.event_id));
    let wav_path = meteor_spool_dir.join(format!("{}.wav", event.record.event_id));

    let json_bytes = serde_json::to_vec(&event.record)
        .context("流星イベント JSON のシリアライズに失敗")?;
    fs::write(&json_path, json_bytes)
        .with_context(|| format!("流星イベント JSON の書き出しに失敗: {:?}", json_path))?;

    let data_bytes = (event.audio_pcm_i16.len() * 2) as u32;
    let header = create_wav_header(AUDIO_SAMPLE_RATE, data_bytes);
    let mut f = File::create(&wav_path)
        .with_context(|| format!("流星イベント WAV の作成に失敗: {:?}", wav_path))?;
    f.write_all(&header)?;
    let mut pcm_bytes = Vec::with_capacity(data_bytes as usize);
    for &sample in &event.audio_pcm_i16 {
        pcm_bytes.extend_from_slice(&sample.to_le_bytes());
    }
    f.write_all(&pcm_bytes)?;
    f.flush()?;

    Ok((json_path, wav_path))
}

/// 10 分サマリ JSON をローカル一時ディレクトリへ書き出す
pub fn write_summary_artifact(
    meteor_spool_dir: &Path,
    summary: &CompletedMeteorSummary,
) -> Result<PathBuf> {
    fs::create_dir_all(meteor_spool_dir)?;
    let json_path = meteor_spool_dir.join(format!("{}.json", summary.record.summary_id));
    let json_bytes = serde_json::to_vec(&summary.record)
        .context("流星サマリ JSON のシリアライズに失敗")?;
    fs::write(&json_path, json_bytes)
        .with_context(|| format!("流星サマリ JSON の書き出しに失敗: {:?}", json_path))?;
    Ok(json_path)
}

/// `rtl_sdr` 標準出力ストリーミング用引数を構築
pub fn build_meteor_rtl_sdr_args(cfg: &MeteorMonitorConfig) -> Vec<String> {
    vec![
        "-f".to_string(),
        format!("{:.0}", cfg.center_freq_hz),
        "-s".to_string(),
        cfg.sample_rate.to_string(),
        "-g".to_string(),
        format!("{:.1}", cfg.rtl_gain),
        "-".to_string(),
    ]
}

/// テスト・モック用の合成流星 I/Q ストリーム生成器 (大津局に周期的な流星エコーを注入)
pub fn generate_synthetic_meteor_hop(
    cfg: &MeteorMonitorConfig,
    hop_index: u64,
    prng_seed: &mut u64,
) -> Vec<Complex32> {
    let mut out = Vec::with_capacity(METEOR_HOP_SIZE);
    let fs = cfg.sample_rate as f64;
    let t_start = (hop_index as f64 * METEOR_HOP_SIZE as f64) / fs;
    let target_offset_hz = cfg
        .stations
        .first()
        .map(|s| s.freq_hz - cfg.center_freq_hz)
        .unwrap_or(22_000.0);

    // 10 秒周期の 2.5〜3.3 秒にアンダーデンス流星を合成
    let cycle_t = t_start % 10.0;
    let in_echo = (2.5..=3.3).contains(&cycle_t);
    let echo_age = (cycle_t - 2.5).max(0.0);

    for n in 0..METEOR_HOP_SIZE {
        let t = t_start + (n as f64) / fs;
        let (ni, nq) = next_gaussian(prng_seed, 0.08);
        let mut re = ni;
        let mut im = nq;
        if in_echo {
            let amp = (0.04 * (-(echo_age + n as f64 / fs) / 0.35).exp()) as f32;
            let phase = 2.0 * std::f64::consts::PI * (target_offset_hz - 40.0) * t;
            re += amp * phase.cos() as f32;
            im += amp * phase.sin() as f32;
        }
        out.push(Complex32::new(re, im));
    }
    out
}

fn next_gaussian(seed: &mut u64, sigma: f32) -> (f32, f32) {
    let mut next_u = || -> f32 {
        *seed ^= *seed >> 12;
        *seed ^= *seed << 25;
        *seed ^= *seed >> 27;
        let v = seed.wrapping_mul(0x2545_f491_4f6c_dd1d);
        (((v >> 40) as f32) / 16_777_216.0).max(1e-7)
    };
    let u1 = next_u();
    let u2 = next_u();
    let r = (-2.0 * u1.ln()).sqrt() * sigma;
    let theta = 2.0 * PI * u2;
    (r * theta.cos(), r * theta.sin())
}

fn classify_echo(duration_sec: f32, doppler_span_hz: f32, doppler_drift_hz_per_sec: f32) -> EchoClass {
    if doppler_span_hz >= 120.0 && doppler_drift_hz_per_sec.abs() >= 150.0 {
        EchoClass::HeadEchoCandidate
    } else if duration_sec >= 1.5 {
        EchoClass::LongOverdense
    } else {
        EchoClass::ShortUnderdense
    }
}

fn compute_doppler_stats(points: &[(f32, f32)]) -> (f32, f32) {
    if points.len() < 2 {
        return (0.0, 0.0);
    }
    let mut f_min = f32::INFINITY;
    let mut f_max = f32::NEG_INFINITY;
    let mut sum_t = 0.0f64;
    let mut sum_f = 0.0f64;
    for &(t, f) in points {
        if f < f_min {
            f_min = f;
        }
        if f > f_max {
            f_max = f;
        }
        sum_t += t as f64;
        sum_f += f as f64;
    }
    let n = points.len() as f64;
    let mean_t = sum_t / n;
    let mean_f = sum_f / n;
    let mut num = 0.0f64;
    let mut den = 0.0f64;
    for &(t, f) in points {
        let dt = t as f64 - mean_t;
        num += dt * (f as f64 - mean_f);
        den += dt * dt;
    }
    let slope = if den > 1e-9 { (num / den) as f32 } else { 0.0 };
    ((f_max - f_min).max(0.0), slope)
}

fn median_f32(vals: &[f32]) -> f32 {
    if vals.is_empty() {
        return 0.0;
    }
    let mut copy: Vec<f32> = vals.to_vec();
    let mid = copy.len() / 2;
    copy.select_nth_unstable_by(mid, |a, b| a.total_cmp(b));
    copy[mid]
}

fn median_deque(vals: &VecDeque<f32>) -> f32 {
    if vals.is_empty() {
        return 0.0;
    }
    let mut copy: Vec<f32> = vals.iter().copied().collect();
    let mid = copy.len() / 2;
    copy.select_nth_unstable_by(mid, |a, b| a.total_cmp(b));
    copy[mid]
}

fn round1(v: f32) -> f32 {
    if v.is_finite() {
        (v * 10.0).round() / 10.0
    } else {
        0.0
    }
}

fn round3(v: f32) -> f32 {
    if v.is_finite() {
        (v * 1000.0).round() / 1000.0
    } else {
        0.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Duration as ChronoDuration;

    #[test]
    fn test_default_53mhz_stations_all_in_band() {
        let cfg = MeteorMonitorConfig::default();
        assert_eq!(cfg.stations.len(), 4);
        for st in &cfg.stations {
            assert!(
                cfg.station_shifted_bin(st.freq_hz).is_some(),
                "station {} ({} Hz) out of band",
                st.id,
                st.freq_hz
            );
        }
    }

    #[test]
    fn test_parse_stations_env_custom_and_fallback() {
        let parsed = parse_stations_env("tobetsu:当別:JR8YPC:50480000:840:8,fukushima:福島:50027000");
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0].id, "tobetsu");
        assert_eq!(parsed[0].callsign, "JR8YPC");
        assert_eq!(parsed[1].id, "fukushima");
        assert_eq!(parsed[1].freq_hz, 50_027_000.0);

        let fallback = parse_stations_env("invalid");
        assert_eq!(fallback.len(), 4);
    }

    #[test]
    fn test_detects_underdense_and_overdense_and_head_echo() {
        let mut cfg = MeteorMonitorConfig::default();
        cfg.stations = vec![default_53mhz_stations()[0].clone()]; // 大津 53.372 MHz (+22 kHz)
        cfg.post_release_frames = 8;
        cfg.pre_buffer_frames = 10;
        let mut engine = MeteorDetectorEngine::new(cfg.clone());

        let base_ts = Utc::now();
        let fs = cfg.sample_rate as f64;
        let offset_hz = 22_000.0; // 53.372 - 53.350 MHz
        let mut seed = 0x1234_5678_9abc_def0u64;
        let mut detected = Vec::new();

        // 160 ホップ (= 5.12 秒) の合成ストリームを投入
        // ホップ 50..62 (0.38s): アンダーデンス・エコー (+15 Hz)
        // ホップ 85..100 (0.48s): ヘッドエコー (+400 Hz -> -200 Hz 急掃引)
        let mut phase_head = 0.0f64;
        for hop in 0..160u64 {
            let t0 = (hop as f64 * METEOR_HOP_SIZE as f64) / fs;
            let mut buf = Vec::with_capacity(METEOR_HOP_SIZE);
            for n in 0..METEOR_HOP_SIZE {
                let t = t0 + n as f64 / fs;
                let (ni, nq) = next_gaussian(&mut seed, 0.05);
                let mut re = ni;
                let mut im = nq;

                if (50..62).contains(&hop) {
                    let p = 2.0 * std::f64::consts::PI * (offset_hz + 15.625) * t;
                    re += 0.03 * p.cos() as f32;
                    im += 0.03 * p.sin() as f32;
                } else if (85..100).contains(&hop) {
                    let frac = ((hop - 85) as f64 * METEOR_HOP_SIZE as f64 + n as f64)
                        / (15.0 * METEOR_HOP_SIZE as f64);
                    let inst_freq = offset_hz + 400.0 - 600.0 * frac;
                    phase_head += 2.0 * std::f64::consts::PI * inst_freq / fs;
                    re += 0.04 * phase_head.cos() as f32;
                    im += 0.04 * phase_head.sin() as f32;
                }
                buf.push(Complex32::new(re, im));
            }
            let ts = base_ts + ChronoDuration::milliseconds((hop * 32) as i64);
            let res = engine.process_complex_hop(&buf, ts);
            detected.extend(res.events);
        }

        assert_eq!(detected.len(), 2, "2 つの流星エコーが検出されるべき");
        assert_eq!(detected[0].record.echo_class, EchoClass::ShortUnderdense);
        assert!(detected[0].record.max_snr_db > 15.0);
        assert!(!detected[0].audio_pcm_i16.is_empty());

        assert_eq!(detected[1].record.echo_class, EchoClass::HeadEchoCandidate);
        assert!(detected[1].record.doppler_span_hz >= 200.0);
        assert!(detected[1].record.doppler_drift_hz_per_sec < -200.0);
    }

    #[test]
    fn test_audio_phase_continuity_pure_tone() {
        // 純粋な搬送波 (+22,000 Hz) を入れたとき、8 kHz 可聴化出力が 812.5 Hz 単一トーンになり
        // 31.25 Hz のホップ境界アーティファクトが出ないことを検証
        let mut cfg = MeteorMonitorConfig::default();
        cfg.stations = vec![default_53mhz_stations()[0].clone()];
        cfg.post_release_frames = 4;
        cfg.pre_buffer_frames = 4;
        let mut engine = MeteorDetectorEngine::new(cfg.clone());
        let fs = cfg.sample_rate as f64;
        let offset_hz = 22_000.0;
        let base_ts = Utc::now();
        let mut seed = 0xdead_beef_cafe_babeu64;
        let mut events = Vec::new();

        for hop in 0..90u64 {
            let t0 = (hop as f64 * METEOR_HOP_SIZE as f64) / fs;
            let mut buf = Vec::with_capacity(METEOR_HOP_SIZE);
            for n in 0..METEOR_HOP_SIZE {
                let t = t0 + n as f64 / fs;
                let (ni, nq) = next_gaussian(&mut seed, 0.01);
                let mut re = ni;
                let mut im = nq;
                if (45..65).contains(&hop) {
                    let p = 2.0 * std::f64::consts::PI * offset_hz * t;
                    re += 0.25 * p.cos() as f32;
                    im += 0.25 * p.sin() as f32;
                }
                buf.push(Complex32::new(re, im));
            }
            let ts = base_ts + ChronoDuration::milliseconds((hop * 32) as i64);
            events.extend(engine.process_complex_hop(&buf, ts).events);
        }

        assert_eq!(events.len(), 1);
        let pcm = &events[0].audio_pcm_i16;
        // 中央付近 2048 サンプルで FFT し、812.5 Hz (ビン 208) が支配的であることを確認
        let start = pcm.len() / 2 - 1024;
        let n_check = 2048usize;
        let mut planner = FftPlanner::<f32>::new();
        let fft = planner.plan_fft_forward(n_check);
        let mut sig: Vec<Complex32> = pcm[start..start + n_check]
            .iter()
            .enumerate()
            .map(|(i, &s)| {
                let w = 0.5 * (1.0 - (2.0 * PI * i as f32 / n_check as f32).cos());
                Complex32::new((s as f32 / 32768.0) * w, 0.0)
            })
            .collect();
        fft.process(&mut sig);
        let mut best_bin = 0usize;
        let mut best_mag = 0.0f32;
        for (i, c) in sig.iter().take(n_check / 2).enumerate() {
            let m = c.norm_sqr();
            if m > best_mag {
                best_mag = m;
                best_bin = i;
            }
        }
        let detected_hz = best_bin as f32 * (AUDIO_SAMPLE_RATE as f32 / n_check as f32);
        assert!(
            (detected_hz - 812.5).abs() < 10.0,
            "expected ~812.5 Hz tone, got {} Hz",
            detected_hz
        );
    }

    #[test]
    fn test_broadband_impulse_noise_rejected() {
        let mut cfg = MeteorMonitorConfig::default();
        cfg.stations = vec![default_53mhz_stations()[0].clone()];
        let mut engine = MeteorDetectorEngine::new(cfg.clone());
        let base_ts = Utc::now();
        let mut seed = 0x55aa_55aa_1122_3344u64;
        let mut events = Vec::new();

        // 100 ホップのうち 50..55 で広帯域ノイズが一斉に +15 dB 跳ね上がるケース
        for hop in 0..100u64 {
            let sigma = if (50..55).contains(&hop) { 0.35 } else { 0.05 };
            let mut buf = Vec::with_capacity(METEOR_HOP_SIZE);
            for _ in 0..METEOR_HOP_SIZE {
                let (ni, nq) = next_gaussian(&mut seed, sigma);
                buf.push(Complex32::new(ni, nq));
            }
            let ts = base_ts + ChronoDuration::milliseconds((hop * 32) as i64);
            events.extend(engine.process_complex_hop(&buf, ts).events);
        }
        assert!(events.is_empty(), "広帯域インパルス雑音は流星として誤検知されないべき");
    }
}
