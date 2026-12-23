"""Download Capital's 1-minute bid and ask candles into .data_cache: python history.py [days]"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import requests

import config
from capital_api import CapitalAPI
from strategy import candle_rows

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".data_cache")
SPAN = timedelta(hours=16)  # the API refuses 1-minute ranges of 17 hours or more


def path(epic):
    return os.path.join(CACHE, f"{epic}_1m.npz")


def fetch(api, epic, start):
    for attempt in range(6):
        try:
            return candle_rows(api.get_candles(epic, "MINUTE", 1000, f"{start:%Y-%m-%dT%H:%M:%S}",
                                               f"{start + SPAN - timedelta(minutes=1):%Y-%m-%dT%H:%M:%S}")["prices"])
        except requests.HTTPError as e:
            if e.response.status_code == 404:
                return []
            time.sleep(2 * (attempt + 1))
        except requests.RequestException:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{epic}: no answer for {start}")


def download(days):
    os.makedirs(CACHE, exist_ok=True)
    api = CapitalAPI()
    api.login()
    end = api.now().replace(hour=0, minute=0, second=0, microsecond=0)
    starts = [end - timedelta(days=days) + n * SPAN for n in range(int(timedelta(days=days) / SPAN) + 1)]
    starts = [s for s in starts if s < end and s.weekday() != 5]  # nothing trades in the 16 hours after any time on Saturday
    with ThreadPoolExecutor(12) as pool:
        for epic in config.EPICS:
            began = time.time()
            data = [r for part in pool.map(lambda s: fetch(api, epic, s), starts) for r in part]
            data = np.array(sorted({r[0]: r for r in data}.values()))
            data = data[(data[:, 0] < end.timestamp()) & (data[:, 1:] > 0).all(axis=1)]
            np.savez_compressed(path(epic), candles=data)
            print(f"{epic}: {len(data):,} candles, {datetime.fromtimestamp(data[0, 0], timezone.utc):%Y-%m-%d} to "
                  f"{datetime.fromtimestamp(data[-1, 0], timezone.utc):%Y-%m-%d}, {time.time() - began:.0f}s", flush=True)


def load(epic):
    return np.load(path(epic))["candles"]


if __name__ == "__main__":
    download(int(sys.argv[1]) if len(sys.argv) > 1 else 735)
