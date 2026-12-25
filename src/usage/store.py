"""Bounded, non-blocking telemetry. Never retain prompts or response bodies."""
import sqlite3
import threading
from contextlib import closing
from queue import Full, Queue


# USD per million tokens at the peak tariff. Off-peak requests cost half as much.
# https://api-docs.deepseek.com/quick_start/pricing/ (2026-12-26)
DEFAULT_PRICES = {"deepseek-flash": dict(input=0.3, output=1.2, cached=0.006)}


class UsageStore:
    def __init__(self, path):
        self.path = path
        self.dropped = 0
        self.queue = Queue(maxsize=2048)
        self.writer = threading.Thread(target=self._run, daemon=True, name="usage")
        self.writer.start()

    def record(self, row):
        try:
            self.queue.put_nowait(row)
        except Full:
            self.dropped += 1

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=2)
        db.execute("""CREATE TABLE IF NOT EXISTS attempts (
            id TEXT PRIMARY KEY, started REAL, profile TEXT, feature TEXT, operation TEXT,
            model TEXT, state TEXT, duration_ms INTEGER, input INTEGER, output INTEGER,
            cached INTEGER, reasoning INTEGER, total INTEGER)""")
        db.execute("CREATE INDEX IF NOT EXISTS by_time ON attempts(started)")
        db.execute("""CREATE TABLE IF NOT EXISTS prices (
            model TEXT PRIMARY KEY, input REAL, output REAL, cached REAL)""")
        return db

    def _run(self):
        while True:
            row = self.queue.get()
            try:
                if row is None:
                    return
                with closing(self._connect()) as db, db:
                    db.execute("INSERT OR IGNORE INTO attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
            except Exception:
                self.dropped += 1
            finally:
                self.queue.task_done()

    def close(self):
        self.queue.put(None)
        self.writer.join()

    def set_price(self, model, price):
        with closing(self._connect()) as db, db:
            if price is None:
                db.execute("DELETE FROM prices WHERE model=?", (model,))
            else:
                db.execute("INSERT OR REPLACE INTO prices VALUES (?,?,?,?)", (model, *price))

    def summary(self, start, end):
        with closing(self._connect()) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT date(started,'unixepoch','localtime') AS day,
                profile, feature, model, COUNT(*) AS requests,
                SUM(state!='ok') AS incomplete, SUM(state='retry') AS retries, SUM(total IS NULL) AS unknown,
                SUM(input) AS input, SUM(output) AS output, SUM(cached) AS cached,
                SUM(reasoning) AS reasoning, SUM(total) AS total, SUM(duration_ms) AS ms
                FROM attempts WHERE started>=? AND started<?
                GROUP BY day,profile,feature,model ORDER BY day DESC,requests DESC""", (start, end))
            prices = {model: dict(values, source="default") for model, values in DEFAULT_PRICES.items()}
            for row in db.execute("SELECT * FROM prices"):
                prices[row["model"]] = dict(input=row["input"], output=row["output"], cached=row["cached"], source="own")
            return {"rows": [dict(r) for r in rows], "dropped": self.dropped, "prices": prices}
