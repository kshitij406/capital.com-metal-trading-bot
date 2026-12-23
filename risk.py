"""Sizing against the virtual balance, and P&L in GBP."""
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


def can_trade(inst, balance, gbpusd):
    """Whether the balance covers the minimum size plus the margin buffer."""
    needed = margin_gbp(inst, inst.min_size, quote_per_gbp(inst.currency, gbpusd))
    return needed <= balance * (1 - config.MARGIN_BUFFER)


def net_gbp(quote_pnl, rate):
    """Quote-currency P&L in GBP after the conversion fee. Spread is already in it, as fills are at bid and offer."""
    gross = quote_pnl / rate
    return gross - abs(gross) * config.CONVERSION_FEE if rate != 1.0 else gross


def plan(inst, side, chart_stop, balance, gbpusd):
    """Size, stop and target so the stop nets -20% and the target +42%, or just enough to reach the goal.

    Size is limited by margin. When margin binds, the stop widens past the chart stop until it is worth 20%.
    When less than a full win finishes the round, size falls and the stop widens to stay worth 20%.
    """
    rate = quote_per_gbp(inst.currency, gbpusd)
    if not can_trade(inst, balance, gbpusd):
        raise Skip("balance cannot cover the minimum size")
    fee = config.CONVERSION_FEE if rate != 1.0 else 0.0
    loss = config.RISK * balance
    full_win = config.REWARD * balance
    win = min(full_win, config.GOAL_BALANCE - balance + 0.02)

    by_margin = balance * (1 - config.MARGIN_BUFFER) / margin_gbp(inst, 1, rate)
    by_risk = loss * rate / (1 + fee) / chart_stop
    size = min(by_margin, by_risk) * win / full_win
    size = max(inst.min_size, round(math.floor(size / inst.step + 1e-9) * inst.step, 8))

    stop_distance = loss * rate / (1 + fee) / size
    target_distance = win * rate / (1 - fee) / size
    if target_distance < config.MIN_TARGET_SPREADS * inst.spread:
        raise Skip(f"target {target_distance:.6g} is under {config.MIN_TARGET_SPREADS}x the spread {inst.spread:.6g}")
    rule = inst.min_distance
    floor = rule["value"] / 100 * inst.mid if rule["unit"] == "PERCENTAGE" else rule["value"]
    if min(stop_distance, target_distance) < floor:
        raise Skip("stop or target is closer than Capital allows")

    sign = 1 if side == "LONG" else -1
    entry = inst.offer if side == "LONG" else inst.bid
    stop = round(entry - sign * stop_distance, inst.decimals)
    target = round(entry + sign * target_distance, inst.decimals)
    if min(stop, target) <= 0:
        raise Skip("stop or target would be below zero")
    return {"size": size, "entry": entry, "stop": stop, "target": target,
            "stop_distance": stop_distance, "target_distance": target_distance,
            "margin": margin_gbp(inst, size, rate), "loss": loss, "win": win}
