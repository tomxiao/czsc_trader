"""A recurrent target-weight model with fitted entry, sizing and survival scores."""

from datetime import timedelta
from math import log
from zoneinfo import ZoneInfo

import numpy as np
from strategy_runtime import (AccountDecision, AccountStepResult, DecisionCalculationSnapshot,
                              SignalBasisSnapshot, SignalExplanationSnapshot, StateRecord, StepDataWindow)

from .weights import ENDPOINTS, GROUPS


NY = ZoneInfo("America/New_York")


def close_features(mu, sector):
    m = np.array([r["Close"] for r in mu])
    s = np.array([r["Close"] for r in sector])
    high = np.array([r["High"] for r in mu])
    low = np.array([r["Low"] for r in mu])
    ranges = np.maximum.reduce((high[-14:] - low[-14:], abs(high[-14:] - m[-15:-1]),
                                abs(low[-14:] - m[-15:-1])))
    assert len(m) == len(s) == 65
    return (100 * log(m[-1] / m[-2]), float(m[-2]), float(np.mean(ranges)),
            10 * log((m[-1] / m[-64]) / (s[-1] / s[-64])),
            float(mu[-1]["Volume"] / np.median([r["Volume"] for r in mu[-6:-1]])),
            *(r["Date"].astimezone(NY).date() for r in mu))


def daily(windows):
    return close_features(*windows)


def opening_scale(windows, before):
    first = {}
    for row in windows[0]:
        day = row["Date"].astimezone(NY).date()
        if day < before:
            first.setdefault(day, row["Volume"])
    assert len(first) >= 5
    return float(np.median(list(first.values())[-5:]))


def clip(x):
    return min(1., max(0., x))


def opening_target(p, slot, prior, bar_return, gap, relative, volume):
    scores = (p[0] + p[1] * prior + p[2] * bar_return,
              p[3] + p[4] * bar_return + p[5] * gap,
              p[6] + p[7] * gap + p[8] * prior)
    response = min(scores) - p[9] * abs(slot - p[10])
    size = clip(p[11] + p[12] * clip(.5 + p[13] * relative))
    participation = clip(p[14] + p[15] * volume)
    return size * participation if response > 0 else 0.


def midcycle_target(p, held, distance, size, prior_risk):
    risk = min(prior_risk, clip(p[16] - p[17] * distance), clip(p[18] - p[19] * held))
    return size * risk, risk


def step(ctx, state):
    day = ctx.session.session_date
    observed = ctx.point.observed_through
    bar_day = observed.astimezone(NY).date()
    prior_day = min(bar_day, day - timedelta(days=1))
    begin = prior_day - timedelta(days=119)
    slot = int((ctx.point.execution_interval.start - ctx.session.segments[0].start).total_seconds() // 1800)
    latest = ctx.dfls.last(StepDataWindow("mu_intraday", bar_day, bar_day))
    assert latest["Date"] == observed
    price = float(latest["Close"])
    p = _weights(ctx.parameters)
    active = ctx.position.active
    values = None
    details = {"price": price, "slot": slot}
    if active is not None or abs(slot - p[10]) <= 1:
        prior, anchor, atr, relative, prior_volume, *dates = ctx.dfls.feature(daily,
            (StepDataWindow("mu_daily", begin, prior_day), StepDataWindow("soxx_daily", begin, prior_day)), rows=65)
    if active is not None:
        old = state.cycle.values
        peak = max(old.get("peak"), price)
        held = sum(d >= active.entry_interval.start.astimezone(NY).date() for d in dates)
        distance = (peak - price) / old.get("atr")
        size = old.get("size")
        target, risk = midcycle_target(p, held, distance, size, old.get("risk"))
        values = StateRecord((("size", size), ("peak", peak), ("atr", old.get("atr")), ("risk", risk)))
        details.update(held=held, drawdown_atr=distance, learned_risk=risk)
    elif abs(slot - p[10]) <= 1:
        vol = ctx.dfls.feature(opening_scale,
            (StepDataWindow("mu_intraday", prior_day - timedelta(days=15), prior_day),), parameters=(day,))
        change = 100 * log(price / latest["Open"])
        gap = 100 * log(price / anchor)
        ratio = max(prior_volume, latest["Volume"] / vol)
        target = opening_target(p, slot, prior, change, gap, relative, ratio)
        if target > 0:
            values = StateRecord((("size", target), ("peak", price), ("atr", atr), ("risk", 1.)))
        details.update(prior_return=prior, bar_return=change, price_gap=gap, relative=relative, volume=ratio)
    else:
        target = 0.
    text = f"学习模型目标仓位 {target:.2%}"
    calc = DecisionCalculationSnapshot("应用从账户净绩效训练的仓位模型", tuple(details.items()), target, text)
    explanation = SignalExplanationSnapshot("target", "long" if target else "flat", text,
        (SignalBasisSnapshot("summary", text),), "核对实际成交和持仓", text, calculation=calc)
    return AccountStepResult(AccountDecision(target, explanation), cycle_values=values)

_PARAMETER_OWNER = None
_PARAMETER_WEIGHTS = None


def _weights(parameters):
    global _PARAMETER_OWNER, _PARAMETER_WEIGHTS
    if parameters is not _PARAMETER_OWNER:
        values = [parameters[f"p{i}"] for i in range(20)]
        for name, members in GROUPS.items():
            scale = parameters[name]
            if scale != 1.:
                for i, sign in members:
                    direction = sign if scale > 1. else -sign
                    values[i] = ENDPOINTS[(i, direction)]
        _PARAMETER_OWNER, _PARAMETER_WEIGHTS = parameters, tuple(values)
    return _PARAMETER_WEIGHTS
