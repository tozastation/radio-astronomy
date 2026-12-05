---
title: 【ベランダ電波観測所 #2】KubeEdge×SDR で衛星電波を自動追尾する
tags: kubernetes kubeedge SDR 宇宙 天文学
author: tozastation
slide: false
---
## はじめに

こんにちは、戸澤（@tozastation）です！  
宇宙が好きで、自宅のベランダから個人で電波天文学や人工衛星の観測を行う「ベランダ電波観測所」プロジェクトを進めています。

本プロジェクトの開発には AI エージェントの Antigravity（Orchestrator を利用し、Neon Medium と Hydrogen High を使い分け）を活用しています。まずは動かして形にしつつ、やったことを後から自分で深掘りして理解し直すための記録として、この記事やリポジトリにまとめています。

ソースコードや設計ドキュメントはすべて GitHub に公開しています。  
[tozastation/radio-astronomy (GitHub)](https://github.com/tozastation/radio-astronomy)

---

## 前回の振り返りと今回のテーマ

前回（[第1弾](https://qiita.com/tozastation/items/d875aa90dc07ee06ce29)）では、Windows 11 + WSL2 で RTL-SDR Blog V4 を動かすところから始め、常時稼働させるエッジ観測機としての安定性を優先して GPD Pocket3 へネイティブ Ubuntu（26.04 LTS）をクリーンインストールする判断まで進めました。

電波天文学や人工衛星観測の現場では、屋外のアンテナ直下に小型のエッジ PC を置き、観測パイプラインを遠隔から管理・監視する構成がよくとられます。今回はその第一歩として、GPD Pocket3（メモリ 16GB）の 1 台のマシン上で k3s（CloudCore）と KubeEdge（EdgeCore）を同居させ、頭上を通過する人工衛星（10 cm 立方＝1U を基本単位とする超小型衛星 **CubeSat** や、地上約 400 km を周回する国際宇宙ステーション **ISS**）の電波を、**SGP4**（軌道要素 TLE から地球の扁平性や大気抵抗も考慮して衛星の位置・速度を計算する標準的な軌道伝搬モデル）による軌道予測と、SDR の **FFT**（Fast Fourier Transform: 時間軸の電波波形を周波数ごとの強さへ高速分解する高速フーリエ変換）解析で自動追尾する環境を組みました。

本記事で紹介するのは次の 4 点です。
1. **システムアーキテクチャ**: 1 台完結の k3s + KubeEdge 構成
2. **通常の Kubernetes と KubeEdge の違い**: 軽量エッジ・単一トンネル・オフライン自律性
3. **衛星追尾の数理**: ドップラー偏移（S 字カーブ）の数式解説とベランダ視界フィルタ
4. **実機可視化と 1 台同居で直面した 5 つの境界衝突**: Grafana ダッシュボードとトラブルシューティング

---

## 1. システムアーキテクチャ（1台完結 PoC）

将来の物理マシン分離も見据えつつ、まずは GPD Pocket3 の単一マシン内で Kubernetes コントロールプレーン（Cloud 側）と KubeEdge エッジノード（Edge 側）を論理的に分離して共存させています。

```mermaid
flowchart TB
    subgraph Host["GPD Pocket3 (Ubuntu 26.04 LTS / 192.168.68.66)"]
        subgraph CloudSide["Control-Plane Node (tozastation-g1621-02)"]
            K3S["k3s server (v1.36.5)"]
            CC["KubeEdge CloudCore"]
            REG["Local Container Registry (:5000)"]
            PROM["Prometheus (v3.15.0)"]
            GRAF["Grafana (NodePort :30080)"]
            KSM["kube-state-metrics"]
            MS["metrics-server"]
        end

        subgraph EdgeSide["Edge Node (gpd-pocket3-edge)"]
            EC["KubeEdge EdgeCore (v1.22.0)"]
            CRI_EDGE["containerd-edge (/run/containerd-edge/containerd.sock)"]
            TRACKER["satellite-tracker Pod (:9100/metrics)"]
            SDR_HW["RTL-SDR v4 (USB Dongle)"]
        end
    end

    CloudSide <-->|"CloudStream / CloudHub (WebSocket/TLS)"| EdgeSide
    TRACKER -->|"USB Direct (/dev/bus/usb)"| SDR_HW
    PROM -->|"Scrape (:9100)"| TRACKER
    GRAF -->|"Query"| PROM
```

| コンポーネント | 配置 | 主な役割 |
| :--- | :--- | :--- |
| CloudHub | CloudCore | エッジノードとの通信エンドポイント（WebSocket / QUIC）。メタデータの送受信を担う |
| EdgeController | CloudCore | Kubernetes API Server を監視し、エッジノード向けのリソース情報を同期 |
| CloudStream | CloudCore | `kubectl logs` や `kubectl exec` のストリーミング通信をエッジ側へトンネリング中継 |
| EdgeHub | EdgeCore | CloudHub と接続し、同期メッセージを送受信する通信クライアント |
| MetaManager | EdgeCore | ローカル SQLite キャッシュ。ネットワーク切断時でも Pod が自律稼働できるようメタデータを保持 |
| edged | EdgeCore | エッジ向けに軽量化された kubelet。CRI（`containerd`）経由で Pod のライフサイクルを管理 |
| EdgeStream | EdgeCore | CloudStream からのリクエストを受け、ローカル `containerd` のストリーミング先へ転送 |

---

## 2. 通常の Kubernetes と KubeEdge の違い

「エッジ側にも k3s を立ててマルチクラスタ管理すればよいのでは？」と思われがちですが、KubeEdge はエッジ端末のリソース制約や回線の不安定さを前提に設計が異なります（参考: [KubeEdge 公式アーキテクチャドキュメント](https://kubeedge.io/docs/architecture/) / [GitHub: kubeedge/kubeedge](https://github.com/kubeedge/kubeedge)）。

| 比較項目 | 通常の Kubernetes (Worker Node) | KubeEdge (Edge Node) |
| :--- | :--- | :--- |
| エッジ側常駐プロセス | kubelet + kube-proxy（クラスタ内直接通信前提） | 単一バイナリ `EdgeCore` + `containerd` のみ |
| ネットワーク・NAT 越え | コントロールプレーン各ポートへの直接接続や VPN が必要 | Edge 側から WebSocket/QUIC 1 本を外向きに張るだけ |
| 通信切断時の挙動 | 一定時間後に `NotReady` となり Pod が Evict されうる | `MetaManager` の SQLite キャッシュで自律稼働・再起動復旧 |

### 2.1 エッジ側にはコントロールプレーンを持たない（EdgeCore のみ）
一次情報: [KubeEdge Architecture - Edge Side](https://kubeedge.io/docs/architecture/edge/edgecore) / [GitHub: `edge/cmd/edgecore`](https://github.com/kubeedge/kubeedge/tree/master/edge/cmd/edgecore)

エッジ端末側には API Server や etcd を置かず、単一バイナリの `EdgeCore` とコンテナランタイム（`containerd`）だけを動かします。クラウド側からは `node-role.kubernetes.io/edge` ラベル付きの 1 つのノードとして見え、kubelet 相当の処理も軽量な [`edged`](https://github.com/kubeedge/kubeedge/tree/master/edge/pkg/edged) が担うため、小型端末でも少ないオーバーヘッドで動作します。

```bash
$ kubectl get nodes
NAME                     STATUS   ROLES                  AGE    VERSION
tozastation-g1621-02     Ready    control-plane,master   2d     v1.36.5+k3s1
gpd-pocket3-edge         Ready    agent,edge             2d     v1.22.0-kubeedge
```

### 2.2 単一 WebSocket トンネル（NAT・モバイル回線越え）
一次情報: [CloudHub](https://kubeedge.io/docs/architecture/cloud/cloudhub) / [EdgeHub](https://kubeedge.io/docs/architecture/edge/edgehub) / [CloudStream Tunnel](https://kubeedge.io/docs/advanced/cloudcore_stream_tunnel/)  
実装コード: [`cloud/pkg/cloudhub`](https://github.com/kubeedge/kubeedge/tree/master/cloud/pkg/cloudhub) / [`edge/pkg/edgehub`](https://github.com/kubeedge/kubeedge/tree/master/edge/pkg/edgehub) / [`cloud/pkg/cloudstream`](https://github.com/kubeedge/kubeedge/tree/master/cloud/pkg/cloudstream) / [`edge/pkg/edgestream`](https://github.com/kubeedge/kubeedge/tree/master/edge/pkg/edgestream)

ベランダや山奥のエッジ端末は NAT の背後にあり、回線も不安定になりがちです。KubeEdge ではエッジ側の `EdgeHub` からクラウド側の `CloudHub` へ**外向きの単一 WebSocket（または QUIC）トンネル**を張るだけで、メタデータ同期から `kubectl logs` / `kubectl exec` まで 1 本の暗号化トンネルに多重化されます。エッジ側のポート開放や複雑な VPN は不要です。

```mermaid
flowchart LR
    subgraph Normal["通常の Kubernetes"]
        C1["Control Plane"] -.->|"内向き接続: NAT で遮断"| NAT1["NAT / ルータ"]
        NAT1 --- E1["エッジ端末"]
    end
    subgraph KE["KubeEdge"]
        E2["EdgeCore (EdgeHub)"] -->|"外向き WebSocket 1 本で通過"| NAT2["NAT / ルータ"]
        NAT2 --> C2["CloudCore (CloudHub)"]
    end
```

### 2.3 オフライン自律性（MetaManager と SQLite）
一次情報: [EdgeCore - MetaManager](https://kubeedge.io/docs/architecture/edge/metamanager)  
実装コード: [`edge/pkg/metamanager`](https://github.com/kubeedge/kubeedge/tree/master/edge/pkg/metamanager) / [SQLite DAO: `dao/meta.go`](https://github.com/kubeedge/kubeedge/blob/master/edge/pkg/metamanager/dao/meta.go)

エッジ側の `MetaManager` は Pod 定義や ConfigMap などのメタデータをローカルの SQLite（`/var/lib/kubeedge/edgecore.db`）に Key-Value 形式でキャッシュしています。そのため、クラウド側との通信が切れてもエッジ上の観測コンテナは稼働し続け、端末を再起動してもローカルの SQLite から自律的に Pod を復元できます。

---

## 3. 衛星追尾の仕組みとドップラー偏移

ノードが組めたら、いよいよ衛星を追尾する **DSP**（Digital Signal Processing: デジタル化した電波データに対して FFT やフィルタリングなどの数値演算を施す技術）と軌道判定を実装します。全体としては次のパイプラインで、軌道計算から受信周波数の補正・実測ピークの記録までを自動化しています。

```mermaid
flowchart LR
    TLE["CelesTrak<br/>(軌道要素 TLE 取得)"] --> SGP4["SGP4 軌道計算<br/>(位置・速度・方位角・仰角)"]
    SGP4 --> Filter["北向き視界フィルタ<br/>(方位角 270°→90° / 仰角 10°以上)"]
    Filter -->|"通過中"| Doppler["ドップラー偏移 Δf 算出<br/>(受信周波数を自動補正)"]
    Doppler --> SDR["RTL-SDR 受信 & FFT<br/>(実測ピーク検出)"]
    SDR --> Metrics["Prometheus メトリクス出力<br/>(:9100/metrics)"]
```

### 3.1 第一宇宙速度とドップラー偏移（Doppler S-Curve）

地上約 400〜600 km の**低軌道（LEO: Low Earth Orbit）**（高度約 200〜2,000 km 付近を約 90〜100 分で 1 周する軌道）を周回する人工衛星は、地球の重力に引かれながら地表すれすれを円軌道で回り続ける最小速度である**第一宇宙速度**（地表付近で約 7.9 km/s、高度 400〜600 km では重力がわずかに弱まり秒速約 7.6 km＝時速約 27,000 km）という猛スピードで移動しています。救急車が近づくときにサイレンが高く聞こえ、通り過ぎると急に低くなるのと同じ「ドップラー効果」が電波でも起きるため、受信機が同じ周波数で待ち構えていると信号を取り逃がしてしまいます。

受信周波数のズレ量 $\Delta f$ は、衛星の速度ベクトル $\vec{v}$ と位置ベクトル $\vec{r}$ を使って次の式で表されます。

```math
\Delta f = - f_0 \frac{v_r}{c}, \qquad v_r = \frac{\vec{v} \cdot \vec{r}}{|\vec{r}|} = |\vec{v}| \cos\theta
```

| 記号 | 物理的意味 | 単位 |
| :--- | :--- | :--- |
| $f_0$ | 衛星が送信している本来の中心周波数（例: 435.000 MHz） | $\text{Hz}$ |
| $c$ | 光速（電波の速さ、約 $3.0 \times 10^8$） | $\text{m/s}$ |
| $\vec{r}$ | 観測者（ベランダ）から衛星へ向かう相対位置ベクトル | $\text{m}$ |
| $\vec{v}$ | 衛星の相対速度ベクトル（軌道上の進む向きと速さ） | $\text{m/s}$ |
| $\theta$ | 位置ベクトル $\vec{r}$ と速度ベクトル $\vec{v}$ のなす角 | $\text{rad}$（度） |
| $v_r$ | 視線速度（観測者との距離が変化する速さ。近づくと負、遠ざかると正） | $\text{m/s}$ |
| $\Delta f$ | 受信周波数の偏移量（本来の周波数からのズレ） | $\text{Hz}$ |

- **式の意味**: 光の速さ $c$ に対して、衛星がこちらへ近づく（または遠ざかる）速さ $v_r$ の割合（$v_r / c$）だけ、元の周波数 $f_0$ が伸縮します。距離が縮む（近づく）ときを $v_r < 0$ と定義するため、式の先頭にマイナスを付けて「近づくほど周波数が高くなる（$\Delta f > 0$）」ように符号を合わせています。

#### ステップ 1: ベクトル内積は何をしているのか？
衛星は地面に真っすぐ突っ込んでくるわけではなく、斜め上空を横切っていきます。電波の波が詰まったり伸びたりするのに効くのは、衛星の全速力 $|\vec{v}|$ のうち「**観測者と衛星を結ぶ線（視線方向 $\vec{r}$）に沿った成分**」だけです。

```text
               衛星 (S) ────→ v (衛星の進行方向)
              ╱  ╲  θ
             ╱    ·
            ╱      · (v cosθ が視線方向の速度成分 vr)
    r (視線)╱
          ╱
  観測者 (O: ベランダ)
```

高校数学のベクトル内積 $\vec{v} \cdot \vec{r} = |\vec{v}||\vec{r}|\cos\theta$ の両辺を $|\vec{r}|$ で割ると、$|\vec{r}|$ が約分されて $v_r = |\vec{v}|\cos\theta$ になります。つまりこの分数式は、「速度 $\vec{v}$ から視線方向 $\vec{r}$ の成分（影の長さ）だけを取り出す」操作を座標計算でそのまま行っています。
- **接近中**: $\vec{r}$（観測者 → 衛星）と $\vec{v}$（衛星 → 観測者側）が逆向きのため $\theta > 90^\circ$ となり、$\cos\theta < 0 \Rightarrow v_r < 0$。先頭のマイナスと打ち消し合って $\Delta f > 0$（高くなる）です。
- **最接近（TCA: Time of Closest Approach）**: 頭上を横切る瞬間は $\vec{r}$ と $\vec{v}$ が直角（$\theta = 90^\circ$）になるため $\cos 90^\circ = 0 \Rightarrow \Delta f = 0$ となります。
- **離脱中**: 遠ざかる向きが $\vec{r}$ と同じ側になるため $\theta < 90^\circ$ で $\cos\theta > 0 \Rightarrow v_r > 0$ となり、$\Delta f < 0$（低くなる）へ転じます。

#### ステップ 2: 具体数値を代入して「約 ±10 kHz」を確かめる
**UHF 帯**（300 MHz〜3 GHz の極超短波。なかでも 435 MHz 帯は小型衛星通信の定番周波数）の衛星（$f_0 = 435\,\text{MHz} = 4.35 \times 10^8\,\text{Hz}$）が秒速 $|\vec{v}| \approx 7.6\,\text{km/s} = 7.6 \times 10^3\,\text{m/s}$ でほぼ真っすぐ近づく（$|\cos\theta| \approx 1$）場合の最大ズレ幅を計算してみます。

```math
|\Delta f|_{\max} \approx 4.35 \times 10^8 \times \frac{7.6 \times 10^3}{3.0 \times 10^8} = 4.35 \times \frac{7.6 \times 10^3}{3.0} \approx 1.10 \times 10^4\,\text{Hz} \text{（約 11 kHz）}
```

$10^8$ 同士がちょうど約分されるため、435 MHz 帯の低軌道衛星では最大で **±10 kHz 程度** 周波数がズレることが手計算でも確かめられます。

#### ステップ 3: なぜグラフが「逆 S 字カーブ」になるのか
**AOS（Acquisition of Signal: 衛星が地平線から昇り信号を捕捉できる時刻）** の直後と **LOS（Loss of Signal: 地平線へ沈み信号を喪失する時刻）** の直前は衛星が遠く、角度 $\theta$ の変化が緩やかなため周波数も +10 kHz や -10 kHz 付近でなだらかに推移します。一方、頭上に近づく TCA 付近では衛星との距離が近く角度 $\theta$ が一気に $90^\circ$ を横切るため、周波数が急降下する**逆 S 字カーブ**を描きます。

```mermaid
xychart-beta
    title "衛星通過時のドップラー偏移 Δf（逆 S 字カーブ）"
    x-axis "通過時刻（TCA 基準）" ["-5m (AOS)", "-4m", "-3m", "-2m", "-1m", "0m (TCA)", "+1m", "+2m", "+3m", "+4m", "+5m (LOS)"]
    y-axis "周波数偏移 Δf [kHz]" -12 --> 12
    line [9.8, 9.5, 8.9, 7.6, 4.8, 0.0, -4.8, -7.6, -8.9, -9.5, -9.8]
```

（参考: 衛星の 2 行形式の軌道パラメータ **TLE（Two-Line Element set）** を配信する代表的データベース [CelesTrak](https://celestrak.org/) / [Wikipedia - ドップラー効果](https://ja.wikipedia.org/wiki/%E3%83%89%E3%83%83%E3%83%97%E3%83%A9%E3%83%BC%E5%8A%B9%E6%9E%9C)）

### 3.2 北向きベランダに合わせた視界フィルタ

自宅のベランダは北向きのため、南側の建物に遮られる**通過パス（Pass: AOS から LOS までの 1 回の飛来イベント）** は受信できません。そこで SGP4 予測器に北天方向の視界フィルタ（**方位角** [Azimuth: 真北 $0^\circ$ から時計回りの水平角] $270^\circ \to 360^\circ \to 90^\circ$、**仰角** [Elevation: 地平線 $0^\circ$〜真上 $90^\circ$ の見上げ角] $10^\circ$ 以上。$10^\circ$ 未満は建物や地表ノイズの影響が大きいため除外）を組み込み、アンテナから見通せるパスだけを対象に自動追尾・受信を行うようにしています。

```text
              北 (0° / 360°)
              ▲  受信可能エリア
         ╭────┼────╮ （方位角 270° → 360° → 90° / 仰角 10° 以上）
  西 (270°) ──●── 東 (90°)
         ▓▓▓▓▓▓▓▓▓▓▓  ← 建物による遮蔽エリア（南側）
              南 (180°)
```

```mermaid
xychart-beta
    title "衛星通過時の仰角推移と視界フィルタ（閾値 10°）"
    x-axis "通過時刻（TCA 基準）" ["-5m (AOS)", "-4m", "-3m", "-2m", "-1m", "0m (TCA)", "+1m", "+2m", "+3m", "+4m", "+5m (LOS)"]
    y-axis "仰角 [度]" 0 --> 35
    line [0, 7, 15, 23, 28, 30, 28, 23, 15, 7, 0]
    line [10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10]
```

このグラフのように、山なりの曲線（衛星の仰角）が水平ライン（閾値 10°）を上回っている区間だけを抽出して自動追尾・受信を実行します。

---

## 4. ノード・Pod 配置と Grafana 可視化

単一端末内で構築したクラスタの Pod 配置を `-o wide` で確認すると、コントロールプレーン・監視スタック（`tozastation-g1621-02`）と USB 実機を扱う観測 Pod（`gpd-pocket3-edge`）が意図どおり分離して稼働していることが分かります。

```bash
$ kubectl get pods -A -o wide
NAMESPACE            NAME                                                        READY   STATUS    IP              NODE
container-registry   local-registry-9d959d85f-j2656                              1/1     Running   10.42.0.144     tozastation-g1621-02
kube-system          coredns-7cfb7bc9c7-2rbxd                                    1/1     Running   10.42.0.142     tozastation-g1621-02
kube-system          local-path-provisioner-77b9867795-wbdkx                     1/1     Running   10.42.0.143     tozastation-g1621-02
kube-system          metrics-server-6f58cdc499-mzswn                             1/1     Running   10.42.0.146     tozastation-g1621-02
kubeedge             cloud-iptables-manager-nxww4                                1/1     Running   192.168.68.66   tozastation-g1621-02
kubeedge             cloudcore-7499476549-t29qs                                  1/1     Running   192.168.68.66   tozastation-g1621-02
monitoring           kube-prometheus-stack-grafana-79d88bc745-4d5cz              3/3     Running   10.42.0.155     tozastation-g1621-02
monitoring           kube-prometheus-stack-kube-state-metrics-687686d88b-64xr8   1/1     Running   10.42.0.148     tozastation-g1621-02
monitoring           kube-prometheus-stack-operator-bdbf4977d-jxftd              1/1     Running   10.42.0.150     tozastation-g1621-02
monitoring           prometheus-kube-prometheus-stack-prometheus-0               2/2     Running   10.42.0.152     tozastation-g1621-02
default              satellite-tracker-59994966b5-vlzjp                          1/1     Running   10.42.3.42      gpd-pocket3-edge
```

監視基盤（Prometheus / Grafana）のメモリ消費は合計約 770 MB に抑えており、16GB メモリの UMPC でも余裕を持って常時稼働できます。

```bash
$ kubectl top pods -n monitoring
NAME                                                        CPU(cores)   MEMORY(bytes)   
kube-prometheus-stack-grafana-79d88bc745-4d5cz              17m          382Mi           
kube-prometheus-stack-kube-state-metrics-687686d88b-64xr8   2m           23Mi            
kube-prometheus-stack-operator-bdbf4977d-jxftd              15m          30Mi            
prometheus-kube-prometheus-stack-prometheus-0               11m          335Mi           
```

![Grafana 衛星追尾リアルタイムダッシュボード](https://qiita-image-store.s3.ap-northeast-1.amazonaws.com/0/192927/9da79684-b0ed-441e-95dc-5b8899a63e58.png)
*▲ GPD Pocket3 上で稼働する Grafana リアルタイムダッシュボード。中央がドップラー S 字カーブ（理論予測と実測ピークの比較）、中下段が仰角・方位角推移、最下段がエッジ Pod のリソース消費*

1. **ドップラー S 字カーブ**（中央パネル）: 緑線（SGP4 理論予測）と黄線（RTL-SDR v4 の FFT 実測ピーク）が +10,000 Hz → 0 Hz（TCA）→ -10,000 Hz へと推移し、理論値と実測値の誤差は約 52.7 Hz（相対誤差 0.5%）に収まっています。
2. **北向きベランダの極軌道推移**（中下段パネル）: 北極・南極付近を通って地球を南北に縦断する**極軌道（Polar Orbit）**（地球の自転と合わせて 1 日で地球全体を観測できるため、気象衛星や多くの CubeSat で採用）の推移として、仰角が 0° → 30° → 10° へと山なりを描き、方位角が 270°（真西）から 0°/360°（真北）を跨いで 55°（北東）へ抜けていく様子が記録されています。
3. **エッジリソース消費**（最下段パネル）: エッジ上の `satellite-tracker` Pod は CPU 0.28〜0.34 Cores、物理メモリ（RSS）約 50 MB で動作しています。

---

## 5. 単一ノード同居環境で直面した 5 つの境界衝突

本来は別マシンに分ける Cloud 側と Edge 側を 1 台の Ubuntu に同居させたことで、OS・ランタイム・ネットワークの境界が重なり 5 つのトラブルに直面しました。

| 衝突した境界 | 症状 | 解決策 |
| :--- | :--- | :--- |
| CRI ソケット | Pod が数秒ごとに削除・再作成ループ | `containerd-edge` を立ち上げソケットを分離 |
| CNI ブリッジ | `bridge cni0 already exists` で起動失敗 | エッジ側ブリッジ名を `edge-cni0` へ変更 |
| iptables DNAT | `edged` のヘルスチェックが `400` で失敗 | 同居環境では不要な `10350 → 10003` 転送を削除 |
| スケジュール Taint | `metrics-server` 等がエッジ側へ誤配置 | `node-role.kubernetes.io/edge:NoSchedule` を付与 |
| kubelet ディレクトリ | `node-exporter` が約 2 秒おきに強制終了 | `edged` による誤削除を避けるため無効化 |

1. **CRI ソケット共有による Pod の再作成ループ**: k3s の kubelet と KubeEdge の `edged` が同じ `/run/k3s/containerd/containerd.sock` を見ていたため、互いに相手の Pod を「管理外の孤児コンテナ」と判断して交互に GC 削除していました。エッジ専用の `containerd-edge.service` を立ててソケットを `/run/containerd-edge/containerd.sock` に分け、`edgecore.yaml` の `runtimeType: "remote"`・`remoteRuntimeEndpoint` を向けて解消しました。
2. **CNI ブリッジ名（`cni0`）の衝突**: k3s の Flannel が使う `cni0`（`10.42.0.1/24`）と、エッジ側のデフォルト `/etc/cni/net.d/10-containerd-net.conflist` が作ろうとした `cni0`（`10.42.3.1/24`）がカーネル内で衝突していました。エッジ側のブリッジ名を `edge-cni0` へリネームして分離しました。
3. **iptables DNAT ルールによる自己通信の破損**: KubeEdge 公式手順にある以下のルールは、本来「別ホストの Cloud 側からエッジ宛て（`10350`）へ送る通信を CloudStream トンネル（`10003`）へ中継する」ためのものです。
   ```bash
   sudo iptables -t nat -A OUTPUT -p tcp --dport 10350 -j DNAT --to 127.0.0.1:10003
   ```
   1 台同居環境でこれを入れると、`edged` 自身のヘルスチェック `http://localhost:10350/healthz/syncloop`（平文 HTTP）まで HTTPS の `10003` に飛ばされて `status code: 400` で無限ループするため、同居環境ではルールを削除しました。

   ```text
   edged (ヘルスチェック)
     │  HTTP (平文) → localhost:10350/healthz/syncloop
     ▼
   [iptables OUTPUT DNAT] ── 10350 宛てを強制転送
     ▼
   CloudStream (127.0.0.1:10003 / HTTPS・TLS 待ち受け)
     │  平文 HTTP が届いたため拒否
     ▼
   400 Bad Request（50ms ごとにリトライループ）
   ```
4. **Taint 欠落によるアドオン Pod の誤配置**: エッジノードにテイントがないと `metrics-server` などがエッジ側へスケジュールされて失敗します。エッジノードに `node-role.kubernetes.io/edge:NoSchedule` を付与し、観測 Pod にだけ `tolerations` を設定して隔離しました。
5. **`edged` による他ノード Pod ボリュームの誤削除ループ**: `node-exporter` が `Exit Code: 137` を繰り返す原因を追うと、`edgecore` が同じホストの `/var/lib/kubelet/pods` を走査して k3s 側 Pod のディレクトリを孤児ボリュームと誤認し、約 2 秒おきに削除していました（`Cleaned up orphaned pod volumes dir`）。1 台同居ではホストパスを触る DaemonSet が競合するため、ノードメトリクスは `metrics-server` で代用し `node-exporter` は無効化（`enabled: false`）しました。

---

## おわりに

1 台の GPD Pocket3 上で k3s と KubeEdge を同居させて運用したことで、CRI・CNI・ホストパスといったコンテナ基盤の分離境界や、ネットワーク切断時でも SQLite キャッシュで動き続けるエッジ運用の利点を実機で確かめられました。また、ドップラー偏移の理論曲線と RTL-SDR 実測値が約 0.5% の誤差で一致し、北向きベランダから衛星を自動追尾する基盤が整いました。

一方で、連続稼働を続けるうちに「Python 製の観測 Pod が常時約 100 MiB のメモリを消費し続ける問題」や「録音した広帯域データの蓄積によるストレージ圧迫」「受信と重い解析処理をエッジで同居させる限界」も見えてきました。次回の第3弾では、エッジ観測アプリを Rust 化して省メモリ化しつつ、Garage S3・Temporal・KEDA を組み合わせて「衛星が来たときだけ解析ワーカーが 0 → 1 起動するパイプライン」を構築した過程を紹介します。

### 続編（シリーズ一覧）
続きの記事では、0-scale 自動解析パイプライン、気象衛星画像の復調、AI 欠損補完と Text-to-SQL 日次改善ループまで進めています。
- 第3弾: [【ベランダ電波観測所 #3】KubeEdge で衛星電波の自動解析パイプラインを組む](https://qiita.com/tozastation/items/81b7bafbf4f4fc3893d9)
- 第4弾: [【ベランダ電波観測所 #4】気象衛星の地球画像を復調し、観測ダッシュボードを作る](https://qiita.com/tozastation/items/ef6437db3365c3efcf02)
- 第5弾: [【ベランダ電波観測所 #5】衛星画像の欠損をAIで補完し、Text-to-SQLで日次改善する](https://qiita.com/tozastation/items/e1bc653b67e620c9814e)

最後までお読みいただきありがとうございました！
