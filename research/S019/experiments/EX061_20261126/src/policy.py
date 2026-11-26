"""Market observation and inference for a fitted five-action forest."""

from datetime import timedelta
from .weights import TREES
from math import log, log1p
from zoneinfo import ZoneInfo

import numpy as np
from strategy_runtime import (AccountDecision, AccountStepResult, DecisionCalculationSnapshot,
                              SignalBasisSnapshot, SignalExplanationSnapshot, StateRecord, StepDataWindow)




ZONE = ZoneInfo("America/New_York")
ACTIONS = (0., .25, .5, .75, 1.)
FEATURES = (
    "mu_30m_return", "mu_30m_range", "mu_30m_log_volume_ratio",
    "mu_daily_1", "mu_daily_5", "mu_daily_20", "mu_daily_63",
    "soxx_daily_5", "mu_minus_soxx_20", "mu_daily_volatility_20",
    "session_progress", "confirmed_stock_weight", "previous_target",
)


def daily_features(windows):
    mu, sector = windows
    if tuple(row["Date"] for row in mu) != tuple(row["Date"] for row in sector):
        raise ValueError("MU and SOXX daily windows must align")
    m = np.log([row["Close"] for row in mu])
    s = np.log([row["Close"] for row in sector])
    return (*[float(m[-1] - m[-lag - 1]) for lag in (1, 5, 20, 63)],
        float(s[-1] - s[-6]), float((m[-1] - m[-21]) - (s[-1] - s[-21])),
        float(np.std(np.diff(m[-21:]))), float(np.mean([row["Volume"] for row in mu[-20:]])))


def observation(ctx, previous):
    observed = ctx.point.observed_through
    day = observed.astimezone(ZONE).date()
    prior = min(day, ctx.session.session_date - timedelta(days=1))
    start = prior - timedelta(days=119)
    daily = ctx.dfls.feature(daily_features, (StepDataWindow("mu_daily", start, prior),
        StepDataWindow("soxx_daily", start, prior)), rows=65)
    bar = ctx.dfls.last(StepDataWindow("mu_intraday", day, day))
    if bar["Date"] != observed or daily[-1] <= 0:
        raise ValueError("Market inputs do not match the causal decision")
    price = float(bar["Close"])
    equity = float(ctx.account.cash) + float(ctx.account.receivable) + ctx.account.quantity * price
    if equity <= 0:
        raise ValueError("Confirmed account equity must be positive")
    progress = (ctx.point.execution_interval.start - ctx.session.segments[0].start).total_seconds() / (12 * 1800)
    values = (log(price / bar["Open"]), log(bar["High"] / bar["Low"]),
              log1p(bar["Volume"] / (daily[-1] / 13)),
              *daily[:-1], progress, ctx.account.quantity * price / equity, ACTIONS[previous])
    if len(values) != len(FEATURES) or not np.isfinite(values).all():
        raise ValueError("Policy requires finite market and account features")
    return values


def utilities(values, trees):
    x = np.asarray(values[:11], dtype=np.float32)
    scores = np.zeros(len(ACTIONS))
    for nodes in trees:
        node = nodes[0]
        while node[0] != -1:
            left, right, feature, threshold = node
            node = nodes[left if x[feature].item() <= threshold else right]
        scores += node[1]
    return scores / len(trees)


def step(ctx, state):
    values = observation(ctx, state.account.get("action"))
    gross = utilities(values, TREES)
    net = gross - .001 * np.abs(np.asarray(ACTIONS) - values[11])
    action = int(np.argmax(net))
    target = ACTIONS[action]
    text = f"五档扣调仓费后预测效用以 {target:.0%} 仓位最高"
    inputs = tuple((name, float(v)) for name, v in zip(FEATURES[:12], values[:12], strict=True))
    scores = tuple((f"net_utility_{i * 25}", float(v)) for i, v in enumerate(net))
    calculation = DecisionCalculationSnapshot("五档持有期预测效用减即时调仓成本，取最大值",
                                               inputs + scores, action, text)
    explanation = SignalExplanationSnapshot("target", "long" if target else "flat", text,
        (SignalBasisSnapshot("summary", text),), "等待本区间成交", text, calculation=calculation)
    return AccountStepResult(AccountDecision(target, explanation), StateRecord((("action", action),)),
                             StateRecord() if ctx.position.active is not None or target else None)



