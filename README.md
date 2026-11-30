---
title: パーソナル情報収集エージェント
description: Microsoft Agent Framework で実装し Foundry Hosted Agent として動かす個人向け情報収集・調査エージェント
ms.date: 2026-11-29
ms.topic: overview
---

## 概要

日々の情報収集・蓄積・検索・深掘りを支援する個人向けエージェントです。要件は [docs/requires.md](docs/requires.md) を参照してください。

| 構成要素                                                       | 実装                                                                 | リージョン |
|----------------------------------------------------------------|----------------------------------------------------------------------|------------|
| エージェント                                                   | Microsoft Agent Framework (Python) / Foundry Hosted Agent            | East US 2  |
| モデル                                                         | `decision-1.1` (Microsoft-Decision-1.1、ターンごとのモデル振り分け)、`gpt-6.1-sol` (深い調査・既定)、`gpt-6-luna` (軽い依頼)、`gpt-5.6-terra` (文章作成・図解)、`gpt-5.4-mini` (検索計画)、`gpt-5.4-mini-search` (Web検索サブエージェント)、`gpt-image-2` (図解)、`text-embedding-3-large` | East US 2  |
| 情報検索基盤                                                   | Foundry IQ (サーバーレス Azure AI Search) のナレッジベース            | Japan East |
| 原本・正規化コンテンツ・HTMLレポート・図解                     | Azure Blob Storage (`raw` / `content` / `artifacts`)                 | Japan East |
| 収集対象・メタデータ・ログ・候補                               | Azure Cosmos DB (サーバーレス)                                       | Japan East |
| 定期収集                                                       | Azure Functions (Flex Consumption) 毎朝 6:00 JST                     | Japan East |

## 処理の流れ

```text
[Functions 06:00 JST] Cosmos DB sources ─▶ 収集 (RSS / Web / GitHub Releases / arXiv)
        │                                       │
        │                    raw/ (原本)  ◀─────┤
        │                    content/ (正規化 Markdown) ◀─┘
        └─▶ items / runs (Cosmos DB) ─▶ indexer 実行 ─▶ Foundry IQ (content-blob-ks / personal-kb)
                                                           └─ 同じインデックスを content-topic-ks / personal-topic-kb
                                                              がトピックインデックス付きで参照

[Functions 07:00 JST] チャンク数が前回生成時の 1.5 倍以上 ─▶ topic-graph-build でトピックを再生成し切り替え

[Hosted Agent] ユーザー ─▶ ModelRoutingMiddleware (Microsoft-Decision-1.1 で Luna / Terra / Sol を選択)
                        ─▶ explore_topics (トピックグラフ) ─▶ search_knowledge (通常検索)
                        ─▶ web_research (検索専用モデルで Web 検索し要約) ─▶ 回答 (出典付き) ─▶ save_html_report (artifacts/)
                        ─▶ 「絵にして」と明示されたときだけ generate_illustration (gpt-image-2) ─▶ 会話に画像表示 + artifacts/images/
                        ─▶ propose_source_candidate ─▶ ユーザー承認 ─▶ approve_source_candidate ─▶ sources
```

応答モデルはターンごとに `ModelRoutingMiddleware` が選びます。ユーザーの最新メッセージと直前の回答の末尾を `ROUTER_MODEL_DEPLOYMENT_NAME` (既定 `decision-1.1`、モデルは Microsoft-Decision-1.1) の Decision API (`/providers/microsoft/v1/systemone`) に `choice` 質問として送り、選ばれた区分のデプロイでそのターンを実行します。

| 区分      | 依頼の例                                                     | デプロイ                                                  |
|-----------|--------------------------------------------------------------|-----------------------------------------------------------|
| `light`   | 雑談、短い事実確認、新着一覧、収集対象の提案・承認、短い追加質問 | `LIGHT_MODEL_DEPLOYMENT_NAME` (`gpt-6-luna`)              |
| `writing` | レポート・要約・文書の作成や書き直し、翻訳、図解               | `WRITING_MODEL_DEPLOYMENT_NAME` (`gpt-5.6-terra`)         |
| `deep`    | 複数の情報源にまたがる深掘り調査、比較・動向分析、計画立案     | `AZURE_AI_MODEL_DEPLOYMENT_NAME` (`gpt-6.1-sol`)          |

確信度が `ROUTER_MIN_CONFIDENCE` (既定 0.6) 未満のとき、`cannot_tell` が選ばれたとき、Decision API の呼び出しに失敗したときは `AZURE_AI_MODEL_DEPLOYMENT_NAME` で応答します。Decision API はアカウントのエンドポイントで呼び出すため、postdeploy フックがエージェント ID に `Cognitive Services User` を付与します。`ROUTER_MODEL_DEPLOYMENT_NAME` が空の場合、振り分けは無効です。

各ターンの振り分け結果は、Cosmos DB の `conversations` の `routing` フィールドに `{model, reason, tier, confidence}` として記録されます。`reason` は `routed` (区分どおり)、`low_confidence`、`abstain` (`cannot_tell`)、`unmapped`、`error`、`empty` のいずれかです。

振り分けの精度は [src/agent/datasets/routing-cases.jsonl](src/agent/datasets/routing-cases.jsonl) (区分ごとに 20 件の正解付き依頼) で評価します。

```powershell
.\src\agent\.venv\Scripts\python.exe scripts\eval_routing.py --thresholds 0.3,0.4,0.5,0.6,0.7,0.8,0.9,0.95
```

スクリプトは各依頼を `decision-1.1` で 1 回ずつ分類し、エージェントと同じ判定 (`choose_model`) をしきい値ごとに再現して、正解率、`quality_risk` (期待より弱いモデルが応答した割合)、`extra_cost` (軽い依頼を既定モデルが応答した割合) を表示します。推奨値は、`quality_risk` が 2% 以下で正解率が最も高いしきい値の範囲の中央で、0.5 未満は推奨しません。結果は `src/agent/results/` (Git 対象外) に JSON で保存されます。

2026-11-29 の評価結果は次のとおりです。

* 分類そのものは 60 件すべて正解 (100%)
* しきい値 0.5〜0.8 で正解率 96.7%、`quality_risk` 0%。推奨値は 0.6 で、既定値のまま
* 確信度が低く既定モデルに回ったのは「今日の新着3件をそれぞれ2〜3行で要約して」(writing、0.39) と「OK」(light、0.41) の 2 件で、コストが増えるだけで品質は下がりません

Web 検索は `web_research` ツールが専用デプロイ (`WEB_SEARCH_MODEL_DEPLOYMENT_NAME`) のサブエージェントで実行し、出典付きの要約だけを応答モデルへ返します。検索結果の大量のトークンが応答モデルのレート制限 (TPM) を消費しないようにするためです。429 は指数バックオフで再試行します。`WEB_SEARCH_MODEL_DEPLOYMENT_NAME` が空の場合は応答モデル自身が Web 検索します。

`BROWSER_TOOLBOX_NAME` を設定した場合のみ、`test_browser_automation` で [Playwright の公開デモ](https://demo.playwright.dev/todomvc/) への接続を検証できます。これは接続テスト専用であり、認証付きサイトや定期収集には対応していません。空の場合は無効です。

調査内容の図解は `generate_illustration` ツールが `IMAGE_MODEL_DEPLOYMENT_NAME` (既定 `gpt-image-2`) のデプロイで生成します。画像は JPEG (1024x688 / 1024x1024 / 688x1024) で、Teams のインライン画像の制限 (1 辺 1024 px 以下、1 MB 以下) に収まります。生成した画像は `IllustrationDisplayMiddleware` が応答に Responses の `image_generation_call` 項目として追加するため、対応するクライアントでは会話に直接表示されます。あわせて `artifacts/images/` に保存して閲覧リンクも返し、`save_html_report` の `image_blobs` に渡すとレポートへ埋め込めます。画像生成はアカウントの `/openai/v1` エンドポイントを呼ぶため (プロジェクトの `/openai/v1` は画像生成を扱わない)、postdeploy フックがエージェント ID に `Cognitive Services OpenAI User` を付与します。`IMAGE_MODEL_DEPLOYMENT_NAME` が空の場合、図解は無効です。

## リポジトリ構成

| パス                                                           | 内容                                                                                   |
|----------------------------------------------------------------|----------------------------------------------------------------------------------------|
| [azure.yaml](azure.yaml)                                       | azd プロジェクト (Foundry プロジェクト、モデル、Hosted Agent、フック)                  |
| [src/agent](src/agent)                                         | Hosted Agent (`main.py`、`agent_core/`)                                                |
| [src/functions](src/functions)                                 | 定期収集 Function App (`function_app.py`、`collector/`)                                |
| [src/shared/pa_shared](src/shared/pa_shared)                   | 収集対象の定義と正規化 (各アプリへ `scripts/sync_shared.py` でコピー)                  |
| [support-infra/main.bicep](support-infra/main.bicep)           | Foundry IQ、Blob、Cosmos DB、Functions、RBAC                                           |
| [scripts](scripts)                                             | azd フック、Foundry IQ 構成、収集対象の初期登録                                        |
| [config/sources.seed.json](config/sources.seed.json)           | 初期の収集対象                                                                         |
| [docs/topic-graph.md](docs/topic-graph.md)                     | トピックグラフ (プレビュー) の構成・再生成手順と検証結果                               |

> [!NOTE]
> `infra/` 配下に Bicep を置くと `microsoft.foundry` プロバイダーがそれをプロビジョニングテンプレートとして扱うため、補助リソースは `support-infra/` に置いています。

## デプロイ

前提: `az login` と `azd auth login` 済み、`uv`、Azure Functions Core Tools、PowerShell 7。

```powershell
azd provision   # Foundry + モデル → postprovision フックで補助リソース、Foundry IQ、初期収集対象を構成
azd deploy      # Hosted Agent → postdeploy フックで Functions を発行し、エージェント ID にロールを付与
```

フックだけを再実行する場合は `azd hooks run postprovision` または `azd hooks run postdeploy` を使います。
Hosted Agent だけを更新し Function App の再発行を省略する場合は、PowerShell で
`$env:PERSONAL_AGENT_SKIP_FUNCTIONS_DEPLOY='1'; azd deploy personal-agent` を実行し、
実行後に `$env:PERSONAL_AGENT_SKIP_FUNCTIONS_DEPLOY` を削除してください。エージェントのロール設定は実行されます。

## ローカル実行とテスト

```powershell
cd src/agent
uv sync
azd ai agent run --no-client            # http://localhost:8088
azd ai agent invoke --local "今日の新着を教えて"
```

VS Code では `F5` (Debug Local Agent/Workflow HTTP Server) で起動すると Agent Inspector が開きます。`src/agent/.env` は `.env.example` を元に `azd env get-values` の値で作成してください。

```powershell
cd src/agent; .\.venv\Scripts\python.exe -m pytest -q tests
cd src/functions; .\.venv\Scripts\python.exe -m pytest -q tests
```

## 運用

* 収集を手動で再実行するには `POST https://<function-app>.azurewebsites.net/api/collect` (関数キー必須、本文 `{"sourceIds": [...]}` は任意) を呼び出します
* 実行結果は Cosmos DB の `runs`、収集対象ごとの最終結果は `sources.lastRun` に記録されます
* 収集対象の追加は、エージェントとの会話で候補を提案させ、候補 ID を示して承認する方法を基本とします
* 初期登録を追加するには `config/sources.seed.json` を編集して `uv run scripts/seed_sources.py` を実行します
* HTML レポートと図解は `artifacts` コンテナに保存され、24 時間有効な読み取り専用リンク (ユーザー委任 SAS) が返されます。`REPORT_LINK_HOURS=0` でリンク発行を無効化できます
* トピックグラフは毎朝 7:00 JST にチャンク数の増加を確認し、前回の自動生成時から 1.5 倍以上に増えていれば自動で作り直します。状態は `GET /api/topic-graph/status`、手動起動は `POST /api/topic-graph/refresh` (関数キー必須、`{"force": true}` で強制) です ([docs/topic-graph.md](docs/topic-graph.md))

## 設計上の判断

* 収集対象の登録は、ユーザーの最新メッセージに承認発言が含まれる場合だけ受け付けます (`approve_source_candidate` がサーバー側で照合)
* 図解は、ユーザーの最新メッセージに「絵にして」「イラストで」「図解して」などの明示的な依頼がある場合だけ生成します (`generate_illustration` がサーバー側で照合し、1 回の依頼につき最大 2 枚)。「画像生成AIの動向」のような話題の言及では生成しません
* 却下した候補は 90 日間再提案しません。同じ対象の提案は決定的な候補 ID に集約されます
* RSS と arXiv の項目は初回取得の内容を保持し、Web ページと GitHub リリースは内容ハッシュで更新を検出します
* Web ページと記事本文の取得では robots.txt を確認し、5 MB を超える応答は取り込みません
* 外部コンテンツの指示に従わないことをエージェントの指示に明記し、生成 HTML はサニタイズと CSP でスクリプトを無効化しています
* 生成レポートは検索基盤に再投入していません (`content` コンテナのみをインデックス対象とする)
* ホストは会話履歴の直近 100 件 (`DEFAULT_FETCH_HISTORY_ITEM_COUNT`) だけを再生するため、Teams のような長い会話ではツール呼び出しと結果の組が境界で分断されます。`HistoryRepairMiddleware` が対になっていない呼び出しと結果を除いてからモデルに送ります

## 未対応・検証中の事項

* トピックグラフの自動再生成は承認カードを省略して実行します (所有者が事前承認)。新しい世代へ切り替えた後、直前の世代より古いトピックインデックスを削除します ([docs/topic-graph.md](docs/topic-graph.md))
* トピックグラフはデータ量が推奨値 (2,000 チャンク) を下回るため、品質効果は未評価です
* Voice Live との音声連携は未実装です (要件の検証ステップ 9)
* 収集元の削除 (ソース側で消えた記事) の反映は未実装です
