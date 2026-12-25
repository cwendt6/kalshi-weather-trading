"""SQLite record of every order, paper or real, and the P&L once markets settle."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY, mode TEXT NOT NULL, bot TEXT NOT NULL, group_key TEXT NOT NULL,
  ticker TEXT NOT NULL, side TEXT NOT NULL, day TEXT NOT NULL, count REAL NOT NULL,
  price REAL NOT NULL, fee REAL NOT NULL, prob REAL, order_id TEXT, created TEXT NOT NULL,
  result TEXT, pnl REAL, settled TEXT,
  UNIQUE (mode, bot, group_key, ticker)
)"""


class Ledger:
    def __init__(self, path: Path | str = "data/bots.db"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute(SCHEMA)

    def has(self, mode: str, bot: str, group_key: str) -> bool:
        return self.db.execute("SELECT 1 FROM trades WHERE mode=? AND bot=? AND group_key=?",
                               (mode, bot, group_key)).fetchone() is not None

    def add(self, mode: str, bot: str, group_key: str, ticker: str, side: str, day: date,
            count: float, price: float, fee: float, prob: float | None = None,
            order_id: str | None = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO trades (mode,bot,group_key,ticker,side,day,count,price,fee,prob,"
                "order_id,created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (mode, bot, group_key, ticker, side, day.isoformat(), count, price, fee, prob,
                 order_id, datetime.now(timezone.utc).isoformat()))

    def open(self, mode: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM trades WHERE mode=? AND result IS NULL",
                               (mode,)).fetchall()

    def settle(self, trade_id: int, side: str, count: float, price: float, fee: float,
               yes_value: float) -> float:
        value = yes_value if side == "yes" else 1 - yes_value
        pnl = round(count * (value - price) - fee, 4)
        with self.db:
            self.db.execute("UPDATE trades SET result=?, pnl=?, settled=? WHERE id=?",
                            (str(yes_value), pnl, datetime.now(timezone.utc).isoformat(), trade_id))
        return pnl

    def realized(self, mode: str) -> float:
        return self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE mode=?",
                               (mode,)).fetchone()[0]

    def pnl_since(self, mode: str, since: datetime) -> float:
        return self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE mode=? AND settled>=?",
                               (mode, since.isoformat())).fetchone()[0]

    def staked(self, mode: str, *, day: date | None = None) -> float:
        q, a = "SELECT COALESCE(SUM(count*price+fee),0) FROM trades WHERE mode=? AND result IS NULL", [mode]
        if day:
            q, a = q + " AND day=?", [*a, day.isoformat()]
        return self.db.execute(q, a).fetchone()[0]
