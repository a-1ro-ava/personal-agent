---
title: トピックグラフの構成と再生成
description: Foundry IQ のトピックグラフ (プレビュー) を通常検索とは独立した知識ベースとして構成し、Functions で自動再生成する仕組みと手動手順
ms.date: 2026-11-29
ms.topic: how-to
---

## 構成

トピックグラフは `searchIndex` 種別のナレッジソースでのみ利用できるため、通常検索とは別の知識ベースとして構成しています。

| 用途         | ナレッジソース                   | ナレッジベース       | 対象インデックス                                       |
|--------------|----------------------------------|----------------------|--------------------------------------------------------|
| 通常検索     | `content-blob-ks` (`azureBlob`)  | `personal-kb`        | `content-blob-ks-index` (Blob 取り込みで自動生成)      |
| トピック探索 | `content-topic-ks` (`searchIndex`) | `personal-topic-kb`  | 同じ `content-blob-ks-index` を参照                    |

トピックインデックス `topicgraph-personal-agent-<generation>` は `foundry-iq-skills` プラグインの `topic-graph-build` CLI で作成します。CLI の `configure-retrieval` がコンテンツインデックスのベクトル項目 `snippet_vector` にトピックプロファイルを結び付けます。保存済みの既定値は `none` で、エージェントの `explore_topics` がリクエストごとに `diverse` または `balanced` を指定します。

`TOPIC_KNOWLEDGE_BASE_NAME` が未設定の環境では、`explore_topics` は通常検索 (`effort=medium`、最大 20 件) で代替し、結果に `mode: explore-fallback` を付けます。

## 初回構成

1. プラグインのランタイムを準備します。GitHub Copilot CLI でプラグインを導入するか、[公開ソース](https://github.com/microsoft/GitHub-Copilot-for-Azure/tree/main/plugins/foundry-iq-skills)を取得して、Python 3.12 から 3.14 で `bootstrap.py setup topicgraph` を実行します。

   ```powershell
   $env:FOUNDRY_IQ_PYTHON = (uv python find 3.13)
   & $env:FOUNDRY_IQ_PYTHON -I "<plugin-root>\graph\runtime\bootstrap.py" setup topicgraph
   ```

2. `searchIndex` 種別のナレッジソースとナレッジベースを作成します。`content-topic-ks` が既に存在する場合は変更しません (`configure-retrieval` の設定を上書きしないため)。

   ```powershell
   $v = azd env get-values --output json | ConvertFrom-Json
   $v.PSObject.Properties | ForEach-Object { Set-Item "Env:$($_.Name)" $_.Value }
   uv run scripts/setup_foundry_iq.py --topic-graph
   ```

3. 下記「トピックの生成と有効化」を実行し (または下記「自動再生成」の手動起動を使い)、`azd deploy` でエージェントを再デプロイします。

## 自動再生成

Function App の `daily_topic_refresh` が毎朝 7:00 JST (収集の 1 時間後) にコンテンツインデックスのチャンク数を調べ、前回の自動生成時から `TOPIC_GRAPH_GROWTH_RATIO` 倍 (既定 1.5) 以上に増えていればトピックを作り直します。自動生成の記録がまだない場合は、チャンク数が `TOPIC_GRAPH_MIN_CHUNKS` (既定 100) 以上であれば作り直します。インデクサーの実行中と、`content-topic-ks` が存在しない環境では何もしません。

処理は [topic_refresh/refresh.py](../src/functions/topic_refresh/refresh.py) が `topic-graph-build` CLI を順に呼び出します。

1. `plan` → `apply --confirm-writes` → `verify` で新しい世代を作成・検証します
2. `plan-retrieval` → `configure-retrieval --confirm-writes` → `verify-retrieval` で `content-topic-ks` と `personal-topic-kb` を新しい世代に切り替えます (保存する既定値は `none`)
3. 切り替えを確認した後、`topicgraph-personal-agent-` で始まるインデックスのうち、新しい世代と直前に使っていた世代以外を削除します

> [!IMPORTANT]
> 自動再生成では CLI の承認カードを表示しません。所有者が無人実行を事前に承認しています (2026-11-29)。直前の世代は切り戻し用に 1 つだけ残ります。

| 項目               | 内容                                                                                                    |
|--------------------|---------------------------------------------------------------------------------------------------------|
| CLI                | `topicgraph_skills` wheel を `scripts/fetch_topicgraph_wheel.py` が固定コミットから取得し、SHA-256 を検証して `src/functions/vendor/` に置きます (git 管理外、postdeploy と CI が実行) |
| ネイティブバイナリ | 実行時に `Azure/foundry-iq-tool-releases` の固定リリース (Linux 版) を `/tmp` に取得します                |
| 状態               | Blob コンテナー `topicgraph` の `status.json` (最新の確認・生成・エラー) と `runs/<runId>.zip` (CLI の状態ディレクトリ。`scratch` を除く) |
| 権限               | Function App の ID に Search Service Contributor、Search Index Data Contributor、Foundry アカウントの Cognitive Services OpenAI User |
| 設定               | `TOPIC_GRAPH_AUTO_REFRESH` (`false` で停止)、`TOPIC_GRAPH_GROWTH_RATIO`、`TOPIC_GRAPH_MIN_CHUNKS`、`TOPIC_GRAPH_MODEL_DEPLOYMENT` (トピック名付け、既定 `gpt-5.4-mini`) |

手動で起動するには関数キーを付けて `POST https://<function-app>.azurewebsites.net/api/topic-graph/refresh` を呼び出します。本文 `{"force": true}` で増加量にかかわらず作り直します。生成には数分かかるため、要求はキュー `topicgraph-refresh` を経由して実行され (再試行なし)、結果は `GET /api/topic-graph/status` で確認します。

失敗した場合は `status.json` の `lastError` に段階 (`stage`) と CLI のエラーコードが残り、旧世代は削除されません。途中まで作成されたインデックスは、次に成功した実行で削除されます。

## トピックの生成と有効化 (手動)

自動再生成を使わずにこの PC から作り直す場合の手順です。以下では `tgb` を `topic-graph-build` の起動コマンドとして表記します。

```text
tgb = <python> -I <plugin-root>\graph\runtime\bootstrap.py run topicgraph topic-graph-build
```

状態ディレクトリは `.foundry-iq/topicgraph-state` (git 管理外) を毎回使います。書き込みを伴う手順はすべて承認カードの確認が必要です。

1. `doctor`、`inspect`、`plan` で読み取り専用の確認と計画を行います。フィールドは `--key-field uid --text-field snippet --source-field blob_url --vector-field snippet_vector --embedding-model-id text-embedding-3-large` を指定し、トピック名付けのモデルは `plan` に `--model-endpoint https://<account>.openai.azure.com/ --model-deployment gpt-5.4-mini --model-name gpt-5.4-mini` で渡します。
2. 承認後に `plan` が出力した `apply_command` をそのまま実行し、`verify --generation-id <id>` で検証します。
3. `plan-retrieval --generation-id <id> --topic-diversity off --knowledge-source content-topic-ks --knowledge-base personal-topic-kb` で有効化を計画し、承認後に `configure-retrieval --plan-id <id> --confirm-writes` と `verify-retrieval --plan-id <id>` を実行します。`state: configured` になれば完了です。

`publish` はこの PC でトピックを閲覧するためだけの操作で、エージェントの検索には不要です。

## 再生成

日次収集で追加された文書は、トピックインデックスを作り直すまでトピックに属しません。通常は上記「自動再生成」が増加量に応じて作り直します。手動で作り直す場合は上記「トピックの生成と有効化 (手動)」を新しい世代で再実行し、旧世代は `generations` と `plan-retire` で確認してから削除します。手動で作った世代も、次に自動再生成が成功したときに直前の世代でなければ削除されます。

## 検証結果 (2026-11-18)

* 149 チャンクから 7 トピックを生成しました (カバレッジ 1.0、名付けは gpt-5.4-mini で 7 回呼び出し、ビルド約 4 分)
* 推奨の 2,000 チャンクを下回るため、トピックはまだ粗い分類です
* 同じ質問で `topicGraph` を `none`、`balanced`、`diverse` に切り替えると返る根拠の構成が変わり、`diverse` では異なる文書の組み合わせになりました。データ量が少ないため、品質向上の有無はまだ判断できません
* 広い質問「収集した情報全体のテーマや傾向」に対し、通常検索 (`personal-kb`) は根拠 0 件、トピック探索 (`personal-topic-kb`) は 20 件を返しました。応答時間はトピック探索が約 6 から 7 秒、通常検索が約 4 秒です
* `setup_foundry_iq.py` の再実行 (Blob ナレッジソースの更新) とインデクサー実行の後も、コンテンツインデックスのトピック結び付けは維持されました

## 残る検証事項

* データ量を増やした後の品質・遅延・コストの比較 (評価スイートで `none` と `diverse` を比較)
* 特定トピックへの絞り込みはトピックグラフでは提供されないため、メタデータ項目と `filterAddOn` で代替できるか
* Blob ナレッジソースの定義変更 (埋め込みモデル変更など) でインデックスが再作成された場合の再構成手順
