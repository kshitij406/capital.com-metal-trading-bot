"""SQLite state. Open one Store per thread."""
import json
import sqlite3
from datetime import datetime, timezone

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY, started TEXT NOT NULL, balance REAL NOT NULL,
    counted INTEGER NOT NULL, ended TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS setups (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, round_id INTEGER, epic TEXT NOT NULL, kind TEXT, side TEXT,
    score REAL, strength REAL, reach REAL, p_target REAL, p_stop REAL, p_time REAL,
    entry REAL, stop REAL, target REAL, size REAL, spread REAL,
    status TEXT NOT NULL, ai_action TEXT, ai_confidence REAL, ai_reason TEXT);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, round_id INTEGER NOT NULL, setup_id INTEGER, epic TEXT NOT NULL, side TEXT NOT NULL,
    size REAL NOT NULL, entry REAL NOT NULL, stop REAL, target REAL, sent_at TEXT NOT NULL, deadline TEXT NOT NULL,
    known_ids TEXT NOT NULL, status TEXT NOT NULL, deal_ref TEXT, deal_id TEXT, close_intent TEXT, gone_at TEXT,
    exit REAL, exit_at TEXT, exit_reason TEXT, pnl REAL, broker_pnl REAL, note TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_trade ON trades ((1)) WHERE status IN ('PENDING', 'OPEN');
CREATE TABLE IF NOT EXISTS flags (name TEXT PRIMARY KEY, value TEXT);
"""


def when(text):
    return datetime.fromisoformat(text)


class Store:
    def __init__(self, path=config.DB_PATH):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def _row(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _insert(self, table, values):
        cols = ", ".join(values)
        marks = ", ".join("?" * len(values))
        return self.db.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(values.values())).lastrowid

    def _update(self, table, row_id, values):
        sets = ", ".join(f"{c} = ?" for c in values)
        self.db.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*values.values(), row_id))

    # flags: paused, kill
    def flag(self, name):
        row = self._row("SELECT value FROM flags WHERE name = ?", name)
        return row["value"] if row else None

    def set_flag(self, name, value):
        self.db.execute("INSERT OR REPLACE INTO flags VALUES (?, ?)", (name, value))

    # rounds
    def current_round(self, now):
        row = self._row("SELECT * FROM rounds WHERE ended IS NULL ORDER BY id DESC LIMIT 1")
        if row is None:
            self._insert("rounds", {"started": now.isoformat(), "balance": config.START_BALANCE,
                                    "counted": int(now >= config.COUNT_FROM)})
            return self.current_round(now)
        return row

    def end_round(self, round_id, result, now):
        self._update("rounds", round_id, {"ended": now.isoformat(), "result": result})

    def results(self):
        """Counted results only."""
        return dict(self.db.execute(
            "SELECT result, COUNT(*) FROM rounds WHERE counted = 1 AND ended IS NOT NULL GROUP BY result").fetchall())

    # setups
    def add_setup(self, **values):
        return self._insert("setups", values)

    def update_setup(self, setup_id, **values):
        self._update("setups", setup_id, values)

    # trades
    def add_trade(self, **values):
        values["known_ids"] = json.dumps(values["known_ids"])
        return self._insert("trades", {**values, "status": "PENDING"})

    def update_trade(self, trade_id, **values):
        self._update("trades", trade_id, values)

    def active_trade(self):
        return self._row("SELECT * FROM trades WHERE status IN ('PENDING', 'OPEN')")

    def close_trade(self, trade, **values):
        """Record the exit and move the round balance together, exactly once."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            done = self._row("SELECT status FROM trades WHERE id = ?", trade["id"])["status"] == "CLOSED"
            if not done:
                self._update("trades", trade["id"], {**values, "status": "CLOSED"})
                self.db.execute("UPDATE rounds SET balance = MAX(0, balance + ?) WHERE id = ?",
                                (values["pnl"], trade["round_id"]))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def trades_today(self, now):
        midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return self._row("SELECT COUNT(*) AS n FROM trades WHERE sent_at >= ? "
                         "AND status NOT IN ('REJECTED', 'NOT_PLACED')", midnight.isoformat())["n"]

    def exits(self):
        """How trades ended, counted and practice rounds together."""
        return dict(self.db.execute(
            "SELECT exit_reason, COUNT(*) FROM trades WHERE status = 'CLOSED' GROUP BY exit_reason").fetchall())
