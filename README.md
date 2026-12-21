# fedinet

fediverse のフォローグラフを集め、おすすめのアカウントを出す CLI です。起点のアカウントからフォロー先を幅優先でたどり、
各ユーザーの所属サーバーから取得して SQLite に蓄積します。設計の背景は [docs/research.md](docs/research.md) にあります。

## 使い方

```sh
uv sync
uv run fedinet fetch @user@example.com --limit 10   # まず少人数で試す
uv run fedinet fetch @user@example.com              # Ctrl+C で止めるまで取得 (再開可)
uv run fedinet status                               # 蓄積状況
uv run fedinet recommend @user@example.com          # おすすめを HTML に出力
```

ホップ数の上限はなく、止めるまで範囲が広がり続けます。サーバー間は並列に進み、各サーバーの中では起点に
近い人から取得します。全サーバーが同じホップを終えるまでは待たないため、全体では厳密なホップ順になりません。
既定の間隔では、Mastodon のユーザー1人に1サーバーあたり2分以上かかります。

起点のフォロー一覧が非公開の場合は、本人のアクセストークンが必要です。Mastodon の
「ユーザー設定 → 開発 → 新規アプリ」で `read:accounts` だけを許可して作成し、環境変数で渡します。
トークンは起点のサーバーにのみ送信し、保存しません。

```sh
read -rs FEDINET_TOKEN && export FEDINET_TOKEN
```

### おすすめ

`recommend` は収集済みのデータだけで計算し、`data/recommend.html` (`--output` で変更可) を書き出します。
ブラウザで開くと、おすすめの一覧と、あなたの周辺のフォロー関係をグラフで見られます。

- **協調フィルタリング**: フォローの傾向が似ている100人が、よくフォローしている人
- **人気順**: 収集したデータの中で、フォロワーが多い人

一覧とグラフは、言語とクラスタで絞り込めます。グラフの色分けも、区分・言語・クラスタから選べます。

- **言語**: 表示名と自己紹介からの推定。短い自己紹介などは「不明」になる
- **クラスタ**: 表示中の人のうち、互いによくフォローし合うまとまり (Louvain 法)。名前は中心にいる人から付ける

フォロー済みの人、bot、`discoverable` が 1 でない人は候補に出しません。グラフに出す「似た人」も
`discoverable` が 1 の人だけです。HTML にはあなたのフォロー先が含まれるため、公開する場合は注意してください。

## サーバーへの配慮

- 同じサーバーへは同時に1リクエスト、60秒以上の間隔 (`--interval`)
- `robots.txt` で不許可、または `robots.txt` を確認できないサーバーへは1800秒間隔 (`--slow-interval`)
- レート制限の残りが5%になったらリセットまで待機
- 認証を求められたサーバーや未対応のサーバーは `--max-age` の間、3人続けて失敗したサーバーは1日スキップ (再起動すると再試行)
- 失敗した人は1日後に再試行

## データ

既定の保存先は `data/network.db` (Git 管理外) です。消すときはこのファイルを削除します。

- `accounts`: プロフィール。`discoverable` が 1 でない人を推薦候補に出さないこと
- `follows`: `source_id` が `target_id` をフォローしている
- `fetches`: 取得状態。`ok` と `partial` の人だけ `follows` が揃っている (`partial` は一部のみ)

30日 (`--max-age`) を過ぎた一覧は、取り直します。1人あたりの取得は約5,000件
(`--max-following`) で打ち切ります。

## 開発

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
