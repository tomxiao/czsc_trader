"""Entry policies evaluated inside the frozen decision clock."""
from functools import lru_cache
import json
from math import isfinite, log1p

from strategy_runtime import DecisionCalculationSnapshot, SignalBasisSnapshot, SignalExplanationSnapshot


FEATURE_NAMES = (
    "prior_day_return", "opening_return", "anchor_gap", "sector_open_return",
    "relative_63", "opening_volume_log", "prior_volume_log", "atr_fraction",
)


@lru_cache(maxsize=16)
def _policy(serialized):
    policy = json.loads(serialized)
    if policy["kind"] == "cohort":
        return "cohort", frozenset(policy["dates"])
    if policy["kind"] == "ridge":
        return "ridge", tuple(policy["models"])
    raise ValueError("Unknown entry policy")


def features(mu_daily, opening_return, price, anchor, sector_return,
             relative63, opening_volume, prior_volume, atr):
    values = (mu_daily[-1]["Close"] / mu_daily[-2]["Close"] - 1,
              opening_return, price / anchor - 1, sector_return, relative63,
              log1p(opening_volume), log1p(prior_volume), atr / price)
    if not all(isfinite(x) for x in values):
        raise ValueError("Entry model requires finite inputs")
    return tuple(float(x) for x in values)


def score(model, values):
    return model["intercept"] + sum(
        (value - mean) / scale * weight
        for value, mean, scale, weight in zip(
            values, model["mean"], model["scale"], model["coefficient"], strict=True)
    )


def decision(serialized, day, values):
    kind, payload = _policy(serialized)
    if kind == "cohort":
        return day in payload, None
    model = next((model for model in reversed(payload) if model["effective"] <= day), None)
    if model is None:
        raise ValueError("Missing entry model for evaluation session")
    predicted = score(model, values)
    if not isfinite(predicted):
        raise ValueError("Entry score must be finite")
    return predicted > 0, predicted


def explain(target, facts):
    inputs = tuple(zip(FEATURE_NAMES, facts["entry_inputs"], strict=True))
    prediction = facts["entry_score"]
    if prediction is None:
        expression = "分组日期允许入场时，采用原版仓位"
        summary = "分组入场标签"
    else:
        expression = "岭回归预测的扣费收益大于零时，采用原版仓位"
        inputs += (("predicted_net_return", prediction),)
        summary = f"预计扣费收益 {prediction:+.4%}，目标仓位 {target:.2%}"
    calculation = DecisionCalculationSnapshot(expression, inputs, f"{target:.2%}", summary)
    return SignalExplanationSnapshot("target", "long" if target else "flat",
        "触发入场" if target else "继续空仓", (SignalBasisSnapshot("summary", summary),),
        "检查委托及成交", summary, calculation=calculation)
