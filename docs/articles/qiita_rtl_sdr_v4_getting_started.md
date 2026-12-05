---
title: 【ベランダ電波観測所 #1】RTL-SDR Blog V4 と WSL2 で電波を受信する
tags: SDR Ubuntu WSL2 宇宙 天文学
author: tozastation
slide: false
---
## はじめに

こんにちは、戸澤（@tozastation）です！  
宇宙が好きで、自宅のベランダから個人で電波天文学や人工衛星の観測を行う「ベランダ電波観測所」プロジェクトを進めています。

以前も [MultimodalUniverse を使って活動銀河核(AGN)の2クラス分類を作ってみる](https://qiita.com/tozastation/items/09e118bf67e129813d00) という記事を書いており、今回はハードウェアを使って実際に電波を捉える側への挑戦です。本プロジェクトの開発には AI エージェントの Antigravity（Orchestrator を利用し、Neon Medium と Hydrogen High を使い分け）を活用しています。まずは動かして形にしつつ、やったことを後から自分で深掘りして理解し直すための記録として、この記事やリポジトリにまとめています。

ソースコードやドキュメントはすべて GitHub に公開しています。  
[tozastation/radio-astronomy (GitHub)](https://github.com/tozastation/radio-astronomy)

---

## 本記事のテーマ

電波天文学というと、長野県の野辺山にある国立天文台の口径 45m 電波望遠鏡や、南米チリで 66 台のアンテナを連携させる巨大電波干渉計「アルマ望遠鏡（ALMA）」のような巨大な**パラボラアンテナ**（放物面の反射鏡で微弱な電波を一点の焦点に集めるお椀型のアンテナ）を思い浮かべます。しかし近年は、数千円〜数万円で手に入る **SDR（Software Defined Radio: ソフトウェア無線）**—従来は専用のアナログ電子回路で行っていた周波数の選局や復調を、汎用 PC のソフトウェア処理に置き換える無線技術—とオープンソースソフトウェアを組み合わせることで、個人でも人工衛星や宇宙からの電波を観測できるようになっています。

第1弾となる今回は、観測所の立ち上げ（Day 1）として次の 4 点を紹介します。
1. **全体アーキテクチャと使用機材**: 同軸ケーブルの減衰を抑えるエッジ配置
2. **ハードウェアと物理層のセットアップ**: 仮想グラウンドとケーブル引き込みの注意点
3. **WSL2 環境構築と V4 公式ドライバのビルド**: `usbipd-win` 設定と R828D チューナー対応
4. **定量テストと FM ストリーミング・OS 判断**: `rtl_power` による検証と常時稼働を見据えたネイティブ Ubuntu への移行

---

## 1. 全体アーキテクチャと使用機材

**高周波**（1 秒間の振動回数が非常に多い数十 MHz〜数 GHz 帯の電波・電気信号）の微弱な電波は、同軸ケーブルを長く引き回すだけで大きく**減衰**（ケーブル内を伝わる間にエネルギーが失われて信号が弱まる現象）してしまいます。そこで、アンテナ直下の窓際に小型 PC（エッジ観測機）を置き、受信したデータだけを宅内 LAN（SSH）経由で手元の作業 PC へストリーミングする構成にしました。

```mermaid
flowchart LR
    Ant["ホイップアンテナ<br/>(ベランダ室外機上)"] -->|"同軸ケーブル<br/>(窓サッシ通過)"| SDR["RTL-SDR Blog V4<br/>(USB 直結)"]
    subgraph Edge["GPD Pocket3 (Windows 11 + WSL2 Ubuntu)"]
        SDR -->|"usbipd-win<br/>(USB/IP パススルー)"| WSL["WSL2 (Ubuntu)<br/>rtl-sdr-blog ドライバ / rtl_fm"]
    end
    WSL -->|"宅内 LAN (SSH)<br/>48kHz PCM ストリーム"| Client["手元の作業 PC<br/>(ffplay リアルタイム再生)"]
```

| 役割 | 使用機材・環境 | 選定・構成のポイント |
| :--- | :--- | :--- |
| SDR ドングル | [RTL-SDR Blog V4](https://www.rtl-sdr.com/V4/) | R828D **チューナー**（膨大な電波から特定の周波数帯を選び出すアナログフロントエンド IC）と **HF**（3〜30 MHz の短波帯）内蔵**アップコンバータ**（チューナーの下限を下回る低い周波数を高い帯域へシフトして受信可能にする回路）を搭載した広帯域受信機 |
| アンテナ | 付属マグネットベース・ホイップアンテナ | 伸縮式ロッドアンテナ。まずは手軽な周辺帯域の疎通確認に使用 |
| エッジ PC | GPD Pocket3（Windows 11 + WSL2 Ubuntu） | 窓際に直置きできる超小型 UMPC。ケーブル長を最短化できる |
| クライアント PC | 宅内の作業 PC（Linux / macOS / WSL2） | エッジから流れてくる **PCM**（Pulse Code Modulation: アナログ波形を一定間隔で数値化した非圧縮デジタル音声形式）音声や信号を手元で再生・解析する |

---

## 2. ハードウェアと物理層のセットアップ

ソフトウェア側の設定に入る前に、ベランダ環境ならではの物理層（アンテナとケーブル）の落とし穴を押さえておきます。

### 2.1 モノポールアンテナには「金属板（仮想グラウンド）」が必須

付属のマグネットベース付きロッドアンテナは、素子（電波を受ける金属棒）が 1 本だけ伸びている**モノポール（単極）アンテナ**です。2 本の導体棒を対にして電流の往復路を作る基本的な**ダイポール（双極）アンテナ**と異なり、モノポールアンテナ単体では片側の極しかありません。

そこで、マグネットベースを広めの金属板の上に吸着させます。電磁気学の**鏡像理論**（Image Antenna: 金属表面に逆符号の電荷が誘導されることで、数学的に鏡の向こう側にもう 1 本の仮想素子があるのと等価な電磁界が生じる現象）により、この金属面が大地に代わる基準電位面（**仮想グラウンド／グランドプレーン**）として働き、初めて電波の波長とアンテナの電気的な長さが一致して最も効率よく振動電流へ変換される状態（**共振**）が得られます。

```text
       │  ← 伸びたアンテナ素子 (1/4波長: 約 75cm〜1m)
       │
     [===] ← マグネットベース
  ═══════════ ← 金属板（エアコン室外機の天板・手すり・スチール缶のフタなど）
      : : :
       │  ← 鏡像効果 (Image Antenna) により仮想的にもう 1 本の素子が形成される
```

なぜアンテナ素子を「75cm〜1m」ほどに伸ばすのかは、電波の波長計算（$\lambda = \frac{c}{f}$）で求められます。モノポールアンテナは 1 波長のちょうど $1/4$ の長さにすると最も効率よく電波を受け取れる（共振する）ため、アンテナの理想の長さ $L$ は次の式で決まります。

```math
\lambda = \frac{c}{f}, \qquad L = \frac{\lambda}{4}
```

| 記号 | 意味 | 値・単位 |
| :--- | :--- | :--- |
| $\lambda$ | 波長（電波が 1 回振動する間に進む距離） | $\text{m}$ |
| $c$ | 光速（電波が進む速さ） | 約 $3.0 \times 10^8\,\text{m/s}$ |
| $f$ | 受信したい電波の周波数（1 秒間の振動回数） | $\text{Hz}$ |
| $L$ | モノポールアンテナの理想の長さ（$1/4$ 波長） | $\text{m}$ |

- **式の意味**: 電波は 1 秒間に約 30 万 km（$3.0 \times 10^8\,\text{m}$）進むため、「速さ ÷ 1 秒間の振動数」で 1 波分の長さ（波長）が求まります。周波数が高いほど波が細かく詰まるため、必要なアンテナも短くなります。
- **具体数値の計算**: 日本の FM 放送帯の中心付近（$f = 85\,\text{MHz} = 8.5 \times 10^7\,\text{Hz}$）を当てはめると、次のように計算できます。

```math
\lambda = \frac{3.0 \times 10^8}{8.5 \times 10^7} \approx 3.53\,\text{m} \quad \Longrightarrow \quad L = \frac{3.53}{4} \approx 0.88\,\text{m} \text{（約 88 cm）}
```

付属の伸縮ロッドを 75cm〜1m 程度に伸ばせば、ちょうど FM 帯の $1/4$ 波長に合うことが数式からも確かめられます。さらに、今後本連載で観測する気象衛星や航空機、宇宙の電波も含めて比較すると、周波数とアンテナサイズの関係がより鮮明になります。

```mermaid
xychart-beta
    title "周波数ごとの 1/4 波長アンテナ長（L = c / 4f）"
    x-axis "観測対象と周波数" ["FM 85MHz", "気象衛星 137MHz", "ADS-B 1090MHz", "21cm水素線 1420MHz"]
    y-axis "1/4 波長 [cm]" 0 --> 100
    bar [88, 55, 6.9, 5.3]
```

このように周波数が高いほど波長が短くなり、共振に必要なアンテナも小さくなります。第4弾で扱う気象衛星（137 MHz）では約 55 cm、航空機の位置信号 ADS-B（1090 MHz）や電波天文学の 21cm 中性水素線（1420 MHz）ではわずか数 cm の世界になります。

今回はベランダに置かれているエアコン室外機の金属天板にピタッと吸着させました。室外機の広い金属面が安定したグラウンドとして機能するため、ベランダ設置では扱いやすい場所です。

![エアコン室外機にマグネット吸着させたアンテナ](https://qiita-image-store.s3.ap-northeast-1.amazonaws.com/0/192927/e73d097f-db7f-4a2b-9ed6-b1e6f0cf64d7.jpeg)
*▲ ベランダのエアコン室外機（金属天板）にマグネット吸着させた付属ホイップアンテナ*

### 2.2 同軸ケーブルの引き込みとエッジ PC の配置

ベランダから室内に同軸ケーブルを引き込む際、金属サッシ枠で力任せに挟んで潰さないよう注意が必要です。同軸ケーブルは「中心の芯線」と「周囲の網組シールド」が絶縁体を挟んで同心円状に配置されており、潰れて絶縁体が破れると**芯線とシールドが内部ショートして受信信号が完全に失われます**。窓を閉める際は、サッシ側面にある柔らかいゴムパッキンに沿って優しく通します。

```text
同軸ケーブルの断面イメージ
  ╭──────────────────╮
  │   網組シールド   │  ← 潰れると芯線に接触して内部ショート
  │   ╭──────────╮   │
  │   │  絶縁体  │   │
  │   │   (●)    │   │  ← 中心の芯線（信号線）
  │   ╰──────────╯   │
  ╰──────────────────╯
```

引き込んだ同軸ケーブルは、窓際に置いた GPD Pocket3 に接続した RTL-SDR Blog V4 へそのまま繋ぎます。アンテナ直下にエッジ機を置いて同軸ケーブルを短く保つことで、**伝送損失**（導体の抵抗や絶縁体の誘電損失により信号電力が熱として失われる現象）を最小限に抑えられます。

![GPD Pocket3 に接続した RTL-SDR Blog V4](https://qiita-image-store.s3.ap-northeast-1.amazonaws.com/0/192927/80f5b4d0-f8ba-486e-b166-67ab7cf1006b.jpeg)
*▲ 窓際に配置した GPD Pocket3 の USB ポートへ直結した RTL-SDR Blog V4*

---

## 3. WSL2 環境構築と V4 公式ドライバのビルド

物理層の準備ができたら、Windows 上の WSL2（Ubuntu）から SDR ドングルを直接叩けるようにセットアップします。

### 3.1 WSL2 への USB パススルー（`usbipd-win`）と Mirrored ネットワーク

管理者権限の PowerShell で Microsoft 公式推奨の `usbipd-win` を導入し、RTL-SDR を WSL2 側へアタッチします（参考: [GitHub: dorssel/usbipd-win](https://github.com/dorssel/usbipd-win) / [Microsoft Learn: USB デバイスの接続](https://learn.microsoft.com/ja-jp/windows/wsl/connect-usb)）。

```powershell
# usbipd-win のインストール（実行後、PowerShell を一度開き直す）
winget install dorssel.usbipd-win

# 1. デバイス一覧から RTL-SDR（ID: 0bda:2838 等）の BUSID を確認
usbipd list

# 2. バインド（初回のみ必要・例: BUSID が 1-6 の場合）
usbipd bind --busid 1-6

# 3. WSL2 へアタッチ（自動再接続オプション付き）
usbipd attach --wsl --auto-attach --busid 1-6
```

あわせて、宅内 LAN の手元 PC から WSL2 へ直接 SSH できるよう、WSL2 のネットワークを Mirrored モードにします（参考: [Microsoft Learn: Mirrored mode networking](https://learn.microsoft.com/ja-jp/windows/wsl/wsl-config#mirrored-mode-networking)）。`C:\Users\<ユーザー名>\.wslconfig` に以下を記述し、ファイアウォールでポート 22 を許可します。

```ini
[wsl2]
networkingMode=mirrored
firewall=true
```

```powershell
wsl --shutdown
New-NetFirewallRule -Name "WSL-SSH" -DisplayName "WSL-SSH-Inbound" -Direction Inbound -LocalPort 22 -Protocol TCP -Action Allow
```

WSL2 側で `openssh-server` を起動し、`ssh-copy-id` で公開鍵を登録しておけば準備完了です。

### 3.2 標準パッケージでは動かない理由と公式ドライバのビルド

ここが今回の環境構築で最も注意すべきポイントです。Ubuntu 標準リポジトリの `apt install rtl-sdr` で入るドライバは旧型の RTL-SDR V3（R820T チューナー）向けであり、**V4 に搭載されている新型チューナー（Rafael Micro R828D）に対応していません**。旧ドライバのまま実行すると、基準となる水晶発振器のクロックと波のタイミングを比較・制御して目的の受信周波数を精密に固定し続ける回路である **PLL（Phase-Locked Loop: 位相同期回路）** のロックに失敗し、以下のエラーが無限に出力されます。

```text
[R82XX] PLL not locked!
[R82XX] PLL not locked!
```

また、RTL-SDR ドングル内部でデジタル変換を担う `RTL2832U` チップは、もともと欧州などの地上デジタルテレビ放送規格である **DVB-T** 用に作られた IC です。そのため、Linux カーネルが自動認識した標準のテレビ用ドライバをブラックリスト化して無効化し、ユーザー空間の `libusb` 経由で `rtl-sdr-blog` 公式ドライバへ信号を通す必要があります。

```mermaid
flowchart LR
    Ant["アンテナ<br/>(アナログ電波)"] --> Tuner["R828D チューナー<br/>(PLL で狙った周波数を選局)"]
    Tuner --> ADC["RTL2832U (ADC)<br/>(2.048 MSPS でデジタル化)"]
    ADC -->|"USB"| Kernel{"Linux カーネル"}
    Kernel -->|"× 標準 DVB-T ドライバ<br/>(blacklist で無効化)"| TV["地デジ受信処理<br/>(競合の原因)"]
    Kernel -->|"○ libusb / rtl-sdr-blog"| App["rtl_power / rtl_fm<br/>(ユーザー空間 DSP)"]
```

そのため、公式パッチが適用された `rtl-sdr-blog` リポジトリからドライバをソースビルドして導入します（参考: [RTL-SDR Blog V4 Users Guide](https://www.rtl-sdr.com/V4/) / [GitHub: rtlsdrblog/rtl-sdr-blog](https://github.com/rtlsdrblog/rtl-sdr-blog)）。

```bash
# 1. 旧ドライバの完全アンインストール
sudo apt purge -y rtl-sdr librtlsdr0 librtlsdr-dev

# 2. ビルドに必要な依存ツールの導入
sudo apt update && sudo apt install -y git cmake build-essential libusb-1.0-0-dev pkg-config

# 3. 公式リポジトリのクローンとビルド
cd /tmp && rm -rf rtl-sdr-blog
git clone https://github.com/rtlsdrblog/rtl-sdr-blog.git
cd rtl-sdr-blog && mkdir build && cd build
cmake ../ -DINSTALL_UDEV_RULES=ON
make -j$(nproc)
sudo make install
sudo cp ../rtl-sdr.rules /etc/udev/rules.d/
sudo ldconfig

# 4. OS 標準の DVB-T テレビ視聴用カーネルモジュールをブラックリスト化
echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/blacklist-dvb_usb_rtl28xxu.conf
```

ビルド後に `rtl_test -t` を実行し、`Found Rafael Micro R828D tuner` と表示されれば V4 ドライバの認識は成功です（末尾の `No E4000 tuner found` はチップ判別の正常終了ログです）。

```text
Found 1 device(s):
  0:  RTLSDRBlog, Blog V4, SN: 00000001

Using device 0: Generic RTL2832U OEM
Found Rafael Micro R828D tuner
Supported gain values (29): 0.0 0.9 1.4 ... 49.6 dB
Sampling at 2048000 S/s
No E4000 tuner found, aborting.
```

出力にある `Supported gain values` は**ゲイン（利得）**—微弱な電波を内部アンプで増幅する倍率を 29 段階で設定できることを示し、`Sampling at 2048000 S/s` は**サンプリングレート**—1 秒間にアナログ電波を約 204.8 万回（2.048 MSPS）デジタル数値として切り取る速度を示しています。

---

## 4. アンテナ健全性の定量評価と FM ストリーミング再生

ドライバが動作したら、実際に電波が受信できているかを定量データと音声の両面から確かめます。

### 4.1 `rtl_power` による S/N 比の定量テスト

「音が聞こえない」ときに、アンテナ・ケーブル・設定のどこに原因があるかを切り分けるため、まずは周波数ごとの信号エネルギー分布（**パワースペクトル密度**）を記録するロガー `rtl_power` で FM 放送帯（80MHz〜100MHz）を 10 秒間スキャンします。ここでは目的の信号電力と背景雑音電力の比である **S/N 比（SNR: Signal-to-Noise Ratio）** を確かめます。

```bash
rtl_power -f 80M:100M:100k -i 5 -e 10s fm_scan.csv
head -n 5 fm_scan.csv
```

#### 電波におけるデシベル（dB）の計算と読み方

電波の強さは「雑音」と「目的の信号」で何百倍・何万倍も差が開くため、そのままの倍率ではなく常用対数（$\log_{10}$）を使った **dB（デシベル）** で表します。電力の比をデシベル差 $\Delta\text{dB}$ に直す式は次のとおりです。

```math
\Delta\text{dB} = 10 \log_{10}\left(\frac{P_1}{P_0}\right)
```

| 記号 | 意味 | 補足 |
| :--- | :--- | :--- |
| $P_1$ | 信号の電力 | 放送局の電波の強さ（ワットなど） |
| $P_0$ | 基準となるノイズの電力 | 電波がない帯域の背景雑音 |
| $\log_{10}(x)$ | 常用対数 | 「10 を何乗すると $x$ になるか」を表す |

- **式の意味**: 掛け算で膨らんでいく電力の倍率を、「10 倍になるごとに `+10 dB` ずつ足し算で増えるものさし」に変換しています。つまり「信号ピークとノイズフロアの引き算（S/N 比）」が大きいほど、雑音の中から目的の電波がくっきり突き抜けていることを意味します。
- **展開ステップ**（なぜ +3 dB で 2 倍、+10 dB で 10 倍になるのか）:
  - 電力が **2 倍**（$P_1 / P_0 = 2$）のとき: $\log_{10}(2) \approx 0.301$ より、$10 \times 0.301 \approx +3.0\,\text{dB}$
  - 電力が **10 倍**（$P_1 / P_0 = 10$）のとき: $10^1 = 10$ なので $\log_{10}(10) = 1$、よって $10 \times 1 = +10\,\text{dB}$
  - 電力が **100 倍**（$P_1 / P_0 = 100$）のとき: $10^2 = 100$ なので $\log_{10}(100) = 2$、よって $10 \times 2 = +20\,\text{dB}$

今回のベランダ設置で得られた CSV を確認すると、目的の電波が存在しない帯域に常に横たわっている熱雑音や環境電磁ノイズの底辺レベルである**ノイズフロア**（約 `-10 dB`）に対し、各 FM 局の周波数で `+20〜25 dB`（電力比 100〜300 倍以上）の鋭いピークが立っており、アンテナ・仮想グラウンド・同軸ケーブルの回路が健全に機能していることが確認できました。

```mermaid
xychart-beta
    title "FM 放送帯の実測ピーク強度とノイズフロア基準線（-10 dB）"
    x-axis "周波数 [MHz]" ["ノイズ", "80.0", "81.3", "82.5", "90.5", "91.6"]
    y-axis "受信強度 [dB]" -15 --> 20
    bar [-10, 12, 11, 10, 15, 15]
    line [-10, -10, -10, -10, -10, -10]
```

グラフ上の水平ライン（`-10 dB` のノイズフロア）から各局の棒グラフがどれだけ高く突き抜けているかが、そのまま **S/N 比** に対応します。

| 周波数 | 局名 | 実測ピーク強度 | ノイズフロアとの差 (S/N 比) |
| :--- | :--- | :--- | :--- |
| 信号のない帯域 | （ノイズフロア） | 約 `-10 dB` | — |
| `80.0 MHz` | TOKYO FM | 約 `+12 dB` | 約 `+22 dB` |
| `81.3 MHz` | J-WAVE | 約 `+11 dB` | 約 `+21 dB` |
| `82.5 MHz` | NHK-FM | 約 `+10 dB` | 約 `+20 dB` |
| `90.5 MHz` | TBSラジオ（ワイドFM） | 約 `+15 dB` | 約 `+25 dB` |
| `91.6 MHz` | 文化放送（ワイドFM） | 約 `+15 dB` | 約 `+25 dB` |

### 4.2 リアルタイム FM ストリーミング再生

回路の健全性が確認できたので、音声に応じて電波（搬送波）の周波数をわずかに上下させる変調方式である **FM（Frequency Modulation: 周波数変調）** の電波を受信し、エッジ側で元の音声を取り出す処理（**復調**）を行います。復調した生 PCM 音声を SSH の標準出力経由で手元 PC の `ffplay` へ流し、リアルタイム再生します。

```mermaid
flowchart LR
    RF["81.3 MHz FM 電波"] -->|"200 kSPS サンプリング"| Demod["rtl_fm (-M wfm)<br/>ベースバンド FM 復調"]
    Demod -->|"48 kHz / 16-bit PCM<br/>(標準出力 → SSH)"| Play["ffplay (クライアント PC)<br/>リアルタイム音声出力"]
```

```bash
# クライアント PC 側から実行（終了は Ctrl + C）
ssh <WSLユーザー名>@<エッジPCのLAN_IP> "rtl_fm -M wfm -f 81.3M -s 200k -r 48k" | ffplay -nodisp -f s16le -ar 48000 -ch_layout mono -
```

| コマンド・オプション | 指定値 | 意味 |
| :--- | :--- | :--- |
| `rtl_fm -M` | `wfm` | **ワイドバンド FM** 復調モード（放送用に約 200 kHz の広い帯域幅を使う FM。アマチュア無線などの狭帯域 FM `nfm` とは帯域幅が異なる） |
| `rtl_fm -f` | `81.3M` | 受信中心周波数（J-WAVE: 81.3 MHz）。高い搬送波周波数から 0 Hz 付近の元の信号帯域（**ベースバンド**）へ落として処理する |
| `rtl_fm -s` | `200k` | SDR のサンプリングレート（FM 帯域をカバーする 200 kHz） |
| `rtl_fm -r` | `48k` | 出力音声の**リサンプリングレート**（200 kHz で取り込んだ信号を音声再生用の 48 kHz へレート変換する処理） |
| `ffplay -f / -ar` | `s16le` / `48000` | 16-bit リトルエンディアン、48 kHz モノラルの生 PCM として再生 |

コマンドを実行すると、ベランダのアンテナが拾った明瞭な FM 放送が手元 PC のスピーカーからリアルタイムで再生されました。

---

## 5. 常時稼働に向けた設計判断：WSL2 からネイティブ Ubuntu へ

ここまで WSL2 と `usbipd-win` で受信環境を構築しましたが、24 時間稼働の観測ステーションとして運用するうえで無視できない制約が見えてきました。Windows の再起動やスリープが発生するたびに USB パススルーが解除され、手動で `usbipd attach` をやり直す必要がある点です。

手元の Windows PC で手軽に SDR を試す用途には WSL2 + `usbipd-win` が便利ですが、ベランダの窓際に常時設置して自動観測を回すエッジノードとしては安定性に欠けます。

| 比較項目 | Windows 11 + WSL2 (`usbipd-win`) | ネイティブ Ubuntu クリーンインストール |
| :--- | :--- | :--- |
| USB デバイス認識 | 再起動・スリープのたびにパススルー再接続が必要 | 起動時から `/dev/bus/usb` に直接認識される |
| 導入の手軽さ | 既存 Windows 環境を壊さず試せる | OS 入れ替えが必要 |
| 常時稼働・遠隔運用 | Windows Update や電源管理の影響を受けやすい | OS 起動と同時に SSH や観測デーモンが自動復旧 |

この検証結果を踏まえ、常設のエッジ観測機となる GPD Pocket3 には**ネイティブの Ubuntu をクリーンインストールして運用する**構成へ切り替えました。

---

## おわりに

今回は、RTL-SDR Blog V4 と GPD Pocket3 を使い、ベランダのアンテナ設置からドライバビルド、定量テスト、リアルタイム FM ストリーミング再生、そして常時稼働を見据えた OS 判断までを進めました。仮想グラウンドの確保や V4 固有の R828D ドライバビルドといった初期のつまずきどころを押さえ、エッジ受信の土台を整えられました。

ネイティブ Linux 化した GPD Pocket3 の環境が手に入ったことで、次のステップはこのエッジ端末上で衛星の通過を自動追尾し、自律観測を回すことです。第2弾では、この 1 台のマシン上で k3s と KubeEdge を同居させ、**SGP4**（人工衛星の軌道要素から現在・未来の位置と速度を計算する標準的な軌道伝搬モデル）による軌道予測と、**ドップラー解析**（高速移動する衛星が近づくときは周波数が高く、遠ざかるときは低くずれるドップラー効果の解析）を組み合わせた衛星自動追尾基盤の構築過程を紹介します。

### 続編（シリーズ一覧）
その後、KubeEdge による自動追尾・ゼロスケール解析パイプラインの構築、気象衛星 METEOR-M2 の地球画像復調、AI 欠損補完と Text-to-SQL 日次改善ループまで進めています。
- 第2弾: [【ベランダ電波観測所 #2】KubeEdge×SDR で衛星電波を自動追尾する](https://qiita.com/tozastation/items/8a1ca95fe3280e19138b)
- 第3弾: [【ベランダ電波観測所 #3】KubeEdge で衛星電波の自動解析パイプラインを組む](https://qiita.com/tozastation/items/81b7bafbf4f4fc3893d9)
- 第4弾: [【ベランダ電波観測所 #4】気象衛星の地球画像を復調し、観測ダッシュボードを作る](https://qiita.com/tozastation/items/ef6437db3365c3efcf02)
- 第5弾: [【ベランダ電波観測所 #5】衛星画像の欠損をAIで補完し、Text-to-SQLで日次改善する](https://qiita.com/tozastation/items/e1bc653b67e620c9814e)

最後までお読みいただきありがとうございました！
