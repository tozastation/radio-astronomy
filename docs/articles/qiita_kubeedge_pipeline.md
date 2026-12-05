---
title: 【ベランダ電波観測所 #3】KubeEdge で衛星電波の自動解析パイプラインを組む
tags: kubernetes kubeedge SDR Rust KEDA
author: tozastation
slide: false
---
## はじめに

こんにちは、戸澤（@tozastation）です！  
宇宙が好きで、自宅のベランダから個人で電波天文学や人工衛星の観測を行う「ベランダ電波観測所」プロジェクトを進めています。

本プロジェクトの開発には AI エージェントの Antigravity（Orchestrator を利用し、Neon Medium と Hydrogen High を使い分け）を活用しています。まずは動かして形にしつつ、やったことを後から自分で深掘りして理解し直すための記録として、この記事やリポジトリにまとめています。

ソースコードや Kubernetes マニフェストはすべて GitHub に公開しています。  
[tozastation/radio-astronomy (GitHub)](https://github.com/tozastation/radio-astronomy)

---

## 前回の振り返りと今回の課題

これまでの歩みは次のとおりです。
- 第1弾: [【ベランダ電波観測所 #1】RTL-SDR Blog V4 と WSL2 で電波を受信する](https://qiita.com/tozastation/items/d875aa90dc07ee06ce29)
- 第2弾: [【ベランダ電波観測所 #2】KubeEdge×SDR で衛星電波を自動追尾する](https://qiita.com/tozastation/items/8a1ca95fe3280e19138b)

第2弾では、GPD Pocket3（Ubuntu 26.04 LTS）上で k3s（CloudCore）と KubeEdge（EdgeCore）を 1 台に同居させ、頭上を通過する人工衛星（ISS や CubeSat 等）を SGP4 軌道予測で自動追尾するエッジ観測環境を組みました。

しかし、連続稼働を続ける中で、小型エッジ端末を安定運用するうえで避けて通れない 3 つの課題が見えてきました。

1. **Python 製エッジ観測コンテナのメモリ消費**（常時約 100 MiB）: SGP4 軌道計算、SDR 受信、FFT ドップラー追尾を Python で常駐させるとメモリ消費が大きく、GC（ガベージコレクション）による一瞬の停止や受信バッファ詰まりのリスクが伴います。
2. **広帯域録音によるストレージ容量の圧迫**: 2.4 MSPS（1 秒間に 240 万回サンプリング）の生データをそのまま保存すると、数分の通過だけでストレージを大きく圧迫してしまいます。
3. **エッジ側で「観測」と「重い解析」を同居させる限界**: **パケット復号**（受信した電波波形から 0/1 のデジタルデータを取り出し文字や数値へ復元する処理）や**スペクトログラム**（横軸に時間、縦軸に周波数、色の濃淡で電波の強さを描く 2 次元ヒートマップ）の描画は瞬間的に CPU とメモリ（150〜200 MiB）を消費するため、受信処理と同じ場所で同時に動かすと電波の取りこぼしに繋がります。

### どれくらいデータ量が減るのか（2.4 MSPS → 48 kHz の計算）

サンプリングレートを絞ることで保存データ量がどれだけ減るかは、次のデータレート計算式で確認できます。

```math
\text{データレート} = f_s \times b
```

| 記号 | 意味 | 単位 |
| :--- | :--- | :--- |
| $f_s$ | サンプリングレート（1 秒あたりに電波を計測する回数） | $\text{samples/s}$（Hz / SPS） |
| $b$ | 1 サンプルあたりのデータ量 | $\text{bytes/sample}$ |

- **式の意味**: 「1 秒間に何回記録するか」×「1 回あたり何バイト使うか」の掛け算で、毎秒溜まるデータサイズが決まります。必要な信号帯域だけに絞り込めば、その倍率どおりにディスク消費も減らせます。
- **具体数値の比較**（**10 進 SI 単位換算**: $1\,\text{KB} = 1,000\,\text{B}$。メモリの MiB＝1,024 進と区別）:
  - **2.4 MSPS の 8-bit I/Q 生データ**（電波の振幅だけでなく波の位相＝タイミングのズレも丸ごと記録するため、直交する 2 つの波—同相成分 In-phase の $I$ と $90^\circ$ ずれた直交成分 Quadrature の $Q$—を複素数 $I + jQ$ のペアで表す形式。$I$ と $Q$ 各 1 byte で合計 $b = 2\,\text{bytes/sample}$）:

```math
2.4 \times 10^6 \times 2 = 4.8\,\text{MB/s} \approx 288\,\text{MB/分} \text{（5 分の通過で約 1.44 GB）}
```

  - **48 kHz の 16-bit モノラル WAV**（復調後の 1 チャネル音声を無圧縮で保存する標準コンテナ形式。1 サンプルあたり $b = 2\,\text{bytes/sample}$）:

```math
48 \times 10^3 \times 2 = 96\,\text{KB/s} \approx 5.76\,\text{MB/分} \text{（5 分の通過で約 28.8 MB）}
```

どちらも 1 サンプルあたり 2 バイトですが、サンプリングレートを $2.4 \times 10^6 \rightarrow 4.8 \times 10^4$ へ絞り込むだけで、データ量は **ちょうど $1/50$** に抑えられます。

```text
          Q（直交成分 / sin: 1 byte）
          ▲
          │      ● サンプル点 (I, Q) = I + jQ
          │    ╱ │
          │  ╱   │ ← 原点からの長さが「振幅」
          │╱ φ   │ ← 角度 φ が「位相（波のタイミング）」
──────────┼──────┴────────► I（同相成分 / cos: 1 byte）
          │
```

```mermaid
xychart-beta
    title "5 分間の衛星通過で発生する録音データ量の比較（1/50 削減）"
    x-axis "録音方式" ["2.4 MSPS 8-bit I/Q", "48 kHz 16-bit WAV"]
    y-axis "5 分間のデータ量 [MB]" 0 --> 1500
    bar [1440, 28.8]
```

そこで今回は「**エッジは Rust 製アプリでデータ収集に専念させ（実測 3.8 MiB）、S3 を境界として重い解析は衛星が来たときだけ 0 → 1 で起動（0-scale）する**」イベント駆動パイプラインへ刷新しました。

---

## 1. システム構成と Before / After

### Before（#2 の構成）: 単一観測コンテナ＋メトリクス監視
Python 製の観測コンテナが常駐し、音声をローカルに溜め込むだけの構成でした。

```mermaid
flowchart TB
    subgraph Host["GPD Pocket3 (Ubuntu 26.04 LTS / 192.168.68.66)"]
        subgraph EdgeSide["エッジ観測ノード (gpd-pocket3-edge / KubeEdge)"]
            RTLSDR["RTL-SDR Blog V4<br/>(USB 直結)"]
            TrackerOld["satellite-tracker (Python)<br/>・メモリ常時 100MiB 消費<br/>・音声をローカル蓄積"]
            RTLSDR --> TrackerOld
        end
        subgraph CloudSide["コントロールプレーン (tozastation-g1621-02 / k3s)"]
            Prometheus["Prometheus & Grafana (:30080)<br/>(メトリクス監視のみ)"]
            TrackerOld -.->|"メトリクス収集 (:9100)"| Prometheus
        end
    end
```

### After（#3 の構成）: 省メモリエッジ＋イベント駆動 0-scale パイプライン
エッジ側を Rust へ書き換え、クラスタ側に Garage S3・Temporal・KEDA を配備して、受信から解析・片付けまでを自動でつなぎました。

```mermaid
flowchart TB
    subgraph Host["GPD Pocket3 (Ubuntu 26.04 LTS / 192.168.68.66)"]
        subgraph EdgeSide["エッジ観測ノード (gpd-pocket3-edge / KubeEdge)"]
            RTLSDR["RTL-SDR Blog V4 (USB 直結)"]
            TrackerNew["satellite-tracker-rs (Rust)<br/>実測 3.8MiB / CPU 0.8m (約96%削減)<br/>通過時のみ SDR 起動・48kHz WAV 保存"]
            Proxy["metrics-proxy (DaemonSet)<br/>cAdvisor :10350 中継"]
            RTLSDR --> TrackerNew
        end

        subgraph CloudSide["クラスタ・解析基盤 (tozastation-g1621-02 / k3s)"]
            Garage["Garage S3 (:3900)<br/>実測 3MiB / 音声・解析結果保存"]
            Viewer["satellite-viewer (:30088)<br/>ダッシュボード & KEDA API ハブ"]
            Temporal["Temporal Server (:7233)<br/>ワークフロー管理 (SQLite 内包)"]
            KEDA["KEDA Operator v2.20.0<br/>0-scale オートスケーラー"]
            Worker["satellite-analyzer-worker<br/>普段 0 / 解析時のみ 1 replica"]
            Prometheus["Prometheus & Grafana (:30080)"]

            TrackerNew -->|"1. WAV アップロード"| Garage
            Garage -.->|"2. 未解析ファイルを検知"| Viewer
            Viewer -->|"3. ワークフロー開始"| Temporal
            Temporal -->|"4. キュー/API 監視"| KEDA
            KEDA -->|"5. 0 → 1 起動"| Worker
            Worker -->|"6. 解析・保存・元 WAV 削除"| Garage
            Proxy -.->|"メトリクス"| Prometheus
        end
    end
```

| コンポーネント | 配置ノード | #2 (前回) | #3 (今回) | 役割と特徴 |
| :--- | :--- | :--- | :--- | :--- |
| `satellite-tracker-rs` | EdgeCore | Python (約 100MiB) | Rust (実測 3.8MiB) | 衛星追尾・SDR 受信・48kHz WAV 保存・通過時のみ起動 |
| `garage` | CloudCore | なし（ローカル蓄積） | Garage S3 (実測 3MiB) | 軽量な S3 互換ストレージ。音声の一時保管と成果物保存 |
| `temporal` | CloudCore | なし | Temporal Server | 耐障害性に優れたワークフローエンジン。中断時の自動再開 |
| `keda` | CloudCore | なし | KEDA v2.20.0 | イベント駆動オートスケーラー。解析ワーカーの 0 ↔ 1 制御 |
| `satellite-analyzer` | CloudCore | なし | Python / direwolf | 解析ワーカー（普段は 0 台）。復調とスペクトログラム描画（`direwolf` はアマチュア無線や ISS のデジタルパケット通信 APRS / AX.25 を音声波形から復調・デコードするオープンソースのパケットモデム） |
| `satellite-viewer` | CloudCore | なし（CLI ログ） | Python (実測 40MiB) | 観測ダッシュボード ＆ KEDA 用未処理件数 API ハブ |
| `metrics-proxy` | EdgeCore | なし | Python DaemonSet | KubeEdge の cAdvisor（:10350）をクラスタ内へ HTTP 中継 |

---

## 2. 主要テクノロジーの選定理由と S3 境界設計

UMPC 単体（メモリ 16GB）でも無理なく常時稼働できるよう、一般的な定番構成ではなくエッジ向けの軽量ツールを選びました。

| 役割 | 一般的な定番構成 | 本プロジェクトの採用 | 選定した主な理由 |
| :--- | :--- | :--- | :--- |
| S3 ストレージ | MinIO (起動時 150〜250 MiB 以上) | **Garage S3** (実測 3 MiB) | Rust 製・SQLite 内包で外部 DB 不要。boto3 や AWS CLI がそのまま使える |
| ワークフロー | cron / シェルスクリプトの連鎖 | **Temporal** | 処理途中でワーカーが落ちても、成功ステップの直後から自動再開できる |
| スケーリング | Kubernetes 標準 HPA | **KEDA** | CPU/メモリではなく「未処理ファイルの有無」で 0 ↔ 1 起動ができる |

```mermaid
xychart-beta
    title "常駐メモリ消費の比較（MiB・低いほど軽量）"
    x-axis ["Python 観測", "Rust 観測 (採用)", "MinIO (初期値)", "Garage S3 (採用)"]
    y-axis "メモリ消費 [MiB]" 0 --> 220
    bar [100, 3.8, 200, 3]
```

- **Garage S3**（[公式サイト](https://garagehq.opera.software/) / [GitHub: dxflrs/garage](https://github.com/dxflrs/garage)）: エッジや小規模分散環境向けに Rust で書かれた S3 互換ストレージです。メタデータを内部の SQLite で持つため別 DB を立てる必要がなく、Rust の `aws-sdk-s3` や Python の `boto3` からそのまま利用できます。
- **Temporal**（[公式サイト](https://temporal.io/) / [GitHub: temporalio/temporal](https://github.com/temporalio/temporal)）: 実行状態（ステート・リトライ・タイマー）を永続化する耐久実行（Durable Execution）基盤です。「WAV 取得 → 解析 → 画像保存 → 元 WAV 削除」の途中でワーカーが落ちても、途中から自動でやり直してくれます。
- **KEDA**（[公式サイト](https://keda.sh/) / [GitHub: kedacore/keda](https://github.com/kedacore/keda)）: 衛星がベランダ上空を通過するのは 1 日に数回（各 5〜10 分程度）で、95% 以上は待機時間です。KEDA を使って普段は解析ワーカーを `replicas: 0` に落とし、未処理ファイルが到着した瞬間だけ `0 → 1` へ起動します。

```text
1日の 95% 以上（衛星なし）
  ├─ Edge  (satellite-tracker-rs) : スリープ待機（SDR 停止・メモリ 3.8MiB）
  └─ Cloud (satellite-analyzer)   : replicas = 0（リソース消費ゼロ）

衛星通過の 5〜10 分間
  └─ Edge  (satellite-tracker-rs) : SDR を起動して 48kHz WAV 録音 → S3 へ PUT

通過直後の数十秒間
  └─ Cloud (satellite-analyzer)   : KEDA が 0 → 1 起動 → 解析・保存・元 WAV 削除 → 0 へ復帰
```

### S3 境界による将来の物理分離への備え
現在は 1 台の GPD Pocket3 上で動かしていますが、「**エッジ側は Garage S3 へ WAV を PUT するだけ**」というシンプルな境界にしています。`satellite-tracker-rs` は Temporal クライアントや解析ライブラリを一切持たないため実測 3.8 MiB・CPU 0.8m に収まっており、将来ベランダの小型機（Edge）と室内の母艦マシン（Cloud）を物理分離するときも、エッジ側のコードを 1 行も変えずにクラスタ側だけを別 PC へ移せます。

---

## 3. 自律パイプラインの実証（ISS 通過時の実機動作）

擬似音声を使った結合検証スクリプト（`scripts/trigger_cluster_e2e.py`）で一連の自動スケール動作を確認したうえで、実際に頭上を通過した **ISS (ZARYA)**（国際宇宙ステーション最初のモジュール名「ザーリャ」に由来する軌道カタログ上の公式登録名。145.825 MHz **APRS** [Automatic Packet Reporting System: 位置情報や短いテキストをデジタルパケットで送受信するアマチュア無線規格] の中継局を運用 / 最大仰角 43.4°）で実機パイプラインを動かしました。

```mermaid
sequenceDiagram
    autonumber
    actor Satellite as 人工衛星 (ISS)
    participant Tracker as エッジ観測 (satellite-tracker-rs)
    participant Garage as Garage S3
    participant Viewer as satellite-viewer
    participant Temporal as Temporal
    participant KEDA as KEDA
    participant Worker as 解析ワーカー (0-scale Pod)

    Satellite->>Tracker: AOS (仰角 10°到達) で SDR 起動・録音開始
    Satellite-->>Tracker: LOS (通過終了) で録音クローズ
    Tracker->>Garage: 1. 48kHz WAV を PUT アップロード
    Viewer->>Garage: 2. 新規 WAV ファイルを検知
    Viewer->>Temporal: 3. 解析ワークフローを開始
    KEDA->>Viewer: 4. 未処理タスク件数をポーリング検知
    KEDA->>Worker: 5. 0 → 1 へオンデマンド起動
    Worker->>Garage: 6. WAV を取得し解析 (デコード / スペクトログラム描画)
    Worker->>Garage: 7. 解析結果 (PNG / JSON) を保存し元 WAV を削除
    Worker-->>Temporal: 8. ワークフロー完了通知
    KEDA->>Worker: 9. 1 → 0 へスケールダウン
```

以下が実際に人間がコマンドを叩くことなく完走した際のログです。

```text
# 1. AOS 突入（14:26:10 JST）: SGP4 予測に基づき SDR がスタンバイから自動起動
2026-10-10 14:26:10 [INFO] AOS entered: ISS (ZARYA) (El: 10.2°, Az: 73.5°, Freq: 145.825 MHz)
2026-10-10 14:26:10 [INFO] SDR warmup completed. 48kHz WAV streaming spool started.

# 2. LOS 完了（14:29:03 JST）: 録音クローズと Garage S3 への自動アップロード
2026-10-10 14:29:03 [INFO] LOS completed: ISS (ZARYA) (Max El: 43.4°)
2026-10-10 14:29:05 [INFO] S3Uploader: Successfully uploaded: raw/ISS (ZARYA)/...wav (152KB)

# 3. 自動ディスパッチ & Temporal ワークフロー開始
[Dispatcher] Found new raw recording. Starting Temporal workflow for ISS...

# 4. KEDA ワーカー自動起動 (0 → 1) & 解析実行
2026-10-10 14:29:12 [INFO] satellite-analyzer-worker: Temporal Worker started.
2026-10-10 14:29:14 [INFO] Running packet analysis & Generating Spectrogram (Matplotlib)...
2026-10-10 14:29:16 [INFO] Uploading artifact spectrogram.png (931KB) to S3...
2026-10-10 14:29:18 [INFO] Cleaning up raw WAV from S3...
2026-10-10 14:29:19 [INFO] Successfully completed AnalyzeSatellitePassWorkflow!

# 5. KEDA による自動スケールダウン (1 → 0)
satellite-analyzer-worker-7f7c765f7f-fbcvt   1/1     Terminating   0   42s
```

元の WAV（152 KB）は解析後に自動削除され、生成された `spectrogram.png`（931 KB）と解析 JSON だけが S3 に残ります（実際に得られたスペクトログラム画像やパケット可視化の詳細は[第4弾](https://qiita.com/tozastation/items/ef6437db3365c3efcf02)で紹介しています）。

---

## 4. 設計・運用で直面した課題とトラブルシューティング

構築・運用中に遭遇した主な課題と対処です。

1. **KubeEdge cAdvisor（`:10350`）と CloudCore のポート競合**
   - **事象**: Prometheus からエッジノードの cAdvisor メトリクスを取りに行くと `Connection Refused` や TLS エラーになる。
   - **原因・解決**: `edged` がループバック（`127.0.0.1:10350`）でしか待っておらず、隣接の `10351` は CloudCore が HTTPS で握っていました。`hostNetwork: true` の軽量 Python プロキシ（`kubeedge-metrics-proxy`）を空きポート `19095` で立てて HTTP 中継することで解決しました。
2. **Temporal Dev モードのメトリクス欠落と KEDA `metrics-api` scaler**
   - **事象**: S3 にファイルが届いても KEDA ワーカーが `0` レプリカのまま動かない。
   - **原因・解決**: 軽量な Temporal Dev モードが Prometheus 向けのキュー長メトリクスを出していませんでした。そこで常駐する `satellite-viewer` に未処理件数を返す `/api/pending-tasks` を生やし、KEDA の `metrics-api` scaler で直接監視する構成に切り替えました。

<details>
<summary><b>その他のトラブルシューティング（IPv6 / レジストリ / 内部DNS / hostPath）</b></summary>

3. **IPv6 未導通ネットワークにおける Happy Eyeballs 遅延**
   - 宅内ネットワークで IPv6 外部経路がないにもかかわらず OS が IPv6 タイムアウト待ちをしてイメージ Pull が固まるため、`/etc/gai.conf` で `precedence ::ffff:0:0/96 100` を有効化し IPv4 優先を強制しました。
4. **Docker Hub レート制限回避とローカルレジストリ徹底**
   - ローリングアップデート時のレート制限を避けるため、クラスタ内にローカルレジストリ（`localhost:5000` / NodePort `30500`）を立てて固定バージョンをミラーリングしました。
5. **KubeEdge エッジノードにおける内部 DNS 未解決と NodePort ルーティング**
   - エッジコンテナは CoreDNS ではなくホストの `/etc/resolv.conf` を参照するため `.svc.cluster.local` が引けません。エッジ Pod にはホスト物理 IP の NodePort（`http://192.168.68.66:30900`）を明示指定しました。
6. **コンテナ Ephemeral ストレージの教訓と `hostPath` 永続化**
   - Pod 再作成時にコンテナ内 `/tmp` の未送信 WAV が消えるリスクを避けるため、ホストの `/tmp/satellite-recordings` を `hostPath` マウントし、起動時に未送信ファイルを再送する `sync_pending_spool` を実装しました。

</details>

---

## おわりに

今回は、エッジ観測アプリを Rust で書き直して常時メモリを 3.8 MiB（約 96% 削減）まで落としつつ、Garage S3 × Temporal × KEDA による 0-scale 自律解析パイプラインを構築しました。S3 を境界としてエッジとクラウドを疎結合にしたことで、1 台の UMPC 上でもリソースを枯渇させずに運用できています。

ただ、自動追尾とパイプラインの枠組みが整った一方で、付属のホイップアンテナと広帯域受信のままでは気象衛星の地球画像を綺麗に復調するところまで電波の強さが届かず、また録音方式も波の山谷のタイミング情報である**位相情報**（デジタル位相変調の復調に必須）を保てる形式へ見直す必要が出てきました。次の第4弾では、2 本の導体棒を 120° の V 字に配置した衛星向け **137 MHz 帯 V ダイポールアンテナ**と、強力な地上 FM 放送波を遮断する帯域阻止フィルタである **FM ブロックフィルタ**の導入、240 kSPS 生 IQ 録音への切り替えによる地球画像・テレメトリの復調、そして観測ダッシュボードの構築を紹介します。

### 続編（シリーズ一覧）
続きの記事では、ハードウェア強化と気象衛星の地球画像復調、さらに AI による画像欠損補完と Text-to-SQL 日次改善ループまで進めています。
- 第4弾: [【ベランダ電波観測所 #4】気象衛星の地球画像を復調し、観測ダッシュボードを作る](https://qiita.com/tozastation/items/ef6437db3365c3efcf02)（Vダイポール×FM ブロックフィルタ導入、ロシアの極軌道気象衛星 METEOR-M2 3/4 の地球画像復調、教育・アマチュア用 CubeSat FUNCUBE-1 のテレメトリ復号、観測ダッシュボード構築）
- 第5弾: [【ベランダ電波観測所 #5】衛星画像の欠損をAIで補完し、Text-to-SQLで日次改善する](https://qiita.com/tozastation/items/e1bc653b67e620c9814e)

最後までお読みいただきありがとうございました！
