"""High-impact scheduled news for USD, EUR and GBP from the free ForexFactory weekly feed.

The feed is unofficial and covers the current week only. When it cannot be read the bot says so and trades on.
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import config

log = logging.getLogger("bot")
URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
REFRESH = timedelta(hours=1)
STALE = timedelta(hours=24)
AFFECTS = {"USD": set(config.EPICS), "EUR": {"EURUSD"}, "GBP": {"GBPUSD"}}


def parse(items):
    """[(time, currency, title)] of the events that matter, soonest first."""
    return sorted((datetime.fromisoformat(i["date"]).astimezone(timezone.utc), i["country"], i["title"])
                  for i in items if i["impact"] == "High" and i["country"] in AFFECTS)


class News:
    def __init__(self, notify, cache=None):
        """cache: a file that lets a restart reuse the last reading, as the feed refuses frequent requests."""
        self.notify, self.events, self.read_at, self.tried_at, self.warned = notify, [], None, None, False
        self.cache = Path(cache) if cache else None
        try:
            saved = json.loads(self.cache.read_text(encoding="utf-8")) if self.cache else None
            if saved:
                self.events, self.read_at = parse(saved["items"]), datetime.fromisoformat(saved["read_at"])
                self.tried_at = self.read_at
        except (OSError, ValueError, KeyError, TypeError):
            log.info("no saved news calendar")

    def refresh(self, now):
        if self.tried_at and now - self.tried_at < (REFRESH if self.read_at == self.tried_at else timedelta(minutes=5)):
            return
        self.tried_at = now
        try:
            resp = requests.get(URL, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            items = resp.json()
            self.events, self.read_at = parse(items), now
            if self.cache:
                self.cache.write_text(json.dumps({"read_at": now.isoformat(), "items": items}), encoding="utf-8")
        except (requests.RequestException, OSError, ValueError, KeyError, TypeError) as e:
            log.warning("news calendar not read: %s", type(e).__name__)
        if not self.available(now) and not self.warned:
            self.notify("⚠️ The news calendar is unavailable. Trading continues without news protection.")
        self.warned = not self.available(now)

    def available(self, now):
        return self.read_at is not None and now - self.read_at < STALE

    def check(self, epic, now):
        """(title of news that blocks entry now or None, time to be flat by or None)."""
        flat_by = None
        for at, currency, title in self.events:
            if epic not in AFFECTS[currency] or at + config.NEWS_AFTER <= now:
                continue
            if at - config.NEWS_BEFORE <= now:
                return f"{currency} {title}", None
            flat_by = min(flat_by or at - config.NEWS_BEFORE, at - config.NEWS_BEFORE)
        return None, flat_by
