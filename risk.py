"""Sizing against the pot, the pot and reserve rules, and P&L in GBP."""
import math

import config


class Skip(Exception):
    """The setup cannot be traded; the message says why."""


def quote_per_gbp(currency, gbpusd):
    if currency == "USD":
        return gbpusd
    if currency == "GBP":
        return 1.0
    raise Skip(f"no GBP rate for {currency}")


def margin_gbp(inst, size, rate):
    return size * inst.offer * inst.margin_pct / 100 / rate


def can_trade(inst, pot, gbpusd):
    """Whether the pot covers the minimum size plus the margin buffer."""
    return margin_gbp(inst, inst.min_size, quote_per_gbp(inst.currency, gbpusd)) <= pot * (1 - config.MARGIN_BUFFER)


def net_gbp(quote_pnl, rate):
    """Quote-currency P&L in GBP after the conversion fee. Spread is already in it, as fills are at bid and offer."""
    gross = quote_pnl / rate
    return gross - abs(gross) * config.CONVERSION_FEE if rate != 1.0 else gross


def full_exposure(margin_pct):
    """Position value over pot at full size, before size rounding."""
    return (1 - config.MARGIN_BUFFER) * 100 / margin_pct


def distances(exposure, fee=config.CONVERSION_FEE):
    """Stop and target distance as fractions of price."""
    return config.STOP / exposure / (1 + fee), config.TARGET / exposure / (1 - fee)


def rule_target(margin_pct):
    """The price move the entry rule measures volatility against, as a fraction of price. The same in every mode."""
    return config.RULE_TARGET / full_exposure(margin_pct) / (1 - config.CONVERSION_FEE)


def plan(inst, side, pot, gbpusd):
    """Near-full size, with the stop and target prices worth STOP and TARGET of the pot after costs."""
    rate = quote_per_gbp(inst.currency, gbpusd)
    if not can_trade(inst, pot, gbpusd):
        raise Skip("the pot cannot cover the minimum size")
    fee = config.CONVERSION_FEE if rate != 1.0 else 0.0
    loss, win = config.STOP * pot, config.TARGET * pot
    most = pot * (1 - config.MARGIN_BUFFER) / margin_gbp(inst, 1, rate)
    size = max(inst.min_size, round(math.floor(most / inst.step + 1e-9) * inst.step, 8))

    stop_distance = loss * rate / (1 + fee) / size
    target_distance = win * rate / (1 - fee) / size
    if inst.spread > config.MAX_SPREAD * target_distance:
        raise Skip(f"spread is {inst.spread / target_distance:.0%} of the target distance")
    rule = inst.min_distance
    floor = rule["value"] / 100 * inst.mid if rule["unit"] == "PERCENTAGE" else rule["value"]
    if min(stop_distance, target_distance) < floor:
        raise Skip("stop or target is closer than Capital allows")

    sign = 1 if side == "LONG" else -1
    entry = inst.offer if side == "LONG" else inst.bid
    return {"size": size, "entry": entry, "stop": round(entry - sign * stop_distance, inst.decimals),
            "target": round(entry + sign * target_distance, inst.decimals),
            "stop_distance": stop_distance, "target_distance": target_distance,
            "margin": margin_gbp(inst, size, rate), "loss": loss, "win": win}


# ---- pot and reserve. m is a dict with pot, reserve, mark (the last banking point) and refilled

def new_money():
    return {"pot": config.START_POT, "reserve": config.START_RESERVE, "mark": config.START_POT, "refilled": 0}


def book(m, pnl):
    """The money after a trade, with any banking done."""
    m = {**m, "pot": max(0.0, m["pot"] + pnl)}
    while config.BANK_STEP and m["pot"] >= m["mark"] + config.BANK_STEP - 1e-9:
        m["mark"] += config.BANK_STEP
        m["pot"] -= config.BANK_AMOUNT
        m["reserve"] += config.BANK_AMOUNT
    return m


def verdict(m, tradable):
    """(result or None, money): WIN, BUST, or carry on, after one refill of the pot towards its starting size."""
    if m["pot"] + m["reserve"] >= config.GOAL - 1e-9:
        return "WIN", m
    if tradable(m["pot"]):
        return None, m
    move = min(m["reserve"], config.START_POT - m["pot"])
    if not m["refilled"] and move > 0:
        m = {**m, "pot": m["pot"] + move, "reserve": m["reserve"] - move, "refilled": 1}
        if tradable(m["pot"]):
            return None, m
    return "BUST", m
