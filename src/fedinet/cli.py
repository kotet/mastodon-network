import asyncio
import fcntl
import os
from contextlib import contextmanager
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

app = typer.Typer(no_args_is_help=True, help="fediverse のフォローグラフを収集します。")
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
        int | None, typer.Option(min=1, help="今回取得するフォロー先の最大人数")
    ] = None,
    max_age: Annotated[float, typer.Option(min=0, help="この日数を過ぎたら再取得")] = 30,
    max_following: Annotated[
        int, typer.Option(min=1, help="1人から取得する件数の目安の上限")
    ] = 5000,
    interval: Annotated[float, typer.Option(min=0.5, help="同じサーバーへの間隔 (秒)")] = 1,
    slow_interval: Annotated[
        float, typer.Option(min=10, help="robots.txt で不許可のサーバーへの間隔 (秒)")
    ] = 60,
) -> None:
    """起点のフォロー先と、その全員のフォロー先を取得します。中断しても続きから再開できます。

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
            due = crawler.due(seed_id)
            targets = due[:limit]
            progress.update(task, description="フォロー先", total=len(targets), completed=0)
            await crawler.fetch_all(targets)
    if not due:
        console.print("すべて取得済みです。")
    elif remaining := len(crawler.due(seed_id)):
        console.print(f"未完了が {remaining} 人います。同じコマンドで続きを取得できます。")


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
