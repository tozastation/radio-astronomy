---
title: 【ベランダ電波観測所 #5】衛星画像の欠損をAIで補完し、Text-to-SQLで日次改善する
tags: PyTorch 機械学習 DuckDB dbt 宇宙
author: tozastation
slide: false
---
## はじめに

こんにちは、戸澤（@tozastation）です！  
宇宙が好きで、自宅のベランダから個人で電波天文学や人工衛星の観測を行う「ベランダ電波観測所」プロジェクトを進めています。

本プロジェクトの開発には AI エージェントの Antigravity（Orchestrator を利用し、Neon Medium と Hydrogen High を使い分け）を活用しています。まずは動かして形にしつつ、やったことを後から自分で深掘りして理解し直すための記録として、この記事やリポジトリにまとめています。

ソースコードや学習・解析パイプラインはすべて GitHub に公開しています。
- 観測・インフラ・診断基盤: [tozastation/radio-astronomy (GitHub)](https://github.com/tozastation/radio-astronomy)
- 衛星画像の AI 欠損補完パイプライン: [tozastation/ml-astronomy (GitHub)](https://github.com/tozastation/ml-astronomy)（`projects/radio-ml`）

---

## 前回の振り返りと今回のテーマ

これまでの歩みは次のとおりです。
- 第1弾: [【ベランダ電波観測所 #1】RTL-SDR Blog V4 と WSL2 で電波を受信する](https://qiita.com/tozastation/items/d875aa90dc07ee06ce29)
- 第2弾: [【ベランダ電波観測所 #2】KubeEdge×SDR で衛星電波を自動追尾する](https://qiita.com/tozastation/items/8a1ca95fe3280e19138b)
- 第3弾: [【ベランダ電波観測所 #3】KubeEdge で衛星電波の自動解析パイプラインを組む](https://qiita.com/tozastation/items/81b7bafbf4f4fc3893d9)
- 第4弾: [【ベランダ電波観測所 #4】気象衛星の地球画像を復調し、観測ダッシュボードを作る](https://qiita.com/tozastation/items/ef6437db3365c3efcf02)

第4弾では 137MHz 帯 Vダイポールアンテナと FM ブロックフィルタを導入して気象衛星 METEOR-M2 3 / 4 の地球画像を復調し、観測ダッシュボード（`satellite-viewer`）を作るところまで進めました。

ただ、ベランダ地上局で運用を続けると、建物や手すりによる遮蔽、壁面反射などで電波の強さが急に変わるフェージングが起き、画像に横一文字の「黒い帯（欠損）」が入ることが避けられません。そこで今回は、AI による欠損補完のアプローチ、実際の補完成果、そして DuckDB × dbt を土台に Text-to-SQL で日次改善ループを安定して回す仕組みを紹介します。

---

## 1. 気象衛星画像に黒い帯が入る理由

気象衛星 METEOR-M2 の電波を受信して SatDump で画像へ復調する全体の流れは第4弾で解説しています。METEOR-M2 には地球を撮影する多波長カメラ（**MSU-MR**: 可視光や赤外線を同時にスキャンするセンサー）が搭載されており、ここで撮られた 3 つの波長帯は、ネットワークのポート番号のようにパケット種別を識別する番号（**APID**: Application Process Identifier）を付けて別々のパケットとして送られます。

受信した 3 つの波長帯を人間が見やすいカラー写真にする際には、**AVHRR 221 合成**と呼ばれる定番の配色ルールを使います（AVHRR は米国気象衛星のセンサー由来の名称で、赤・緑に Ch2、青に Ch1 を割り当てるため `2-2-1` と呼びます）。

| チャネル | 波長帯 | 捉える対象 | `AVHRR 221` 合成での色割り当て |
| :--- | :--- | :--- | :--- |
| Ch1 (`MSU-MR-1`) | 可視光 (`0.64 μm`) | 雲や雪の反射 | Blue (B) |
| Ch2 (`MSU-MR-2`) | 近赤外 (`0.86 μm`) | 植物は強く反射し海は吸収するため、陸と海の境目がくっきり出る | Red (R) ・ Green (G) |
| Ch4 (`MSU-MR-4`) | 熱赤外 (`10.8 μm`) | 物体が出す熱を測るため、夜でも雲や海の温度が分かる | (赤外単体などで使用) |

※ 表中の `μm`（マイクロメートル）は $1\,\mu\text{m} = 10^{-6}\,\text{m}$（1 mm の 1,000 分の 1）という波長の単位です。人間の目に見える可視光は約 `0.38〜0.75 μm` で、それより波長が長いものが赤外線です。

![METEOR-M2 3 の横一文字欠損の実例（20261026_003009 Raw）](./images/ml_20261026_003009_raw.png)
*▲ 実際にベランダで受信した METEOR-M2 3（`20261026_003009`）の生画像。青や黄の細い横筋が「一部バンドだけの欠損」、太い黒帯が「全バンド同時欠損」です*

ベランダで電波が乱れたときに画像へ入る欠損は、大きく 2 種類あります。Ch1 だけが落ちると青成分が抜けて**黄色い横筋**になり、Ch2 だけが落ちると赤と緑の成分が抜けて**青い横筋**になります。さらに、電波の波（搬送波）のタイミングに受信機をピタッと合わせて 0/1 のデータを取り出す仕組み（キャリア同期／位相のロック）が一瞬途絶えると、数秒間データがまったく読めず、全チャネルが同時に欠けた高さ `40〜128 px` の太い黒帯になります。

上下の生きている画素をグラデーションで繋ぐだけの単純な補間（上下左右の隣接画素の明るさを直線的に平均して間を埋める**バイリニア補間**）では、黒帯の中に隠れた海岸線や雲の渦を予測できません。また、画像をいったん縮小して全体像を掴み、元のサイズに戻しながら細部を復元する定番の画像修復 AI（U-Net）に「画素ごとの予測値と正解値の差（絶対値）の平均だけを小さくせよ（L1 損失）」というルールで学習させると、雲（白）か海（黒）か迷った場所で大外れによる大きな減点を避けるため、無難な中間の灰色を答えた方が平均誤差を小さくできてしまいます。その結果、黒帯の中がすりガラスのようにぼやけてしまいます（平均ボケ）。

---

## 2. 補完アプローチの進化と手法を選んだ理由

ぼやけや広い黒帯の壁を越えるため、母艦 Mac（Apple Silicon）上の実験ノートブック `01`〜`13` で試行錯誤を繰り返し、大きく 4 つのステップでモデルを育てました。

```mermaid
flowchart LR
    S1["ステップ 1<br/>3 波長をバラバラで入力<br/>(生きている波長で助け合う)"] --> S2["ステップ 2<br/>陸と海の輪郭＋GAN<br/>(ぼやけず海岸線をくっきり)"]
    S2 --> S3["ステップ 3<br/>過去の晴天画像を混ぜる<br/>(残存 11.4% でも地形を復元)"]
    S3 --> S4["ステップ 4 (NB13)<br/>見る範囲を 2 倍＋自信度<br/>(広い黒帯に強く処理も高速化)"]
```

### ステップ 1: カラー合成後の 1 枚ではなく、3 波長をバラバラのまま渡す
最初は表示用に合成した RGB 画像 1 枚を、画像修復用の AI（U-Net）で穴埋めするところから始めました。高度約 35,786 km の赤道上空を地球の自転と同じ 24 時間周期で回り、常に日本周辺を 10 分おきに撮影し続けられる**静止気象衛星「ひまわり 8 号」**で基礎を学ばせてから METEOR の実測データに合わせて調整しましたが、合成後の 1 枚絵では「Ch1 は落ちたが Ch2 は生きている」という手がかりが失われてしまいます。

| 衛星 | 軌道・高度 | 観測の特徴 | 本プロジェクトでの役割 |
| :--- | :--- | :--- | :--- |
| **METEOR-M2 3 / 4** | 極軌道（高度 約 820 km） | 地球に近く高解像度だが、1 日数回しか通らずベランダ受信では欠損しやすい | ベランダで直接受信・復調する本番対象 |
| **ひまわり 8 号** | 静止軌道（高度 約 35,786 km） | 地球の自転と同期して常に日本上空に静止し、10 分おきに連続撮影 | 基礎学習・陸海輪郭・過去晴天画像の教師データ |

そこで生 3 波長と「どこが欠けたか」の情報をそのまま渡すように変えたところ、生きている別の波長から色を復元できるようになり、元の画像と予測画像の近さを dB で表す画質指標 **PSNR**（Peak Signal-to-Noise Ratio、数値が大きいほど元画像に近い高画質）が **`+8.8 dB`** と大きく跳ね上がりました（PSNR は対数スケールで `+3 dB` ごとに誤差が約半分になるため、`+8.8 dB` は平均二乗誤差（正解と予測の画素のズレを 2 乗して平均した値）が **約 1/7.6** に減ったことに相当します）。つまり「可視光が欠けても、同時に撮っていた赤外線を見れば雲や陸の形が分かる」という別角度のヒントが効くようになったわけです。

![同じ時刻でも波長ごとに欠損の位置がズレている 3 波長の比較](./images/ml_step1_3bands.png)
*▲ 3 波長に分けて見ると、ある波長が欠けていても別の波長に地形や雲の手がかりが残っていることが分かります*

### ステップ 2: 陸と海の輪郭をヒントに渡し、ぼやけを抑える
次の壁は、幅 `90 px` ほどにわたって全チャネルが欠けた黒帯の中にある海岸線でした。画像だけの情報では、90km 先の海岸線が 1px 単位でどこを通るかまでは当てられません。

そこで外部の地図サービスに頼るのではなく、ひまわり 8 号から作った「陸と海の輪郭」をヒントとして一緒に渡し、さらに絵を描く「生成役」と偽物を見抜く「鑑定役（Discriminator）」の 2 つの AI を競わせて学習する手法（GAN）を取り入れました。ぼやけた画像を出すとすぐ鑑定役に「偽物」と見抜かれるため、生成側が海岸線や雲の輪郭をくっきり描かざるを得なくなります。つまり「白地図を下敷きにして、ぼやけた下書きを厳しく採点しながら清書させる」イメージです。

![受信した生画像と位置合わせした陸海輪郭ヒントの比較](./images/ml_step2_coast_prior.png)
*▲ 生画像（左）と、モデルへヒントとして渡す陸と海の輪郭（右）。黒帯で隠れた部分の海岸線もオレンジの線で位置が分かります*

### ステップ 3: 過去の晴天画像を「状況に応じて混ぜる」仕組みを入れる
さらに検証を進めると、欠損せずに残った画素が全体の **`11.4%`** しかない厳しい上空通過（パス）では、当日の画像だけでは灰色の帯が残る限界が見えました。

そこで、ひまわり 8 号と過去に受信した METEOR 画像（推論対象自身は必ず除外してカンニングを防止）を地図座標に重ね直した「過去の晴天画像」をもう 1 つのヒントとして加えました。実測できた画素は 100% そのまま保ちつつ、欠損部分では AI が状況を見て自動で混ぜ具合を切り替えます。つまり、当日の画像と過去の晴天写真の 2 枚を重ねて、場所ごとに自動でブレンド比率（透明度）を調整するスライダーのような仕組みです。
- **当日の厚い雲が上下に迫っている場所**: 当日の周囲の画像を優先して、雲同士を自然に繋ぎます。
- **広い黒帯や欠損だらけのパス**: 過去の晴天画像の割合を増やし、地形や海岸線の細部を借ります。

![当日の受信画像・過去の晴天画像・AI 補完結果の比較](./images/ml_step3_temporal_blend.png)
*▲ 残存 11.4% の厳しいパスでも、過去の晴天画像（中段）の地形を借りながら当日の雲と自然に繋げられます（下段）*

### ステップ 4: 一度に見る範囲を縦横 2 倍に広げ、AI の「自信度」も一緒に出させる（NB13）
実測データでは `64 px` を超える黒帯が多かったため、現行の主力モデル（`NB13`）では AI が一度に見る範囲（パッチサイズ）を `64×64` から **`128×128`（面積 4 倍）** へ広げました。さらに、画像の明るさパターンを細かな模様（高周波）と大きな地形・雲塊（低周波）の**空間周波数**へ分解して一度に見渡す**高速フーリエ畳み込み（LaMa の FFC: Fast Fourier Convolution）**に変えたことで、推論時間も **22〜45% 短縮** できています。狭いフィルタを何層も重ねる代わりに周波数領域で画像全体を一度に参照するため、視野が広がりつつ処理も速くなります。つまり「虫眼鏡で狭い範囲だけを見るのをやめて、少し引いて全体を見ながら描く」ことで、広い黒帯でも迷子にならなくなりました。

あわせて、予測画像と同時に「その画素の予測にどれくらい迷っているか（統計学で予測分布のばらつきを表す**標準偏差 $\sigma$**＝大きいほど取り得る値の幅が広く迷っている状態）」も出力するようにしました。いわば、画素ごとの自信度ヒートマップです。

![パッチ拡大による80px欠損の比較と不確実性キャリブレーション](./images/ml_step4_patch_and_uncertainty.png)
*▲ 見る範囲を縦横 2 倍（`128×128`）にしたことで広い欠損でも地形がくっきり残り（上段）、自信度スコアも実際の誤差と綺麗に連動しています（下段）*

### この方針を選んだ 3 つの理由
細かい手法の組み合わせはいくつかありますが、今回の設計で大切にした軸は次の 3 つです。

1. **正解画像がなくても自動で学習できること**  
   受信画像には「欠損のないお手本ペア」がありません。無傷の領域にプログラムで疑似黒帯を貼り、人手ゼロで練習問題を自動生成する仕組み（自己教師あり学習）にしています。（参考: [Context Encoders (CVPR 2016)](https://arxiv.org/abs/1604.07379)）

```mermaid
flowchart LR
    Orig["受信画像<br/>(無傷領域を切り出し)"] -->|"自動で疑似マスク"| Mask["疑似黒帯を貼った問題<br/>(入力画像)"]
    Mask -->|"U-Net / GAN で推論"| Pred["AI が穴埋めした画像"]
    Pred -->|"元の無傷領域と比較して誤差計算"| Orig
```
2. **手元の Mac で実用的な速さで動くこと**  
   ゼロから絵を描く大型モデルではなく、実測画素の位置をそのまま保ちやすい軽量な U-Net ベースの構造にすることで、手元の Mac の GPU 計算機能（Apple Silicon MPS）上でサクッと学習・推論を回せるようにしました。（参考: [U-Net (MICCAI 2015)](https://arxiv.org/abs/1505.04597) / [LaMa (WACV 2022)](https://arxiv.org/abs/2109.07161) / [PyTorch MPS バックエンド公式ドキュメント](https://docs.pytorch.org/docs/stable/notes/mps.html)）
3. **架空の雲を勝手に描きすぎないこと**  
   近年よく使われる **Diffusion モデル（拡散モデル）**（画像にノイズを加えて壊す過程の逆再生＝ノイズ除去を何十ステップも繰り返して画像を生成する確率的生成モデル）は 100px 超の空白でもリアルな雲を描ける反面、何十ステップも計算するため動作が重く、「実際にはなかった架空の雲」を描いてしまうリスクがあります。気象観測として実測と推測の境界を守るため、軽量な広域モデルと不確実性マップの組み合わせを選びました。（参考: 拡散モデル補完の代表例 [RePaint (CVPR 2022)](https://arxiv.org/abs/2201.09865) / 画素ごとの不確実性推定 [Kendall & Gal (NeurIPS 2017)](https://arxiv.org/abs/1703.04977)）

（Notebook `01`〜`13` の詳しい実験履歴や数式・パラメータの詳細は [tozastation/ml-astronomy (projects/radio-ml)](https://github.com/tozastation/ml-astronomy/tree/main/projects/radio-ml) にまとめています）

---

## 3. 実際の補完結果

実際にベランダで受信した METEOR-M2 3 の実測パスを、最新の `NB13`（`128×128` パッチ対応モデル）で補完した結果です。不確実性マップは青が「高信頼（自信あり）」、赤〜黄が「低信頼（その日の雲の縁などで迷っている領域）」を表しています。

まずは第1章で見た `20261026_003009`（`792×1568`, 生存率 51.3%（欠損せず残った画素の割合）, 最大欠損 96 px）の補完後画像です。

![20261026 NB13 補完後](./images/ml_20261026_003009_inpainted.png)
*▲ 最新の `NB13` で補完した METEOR-M2 3（`20261026_003009`）の地球画像。画像の上部と下部を横切っていた太い黒帯や色抜けの筋が消え、日本列島周辺の海岸線と雲がひと繋がりに見えます*

| 補完前（Raw AVHRR 221） | 不確実性マップ（青:高信頼 / 赤:低信頼） |
| :---: | :---: |
| ![20261026 Raw](./images/ml_20261026_003009_raw.png) | ![20261026 Unc](./images/ml_20261026_003009_uncertainty.png) |

続いて、さらに受信条件が厳しかった `20261122_000222`（`168×1568`, 生存 11.4%, 最大連続欠損 128 px）の比較です。

| 補完前（Raw AVHRR 221） | 補完後（NB13） | 不確実性マップ（青:高信頼 / 赤:低信頼） |
| :---: | :---: | :---: |
| ![20261122 Raw](./images/ml_20261122_000222_raw.png) | ![20261122 NB13](./images/ml_20261122_000222_inpainted.png) | ![20261122 Unc](./images/ml_20261122_000222_uncertainty.png) |

特に `20261122_000222` は生存率わずか **11.4%**（最大連続欠損 128 px）という厳しいパスですが、かろうじて残った横ライン（衛星センサーが進行方向と直角に 1 行ずつ横にスキャンして撮る 1 ライン分の画像データ＝**走査線／スキャンライン**）と過去の基準画像が融合し、日本列島・北海道・樺太・沿海州の地形と当日の雲が自然に繋がっています。

### 広い黒帯の拡大比較と実測・補完の色分け

`64×64` パッチの `NB12` と `128×128` パッチの `NB13` を拡大比較した図です（`20261026_003009`）。

![20261026 広い黒帯の拡大比較](./images/ml_nb13_20261026_closeup.png)
*▲ NB12 では欠損帯の中央が横方向に淡く引き伸ばされていましたが、NB13 では海と陸の境界やテクスチャがより鮮明に繋がり、右上の雲の縁には高い不確実性（黄〜赤）が出力されています*

また、NB13 が出力する不確実性 $\sigma$ と実際の誤差 $|y - \hat{y}|$（$y$ が実測の正解画素値、$\hat{y}$〔ワイ・ハット〕が AI の予測値、$|y - \hat{y}|$ がその絶対誤差）の関係を幅 80px の全欠損テストで確かめたところ、Pearson 相関係数 $r = 0.4939$ を記録しました（相関係数は `-1`〜`+1` で 2 つの値の連動度合いを表す指標で、`+1` に近いほど連動が強く、ノイズを含む実測画像の画素単位で `0.49` は明確な正の連動を示します）。予測の自信度（$\sigma$）を 5 段階に分けて実測平均誤差（画素の明るさを `0〜1` に正規化した値での平均誤差）を比べると、次のように綺麗な右肩上がりになっており、「モデルが『自信がない』と示す場所ほど実際に誤差が大きい」ことが数値でも裏付けられています。

| モデルが示す自信度（$\sigma$ の 5 段階） | 実測平均誤差（`0〜1` 正規化） |
| :--- | :--- |
| 段階 1（最も自信あり・高信頼） | `0.0203` |
| 段階 2 | `0.0293` |
| 段階 3 | `0.0483` |
| 段階 4 | `0.0711` |
| 段階 5（最も迷っている・低信頼） | `0.1281` |

```mermaid
xychart-beta
    title "不確実性 σ の 5 段階と実測平均誤差の関係（段階 5 は段階 1 の約 6.3 倍）"
    x-axis "モデルが示す自信度（不確実性 σ の 5 段階）" ["段階1(高信頼)", "段階2", "段階3", "段階4", "段階5(低信頼)"]
    y-axis "実測平均誤差（0〜1 正規化）" 0 --> 0.14
    bar [0.0203, 0.0293, 0.0483, 0.0711, 0.1281]
```

さらに、実測と AI 推定を混ぜない配慮として、補完結果には「元の画像の上に、実測・一部救済・AI 補完の範囲を半透明の色で重ねた確認用画像（マスクオーバーレイ）」も必ず添えてオブジェクトストレージ（Garage S3）へ保存しています（PNG 群を先に送り、最後に完了マーカーの `metadata.json` を書き込むことで途中中断時の半端な状態を防いでいます）。

![実測・一部救済・AI 補完の範囲を色分けした確認用画像（20261026_003009）](./images/ml_20261026_003009_mask_overlay.png)
*▲ 確認用画像（マスクオーバーレイ）の例。色の付いていない部分が実測値、黄色の帯が一部バンドからの救済領域（`#D4A039`）、オレンジ色の帯が AI による全欠損補完領域（`#E07A38`）です*

（他パスの比較画像や数値検証の詳細は [inpainting_improvement_report.md](https://github.com/tozastation/ml-astronomy/blob/main/projects/radio-ml/docs/inpainting_improvement_report.md) にまとめています）

---

## 4. Text-to-SQL で日次改善ループを安定して回す

第4弾でも触れたとおり、この観測所では毎日 05:00 JST に Antigravity の `agy` CLI を定期実行し、直近の観測ログをもとにパラメータ調整や精度改善の調査・PR 作成を日次で回しています。ML の欠損補完モデルも同様に、日々の実測データから「`patch_size` を超える長い黒帯がどれくらい起きているか」「更新後に実測領域と AI 補完領域の境界での明るさの段差（`seam_jump_l1`）は減ったか」を追いながら改善したいと考えました。

ところが日次で改善を回しているうちに、良かれと思って入れたパラメータ調整のあとで、かえって受信や復号の精度が下がってしまうことがありました。原因を振り返ると、調整ロジックそのものよりも「調査するときの前提がズレていた」ことが問題でした。

Garage S3 の生 JSON に対して LLM へ直接集計や Text-to-SQL をさせると、動作確認用の固定サンプル（`GOLDEN` データ）や判定不能パス（`unknown`）が集計に混ざったり、衛星名の表記揺れで別集計になったりします。さらに、建物に遮られてそもそも電波が弱いだけの失敗を「デコーダ設定の問題」と取り違えて閾値をいじってしまうなど、毎回前提がぶれて誤った結論に繋がっていました。

そこで「AI が前提を間違えずに調査・Text-to-SQL を回せる仕組みを先に作ろう」と考え、観測所リポジトリ（`radio-astronomy`）の `analytics/` に [DuckDB](https://duckdb.org/) と [dbt-duckdb](https://github.com/duckdb/dbt-duckdb) を使った「軽量オントロジー」と「セマンティック層」を用意しました。衛星名の表記ルールや「実測か AI 推定か」の認識区分、原因の切り分け・シグナル発火のルールを YAML で構造化して定義し、その定義をもとに計算式を固定した公式集計ビュー（セマンティック層）を DuckDB 上に作っています。

※ ここでいうオントロジーは、W3C が策定したセマンティック Web 向けの知識表現規格である **RDF（Resource Description Framework）/ OWL（Web Ontology Language）** のような狭義の形式オントロジーや論理推論エンジンを指すものではありません。近年のデータ基盤や LLM 活用の文脈で用いられる「**ドメインの概念・関係・認識区分（実測と推定の境界）・判断ルールをコード化した軽量な運用オントロジー**」として、個人観測所の運用サイズに合わせて実装したものです。

```mermaid
flowchart LR
    Raw["Raw 層<br/>(S3 JSON / Git / YAML)"] -->|"正規化・GOLDEN除外"| Marts["Staging & Marts 層<br/>(表記統一・パス単位結合)"]
    Marts -->|"計算式を固定"| Sem["Semantic 層<br/>(公式集計ビュー)"]
    Sem -->|"閾値・ルールで判定"| Ont["Ontology 層<br/>(原因分類・シグナル発火)"]
```

| 比較項目 | 生ログに直接 Text-to-SQL | オントロジー＋セマンティック層を経由 |
| :--- | :--- | :--- |
| 衛星名の表記揺れ | `METEOR-M2 3` と `METEOR-M2-3` が別集計になる | `entities.yaml` で名前を 1 つに統一済み |
| テストデータの除外 | 検証用 `GOLDEN` や判定不能 `unknown` が混ざる | 公式ビューで自動除外済み |
| 失敗原因の切り分け | 電波が弱いだけの失敗を設定ミスと混同しやすい | `rules.yaml` の閾値で調整対象と遮蔽要因を分離 |
| 指標・劣化の定義 | 閾値や計算式がプロンプトごとに揺れる | `metrics.yaml` / `rules.yaml` に計算式と閾値を固定 |
| 実測と AI 推定の区別 | 補完後データと生の受信データが混同されやすい | 実測か AI 推定かの区分（`epistemic_status`）を列として保持 |

### DuckDB + dbt のモデルとスキーマ例

実際の `analytics/` 基盤では、**① YAML で前提・閾値を定義 → ② Marts / Semantic 層で集計 → ③ Ontology 層で原因分類・シグナル化 → ④ `schema.yml` でテスト** という 4 段階で DuckDB 上のテーブルを構築しています。

#### ① YAML でドメインの前提・表記統一・閾値を定義

まず `entities.yaml` で衛星名の表記揺れ（例: `METEOR-M2 3` と `METEOR-M2-3`）や実測・救済・AI 推定の 3 区分を定め、`rules.yaml` で「どの SNR 以上なら調整対象か」「どの割合を超えたら分布シフトとみなすか」といった閾値をコード化しています。

```yaml
# analytics/ontology/entities.yaml（抜粋）
satellites:
  - canonical_id: METEOR-M2-3
    satellite_type: WeatherSatellite
    canonical_signal: LRPT_QPSK_72K
    aliases:
      - METEOR-M2 3
      - METEOR-M2-3

epistemic_statuses:
  - id: Observed
    description: 実測信号から直接復調・観測されたデータ
  - id: PartiallyRecovered
    description: 一部バンド欠損を他バンド実測値から補完救済した領域を含むデータ
  - id: ModelEstimated
    description: 全バンド欠損領域に対して ML モデルおよび過去アトラスから推定された補完データ
```

```yaml
# analytics/ontology/rules.yaml（抜粋）
pass_diagnosis_thresholds:
  high_snr_db: 8.0
  tca_drift_sec: 15.0
  seam_jump_l1_degraded: 0.035
  degraded_tiers:
    - Tier C

tuning_signals:
  - signal_id: ML_MASK_DISTRIBUTION_SHIFT
    description: 実測パスにおけるパッチサイズ超過欠損または単一バンド欠落の割合が学習時の想定を上回っている
    large_gap_rate_pct_threshold: 30.0
    single_band_dropout_rate_pct_threshold: 25.0
    severity: medium
    recommended_action: ml-astronomy (projects/radio-ml) の次期学習でパッチサイズ拡大やバンドドロップ拡張比率の見直しを検討する
```

#### ② Marts / Semantic 層で特徴量フラグとモデル別集計を固定

次に Marts 層の `fct_inpaint_runs.sql` で、S3 の補完メタデータ（`stg_inpaint_runs`）と観測パス情報（`fct_passes`）を結合し、「一部バンド欠落か」「モデルの `patch_size` を超える欠損が起きたか」のフラグを付与します。その上で Semantic 層の `sem_inpaint_quality.sql` が動作確認用の `is_golden` を除外し、モデル別の公式集計ビューを作ります。

```sql
-- analytics/dbt_observatory/models/marts/fct_inpaint_runs.sql（抜粋）
with inpaint as (
    select * from {{ ref('stg_inpaint_runs') }}
),
passes as (
    select pass_id, observed_at_utc, canonical_sat_id, snr_db, is_golden
    from {{ ref('fct_passes') }}
)
select
    i.*,
    p.observed_at_utc,
    p.canonical_sat_id,
    p.snr_db,
    coalesce(p.is_golden, false) as is_golden,
    (coalesce(i.available_channels, '124') != '124') as is_single_band_dropout,
    (coalesce(i.max_gap_px, 0) > coalesce(i.patch_size, 64)) as exceeds_patch_size
from inpaint i
left join passes p
    on i.pass_id = p.pass_id
```

```sql
-- analytics/dbt_observatory/models/semantic/sem_inpaint_quality.sql（抜粋）
select
    coalesce(config_hash, 'unknown') as config_hash,
    max(model_name) as model_name,
    coalesce(model_mode, 'unknown') as model_mode,
    coalesce(notebook_ref, 'unknown') as notebook_ref,
    coalesce(patch_size, 64) as patch_size,
    count(*) as run_count,
    count(*) filter (where tier = 'Tier A') as tier_a_count,
    count(*) filter (where tier = 'Tier B') as tier_b_count,
    count(*) filter (where tier = 'Tier C') as tier_c_count,
    round(avg(seam_jump_l1), 4) as mean_seam_jump_l1,
    round(avg(mean_uncertainty), 4) as mean_uncertainty,
    round(100.0 * sum(case when is_single_band_dropout then 1 else 0 end) / nullif(count(*), 0), 2) as single_band_dropout_rate_pct,
    round(100.0 * sum(case when exceeds_patch_size then 1 else 0 end) / nullif(count(*), 0), 2) as large_gap_rate_pct
from {{ ref('fct_inpaint_runs') }}
where not coalesce(is_golden, false)
group by coalesce(config_hash, 'unknown'), coalesce(model_mode, 'unknown'), coalesce(notebook_ref, 'unknown'), coalesce(patch_size, 64)
```

#### ③ Ontology 層で原因分類・認識区分・改善シグナルを SQL 化

Ontology 層の `ont_pass_diagnosis.sql` では、`rules.yaml` の閾値を `{{ var(...) }}` で参照しながら、失敗原因（調整対象か、単なる電波微弱か）と認識区分（実測か AI 推定か）をパスごとに確定させます。さらに `ont_tuning_signals.sql` が集計結果から閾値超過を検知し、日次レビュー向けの根拠サマリ（`evidence_summary`）を自動で組み立てます。

```sql
-- analytics/dbt_observatory/models/ontology/ont_pass_diagnosis.sql（抜粋）
select
    p.pass_id,
    p.canonical_sat_id,
    p.observed_at_utc,
    p.outcome,
    p.snr_db,
    case
        when p.is_golden then 'GoldenBenchmark'
        when p.outcome = 'unknown' then 'UnverifiableSignal'
        when p.outcome = 'failure' and p.snr_db is not null and p.snr_db >= {{ var('high_snr_db') }}
            then 'HighSNRDecodeFailure'
        when p.outcome = 'failure' and p.actual_tca_drift_seconds is not null and abs(p.actual_tca_drift_seconds) >= {{ var('tca_drift_sec') }}
            then 'TcaDriftAnomaly'
        when p.outcome = 'failure'
            then 'LowSNRWeakSignal'
        when p.outcome = 'success' and i.pass_id is not null and (
            i.tier = 'Tier C'
            or (i.seam_jump_l1 is not null and i.seam_jump_l1 >= {{ var('seam_jump_l1_degraded') }})
        )
            then 'InpaintDegraded'
        else 'Healthy'
    end as failure_cause,
    case
        when i.pass_id is not null and coalesce(i.missing_pct, 0) > 0 then 'ModelEstimated'
        when i.pass_id is not null and coalesce(i.partial_valid_pct, 0) > 0 then 'PartiallyRecovered'
        else 'Observed'
    end as epistemic_status,
    case
        when p.is_golden then false
        when p.outcome = 'failure' and (
            (p.snr_db is not null and p.snr_db >= {{ var('high_snr_db') }})
            or (p.actual_tca_drift_seconds is not null and abs(p.actual_tca_drift_seconds) >= {{ var('tca_drift_sec') }})
        ) then true
        else false
    end as is_tunable
from {{ ref('fct_passes') }} p
left join {{ ref('fct_inpaint_runs') }} i
    on p.pass_id = i.pass_id
```

```sql
-- analytics/dbt_observatory/models/ontology/ont_tuning_signals.sql（ML シグナル抜粋）
ml_shift as (
    select
        config_hash, notebook_ref, patch_size, run_count,
        single_band_dropout_rate_pct, large_gap_rate_pct
    from {{ ref('sem_inpaint_quality') }}
    where large_gap_rate_pct >= {{ var('large_gap_rate_pct_threshold') }}
       or single_band_dropout_rate_pct >= {{ var('single_band_dropout_rate_pct_threshold') }}
)
-- ...（他のシグナルと union all で統合）
select
    'ML_MASK_DISTRIBUTION_SHIFT' as signal_id,
    'medium' as severity,
    notebook_ref || ' (' || config_hash || ')' as target_entity,
    '実測 ' || cast(run_count as varchar) || ' 件で patch_size(' || cast(patch_size as varchar) || 'px)超過率 ' || cast(large_gap_rate_pct as varchar) || '%, 単一Ch欠落率 ' || cast(single_band_dropout_rate_pct as varchar) || '%' as evidence_summary,
    'ml-astronomy (projects/radio-ml) の次期学習でパッチサイズ拡大やバンドドロップ拡張比率の見直しを検討する' as recommended_action
from ml_shift
```

#### ④ `schema.yml` の dbt テストで値域を厳格に縛る

最後に `models/ontology/schema.yml` で原因分類（`failure_cause`）・認識区分（`epistemic_status`）・改善シグナル（`signal_id`）の取り得る値を `accepted_values` テストで縛り、日次レビューの途中で列の値や命名がブレないようにしています。

```yaml
# analytics/dbt_observatory/models/ontology/schema.yml（抜粋）
version: 2

models:
  - name: ont_pass_diagnosis
    columns:
      - name: pass_id
        tests: [not_null, unique]
      - name: failure_cause
        tests:
          - not_null
          - accepted_values:
              arguments:
                values:
                  - GoldenBenchmark
                  - UnverifiableSignal
                  - HighSNRDecodeFailure
                  - TcaDriftAnomaly
                  - LowSNRWeakSignal
                  - InpaintDegraded
                  - Healthy
      - name: epistemic_status
        tests:
          - not_null
          - accepted_values:
              arguments:
                values: [Observed, PartiallyRecovered, ModelEstimated]
  - name: ont_tuning_signals
    columns:
      - name: signal_id
        tests:
          - not_null
          - accepted_values:
              arguments:
                values:
                  - RF_DECODER_TUNING
                  - TLE_OR_CLOCK_DRIFT
                  - REVISION_REGRESSION
                  - ML_MASK_DISTRIBUTION_SHIFT
                  - GALACTIC_NOISE_FLOOR_SPIKE
```

### 観測から次期モデル設計への改善ループ

```mermaid
flowchart LR
    S3["Garage S3<br/>(実測・AI補完結果)"] -->|"新しい分だけ取り込む"| DBT["DuckDB + dbt<br/>(sem_inpaint_quality)"]
    DBT -->|"patch_size超過 >= 30%<br/>単一Ch欠落 >= 25%"| Sig["ML_MASK_DISTRIBUTION_SHIFT<br/>シグナル検知"]
    Sig -->|"設計フィードバック"| Next["ml-astronomy 次期学習<br/>(例: パッチ 64 -> 128 へ拡大)"]
    DBT -->|"latest_report.json"| View["satellite-viewer<br/>(05 / ANALYTICS タブ)"]
```

このように dbt で集計式と値域テストを固定したテーブル（`sem_inpaint_quality` や `ont_tuning_signals`）が DuckDB 上に揃っているため、「モデルごとの補完品質と、パッチサイズ超過・単一バンド欠落の傾向を教えて」と聞けば、複雑な JSON パースやテストデータ除外を書かずに次の短い SQL だけで確認できます。

```sql
-- モデルバージョン別の実測品質とマスク分布シフト指標を比較
SELECT
    notebook_ref,
    model_name,
    patch_size,
    run_count,
    tier_a_count,  -- 品質ランク（Tier A/B/C）別の実行件数
    tier_b_count,
    tier_c_count,
    mean_seam_jump_l1,
    mean_uncertainty,
    single_band_dropout_rate_pct,
    large_gap_rate_pct
FROM sem_inpaint_quality
ORDER BY notebook_ref;
```

実測パスで「`patch_size` を超える連続欠損の割合（`large_gap_rate_pct` >= 30%）」や「単一バンド欠落の割合（>= 25%）」が閾値を超えると、`ont_tuning_signals` 上で `ML_MASK_DISTRIBUTION_SHIFT` シグナル（学習時に想定した欠損パターンと本番実測データのズレ＝マスク分布シフト）が自動で検知されます。実際、この「`64 px` パッチでは実測の連続欠損幅に負けている」という気づきが、`NB13` でパッチサイズを `128×128` へ広げる判断を後押しする根拠になりました。

診断レポートは毎日 05:00 JST の定期レビュー（`agy` CLI）から参照されるほか、Garage S3 経由で `satellite-viewer` の `05 / ANALYTICS` タブにも配信され、ブラウザからいつでもグラフを確認できます（基盤の詳細は [analytics/README.md](https://github.com/tozastation/radio-astronomy/blob/main/analytics/README.md) をご覧ください）。

---

## おわりに

今回は、ベランダで受信した気象衛星 METEOR-M2 画像の黒帯欠損を AI で補完するアプローチの進化と、DuckDB + dbt を土台に Text-to-SQL で日次改善ループを安定して回す仕組みを紹介しました。

単純な 1 枚画像の補完から始まり、3 波長の分離入力・陸と海の輪郭ガイド・過去画像の活用・見る範囲の拡大と不確実性マップ（`NB13`）まで進めたことで、生存率 11.4% の厳しいパスでも海岸線と雲を自然に復元できるようになりました。

今後は、100px を超える完全欠損帯の内部を少ない計算ステップで高速かつリアルに画像を生成できる次世代手法（ランダムなノイズ分布から目的の画像分布へ、滑らかな速度場＝微分方程式の軌道に沿って一直線に近い経路で変換する軽量 **Conditional Flow Matching** や少数ステップ Diffusion）の検証や、日々溜まる高受信率パスを自動的に学習データへ取り込む継続学習の仕組みにも挑戦していきます。

最後までお読みいただきありがとうございました！
