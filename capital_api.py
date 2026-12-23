"""Capital.com REST client. Demo only: the base URL is a constant and a configured live URL blocks startup."""
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
from dotenv import dotenv_values

DEMO_URL = "https://demo-api-capital.backend-capital.com"
LIVE_HOST = re.compile(r"(?<![\w-])api-capital\.backend-capital\.com", re.I)
TIMEOUT = 10


class LiveUrlError(SystemExit):
    pass


def load_env(path=".env"):
    """.env wins over the process environment. Values never go into os.environ, so child processes cannot see them."""
    return {**os.environ, **{k: v or "" for k, v in dotenv_values(path).items()}}


def assert_demo_only(env):
    for key, value in env.items():
        if LIVE_HOST.search(value or ""):
            raise LiveUrlError(f"REFUSING TO START: {key} contains the live Capital.com URL. This bot is demo only.")
    if env.get("IS_DEMO", "true").strip().lower() not in ("true", ""):
        raise LiveUrlError("REFUSING TO START: IS_DEMO is not true. This bot is demo only.")


class CapitalAPI:
    def __init__(self, env=None):
        env = load_env() if env is None else env
        assert_demo_only(env)
        self._key, self._email, self._password = (
            env["CAPITAL_API_KEY"], env["CAPITAL_EMAIL"], env["CAPITAL_PASSWORD"])
        self._tokens = {}
        self._gate, self._login_gate = threading.Lock(), threading.Lock()
        self._last = 0.0
        self._offset = timedelta(0)

    def now(self):
        """UTC now, corrected to the server clock."""
        return datetime.now(timezone.utc) + self._offset

    def _send(self, method, path, **kwargs):
        with self._gate:  # the documented limit is 10 requests a second
            time.sleep(max(0.0, self._last + 0.12 - time.monotonic()))
            self._last = time.monotonic()
        resp = requests.request(method, DEMO_URL + path, timeout=TIMEOUT, **kwargs)
        if "Date" in resp.headers:
            drift = parsedate_to_datetime(resp.headers["Date"]) - datetime.now(timezone.utc)
            self._offset = drift if abs(drift) > timedelta(seconds=2) else timedelta(0)
        return resp

    def login(self):
        resp = self._send("POST", "/api/v1/session", headers={"X-CAP-API-KEY": self._key},
                          json={"identifier": self._email, "password": self._password})
        resp.raise_for_status()
        self._tokens = {k: resp.headers[k] for k in ("CST", "X-SECURITY-TOKEN")}

    def _renew(self, stale):
        """Log in once when several requests find the session expired together."""
        with self._login_gate:
            if self._tokens == stale:
                self.login()
            return self._tokens

    def _request(self, method, path, **kwargs):
        used = self._tokens or self._renew({})
        resp = self._send(method, path, headers=used, **kwargs)
        # A POST is never repeated here: the caller must first check whether the order exists.
        if resp.status_code == 401 and method != "POST":
            resp = self._send(method, path, headers=self._renew(used), **kwargs)
        resp.raise_for_status()
        return resp.json()

    def _get_or_none(self, path):
        try:
            return self._request("GET", path)
        except requests.HTTPError as e:
            if e.response.status_code == 404:
                return None
            raise

    def get_market(self, epic):
        return self._request("GET", f"/api/v1/markets/{epic}")

    def get_candles(self, epic, resolution="MINUTE", max_candles=200, from_date=None, to_date=None):
        params = {"resolution": resolution, "max": max_candles}
        if from_date:
            params["from"] = from_date
        if to_date:
            params["to"] = to_date
        return self._request("GET", f"/api/v1/prices/{epic}", params=params)

    def get_open_positions(self):
        return self._request("GET", "/api/v1/positions")["positions"]

    def place_order(self, epic, direction, size, stop_level, profit_level):
        return self._request("POST", "/api/v1/positions", json={
            "epic": epic, "direction": direction, "size": size, "guaranteedStop": False,
            "stopLevel": stop_level, "profitLevel": profit_level})

    def close_position(self, deal_id):
        """None if the position no longer exists."""
        try:
            return self._request("DELETE", f"/api/v1/positions/{deal_id}")
        except requests.HTTPError as e:
            if e.response.status_code == 404:
                return None
            raise

    def get_confirmation(self, deal_reference):
        """None if Capital does not know the reference."""
        return self._get_or_none(f"/api/v1/confirms/{deal_reference}")

    def get_activity(self, since, deal_id=None):
        """Detailed activity from `since` to now. The API allows one day per request."""
        out, start, end = [], since, self.now() + timedelta(minutes=1)
        while start < end:
            stop = min(start + timedelta(days=1), end)
            params = {"from": f"{start:%Y-%m-%dT%H:%M:%S}", "to": f"{stop:%Y-%m-%dT%H:%M:%S}", "detailed": "true"}
            if deal_id:
                params["dealId"] = deal_id
            out += self._request("GET", "/api/v1/history/activity", params=params).get("activities", [])
            start = stop
        return out

    def get_transactions(self, since):
        return self._request("GET", "/api/v1/history/transactions", params={
            "from": f"{since:%Y-%m-%dT%H:%M:%S}", "to": f"{self.now():%Y-%m-%dT%H:%M:%S}",
            "type": "TRADE"}).get("transactions", [])
