# 仕様調査とライブラリ選定

調査日: 2026-12-20

「実測」は公開 API を未認証で呼んだ結果、「ソース」は各プロジェクトの開発ブランチのコードを読んだ結果。

## 結論

- 自分のフォロー先 (1次) がフォローしている人 (2次) を集め、未フォローの人を順位付けする。
- フォロー一覧は、**各ユーザーの所属サーバーから直接取得する**。自分のサーバー経由では大半が欠ける。
- 最初は Mastodon と Misskey に対応する。
- Python 3.13 / uv、httpx、SQLite、NetworkX + SciPy、Typer + Rich で CLI を作る。

## 1. API の仕様

### フォロー一覧は所属サーバーにしか揃っていない

同じアカウント (`Gargron@mastodon.social`) のフォロー一覧を3つのサーバーから全ページ取得した (実測)。

| 問い合わせ先 | `following_count` | 実際に取れた件数 |
|---|---:|---:|
| mastodon.social (所属サーバー) | 772 | 772 |
| fosstodon.org | 772 | 6 |
| mstdn.jp | 772 | 0 |

他サーバーは自分が把握している関係しか返さず、エラーにもならない。`following_count` と取得件数を比べて欠落を検出する。

Mastodon 内蔵のおすすめ機能もサーバー内の DB で計算するため、同じ偏りを受けるはずである。所属サーバーから集め直すことが、このツールの主な価値になる。

### ソフトウェアごとの取得可否

| ソフトウェア | 未認証での取得 | 方法 | 確認 |
|---|---|---|---|
| Mastodon | 可 (4.0 以降) | `GET /api/v1/accounts/lookup` → `GET /api/v1/accounts/:id/following` (最大80件/ページ、`Link` ヘッダーで次へ) | 実測 (5.0.4) |
| Misskey | 公開設定の人のみ可 | `POST /api/users/following` に `username` と `host: null` (最大100件/ページ、`untilId` で次へ) | 実測 |
| Pixelfed | 不可 (401) | - | 実測、1サーバー |
| GoToSocial | 不可 (401) | - | 実測、1サーバー |
| Akkoma | 不可 (401) | - | 実測、1サーバー |

- Mastodon では `lookup` のドキュメントに「ユーザートークンが必要」とあるが、mastodon.social などでは未認証で動いた。要求するサーバーもありうるため、401 は「取得不可」として記録して続行する。
- 非公開設定は、Mastodon では**空配列**、Misskey では HTTP 400 `FORBIDDEN` になる。Mastodon では `hide_collections` を見て「0人」と区別する。
- Misskey の人気ローカルユーザー30人ずつのうち、フォロー一覧が公開だったのは misskey.io で25人、nijimiss.moe で21人。
- ソフトウェアの種別は NodeInfo で判別する。
- ActivityPub の `following` コレクションでも取得できるが、得られるのは URI だけで、表示名などは別途取得が必要。REST が使えないサーバー向けの予備とする。

### アカウントの識別

ID はサーバーごとに異なるため、キーには使えない。`user@domain` (小文字) を一意キーにし、ActivityPub の `uri` は所属サーバーの判別に使う。`uri` は返さないサーバーがありうるため、ない場合は WebFinger で解決する。`uri` はユーザー名から組み立てない。新しい Mastodon アカウントは `/ap/users/<数字>` 形式になっている (実測)。Misskey のローカルユーザーは `uri` が空なので、`https://<host>/users/<id>` とする。

### レート制限 (Mastodon、ソース)

| 対象 | 上限 |
|---|---|
| 未認証 API (IP ごと) | 300回 / 5分 |
| トークンごと | 300回 / 5分 |
| **ページ送り** (`max_id` などを含むリクエスト) | **300回 / 15分** |

ページ送りの上限は公式ドキュメントのレート制限ページに載っていないが、今回はこれが最も効く。制限はサーバーごとなので、サーバー間は並列、サーバー内は直列にし、`X-RateLimit-*` と 429 に従う。

所要量の目安: 500人をフォローし、各人が平均400人をフォローしている場合、約2,500回以上。うち100人が同じサーバーにいると、そのサーバーだけでページ送りが約400回となり、15分の枠を1回またぐ。キャッシュと中断・再開は必須。

Misskey の `users/following` には個別の制限の宣言もレート制限ヘッダーもないため、自主的に間隔を空ける。

### 認証

公開データの収集には不要。次の用途でのみ、自分のサーバーのトークンを使う (任意)。

- 自分の一覧が非公開の場合の取得: `read:accounts`
- ミュート・ブロック済みの人の除外: `read:mutes`, `read:blocks`

フォロー操作の自動化は行わず、書き込み権限は要求しない。

## 2. プライバシーとマナー

- `discoverable` が `true` でない人は候補に出さない。Mastodon 内蔵のおすすめ機能と同じ基準。Misskey の一覧応答にはこれに相当する項目が見当たらず、扱いは未決。
- 非公開の一覧を、フォロワー側からの逆引きなどで復元しない。
- 取得範囲は限定せず、利用者が止めるまで幅優先でたどる (決定)。その代わり、同じサーバーへの間隔を既定で60秒と長く取る。
- User-Agent でツール名を名乗る。個人の連絡先は入れない。
- データは手元にのみ保存する。消すときは SQLite ファイルを削除する。
- `robots.txt` で不許可のサーバー (misskey.io、nijimiss.moe など) は、間隔を1800秒に延ばして取得する (決定)。`robots.txt` を確認できない場合も同じ扱いにする。各サーバーの規約は網羅的には確認していない。

## 3. 推薦方式

| 方式 | 内容 | 追加の取得 |
|---|---|---|
| 共通フォロー数 | 候補をフォローしている1次の人数。Mastodon 内蔵と同じ考え方 | なし |
| 正規化した共通フォロー数 | 多くの人をフォローしている人の1票を軽くし、有名人も割り引く | なし |
| Personalized PageRank (PPR) | 自分を起点にしたランダムウォーク | なし |
| 協調フィルタリング (BM25) | フォロー傾向が似た人を探す | 範囲を広げるなら必要 |

Mastodon を対象にした[研究](https://arxiv.org/abs/1811.09292)では、オフライン評価で協調フィルタリングが PPR を上回り、利用者実験では同等だった。

> 2026-12-21 追記: 収集データで、フォローの20%を隠して復元できるかを比較したところ、協調フィルタリングが最も良かったため、これを既定にした。以下は当初の案。

**正規化した共通フォロー数を既定とし、PPR を選択可能にする。** 前者は「A さん、B さんなど12人がフォロー」と理由を示せる。どちらが合うかは、既存フォローの一部を隠して上位に復元できるかで比較する。

既存の [Followgraph](https://github.com/gabipurcaru/followgraph) (MIT) は近い目的の Web ツールだが、最終更新は2023年9月。

## 4. ライブラリ選定

バージョンは調査日時点の PyPI 最新版。

| 用途 | 採用 | 理由 | 見送り |
|---|---|---|---|
| 実行環境 | Python 3.13 / uv | uv は devcontainer に導入済み。NetworkX 3.7 は 3.12 以上が必要で、Debian 標準の 3.11 では足りない | - |
| HTTP | httpx 0.29 | 非同期で多数のサーバーに並列接続でき、Mastodon と Misskey を同じ実装で扱える | Mastodon.py 2.4: 良質だが同期式 (requests)、Mastodon 専用。misskey.py: 2022年から更新なし |
| 保存 | SQLite (標準ライブラリ) | 単一ファイルで、キャッシュと再開に十分 | DuckDB、SQLModel: この規模では不要 |
| グラフ計算 | NetworkX 3.7 + SciPy 1.18 | 想定規模で十分速く、BSD ライセンス。コミュニティ検出や GEXF 出力もある | igraph: 最速だが GPL。rustworkx: 速度差が必要になれば候補 |
| CLI・表示 | Typer 0.29 + Rich 15 | 型ヒントで定義でき、進捗と表を出せる | Streamlit: CLI の後で検討 |
| 検証 | pytest、respx、Ruff | respx で httpx の通信を模擬できる | - |

レート制限はサーバーの応答ヘッダーに合わせる必要があるため、汎用ライブラリを使わず小さく自作する。グラフの可視化は GEXF を出力して Gephi で見る。

### PPR の実測

合成グラフで各1回、1つずつ単独で実行。上位20件は全ライブラリで一致した。

| ライブラリ | 18万辺 (構築 + 計算) | メモリ | 184万辺 (構築 + 計算) | メモリ |
|---|---:|---:|---:|---:|
| NetworkX | 0.73秒 | 200MB | 5.40秒 | 1,057MB |
| igraph | 0.05秒 | 90MB | 0.57秒 | 454MB |
| rustworkx | 0.16秒 | 97MB | 1.32秒 | 564MB |
| SciPy で自作 | 0.12秒 | 71MB | 0.72秒 | 198MB |

18万辺は500人フォロー、184万辺は2,000人フォロー程度の想定。時間の大半は通信が占めるため、NetworkX で問題ない。足りなくなれば PPR だけ SciPy に置き換える。

## 5. 構成

収集と分析を分け、分析は SQLite に蓄積したデータに対して行う (決定)。

- `fedinet fetch` / `fedinet status`: 実装済み。使い方は [README](../README.md)
- `fedinet recommend`: 協調フィルタリングと人気順を実装済み。対話式の HTML を出力する
- GEXF / CSV 出力: 未着手

## 出典

- [Mastodon accounts API](https://docs.joinmastodon.org/methods/accounts/) / [レート制限](https://docs.joinmastodon.org/api/rate-limits/)
- Mastodon のソース: [rack_attack.rb](https://github.com/mastodon/mastodon/blob/main/config/initializers/rack_attack.rb) / [following_accounts_controller.rb](https://github.com/mastodon/mastodon/blob/main/app/controllers/api/v1/accounts/following_accounts_controller.rb) / [friends_of_friends_source.rb](https://github.com/mastodon/mastodon/blob/main/app/models/account_suggestions/friends_of_friends_source.rb)
- Misskey のソース: [users/following.ts](https://github.com/misskey-dev/misskey/blob/develop/packages/backend/src/server/api/endpoints/users/following.ts)
- [Recommending Users: Whom to Follow on Federated Social Networks](https://arxiv.org/abs/1811.09292)
- [Mastodon.py](https://github.com/halcy/Mastodon.py)
