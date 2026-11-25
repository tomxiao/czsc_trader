"""Train action values from confirmed market-execution transitions."""

from datetime import datetime

import numpy as np
from sklearn.linear_model import Ridge


def transitions(run, actions, features, initial_cash):
    decisions, points = run["decisions"], run["account_points"]
    if len(decisions) != len(points) or not decisions:
        raise ValueError("Training requires matched decision and equity rows")
    previous = initial_cash
    rows = []
    for decision, point in zip(decisions, points, strict=True):
        if datetime.fromisoformat(decision["execution_end"]) != datetime.fromisoformat(point["time"]):
            raise ValueError("Training equity timestamp differs from the execution interval")
        current = point["equity"]
        if previous <= 0 or current <= 0:
            raise ValueError("Training requires positive marked equity")
        increment = float(np.log(current / previous))
        previous = current
        if decision["signal_status"] != "EVALUATED":
            rows.append(None)
            continue
        calc = decision["explanation"]["calculation"]
        inputs, action = calc["inputs"], int(calc["result"])
        if set(inputs) != set(features) or decision["target"] != actions[action]:
            raise ValueError("Training state or action differs from the logged policy")
        reward = 1e4 * (increment - .25 * max(0., -increment))
        rows.append((tuple(inputs[name] for name in features), action, reward))
    state, chosen, reward, following, continues = [], [], [], [], []
    for index, row in enumerate(rows):
        if row is None:
            continue
        values, action, observed = row
        successor = rows[index + 1] if index + 1 < len(rows) else None
        state.append(values)
        chosen.append(action)
        reward.append(observed)
        following.append(values if successor is None else successor[0])
        continues.append(successor is not None)
    return tuple(np.asarray(part) for part in (state, chosen, reward, following, continues))


def fit(parts, actions, basis):
    x, a, r, next_x, continues = (np.concatenate(batch) for batch in zip(*parts, strict=True))
    if not all(np.isfinite(array).all() for array in (x, r, next_x)):
        raise ValueError("Nonfinite training transitions")
    coverage = np.bincount(a, minlength=len(actions))
    if min(coverage) < 20:
        raise ValueError("Training requires observed transitions for every action")
    mean = x.mean(axis=0)
    scale = x.std(axis=0)
    if (scale == 0).any():
        raise ValueError("Training requires nonconstant features")
    z, next_z = basis(x, mean, scale), basis(next_x, mean, scale)
    target = r
    fit_trace = []
    for _ in range(12):
        models = [Ridge(alpha=100., solver="cholesky").fit(z[a == pos], target[a == pos])
                  for pos in range(len(actions))]
        weight = np.stack([m.coef_ for m in models])
        intercept = np.array([m.intercept_ for m in models])
        fitted = (z * weight[a]).sum(axis=1) + intercept[a]
        fit_trace.append({"rmse_bps": float(np.sqrt(np.mean((fitted - target) ** 2))),
                          "mean_target_bps": float(target.mean())})
        target = r + .99 * np.max(next_z @ weight.T + intercept, axis=1) * continues
    return {
        "mean": mean.tolist(), "scale": scale.tolist(), "weight": weight.tolist(),
        "intercept": intercept.tolist(), "coverage": coverage.tolist(),
        "transitions": len(x), "bootstrapped_transitions": int(continues.sum()),
        "observed_reward_bps": [float(r[a == i].mean()) for i in range(len(actions))],
        "fit_trace": fit_trace,
    }
