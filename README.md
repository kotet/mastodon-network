# fedinet

fediverse のフォローグラフを集める CLI です。起点のアカウントのフォロー先と、その全員のフォロー先を、
各ユーザーの所属サーバーから取得して SQLite に蓄積します。設計の背景は [docs/research.md](docs/research.md) にあります。

## 使い方

```sh
uv sync
uv run fedinet fetch @user@example.com --limit 10   # まず少人数で試す
uv run fedinet fetch @user@example.com              # 残りを取得 (中断・再開可)
uv run fedinet status                               # 蓄積状況
```

起点のフォロー一覧が非公開の場合は、本人のアクセストークンが必要です。Mastodon の
「ユーザー設定 → 開発 → 新規アプリ」で `read:accounts` だけを許可して作成し、環境変数で渡します。
トークンは起点のサーバーにのみ送信し、保存しません。

```sh
read -rs FEDINET_TOKEN && export FEDINET_TOKEN
```

## サーバーへの配慮

- 同じサーバーへは同時に1リクエスト、1秒以上の間隔 (`--interval`)
- `robots.txt` で不許可、または `robots.txt` を確認できないサーバーへは60秒間隔 (`--slow-interval`)
- レート制限の残りが5%になったらリセットまで待機
- 認証を求められたサーバーや、3人続けて失敗したサーバーは、その回の残りをスキップ

## データ

既定の保存先は `data/network.db` (Git 管理外) です。消すときはこのファイルを削除します。

- `accounts`: プロフィール。`discoverable` が 1 でない人を推薦候補に出さないこと
- `follows`: `source_id` が `target_id` をフォローしている
- `fetches`: 取得状態。`ok` と `partial` の人だけ `follows` が揃っている (`partial` は一部のみ)

30日 (`--max-age`) を過ぎた一覧は、次の `fetch` で取り直します。1人あたりの取得は約5,000件
(`--max-following`) で打ち切ります。

## 開発

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
