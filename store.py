"""SQLite state. Open one Store per thread."""
import json
import sqlite3
from datetime import datetime, timezone

import config
import risk

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY, started TEXT NOT NULL, counted INTEGER NOT NULL, mode TEXT NOT NULL,
    pot REAL NOT NULL, reserve REAL NOT NULL, mark REAL NOT NULL, refilled INTEGER NOT NULL, ended TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS setups (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, round_id INTEGER, epic TEXT NOT NULL, kind TEXT, side TEXT,
    score REAL, entry REAL, stop REAL, target REAL, size REAL, spread REAL, deadline TEXT,
    status TEXT NOT NULL, ai_action TEXT, ai_confidence REAL, ai_reason TEXT,
    would_exit TEXT, would_pnl REAL);  -- what a setup the AI turned down would have done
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
            self._insert("rounds", {"started": now.isoformat(), "counted": int(now >= config.COUNT_FROM), "mode": config.MODE,
                                    **risk.new_money()})
            return self.current_round(now)
        return row

    def set_money(self, round_id, m):
        self._update("rounds", round_id, {k: m[k] for k in ("pot", "reserve", "mark", "refilled")})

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

    def rejected_to_follow(self, now):
        """Setups the AI turned down or failed on, whose time is up and whose outcome is not recorded yet."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM setups WHERE status IN ('AI rejected', 'AI failed') AND would_exit IS NULL AND deadline < ? "
            "ORDER BY id LIMIT 5", (now.isoformat(),))]

    def rejected_results(self):
        return self._row("SELECT COUNT(*) AS n, COALESCE(SUM(would_pnl > 0), 0) AS wins, COALESCE(SUM(would_pnl), 0) AS pnl "
                         "FROM setups WHERE would_pnl IS NOT NULL")

    # trades
    def add_trade(self, **values):
        values["known_ids"] = json.dumps(values["known_ids"])
        return self._insert("trades", {**values, "status": "PENDING"})

    def update_trade(self, trade_id, **values):
        self._update("trades", trade_id, values)

    def active_trade(self):
        return self._row("SELECT * FROM trades WHERE status IN ('PENDING', 'OPEN')")

    def close_trade(self, trade, **values):
        """Record the exit and book the pot and reserve together, exactly once."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            done = self._row("SELECT status FROM trades WHERE id = ?", trade["id"])["status"] == "CLOSED"
            if not done:
                self._update("trades", trade["id"], {**values, "status": "CLOSED"})
                rnd = self._row("SELECT * FROM rounds WHERE id = ?", trade["round_id"])
                self.set_money(rnd["id"], risk.book(rnd, values["pnl"]))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def trades_today(self, now):
        midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return self._row("SELECT COUNT(*) AS n FROM trades WHERE sent_at >= ? "
                         "AND status NOT IN ('REJECTED', 'NOT_PLACED')", midnight.isoformat())["n"]

    def last_loss(self, epic):
        """When the instrument's latest losing trade closed, or None."""
        row = self._row("SELECT MAX(exit_at) AS at FROM trades WHERE epic = ? AND status = 'CLOSED' AND pnl < 0", epic)
        return when(row["at"]) if row["at"] else None

    def exits(self):
        """How trades ended, counted and practice rounds together."""
        return dict(self.db.execute(
            "SELECT exit_reason, COUNT(*) FROM trades WHERE status = 'CLOSED' GROUP BY exit_reason").fetchall())
