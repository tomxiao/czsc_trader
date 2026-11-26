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
    timing = p[9] * (slot - p[10]) ** 2
    response = min(scores) - timing
    size = clip(p[11] + p[12] * clip(.5 + p[13] * relative))
    participation = clip(p[14] + p[15] * volume)
    strength = clip(response / 0.18)
    target = size * participation * strength
    labels = ("前日涨跌与当根涨跌", "当根涨跌与两日前收盘偏离", "两日前收盘偏离与前日涨跌")
    weakest = "、".join(label for label, score in zip(labels, scores) if score == min(scores))
    action = "计划买入" if target > 0 else "继续空仓"
    summary = (f"{action}。MU 前一日 {prior:+.2f}%，刚结束的半小时 {bar_return:+.2f}%，"
               f"较两日前收盘 {gap:+.2f}%（对数涨跌）。最低分来自「{weakest}」，"
               f"扣除时段惩罚后净分 {response:.5f}，大于 0 才入场，达到 0.18 时强度满额。"
               f"入场强度 {strength:.2%} × 相对行业仓位系数 {size:.2%} × 量能系数 {participation:.2%}"
               f" 得到账户目标仓位 {target:.2%}。")
    facts = (("开盘后已过半小时数", slot), ("前日对数涨跌（%）", prior), ("当根对数涨跌（%）", bar_return),
             ("距两日前收盘对数涨跌（%）", gap), *zip(labels, scores),
             ("时段惩罚", timing), ("净分", response), ("63日MU相对SOXX对数强弱（10倍）", relative),
             ("相对量能倍数", volume), ("行业系数", size), ("量能系数", participation), ("入场强度", strength))
    return target, explain(target, action, summary, "三项评分取最低，扣除时段惩罚后换算强度，再按行业强弱和量能定仓。",
                           facts, "核对执行回报；空仓时只在开盘后半小时和一小时评估入场。")


def midcycle_target(p, held, distance, size, prior_risk):
    drawdown_cap = clip(p[16] - p[17] * distance)
    age_cap = clip(p[18] - p[19] * held)
    risk = min(prior_risk, drawdown_cap, age_cap)
    target = size * risk
    action = "计划清仓" if risk == 0 else "降低目标仓位" if risk < prior_risk else "维持目标仓位"
    limits = (("此前已降至的风险上限", prior_risk), ("价格回撤", drawdown_cap), ("持有期限", age_cap))
    binding = "、".join(name for name, cap in limits if cap == risk)
    reason = "各项上限均为满额" if risk == 1 else f"本次取最低上限，决定因素为{binding}"
    summary = (f"{action}。已过 {held} 个交易日，期限上限 {age_cap:.2%}；"
               f"从持仓期观测高点回落 {distance:.2f} 倍入场时平均真实波幅，回撤上限 {drawdown_cap:.2%}。"
               f"{reason}。初始目标 {size:.2%} × 保留比例 {risk:.2%} = 目标仓位 {target:.2%}。")
    facts = (("已过交易日", held), ("回撤（入场波幅倍数）", distance), ("原有风险上限", prior_risk),
             ("期限上限", age_cap), ("回撤上限", drawdown_cap), ("初始目标", size),
             ("期限归零（日）", p[18] / p[19]), ("回撤归零（波幅倍数）", p[16] / p[17]))
    return target, risk, explain(target, action, summary, "初始目标乘以原有风险、价格回撤和持有期限三项上限的最低值。",
                                 facts, "核对执行回报，并观察期限和自高点回撤是否进一步收紧仓位。")


def explain(target, action, summary, expression, facts, watch):
    calc = DecisionCalculationSnapshot(expression, facts, target, summary)
    return SignalExplanationSnapshot("target", "long" if target else "flat", action,
        (SignalBasisSnapshot("summary", summary),), watch, summary, calculation=calc)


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
    if active is not None or slot in (1, 2):
        prior, anchor, atr, relative, prior_volume, *dates = ctx.dfls.feature(daily,
            (StepDataWindow("mu_daily", begin, prior_day), StepDataWindow("soxx_daily", begin, prior_day)), rows=65)
    if active is not None:
        old = state.cycle.values
        peak = max(old.get("peak"), price)
        held = sum(d >= active.entry_interval.start.astimezone(NY).date() for d in dates)
        distance = (peak - price) / old.get("atr")
        size = old.get("size")
        target, risk, explanation = midcycle_target(p, held, distance, size, old.get("risk"))
        values = StateRecord((("size", size), ("peak", peak), ("atr", old.get("atr")), ("risk", risk)))
    elif slot in (1, 2):
        vol = ctx.dfls.feature(opening_scale,
            (StepDataWindow("mu_intraday", prior_day - timedelta(days=15), prior_day),), parameters=(day,))
        change = 100 * log(price / latest["Open"])
        gap = 100 * log(price / anchor)
        ratio = max(prior_volume, latest["Volume"] / vol)
        target, explanation = opening_target(p, slot, prior, change, gap, relative, ratio)
        if target > 0:
            values = StateRecord((("size", target), ("peak", price), ("atr", atr), ("risk", 1.)))
    else:
        target = 0.
        watch = "等待首根完整半小时行情。" if slot == 0 else "本交易日入场窗口已过，等待下一交易日。"
        explanation = explain(target, "保持空仓", f"保持空仓，目标 0%。{watch}",
                              "空仓时只在开盘后第 1、2 根半小时线结束时评估入场。",
                              (("开盘后已过半小时数", slot),), watch)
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
