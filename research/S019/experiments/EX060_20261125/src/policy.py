"""V5 target-position policy for logged behaviors and learned action values."""

from datetime import timedelta
from hashlib import blake2b
from math import log, log1p
from zoneinfo import ZoneInfo

import numpy as np
from strategy_runtime import (AccountDecision, AccountStepResult, DecisionCalculationSnapshot,
                              SignalBasisSnapshot, SignalExplanationSnapshot, StateRecord, StepDataWindow)

from .weights import WEIGHTS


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


def basis(values, mean, scale):
    normalized = np.clip((values - mean) / scale, -5., 5.)
    return np.concatenate((normalized, normalized ** 2), axis=-1)


_MODEL = None if WEIGHTS is None else tuple(np.asarray(WEIGHTS[k]) for k in ("mean", "scale", "weight", "intercept"))


def choose(values):
    if _MODEL is None:
        raise ValueError("Learned policy requires frozen weights")
    mean, scale, weight, intercept = _MODEL
    return int(np.argmax(weight @ basis(np.asarray(values), mean, scale) + intercept))


def behavior_action(seed, at):
    block = (int(at.timestamp()) // 1800 + seed % 4) // 4
    token = blake2b(f"{seed}:{block}".encode(), digest_size=8).digest()
    return int.from_bytes(token, "big") % len(ACTIONS)


def step(ctx, state):
    last = state.account.get("action")
    features = observation(ctx, last)
    seed = ctx.parameters["behavior_seed"]
    action = choose(features) if seed < 0 else behavior_action(seed, ctx.point.execution_interval.start)
    target = ACTIONS[action]
    text = f"目标仓位 {target:.0%}"
    calculation = DecisionCalculationSnapshot("比较五档目标仓位的预计累计净奖励" if seed < 0 else
        "按预定区块行为抽取训练动作",
        tuple((name, float(val)) for name, val in zip(FEATURES, features, strict=True)),
        action, text)
    explanation = SignalExplanationSnapshot("target", "long" if target else "flat", text,
        (SignalBasisSnapshot("summary", text),), "等待当次执行回报", text, calculation=calculation)
    return AccountStepResult(AccountDecision(target, explanation),
        StateRecord((("action", action),)), StateRecord() if ctx.position.active is not None or target else None)
