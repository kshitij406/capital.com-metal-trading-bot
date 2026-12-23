"""One instrument as the API describes it: price, dealing rules, trading hours and overnight fee time."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import config

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


@dataclass
class Instrument:
    epic: str
    bid: float
    offer: float
    status: str
    currency: str
    margin_pct: float
    min_size: float
    step: float
    decimals: int
    min_distance: dict
    hours: dict
    fee_at: datetime
    fee_every: timedelta

    @classmethod
    def from_api(cls, m):
        i, s, d = m["instrument"], m["snapshot"], m["dealingRules"]
        if i["marginFactorUnit"] != "PERCENTAGE":
            raise ValueError(f"{i['epic']}: unexpected margin unit {i['marginFactorUnit']}")
        fee = i["overnightFee"]
        return cls(i["epic"], s["bid"], s["offer"], s["marketStatus"], i["currency"], i["marginFactor"],
                   d["minDealSize"]["value"], d["minSizeIncrement"]["value"], s["decimalPlacesFactor"],
                   d["minStopOrProfitDistance"], i["openingHours"],
                   datetime.fromtimestamp(fee["swapChargeTimestamp"] / 1000, timezone.utc),
                   timedelta(minutes=fee["swapChargeInterval"]))

    @property
    def mid(self):
        return (self.bid + self.offer) / 2

    @property
    def spread(self):
        return self.offer - self.bid

    @property
    def leverage(self):
        return 100 / self.margin_pct

    def session_end(self, now):
        """End of the trading session containing `now`, or None when closed. Holiday hours come with the API data."""
        zone = ZoneInfo(self.hours.get("zone", "UTC"))
        today = now.astimezone(zone).date()
        merged = []
        for offset in range(-1, 8):
            day = today + timedelta(days=offset)
            for text in self.hours.get(DAYS[day.weekday()], []):
                start, end = (_at(day, part.strip(), zone) for part in text.split(" - "))
                if end <= start:
                    end = _at(day + timedelta(days=1), "00:00", zone)
                if merged and merged[-1][1] == start:
                    merged[-1][1] = end
                else:
                    merged.append([start, end])
        return next((end for start, end in merged if start <= now < end), None)

    def next_fee(self, now):
        periods = max(0, (now - self.fee_at) // self.fee_every + 1)
        return self.fee_at + periods * self.fee_every

    def deadline(self, now, flat_by=None):
        """Latest time a position opened now may stay open, or None when the market is closed. flat_by: before news."""
        end = self.session_end(now)
        if end is None:
            return None
        return min(now + config.MAX_HOLD, end - config.CLOSE_BEFORE, self.next_fee(now) - config.CLOSE_BEFORE,
                   *([flat_by] if flat_by else []))


def _at(day, hhmm, zone):
    parts = [int(x) for x in hhmm.split(":")]
    return datetime(day.year, day.month, day.day, *parts, tzinfo=zone).astimezone(timezone.utc)
