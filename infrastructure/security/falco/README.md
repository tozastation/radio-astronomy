# Falco + Falcosidekick UI による KubeEdge EDR セットアップ

本ディレクトリでは、GPD Pocket3（Ubuntu 26.04 LTS / k3s + KubeEdge EdgeCore 同居環境）向けに [Falco](https://falco.org/docs/)（`modern_ebpf`）および [Falcosidekick](https://github.com/falcosecurity/falcosidekick) / Falcosidekick UI を Helmfile でデプロイし、コンテナおよびホスト上の不審プロセスを検知する構成を定義します。

---

## 公式一次情報・リファレンスリンク

- **Falco 公式ドキュメント**: https://falco.org/docs/
- **Falco リポジトリ**: https://github.com/falcosecurity/falco
- **Modern eBPF Probe 仕様**: https://falco.org/docs/concepts/event-sources/kernel/#modern-ebpf-probe
- **Falcosidekick リポジトリ**: https://github.com/falcosecurity/falcosidekick
- **Falco 公式 Helm Charts**: https://github.com/falcosecurity/charts

---

## 1. 構成と設計のポイント

```mermaid
flowchart TB
    subgraph Host["GPD Pocket3 (Ubuntu 26.04 LTS)"]
        direction TB
        subgraph Edge["KubeEdge Edge ノード (gpd-pocket3-edge)"]
            Falco["Falco DaemonSet (modern_ebpf)<br/>hostNetwork: true / containerd CRI 参照"]
            Tracker["satellite-tracker<br/>(privileged: true)"]
            Falco -.->|"execve 等 syscall 監視"| Tracker
        end

        subgraph Cloud["k3s Cloud 側 (namespace: falco)"]
            SidekickSvc["Service: falcosidekick-edge-ingest<br/>NodePort :30281"]
            Sidekick["Falcosidekick Pod"]
            Redis["Redis (emptyDir / maxmemory 128mb)"]
            WebUI["Falcosidekick UI<br/>NodePort :30282"]

            SidekickSvc --> Sidekick
            Sidekick --> WebUI
            WebUI <--> Redis
        end

        Falco -->|"http://127.0.0.1:30281 (JSON)"| SidekickSvc
    end
```

1. **同一ホストでの重複監視回避**: GPD Pocket3 上では k3s と EdgeCore が同一カーネルを共有しているため、`falco` は `node-role.kubernetes.io/edge: ""` のみにスケジュールします。
2. **Modern eBPF (`modern_ebpf`) の採用**: Ubuntu 26.04 LTS のカーネル（BTF 対応）上で動作するため、カーネルヘッダ導入や `falco-driver-loader` によるモジュールビルドが不要です。
3. **KubeEdge ネットワーク・API 制約への対応**:
   - Edge ノード上の Pod は k3s の ClusterIP DNS を解決できないため、`falco` と `falcosidekick` を別リリースに分離し、`falco` から `hostNetwork: true` 経由で `http://127.0.0.1:30281`（`falcosidekick` の NodePort）へイベントを送信します。
   - Kubernetes API Server へのメタデータ問い合わせ（`k8s-metacollector`）は無効化し、`/run/containerd/containerd.sock` および `/run/k3s/containerd/containerd.sock` の CRI/OCI アノテーションから Pod 名・Namespace を直接解決します。

---

## 2. デプロイ手順（GPD Pocket3 上で実行）

事前に `helm` と `helmfile` がインストールされ、`kubectl` が k3s クラスタを向いている状態で実行します。

```bash
cd infrastructure/security/falco

# 1. Falcosidekick (UI/Redis 含む) と Falco を Helmfile でデプロイ
helmfile apply

# 2. Edge からのイベント受信用に Falcosidekick の固定 NodePort (:30281) Service を作成
kubectl apply -f service-falcosidekick-nodeport.yaml

# 3. Falco DaemonSet に KubeEdge 適合パッチ (hostNetwork / SA トークン無効化) を適用
kubectl patch daemonset falco -n falco --patch-file patch-falco-kubeedge.yaml
```

デプロイ状況の確認:

```bash
kubectl get pods,svc -n falco -o wide
```

---

## 3. Falcosidekick UI へのアクセス

ブラウザで以下へアクセスします。

- URL: `http://<GPD_POCKET3_IP>:30282`
- 初期ログイン: `admin` / `admin`（`values-falcosidekick.yaml` の `webui.user` で変更可能）

---

## 4. カスタム EDR ルール（`values-falco-edge.yaml`）

標準の Falco ルールに加え、本観測所向けのカスタムルール（`edr-edge-rules.yaml`）を組み込んでいます。

| ルール名 | 優先度 | 検知対象 |
| :--- | :--- | :--- |
| `Unexpected Process in Satellite Tracker` | `CRITICAL` | 特権コンテナ `satellite-tracker` 内で許可プロセス（`sh`, `satellite-tracker-rs`, `tee`）以外が実行された場合 |
| `Suspicious Network or Recon Tool in Container` | `WARNING` | コンテナ内で `curl`, `wget`, `nc`, `ncat`, `netcat`, `socat`, `nmap`, `ssh`, `scp`, `sftp` が実行された場合 |
| `Non-Entrypoint Shell Spawned in Container` | `WARNING` | コンテナの初期エントリポイント以外からシェル（`sh`, `bash`, `dash`, `ash`, `zsh`）が起動された場合 |
| `Outbound Connection to Non-Standard Public Port` | `WARNING` | ホスト上プロセス・コンテナから非標準ポート（80/443/53 以外）への外部 TCP 接続を検知した場合 |
| `Host Process Outbound Public Connection` | `NOTICE` | ホスト上プロセス（定常インフラプロセス除く）から標準ポート（80/443/53）への外部 TCP 接続を行った場合 |

---

## 5. 動作確認（安全な EDR 検知テスト）

デプロイ後、テスト用コンテナや実行中コンテナで安全なコマンドを実行し、Falco ログおよび Falcosidekick UI に検知結果が出ることを確認します。

```bash
# 例 1: 一時コンテナで /etc/shadow を読み取る (Falco 標準ルールで検知)
kubectl run falco-test --rm -it --restart=Never --image=alpine -- cat /etc/shadow

# 例 2: Falco DaemonSet の JSON ログを直接確認
kubectl logs -n falco -l app.kubernetes.io/name=falco -c falco --tail=50
```

Falcosidekick UI（`http://<GPD_POCKET3_IP>:30282`）の Events 一覧にも同イベントが表示されれば、Edge → Cloud のパイプラインは正常に動作しています。

---

## 6. 定期チェック & 宛先 IP の PTR / RDAP 逆引きサマリ

Falcosidekick UI API に蓄積されたイベントとアウトバウンド接続先 IP を集計し、DNS 逆引き（PTR）および RDAP 所有組織名を付与した Markdown サマリを生成するスクリプトを用意しています。

```bash
# 手動で直近 24 時間の EDR・アウトバウンドサマリを確認する
python3 scripts/collect_falco_edr_summary.py --since-hours 24
```

- **キャッシュ**: 解決した PTR / RDAP 結果は `~/.cache/falco-edr-ip-cache.json` に 24 時間キャッシュされます。
- **定期ヘルスチェック連携**: [scripts/collect_system_health.py](../../../scripts/collect_system_health.py) のセクション 5 として自動出力されるため、定期健全性チェック（`scripts/run_system_health_check.sh`）のレポートに自動統合されます。

---

## 7. 今後の拡張メモ

- **CloudCore を別 PC へ物理分離する場合**: `values-falco-edge.yaml` の `falco.http_output.url` を `http://127.0.0.1:30281` から `http://<CLOUD_HOST_IP>:30281` へ変更し、`helmfile apply` を再実行します。
- **Discord / Slack 通知の追加**: `values-falcosidekick.yaml` の `config:` ブロック内のコメントを外して Webhook URL を設定し、`helmfile apply` を再実行します。
