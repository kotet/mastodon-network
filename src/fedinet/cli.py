import asyncio
import fcntl
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

from .client import Client
from .crawl import Crawler
from .db import Database
from .models import FetchFailed, normalize_acct
from .recommend import NoFollows
from .recommend import recommend as compute
from .report import build, render

app = typer.Typer(
    no_args_is_help=True, help="fediverse のフォローグラフを収集し、おすすめを出します。"
)
console = Console()

LABELS = {
    "ok": "[green]取得済み[/]",
    "partial": "[yellow]一部のみ[/]",
    "in_progress": "[cyan]途中[/]",
    "pending": "[cyan]未取得[/]",
    "hidden": "[dim]非公開[/]",
    "unauthorized": "[dim]要認証[/]",
    "unsupported": "[dim]未対応[/]",
    "not_found": "[dim]存在しない[/]",
    "error": "[red]エラー[/]",
}
DbOption = Annotated[Path, typer.Option("--db", help="保存先の SQLite ファイル")]
DEFAULT_DB = Path("data/network.db")


@contextmanager
def exclusive(db: Path):
    """Two runs at once would halve the intervals we promise to servers."""
    with open(f"{db}.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            console.print("[red]別の fetch がこのデータベースで実行中です。[/]")
            raise typer.Exit(1) from None
        yield


@app.command()
def fetch(
    acct: Annotated[str, typer.Argument(help="起点のアカウント (例: @user@example.com)")],
    db: DbOption = DEFAULT_DB,
    limit: Annotated[
        int | None, typer.Option(min=1, help="この人数を取得したら終了 (既定は無制限)")
    ] = None,
    max_age: Annotated[float, typer.Option(min=0, help="この日数を過ぎたら再取得")] = 30,
    max_following: Annotated[
        int, typer.Option(min=1, help="1人から取得する件数の目安の上限")
    ] = 5000,
    interval: Annotated[float, typer.Option(min=0.5, help="同じサーバーへの間隔 (秒)")] = 60,
    slow_interval: Annotated[
        float, typer.Option(min=10, help="robots.txt で不許可のサーバーへの間隔 (秒)")
    ] = 1800,
) -> None:
    """起点からフォロー先を幅優先でたどり、Ctrl+C で止めるまで取得し続けます。

    中断しても、同じコマンドで続きから再開できます。

    起点の一覧が非公開の場合は、環境変数 FEDINET_TOKEN に本人のアクセストークンを設定してください。
    """
    try:
        acct = normalize_acct(acct)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    db.parent.mkdir(parents=True, exist_ok=True)
    with exclusive(db):
        database = Database(db)
        try:
            asyncio.run(
                _fetch(database, acct, limit, max_age, max_following, interval, slow_interval)
            )
        except KeyboardInterrupt:
            console.print("\n中断しました。同じコマンドで続きから再開できます。")
            raise typer.Exit(130) from None
        finally:
            database.close()


async def _fetch(
    database: Database,
    acct: str,
    limit: int | None,
    max_age: float,
    max_following: int,
    interval: float,
    slow_interval: float,
) -> None:
    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )

    def report(name: str, state: str, detail: str) -> None:
        progress.console.print(f"{LABELS[state]} {escape(name)} [dim]{escape(detail)}[/]")
        progress.advance(task)

    token = os.environ.get("FEDINET_TOKEN")
    async with Client(
        interval=interval,
        slow_interval=slow_interval,
        token=token,
        notify=lambda message: progress.console.print(f"[yellow]{escape(message)}[/]"),
    ) as client:
        crawler = Crawler(
            database, client, max_age=max_age * 86400, max_following=max_following, report=report
        )
        with progress:
            task = progress.add_task("起点を取得中", total=None)
            try:
                seed_id = await crawler.fetch_seed(acct)
            except FetchFailed as e:
                console.print(f"[red]起点を取得できませんでした: {escape(str(e))}[/]")
                if e.state in ("hidden", "unauthorized"):
                    hint = "トークンの持ち主と権限 (read:accounts) を確認してください。"
                    if not token:
                        hint = (
                            "環境変数 FEDINET_TOKEN に本人のトークン (read:accounts) が必要です。"
                        )
                    console.print(hint)
                raise typer.Exit(1) from None
            progress.update(task, description="フォロー先", total=limit, completed=0)
            await crawler.crawl(seed_id, limit)
    console.print("終了しました。同じコマンドで続きを取得できます。")


@app.command()
def recommend(
    acct: Annotated[str, typer.Argument(help="おすすめを受け取るアカウント (fetch の起点)")],
    db: DbOption = DEFAULT_DB,
    output: Annotated[Path, typer.Option("--output", "-o", help="出力する HTML ファイル")] = Path(
        "data/recommend.html"
    ),
    limit: Annotated[int, typer.Option(min=1, max=200, help="方式ごとの人数")] = 50,
) -> None:
    """おすすめのアカウントとその周辺のグラフを、ブラウザで見られる HTML に書き出します。

    収集済みのデータだけを使い、通信はしません。
    """
    try:
        acct = normalize_acct(acct)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    if not db.exists():
        console.print(f"[red]データベースがありません: {escape(str(db))}[/]")
        raise typer.Exit(1)
    database = Database(db)
    try:
        row = database.conn.execute("SELECT id FROM accounts WHERE acct = ?", (acct,)).fetchone()
        if not row:
            raise NoFollows
        result = compute(database.conn, row["id"], limit)
        page = render(build(database.conn, result, datetime.now()))
    except NoFollows:
        console.print(f"[red]{escape(acct)} のフォロー一覧がありません。[/]")
        console.print(f"先に fedinet fetch @{escape(acct)} を実行してください。")
        raise typer.Exit(1) from None
    finally:
        database.close()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    console.print(
        f"協調フィルタリング {len(result.collaborative)}人、人気順 {len(result.popular)}人を "
        f"{escape(str(output))} に書き出しました。"
    )


@app.command()
def status(db: DbOption = DEFAULT_DB) -> None:
    """蓄積したデータの状況を表示します。"""
    if not db.exists():
        console.print(f"[red]データベースがありません: {db}[/]")
        raise typer.Exit(1)
    database = Database(db)
    conn = database.conn
    accounts = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    follows = conn.execute("SELECT COUNT(*) FROM follows").fetchone()[0]
    console.print(f"アカウント {accounts:,} / フォロー関係 {follows:,}")

    table = Table("状態", "人数")
    counts = dict(conn.execute("SELECT state, COUNT(*) FROM fetches GROUP BY state").fetchall())
    counts["pending"] = accounts - sum(n for state, n in counts.items() if state != "pending")
    for state, label in LABELS.items():
        if state in counts:
            table.add_row(label, f"{counts[state]:,}")
    console.print(table)

    errors = conn.execute(
        """SELECT a.acct, q.error FROM fetches q JOIN accounts a ON a.id = q.account_id
           WHERE q.state = 'error' ORDER BY q.updated_at DESC LIMIT 10"""
    ).fetchall()
    for row in errors:
        console.print(f"{LABELS['error']} {escape(row['acct'])} [dim]{escape(row['error'])}[/]")
    database.close()
