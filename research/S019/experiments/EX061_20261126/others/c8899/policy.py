"""Market observation and inference for a fitted five-action forest."""

from datetime import timedelta
from .weights import TREES
from functools import lru_cache
from math import expm1, log, log1p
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
    weight = ctx.account.actual_weight
    if weight is None:
        raise ValueError("Confirmed account equity must be positive")
    progress = (ctx.point.execution_interval.start - ctx.session.segments[0].start).total_seconds() / (12 * 1800)
    values = (log(price / bar["Open"]), log(bar["High"] / bar["Low"]),
              log1p(bar["Volume"] / (daily[-1] / 13)),
              *daily[:-1], progress, weight, ACTIONS[previous])
    if len(values) != len(FEATURES) or not np.isfinite(values).all():
        raise ValueError("Policy requires finite market and account features")
    return values


LABELS = ("MU半小时涨跌", "MU半小时高低振幅", "MU半小时相对量能", "MU一日涨跌",
          "MU五日涨跌", "MU二十日涨跌", "MU六十三日涨跌", "SOXX五日涨跌",
          "MU相对SOXX二十日强弱", "MU二十日日波动", "当日交易时段进度")
SCALE = 10000  # One display point is 0.0001 unit of the fitted objective.


@lru_cache(maxsize=1)
def forest_reference():
    """Equal-child reference utilities for an exact telescoping path decomposition."""
    references = []
    for tree in TREES:
        means = np.zeros((len(tree), len(ACTIONS)))
        for i in range(len(tree) - 1, -1, -1):
            node = tree[i]
            if node[0] == -1:
                means[i] = node[1]
            else:
                left, right = node[:2]
                means[i] = (means[left] + means[right]) / 2
        references.append(means)
    return references


def predict(values):
    x = np.asarray(values[:11], dtype=np.float32)
    total = np.zeros(len(ACTIONS))
    paths = []
    for tree in TREES:
        index = 0
        path = []
        while tree[index][0] != -1:
            left, right, feature, threshold = tree[index]
            child = left if float(x[feature]) <= threshold else right
            path.append((index, child, feature))
            index = child
        total += tree[index][1]
        paths.append(path)
    return total / len(TREES), paths


def market_value(feature, value):
    if feature == 2:
        return f"{expm1(value):.4f}倍"
    if feature in (9, 10):
        return f"{value:.4%}"
    return f"{expm1(value):+.4%}"


def explain_path(paths, values, winner, runner):
    impacts = np.zeros(len(LABELS))
    examples = {}
    reference = 0.
    for tree_id, (means, path) in enumerate(zip(forest_reference(), paths, strict=True)):
        differences = means[:, winner] - means[:, runner]
        reference += differences[0]
        for parent, child, feature in path:
            change = differences[child] - differences[parent]
            impacts[feature] += change
            if feature not in examples or abs(change) > examples[feature][0]:
                left, _, _, threshold = TREES[tree_id][parent]
                examples[feature] = (abs(change), tree_id, parent, child == left, threshold)
    impacts *= SCALE / len(paths)
    feature = max(examples, key=lambda i: abs(impacts[i]))
    _, tree_id, parent, goes_left, threshold = examples[feature]
    value = float(np.float32(values[feature]))
    sign = "≤" if goes_left else ">"
    branch = (f"树{tree_id + 1}节点{parent}，{LABELS[feature]}{market_value(feature, value)}"
              f" {sign} {market_value(feature, threshold)}")
    return (float(reference * SCALE / len(paths)), feature, float(impacts[feature]),
            float(impacts.sum() - impacts[feature]), branch)


def intent(target, previous_target, quantity):
    if not quantity:
        return "计划入场" if target else "继续空仓"
    if not target:
        return "计划清仓"
    if target == previous_target:
        return "维持目标"
    return "上调目标" if target > previous_target else "下调目标"


def step(ctx, state):
    previous = state.account.get("action")
    values = observation(ctx, previous)
    weight = values[11]
    gross, paths = predict(values)
    costs = .001 * np.abs(np.asarray(ACTIONS) - weight)
    net = gross - costs
    winner = int(np.argmax(net))
    runner = max((i for i in range(len(ACTIONS)) if i != winner), key=net.__getitem__)
    target, alternative = ACTIONS[winner], ACTIONS[runner]
    base, feature, main, other, branch = explain_path(paths, values, winner, runner)
    gross_gap = float((gross[winner] - gross[runner]) * SCALE)
    fee_edge = float((costs[runner] - costs[winner]) * SCALE)
    margin = (net[winner] - net[runner]) * SCALE
    direction = "提高" if main >= 0 else "压低"
    action = intent(target, ACTIONS[previous], ctx.account.quantity)
    selection = (f"扣费后比次选{alternative:.0%}领先{margin:.3f}分" if margin else
                 f"与{alternative:.0%}同分，按原顺序取较低仓位")
    text = (f"{action}至{target:.0%}" if action in ("计划入场", "上调目标", "下调目标") else
            f"{action}（{target:.0%}）")
    text += (f"。实际仓位{weight:.2%}，{selection}。"
             f"两档比较中，{LABELS[feature]}{market_value(feature, values[feature])}对毛分差影响最大，"
             f"{direction}{abs(main):.3f}分。")
    score_table = "、".join(f"{a:.0%}仓 {s * SCALE:.4f}" for a, s in zip(ACTIONS, net, strict=True))
    details = (
        ("上次目标", f"{ACTIONS[previous]:.0%}"), ("已确认仓位", weight),
        ("五档扣费后效用分", score_table), ("实际走过的分支举例", branch),
        ("选中档对次选档的参考毛分差", base), ("上述特征的路径贡献", main), ("其余特征的路径贡献", other),
        ("两档毛分差", gross_gap), ("选中档换仓成本分", float(costs[winner] * SCALE)),
        ("次选档换仓成本分", float(costs[runner] * SCALE)), ("换仓成本对分差的贡献", fee_edge),
        ("扣费后领先分", float(margin)))
    calculation = DecisionCalculationSnapshot(
        "各档预测效用扣除从实际仓位调仓的成本后取最高。效用乘一万显示为分；路径以左右分支等权均值为参考。",
        details, f"{target:.0%}", text)
    explanation = SignalExplanationSnapshot("target", "long" if target else "flat", text,
        (SignalBasisSnapshot("market", branch), SignalBasisSnapshot("actions", score_table)),
        "下一决策区间用新行情和已确认仓位重新评分，成交以渠道回报为准。", text, calculation=calculation)
    return AccountStepResult(AccountDecision(target, explanation), StateRecord((("action", winner),)),
                             StateRecord() if ctx.position.active is not None or target else None)
