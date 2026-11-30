# YouTube Summary API

YouTube 動画のメタデータ・字幕取得 (`/api/v1/summary`) と検索 (`/api/v1/search`) を提供する FastAPI サーバーです。Docker Compose で常駐し、ホスト側 Tailscale 経由で Tailnet 内にプライベート公開して運用します。

## 機能

- **動画詳細取得 (`/api/v1/summary`)**: YouTube Data API v3 + oEmbed フォールバックでメタデータ、`youtube-transcript-api` で字幕を取得
- **検索エンドポイント (`/api/v1/search`)**: 信憑性指標 (`like_view_ratio` / `comment_view_ratio` / `channel_avg_views` 等) 付きの検索結果を最大 50 件返却
- **クォータ追跡 (`quota` フィールド)**: 全レスポンスに本日消費 units、残量推定、PT 0:00 までのリセット秒数を同梱
- **永続化された使用履歴**: SQLite (WAL mode) に全 API 呼び出しを記録、プロセス再起動後に `consumed_units_today` を SUM で復元
- **二系統のレート制限**: `/summary` (60 秒最低間隔) と `/search` (60 秒/10 リクエストのスライディングウィンドウ)
- **HTTP ステータス正規化** (`/search` のみ): 200 / 401 / 422 / 429 / 503 / 500 を error_code に対応付け
- **Tailnet 経由のセキュアなアクセス**
- **iPhone ショートカット後方互換**: `/summary` の既存 22 フィールドは完全維持、`quota` のみ追加

## API リファレンス

### `POST /api/v1/summary`

YouTube 動画 URL からメタデータと字幕を返します。**HTTP は常に 200**（既存挙動・iPhone ショートカット互換のため）。

#### リクエスト

```bash
curl -X POST http://<host>:10000/api/v1/summary \
  -H "Content-Type: application/json" \
  -H "X-API-KEY: your-api-key" \
  -d '{"url": "https://www.youtube.com/watch?v=xxxxx"}'
```

#### レスポンスフィールド

| フィールド | 型 | 説明 |
|---|---|---|
| `success` | bool | 字幕取得に成功したか |
| `status` | string | `"ok"` / `"error"` |
| `message` | string | 処理結果の説明 |
| `error_code` | string \| null | エラー種別コード |
| `title` | string \| null | 動画タイトル |
| `channel_name` | string \| null | チャンネル名 |
| `channel_id` | string \| null | チャンネル ID |
| `channel_follower_count` | int \| null | チャンネル登録者数 |
| `upload_date` | string \| null | 投稿日 (YYYY-MM-DD) |
| `duration` | int \| null | 動画の長さ（秒） |
| `duration_string` | string \| null | 動画の長さ ("6:00" 形式) |
| `view_count` | int \| null | 再生回数 |
| `like_count` | int \| null | 高評価数 |
| `thumbnail_url` | string \| null | サムネイル URL |
| `description` | string \| null | 概要欄テキスト |
| `tags` | list[str] \| null | タグ一覧 |
| `categories` | list[str] \| null | カテゴリ一覧 |
| `webpage_url` | string \| null | 正規化された動画 URL |
| `transcript` | string \| null | タイムスタンプ付き文字起こし全文 |
| `transcript_language` | string \| null | 取得した字幕の言語コード |
| `is_generated` | bool \| null | 自動生成字幕かどうか |
| `retry_after` | int \| null | クライアント側レート制限時のみ |
| `quota` | object \| null | API クォータ状態（業務処理を通った場合に付与）— [Quota フィールド](#quota-オブジェクト) を参照 |

#### レスポンス例（成功）

```json
{
  "success": true,
  "status": "ok",
  "message": "Successfully retrieved data.",
  "error_code": null,
  "title": "動画タイトル",
  "channel_name": "チャンネル名",
  "channel_id": "UCxxxx",
  "channel_follower_count": 1250000,
  "upload_date": "2026-02-08",
  "duration": 360,
  "duration_string": "6:00",
  "view_count": 54000,
  "like_count": 1200,
  "thumbnail_url": "https://i.ytimg.com/vi/xxx/maxresdefault.jpg",
  "description": "概要欄テキスト...",
  "tags": ["Python", "Tutorial"],
  "categories": ["Education"],
  "webpage_url": "https://www.youtube.com/watch?v=xxx",
  "transcript": "[00:00:00] こんにちは...",
  "transcript_language": "ja",
  "is_generated": true,
  "quota": {
    "consumed_units_today": 1228,
    "daily_limit": 10000,
    "last_call_cost": 2,
    "remaining_units_estimate": 8772,
    "reset_at_utc": "2026-04-26T07:00:00Z",
    "reset_at_jst": "2026-04-26T16:00:00+09:00",
    "reset_in_seconds": 18324
  }
}
```

---

### `POST /api/v1/search`

検索クエリから動画一覧 (最大 50 件) を信憑性指標付きで返します。**HTTP ステータスを正規化**（200/401/422/429/503/500）。

#### リクエスト

```bash
curl -X POST http://<host>:10000/api/v1/search \
  -H "Content-Type: application/json" \
  -H "X-API-KEY: your-api-key" \
  -d '{"q": "FastAPI tutorial"}'
```

#### リクエストフィールド

| フィールド | 型 | 必須 | 説明 |
|---|---|---|---|
| `q` | string | ✓ | 検索クエリ（空白のみは不可） |
| `order` | string | — | `relevance` / `date` / `rating` / `viewCount` / `title` |
| `published_after` | datetime | — | この日時以降に投稿された動画のみ（RFC 3339 / TZ aware） |
| `published_before` | datetime | — | この日時以前に投稿された動画のみ（RFC 3339 / TZ aware） |
| `video_duration` | string | — | `any` / `short` / `medium` / `long` |
| `region_code` | string | — | ISO 3166-1 alpha-2（例: `JP`, `US`） |
| `relevance_language` | string | — | ISO 639-1（例: `ja`, `en`） |
| `channel_id` | string | — | 特定チャンネル内検索 |

#### レスポンスフィールド (`results[]` の各要素)

| フィールド | 型 | 説明 |
|---|---|---|
| `video_id` | string | YouTube 動画 ID |
| `title` | string | 動画タイトル |
| `channel_name` | string | チャンネル名 |
| `channel_id` | string | チャンネル ID |
| `upload_date` | string \| null | 投稿日 (YYYY-MM-DD) |
| `thumbnail_url` | string \| null | サムネイル URL |
| `webpage_url` | string | 動画 URL |
| `description` | string | 概要欄テキスト |
| `tags` | list[str] \| null | タグ一覧 |
| `category` | string \| null | カテゴリ名 |
| `duration` | int \| null | 動画の長さ（秒） |
| `duration_string` | string \| null | 動画の長さ ("mm:ss" 形式) |
| `has_caption` | bool | 字幕の有無（`contentDetails.caption` 由来） |
| `definition` | string \| null | 動画品質 (`hd` / `sd`) |
| `view_count` | int \| null | 再生回数 |
| `like_count` | int \| null | 高評価数 |
| `like_view_ratio` | float \| null | `like_count / view_count`（分母 0 で null） |
| `comment_count` | int \| null | コメント数 |
| `comment_view_ratio` | float \| null | `comment_count / view_count` |
| `channel_follower_count` | int \| null | チャンネル登録者数 |
| `channel_video_count` | int \| null | チャンネル動画総数 |
| `channel_total_view_count` | int \| null | チャンネル累計再生数 |
| `channel_created_at` | string \| null | チャンネル作成日 (YYYY-MM-DD) |
| `channel_avg_views` | int \| null | チャンネル動画あたり平均再生数 |

> **注**: `transcript` / `transcript_language` / `is_generated` は `/search` には **含まれません**（最大 50 件取得時のクォータ消費を抑えるため）。字幕が必要な動画は `has_caption: true` を確認してから `/summary` を呼び出してください。

#### レスポンス例（成功）

```json
{
  "success": true,
  "status": "ok",
  "message": "Successfully retrieved search results.",
  "error_code": null,
  "query": "FastAPI tutorial",
  "total_results_estimate": 138293,
  "returned_count": 50,
  "results": [ /* SearchResult x 50 */ ],
  "retry_after": null,
  "quota": {
    "consumed_units_today": 1330,
    "daily_limit": 10000,
    "last_call_cost": 102,
    "remaining_units_estimate": 8670,
    "reset_at_utc": "2026-04-26T07:00:00Z",
    "reset_at_jst": "2026-04-26T16:00:00+09:00",
    "reset_in_seconds": 18324
  }
}
```

#### レスポンス例（クライアント側レート制限超過）

```json
{
  "success": false,
  "status": "error",
  "message": "Search rate limit exceeded: more than 10 requests in the last 60 seconds. Rule: max 10 requests per 60 seconds. Retry after 52 seconds.",
  "error_code": "CLIENT_RATE_LIMITED",
  "query": "x",
  "retry_after": 52,
  "quota": { /* ... */ }
}
```
HTTP `429`、`Retry-After: 52` ヘッダ付き。

---

### `quota` オブジェクト

`/summary` (業務処理通過時) と `/search` (200/429/503/500) のレスポンスに同梱されます。`/search` の 401/422 では含まれません。

| フィールド | 型 | 説明 |
|---|---|---|
| `consumed_units_today` | int | 本日消費した units 累計（推定） |
| `daily_limit` | int | 日次クォータ上限（10,000） |
| `last_call_cost` | int | 本リクエストで消費した units |
| `remaining_units_estimate` | int | `daily_limit - consumed_units_today`（負値はゼロにクランプ） |
| `reset_at_utc` | string | 次のリセット時刻 (UTC, RFC 3339) |
| `reset_at_jst` | string | 次のリセット時刻 (JST) |
| `reset_in_seconds` | int | 応答時点の現在 UTC とリセット時刻の差秒数 |

> リセットは **太平洋時間 (PT) 0:00**（YouTube Data API のクォータ仕様準拠）。DST は `zoneinfo` が自動処理。

---

### エラーコード

| error_code | HTTP (`/search`) | HTTP (`/summary`) | 意味 |
|---|---|---|---|
| `null` | 200 | 200 | エラーなし |
| `INVALID_URL` | — | 200 | YouTube URL として認識できない |
| `VIDEO_NOT_FOUND` | — | 200 | 動画が存在しない・非公開・削除済み |
| `TRANSCRIPT_NOT_FOUND` | — | 200 | 指定言語の字幕が見つからない |
| `TRANSCRIPT_DISABLED` | — | 200 | 字幕機能が無効化されている |
| `RATE_LIMITED` | 503 | 200 | YouTube 側のレート制限・5xx |
| `CLIENT_RATE_LIMITED` | 429 | 200 | 本 API のクライアント側レート制限超過 |
| `METADATA_FAILED` | — | 200 | メタデータ取得失敗（字幕は取得成功） |
| `INTERNAL_ERROR` | 500 | 200 | 予期せぬエラー |
| `QUOTA_EXCEEDED` | 429 | — | YouTube Data API 日次クォータ枯渇 |
| `UNAUTHORIZED` | 401 | (403) | `X-API-KEY` 不正・欠落（`/summary` は後方互換のため 403） |

---

## 必要条件

- Docker Engine 20.10 以降
- Docker Compose v2.0 以降
- Python 3.12（ローカル開発時のみ）
- YouTube Data API v3 の API キー（[Google Cloud Console](https://console.cloud.google.com/apis/credentials) で発行）
- Tailscale アカウント（ホスト側にインストール済みのクライアント）

## セットアップ手順

### 1. 環境変数の設定

```bash
cp .env.example .env

cat > .env.local << 'EOF'
API_KEY=your-secret-api-key-here
YOUTUBE_API_KEY=AIzaSyXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
EOF
```

| ファイル | 変数名 | 説明 | 必須 |
|---|---|---|---|
| `.env` | `LOG_LEVEL` | DEBUG / INFO / WARNING / ERROR | いいえ |
| `.env.local` | `API_KEY` | FastAPI 認証キー（X-API-KEY ヘッダーで送信） | はい |
| `.env.local` | `YOUTUBE_API_KEY` | YouTube Data API v3 のキー | はい |

### 2. Tailscale のセットアップ（ホスト側）

ホスト側（Windows 等）の Tailscale クライアントに依存します。サイドカーコンテナは使用しません。

1. ホスト OS に [Tailscale クライアント](https://tailscale.com/download) をインストール
2. ログインして Tailnet に参加

### 3. 起動

```bash
docker compose up -d
docker compose logs -f api
```

起動時に `quota_tracker を初期化しました（DB: data/usage/usage.db, consumed_units_today: …）` のログが出れば SQLite 復元 OK。

### 4. 動作確認

```bash
# ヘルスチェック
curl http://localhost:10000/

# /summary
curl -X POST http://localhost:10000/api/v1/summary \
  -H "Content-Type: application/json" -H "X-API-KEY: your-api-key" \
  -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}'

# /search
curl -X POST http://localhost:10000/api/v1/search \
  -H "Content-Type: application/json" -H "X-API-KEY: your-api-key" \
  -d '{"q": "FastAPI tutorial"}'
```

---

## 運用

### 本番

```bash
docker compose up -d        # 起動
docker compose down         # 停止
docker compose restart api  # 再起動
docker compose logs -f api  # ログ
docker compose build api    # 再ビルド
```

本番 `docker-compose.yml` は `data/usage/` を bind mount し、SQLite (`usage.db`) をホスト側に永続化します。コンテナ再起動・再ビルド後も `consumed_units_today` は復元されます。

### Staging（並走検証）

`compose.staging.yml` は本番 `:10000` を生かしたまま `:10001` で並走できる構成です。

```bash
docker compose -f compose.staging.yml up -d   # 起動 (port 10001)
docker compose -f compose.staging.yml down    # 停止
```

トップレベルに `name: youtube-api-staging` を持つので本番プロジェクト (`youtube_summary_api`) と分離されます。

### ローカル開発（Docker 外）

```bash
uvicorn main:app --host 0.0.0.0 --port 10000
```

---

## YouTube要約ワーカー（worker）

URL を受け付けてストックに貯め、1分に1本ずつ「字幕取得 → 要約（OpenAI）→ Google ドキュメント作成」を進める別の箱です（設計書 `docs/specs/001_2026-11-28_YouTube要約ワーカー.md`）。
`docker-compose.yml` には書かず、`compose.worker.yml` を重ねて使います（api だけの起動と切り戻しを今までどおりに保つため）。

| 入口 | 鍵 | 内容 |
|---|---|---|
| `POST https://endoke-pc.tailee48cd.ts.net:8445/api/v1/jobs` | `X-API-KEY`（1Password「YouTube Docs Worker Intake Key」） | `{"url": "..."}` か `{"urls": [...]}`。202 と `message`（例「受け付けました（待ち 3本）」） |
| `GET https://endoke-pc.tailee48cd.ts.net:8445/api/v1/jobs?ids=a,b` | 不要 | 各1本の状態 |
| `GET https://endoke-pc.tailee48cd.ts.net:8445/` | 不要 | 状態ページ（Tailscale の中だけ） |

コンテナの入口は Windows の `127.0.0.1:18080` だけで、外へは Tailscale serve（`tailscale serve --bg --https=8445 http://127.0.0.1:18080`）が取り次ぎます。

### 秘密の置き方

秘密は環境変数では渡さず、Docker の file 形式の secrets で `/run/secrets/` に渡します。WSL2 の置き場所は
`/home/hirok/.config/youtube-docs-worker/secrets/`（フォルダ 700・ファイル 600・リポの外）で、`.env` に次の1行を書きます。

```bash
WORKER_SECRETS_DIR=/home/hirok/.config/youtube-docs-worker/secrets
```

1Password（`ai-vault`）から WSL2 のファイルへは、Mac で次の形で書きます（値は画面にもログにも出ません）。
1Password の項目名に「(」があると `op://` の参照に名前を使えないので、項目の ID で書きます。

```bash
ai-vault run --why "YouTube Docs Workerの秘密をWSL2へ置く" \
  --env 'X=op://ai-vault/<項目ID>/<欄>' \
  -- sh -c 'printf "%s\n__END__\n" "$X" | ssh wsl-sh "~/Development/youtube_summary_api/scripts/receive_worker_secret.sh <secrets名>"'
```

受け取り側の `scripts/receive_worker_secret.sh` は、いったん同じフォルダの一時ファイルに受け、最後の `__END__` まで届いたことと、
値が空でない1行であることを確かめてから置き換えます。入力が空・途中で切れた・値が空のときは、既存のファイルを1バイトも変えずに失敗で終わります
（直接 `cat >` で書くと、送る側の失敗で空のファイルになり、worker が起動を止めるため）。

| secrets名 | 1Password の項目（ID） | 欄 |
|---|---|---|
| `intake_api_key` | YouTube Docs Worker Intake Key（`qr425gofym75gyljsptkupukzy`） | `credential` |
| `caption_api_key` | YouTube Summary API Key (endoke-pc)（`dx7p4ic2wiqy5zxndebyy2d3hq`） | `credential` |
| `openai_api_key` | OpenAI API Key (youtube-docs-worker)（`g2azjnlr3l7dssd7grwd25qj6e`） | `credential` |
| `google_oauth_client_id` | Google OAuth Client (youtube-docs-worker)（`mwrb25j7w3h4mygnmeuqpncwoa`） | `client_id` |
| `google_oauth_client_secret` | Google OAuth Client (youtube-docs-worker)（`mwrb25j7w3h4mygnmeuqpncwoa`） | `client_secret` |
| `google_refresh_token` | Google Refresh Token (youtube-docs-worker)（`am7ede2bpnpyjghfxw6whtscfa`） | `refresh_token` |

### 起動・停止

全体を起動するとき（初回・PC を入れ直したときなど）と、worker だけを反映するとき（worker のコードを直したとき）で使い分けます。
全体の起動は api のコンテナも作り直すことがあり、そのあいだ字幕 API が数秒止まります（2026-11-29 の初回反映で実測）。
worker の直しの反映には、api に触れない `--no-deps worker` を使います。

```bash
# 全体を起動（api と worker）
docker compose -f docker-compose.yml -f compose.worker.yml up -d --build

# worker だけを反映（api は作り直さない。前後で api のコンテナ ID が同じことを確かめる）
docker compose -f docker-compose.yml -f compose.worker.yml ps -q api            # 反映の前の ID
docker compose -f docker-compose.yml -f compose.worker.yml up -d --build --no-deps worker
docker compose -f docker-compose.yml -f compose.worker.yml ps -q api            # 反映の後の ID（同じであること）

docker compose -f docker-compose.yml -f compose.worker.yml ps -a           # 状態
docker compose -f docker-compose.yml -f compose.worker.yml logs -f worker  # ログ
docker compose -f docker-compose.yml -f compose.worker.yml restart worker  # worker だけ再起動
curl http://127.0.0.1:18080/healthz                                         # Windows/WSL2 の中から
```

ストック（SQLite）は `data/worker/worker.db` に残ります（bind mount）。再起動しても、処理中だった1本は待ちの先頭に戻って続きから進みます。

### 切り戻し（worker だけを止め、api は今までどおり）

1. 両方のファイルを指定して worker を止める
   ```bash
   docker compose -f docker-compose.yml -f compose.worker.yml stop worker
   ```
2. 止まったことと、api が今までどおり答えることを確かめる
   ```bash
   docker compose -f docker-compose.yml -f compose.worker.yml ps -a worker   # STATUS が Exited（-a が無いと止まったコンテナは出ない）
   curl -X POST http://localhost:10000/api/v1/summary \
     -H "Content-Type: application/json" -H "X-API-KEY: your-api-key" \
     -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}'
   ```

**注意**：今までどおりの `docker compose up -d` / `docker compose down` は `docker-compose.yml` だけを読むので、別のファイルで起動した worker は止まりません（`down` では「孤児」の警告が出るだけ）。worker を扱うときは必ず両方のファイルを指定します。

#### iPhone のショートカットを n8n に戻す

送り先だけを戻すと、worker の受付の鍵（`X-API-KEY` のヘッダ）が n8n へ送られてしまいます。次のどちらかで戻します（n8n の「YouTube Transcription」は予備期間のあいだ有効のまま）。

- **A（おすすめ）**：切り替える前に複製しておいた元のショートカット（n8n 宛て）を使い、切り替えた方は使わない・消す
- **B**：切り替えたショートカットを、次の3か所とも元に戻す
  1. 「URL の内容を取得」の宛先を n8n の Webhook に戻す
  2. 同じアクションの「ヘッダ」から `X-API-KEY` を**消す**（残したまま n8n に送らない）
  3. 通知の文言を元に戻す（応答の `message` は n8n の応答には無い）

戻したら、そのショートカットの「URL の内容を取得」を開き、ヘッダの欄に `X-API-KEY` が無いことを目で確かめてから使います。

### Google の許可が切れたとき（一時停止の理由が「Google の許可切れ」）

1. Mac で許可を取り直し、新しいリフレッシュトークンを画面に出さずに 1Password へ入れる（ブラウザで Google の許可の画面が開くので、許可する）
   ```bash
   ai-vault run --why "YouTube Docs WorkerのGoogle許可を取り直す" \
     --env 'GOOGLE_OAUTH_CLIENT_ID=op://ai-vault/mwrb25j7w3h4mygnmeuqpncwoa/client_id' \
     --env 'GOOGLE_OAUTH_CLIENT_SECRET=op://ai-vault/mwrb25j7w3h4mygnmeuqpncwoa/client_secret' \
     -- python3 scripts/obtain_google_refresh_token.py \
   | ai-vault edit --why "YouTube Docs WorkerのGoogle許可を更新" am7ede2bpnpyjghfxw6whtscfa --set-secret refresh_token
   ```
   `scripts/obtain_google_refresh_token.py` は標準ライブラリだけで動き、127.0.0.1 で受ける形と PKCE を使い、`drive.file` だけを求めます。リフレッシュトークンだけを標準出力に出し、案内は標準エラーに出します。
2. WSL2 の `google_refresh_token` を置き換え、**置き換えに成功したときだけ** worker を再起動する。
   起動時の確かめで一時停止が解け、待ちに戻していた1本から自動で再開する
   ```bash
   ai-vault run --why "YouTube Docs Workerの新しいGoogle許可をWSL2へ置く" \
     --env 'X=op://ai-vault/am7ede2bpnpyjghfxw6whtscfa/refresh_token' \
     -- sh -c 'printf "%s\n__END__\n" "$X" | ssh wsl-sh "~/Development/youtube_summary_api/scripts/receive_worker_secret.sh google_refresh_token"' \
   && ssh wsl-sh 'cd ~/Development/youtube_summary_api && docker compose -f docker-compose.yml -f compose.worker.yml restart worker'
   ```
   置き換えに失敗したとき（「何も届きませんでした」「受信が途中で終わりました」など）は、既存のファイルはそのままで、worker も再起動しない。
   1 の 1Password の更新が済んでいるかを確かめてから、2 をやり直す
3. 状態ページ（`https://endoke-pc.tailee48cd.ts.net:8445/`）で「動作中」に戻ったことを確かめる

### AI がドキュメントを探す方法（動画 ID から）

worker が作るドキュメントには、どのアプリ（ユーザーの `gws` など）からも読める**公開の札**（Drive の `properties`）`video_id` が付きます（設計書 `docs/specs/001-1_2026-11-30_動画IDで探せるドキュメント.md`）。
見えない札（`appProperties` の `video_id`・`job_id`）は worker 専用で、`gws` からは読めません。AI は次の手順で探します。

1. **動画 ID を取り出す**：URL からは worker と同じ決まり（`docs_worker/youtube_url.py` の `extract_video_id`。`watch?v=`・`youtu.be/`・`/shorts/`・`/live/`）で取り出す。YouTube の検索結果から選んだときは、結果の `video_id` をそのまま使う
2. **形を確かめる**：`[A-Za-z0-9_-]{11}` でなければ、探さずに止まる（検索の条件に引用符などを入れないため）
3. **範囲を絞る**：どの検索も、条件の先頭に次を付ける（保存先フォルダ「YouTube文字起こし」の直下の Google ドキュメントだけ。フォルダ ID は `docs_worker/settings.py` の `DEFAULT_DRIVE_FOLDER_ID`）。ほかのフォルダや共有されたファイルに同じ札や番号があっても選ばない
   ```text
   '1YLBhK4IjfjxiNkC1lTuwufOV5xN7PjQt' in parents and mimeType = 'application/vnd.google-apps.document' and trashed = false
   ```
4. **最後のページまでたどる**：`fields=nextPageToken,incompleteSearch,files(id,name,createdTime)` を付け、`nextPageToken` が無くなるまでたどってから判断する。途中で検索に失敗した、またはどれかのページで `incompleteSearch` が `true` なら、「確認できなかった」と伝えて止まる（「無い」「一番新しい」を決めない）。`gws` の `--page-all` は既定で10ページまでなので、`--page-limit` を十分大きくし、最後のページに `nextPageToken` が無いことも確かめる。ページをまたいで同じ文書が重複して返ることがあるので、文書 ID で重複を除いてから数える（2026-11-30 実測：全文検索で24本当たる動画を5件ずつたどると29件返った）
5. **札で探す**：1件以上なら、失敗の文書を除いたもののうち `createdTime` が一番新しい1本を使う
   ```bash
   ID=dQw4w9WgXcQ   # 2 で形を確かめた値だけを入れる
   gws drive files list --page-all --page-limit 100 --params "$(cat <<EOF
   {"q": "'1YLBhK4IjfjxiNkC1lTuwufOV5xN7PjQt' in parents and mimeType = 'application/vnd.google-apps.document' and trashed = false and properties has { key='video_id' and value='$ID' }",
    "fields": "nextPageToken,incompleteSearch,files(id,name,createdTime)", "pageSize": 100}
   EOF
   )"
   ```
   - **失敗の文書の見分け方**：名前が `【文字起こし失敗】` か `【要約失敗】` で始まり、**かつ**本文の冒頭（題名の見出しと情報の行のすぐ下）に「⚠ この動画は文字起こしに失敗しました。」か「⚠ この動画は要約に失敗しました。」があるもの。名前の頭が合っても本文にこの表示が無ければ、正常な要約として扱う（題名が「【解説】…」「【要約失敗】の対処法」などの動画があるため）。本文を読むのは、名前の頭が合ったときだけでよい
   - **本文の書き出し方**：文書は持ち主だけが読めるので、`/tmp/doc.txt` のような決まった場所には書き出さない（`umask 022` のままだと `0644` になり、ほかのアカウントからも読める）。実行ごとに `mktemp -d` で作った自分だけのフォルダへ `umask 077` で書き出し、書き出せたときだけ読み、書き出せなければ「確認できなかった」として0でない終わりのコードで止まり、終わったら消す（2026-11-30 実測：フォルダ `0700`・ファイル `0600`、終わったあとに残るファイル 0件。書き出しに失敗したときはファイルが作られない）
     ```bash
     DOC_ID='ここに札・全文検索で見つけた文書ID'
     (
       umask 077
       dir=$(mktemp -d) || exit 1
       trap 'rm -rf "$dir"' EXIT
       if ! gws drive files export --params "{\"fileId\": \"$DOC_ID\", \"mimeType\": \"text/plain\"}" -o "$dir/doc.txt" >/dev/null; then
         echo "本文を書き出せなかったので、確認できなかった" >&2   # 「失敗の表示が無い」と取り違えない
         exit 1
       fi
       head -n 30 "$dir/doc.txt"   # 冒頭の失敗の表示や「動画URL」の欄を読む
     )
     ```
   - 全部が失敗の文書なら、「その動画は失敗で終わった」と伝える
6. **札で0件なら全文検索**：最後のページまでたどって0件のときだけ、3 の条件に `and fullText contains '$ID'` を付けて探す（4 と同じく全ページ）。見つかった文書を開き、「動画URL」の欄の動画 ID が同じものだけを残す（概要欄でその動画を紹介しているだけの文書を除く。n8n 時代の文書はこちらで見つかる）。残ったものから、5 と同じ決まりで1本を選ぶ
7. **それでも無ければ**「この動画の文書はまだ無い」と伝える

### 前に作った文書に公開の札を足す（足し込み）

公開の札を付ける前に worker が作った文書（約45本）に、あとから札を足します。書くのは、worker の DB に文書 ID があり（状態は問わない）、
見えない札の `video_id` と `job_id` が DB の同じ行と**両方**同じ文書だけです（n8n 時代の文書には見えない札が無いので書かれません）。
足すのは公開の札 `video_id` だけで、名前・中身・見えない札・共有設定には触れません。worker の起動中に動かしてもかまいません。

```bash
# 1. 下見（何も書かない）。「書く予定／済み／飛ばした（理由）」と合計が出る
docker compose -f docker-compose.yml -f compose.worker.yml exec -T worker python -m docs_worker.backfill_video_id_property

# 2. 下見の結果を持ち主に見せ、許可を得てから書く（本番のドライブへの書き込み）
docker compose -f docker-compose.yml -f compose.worker.yml exec -T worker python -m docs_worker.backfill_video_id_property --apply
```

- 出力のドキュメント ID は先頭4文字＋桁数だけです。終わりのコードは 0（最後まで進んだ）・1（止まった）・2（設定が足りない、または DB か jobs の表が無いので始められない。DB は読むだけで開き、作らない）
- 書いたあとは読み直し、公開の札が付いたこと、見えない札全体とほかの公開の札が書く前と同じことを確かめます。違えば（または Google の許可切れ・OAuth クライアントが断られた `invalid_client` などなら）**その場で止まり、残りは書きません**。書いた応答が通信断・5xx で成否が分からないときも、同じ文書を読み直して決めます（読み直せなければ止まります）。理由を確かめてから動かし直します
- 何度動かしても、済んだ分は「済み」で飛ばします。公開の札がすでに別の値の文書は書き換えずに「飛ばした（公開の札が違う）」になります
- 反映の前に作成の結果が分からないまま（作成中・結果不明で DB に文書 ID が無い）の1本があれば、worker の照合で文書 ID が決まったあとに、もう一度 下見 → 許可 → `--apply` を行います

---

## テスト

```bash
pip install -r requirements-dev.txt
pytest tests/ -v
```

全 207 件、外部通信なし（すべてモック）。テストは Phase ごとに整理されています:

| ファイル | 件数 | 範囲 |
|---|---|---|
| `test_schemas.py` | 6 | 既存 `SummaryResponse` モデル |
| `test_search_schemas.py` | 50 | `SearchRequest` / `SearchResult` / `SearchResponse` / `Quota` |
| `test_async_rate_limiter.py` | 5 | `/search` のスライディングウィンドウ・レート制限 |
| `test_quota_tracker.py` | 10 | SQLite 永続化 + ContextVar 隔離 + PT 0:00 リセット |
| `test_search_service.py` | 31 | `/search` サービス層 (search/videos/channels) + 防御的型チェック |
| `test_search_endpoint.py` | 9 | `/search` ルーター統合 |
| `test_summary_quota_injection.py` | 5 | `/summary` への quota 注入 + 履歴記録 |
| `test_youtube_service.py` | 72 | 既存 `/summary` サービス層（回帰確認用） |
| `test_api_endpoint.py` | 9 | 既存 `/summary` ルーター（回帰確認用） |
| `test_rate_limiter.py` | 10 | 既存 `/summary` レート制限（回帰確認用） |

---

## ディレクトリ構造

```
.
├── app/
│   ├── core/
│   │   ├── constants.py            # エラーコード・メッセージ・APIエンドポイント等の定数（10種のエラーコード）
│   │   ├── logging_config.py       # ロギング設定
│   │   ├── rate_limiter.py         # /summary 用クライアント側レート制限（threading.Lock）
│   │   ├── async_rate_limiter.py   # /search 用クライアント側レート制限（asyncio.Lock + sliding window）
│   │   ├── quota_tracker.py        # YouTube Daily Quota 追跡（in-memory + SQLite + ContextVar）
│   │   └── security.py             # APIキー認証（/summary は 403、/search は 401）
│   ├── models/
│   │   └── schemas.py              # SummaryResponse / SearchRequest / SearchResponse / SearchResult / Quota
│   ├── routers/
│   │   ├── summary.py              # POST /api/v1/summary
│   │   └── search.py               # POST /api/v1/search
│   └── services/
│       ├── youtube.py              # /summary 用: YouTube Data API v3 + youtube-transcript-api
│       └── youtube_search.py       # /search 用: search.list → videos.list → channels.list
├── tests/                           # 207 件、全モック
├── data/
│   ├── usage/
│   │   ├── .gitkeep
│   │   └── usage.db                # SQLite (WAL mode、bind mount で永続化、Git 管理外)
│   └── worker/                     # YouTube要約ワーカーのストック worker.db（Git 管理外）
├── docs_worker/                     # YouTube要約ワーカー（受付・順番係・要約・Google ドキュメント・状態ページ）
├── scripts/
│   └── obtain_google_refresh_token.py  # Google の許可の取り直し（worker 用）
├── docker/
│   ├── Dockerfile.api
│   └── Dockerfile.worker
├── docker-compose.yml              # 本番 (port 10000、SQLite bind mount あり)
├── compose.worker.yml              # worker（docker-compose.yml に重ねる。127.0.0.1:18080）
├── compose.worker-e2e.yml          # E2E-06 の残高切れ試験専用（本番と切り離した別プロジェクト）
├── docker-compose.override.yml     # 開発用プロファイル
├── compose.staging.yml             # 仮運用 (port 10001、本番並走可能)
├── main.py
├── requirements.txt
├── requirements-dev.txt
├── requirements-worker.txt
└── pytest.ini
```

---

## 技術スタック

| コンポーネント | 技術 |
|---|---|
| フレームワーク | FastAPI + Uvicorn |
| メタデータ取得 | YouTube Data API v3（主）/ oEmbed API（フォールバック） |
| 字幕取得 | youtube-transcript-api v1.2.x |
| ネットワーク | Tailscale（ホスト側、WireGuard 暗号化） |
| 認証 | API キー（X-API-KEY ヘッダー） |
| レート制限 (`/summary`) | プロセス内グローバル、最低 60 秒間隔 (`threading.Lock`) |
| レート制限 (`/search`) | スライディングウィンドウ 60 秒/10 リクエスト (`asyncio.Lock`) |
| クォータ追跡 | プロセス内 in-memory + SQLite (WAL mode) 永続化、PT 0:00 自動リセット |
| 履歴記録 | SQLite `api_calls` テーブル、認証通過後の全リクエストを 1 行記録 |

---

## セキュリティ

- `.env` / `.env.local` / `data/usage/usage.db` は `.gitignore` に含まれ、バージョン管理されません
- 本 API は公開せず、Tailnet 経由のアクセスのみを想定
- API キーの比較には `secrets.compare_digest` を使用（タイミング攻撃対策）
- `YOUTUBE_API_KEY` はログ・エラーレスポンスに出力されないことをテストで検証

## ライセンス

Private
