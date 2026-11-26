"""Attribute the fixed C8100 ledger using its content-addressed MU bars and fills."""

from collections import defaultdict
from decimal import Decimal, ROUND_FLOOR
from hashlib import sha256
import json
from pathlib import Path

import numpy as np


HERE = Path(__file__).resolve().parent
STORE = HERE.parents[3] / "assets/evidence/EX060_20261125"
HEADER = "0b1aa822f06f8bb8372a4e929a50679853792694d62f50ba0e9ef93ec184cde4"
MODEL = "0633b40e073e2e203c875a45c64084ba515d7cda3602c65f7dd949f804415a0d"
FEE = .001


def evidence(digest):
    data = (STORE / f"{digest}.json").read_bytes()
    assert sha256(data).hexdigest() == digest
    return json.loads(data)


def purchase(bar, reference):
    limit = float((Decimal(str(reference)) * Decimal("1.01")).quantize(
        Decimal(".01"), rounding=ROUND_FLOOR))
    if bar["Open"] <= limit:
        return bar["Open"]
    if bar["Low"] < limit:
        return limit
    return None


def interval(rows, key):
    # Resample entire calendar quarters to retain repeated controls and nearby events together.
    quarters = defaultdict(list)
    for row in rows:
        day = row["day"]
        quarters[day[:4], (int(day[5:7]) - 1) // 3].append(row[key])
    counts = np.array([len(group) for group in quarters.values()])
    sums = np.array([sum(group) for group in quarters.values()])
    rng = np.random.default_rng(20261126)
    indices = rng.integers(len(counts), size=(10000, len(counts)))
    means = sums[indices].sum(1) / counts[indices].sum(1)
    return np.quantile(means, [.025, .975]).tolist()


def hold_account(records, days, sessions, bars, initial, weight, use_actual_exit):
    """Replay the recorded entry calendar with a cash constraint and integer units."""
    entries = {sessions[r["day"]][1]: r for r in records}
    day_index = {day: i for i, day in enumerate(days)}
    cash, shares, exit_time = initial, 0, None
    levels, skipped = [initial], []
    for day in days:
        for t in sessions[day]:
            price = bars[t]["Open"]
            if t == exit_time:
                cash += shares * price * (1 - FEE)
                shares, exit_time = 0, None
            if t in entries:
                if shares:
                    skipped.append(day)
                    continue
                r = entries[t]
                fraction = r["exposure"] if weight is None else weight
                shares = int(np.floor(cash * fraction / (price * (1 + FEE)) + 1e-9))
                cash -= shares * price * (1 + FEE)
                assert cash >= -1e-7 and shares > 0
                if r["closed"]:
                    exit_time = r["actual_exit"] if use_actual_exit else sessions[days[day_index[day]+5]][0]
        levels.append(cash + shares * bars[sessions[day][-1]]["Close"])
    levels = np.asarray(levels)
    return dict(final=levels[-1], nar=(levels[-1]/initial)**(252/len(days))-1,
                mdd=float(np.max(1 - levels / np.maximum.accumulate(levels))), skipped=skipped)


def main():
    header = evidence(HEADER)
    request = header["request"]
    assert request["content_sha256"] == MODEL and request["fee_rate"] == FEE
    run = evidence(header["candidate_ref"]["sha256"])["run"]
    benchmark = evidence(header["benchmark_ref"]["sha256"])["run"]
    products = evidence(header["input_ref"]["sha256"])["products"]
    bars = {r["BarStart"]: r for r in products["bars"]}
    assert all(r["Tradable"] for r in products["trading_facts"])
    daily = run["account_daily"]
    days = [r["session"] for r in daily]
    decisions = run["decisions"]
    points = run["account_points"]
    sessions = defaultdict(list)
    fills = defaultdict(list)
    for fill in run["fills"]:
        fills[fill["cycle_id"]].append(fill)
    initial = request["initial_cash"]
    by_start = {}
    cash, shares, prev_close = initial, 0, 0.
    pnl = defaultdict(float)
    fill_time = defaultdict(list)
    for group in fills.values():
        for fill in group:
            fill_time[fill["interval_start"]].append(fill)
    for d, point in zip(decisions, points, strict=True):
        t = d["execution_start"]
        bar = bars[t]
        assert d["decision_id"] == point["decision_id"] and point["close"] == bar["Close"]
        sessions[point["session"]].append(t)
        by_start[t] = (d, cash, shares)
        slot = d["explanation"]["calculation"]["inputs"]["slot"]
        pnl["overnight" if slot == 0 else "intraday_bar_gap"] += shares * (bar["Open"] - prev_close)
        for f in fill_time[t]:
            assert f["price"] == bar["Open"] and f["time_precision"] == "MODEL_BAR_OPEN"
            delta = f["quantity"] if f["side"] == "BUY" else -f["quantity"]
            cash -= delta * f["price"] + f["fees"]
            shares += delta
            pnl["fees"] -= f["fees"]
        pnl["first_30m" if slot == 0 else "rest_of_session"] += shares * (bar["Close"] - bar["Open"])
        assert abs(cash - point["cash"]) < .005 and shares == point["quantity"]
        prev_close = bar["Close"]
    actual = daily[-1]["equity"] - initial
    assert abs(sum(pnl.values()) - actual) < .005

    opportunities = []
    for day in days:
        t = sessions[day][1]
        d, _, q = by_start[t]
        x = d["explanation"]["calculation"]["inputs"]
        assert x["slot"] == 1 and (q == 0) == ("prior_return" in x)
        opportunities.append(dict(inputs=x, rejected=q == 0 and d["target"] == 0,
                                  price=purchase(bars[t], d["reference_price"])))

    def unit_return(i, horizon):
        if horizon:
            sell = bars[sessions[days[i + horizon]][0]]["Open"] * (1 - FEE)
        else:
            sell = daily[i]["close"]  # still held at the right boundary, no liquidation fee
        price = opportunities[i]["price"]
        return sell / (price * (1 + FEE)) - 1 if price is not None else 0.

    records = []
    closed = {t["cycle_id"]: t for t in run["trades"]}
    for cycle, group in fills.items():
        first, last = group[0], group[-1]
        t = first["interval_start"]
        day = t[:10]
        i = days.index(day)
        d, equity, q = by_start[t]
        assert q == 0 and t == sessions[day][1] and first["price"] == opportunities[i]["price"]
        cost = first["price"] * first["quantity"] + first["fees"]
        complete = cycle in closed
        horizon = 5 if complete else 0
        assert i + horizon < len(days) and (complete or i == len(days) - 1)
        controls = [j for j, other in enumerate(days) if other[:7] == day[:7]
                    and opportunities[j]["rejected"] and j + horizon < len(days)]
        assert controls
        x = opportunities[i]["inputs"]
        # Match the previous completed session's return within the same calendar month.
        nearest = sorted(controls, key=lambda j: abs(opportunities[j]["inputs"]["prior_return"]
                                                      - x["prior_return"]))[:3]
        at_final = last["price"] * (1 - FEE) if complete else daily[-1]["close"]
        proceeds = sum((1 if f["side"] == "SELL" else -1) * f["quantity"] * f["price"]
                       - f["fees"] for f in group)
        if not complete:
            proceeds += daily[-1]["quantity"] * daily[-1]["close"]
        else:
            assert abs(proceeds - closed[cycle]["net_pnl"]) < .005
        record = dict(day=day, closed=complete, id=cycle, equity=equity, cost=cost,
                      exposure=cost/equity, actual=proceeds, controls=[days[j] for j in controls],
                      nearest=[days[j] for j in nearest], inputs=x, actual_exit=last["interval_start"] if complete else None,
                      initial_shares=first["quantity"], exit_only=first["quantity"] * at_final - cost)
        if complete:
            comparable = [j for j in controls if opportunities[j]["inputs"]["prior_return"] < 0
                          and abs(opportunities[j]["inputs"]["prior_return"] - x["prior_return"]) <= 1]
            record["within_one_point"] = [days[j] for j in comparable]
            if comparable:
                record["gap_caliper5"] = unit_return(i, 5) - float(np.mean(
                    [unit_return(j, 5) for j in comparable]))
        for h in ((1, 3, 5) if complete else (0,)):
            selected = unit_return(i, h)
            ordinary = float(np.mean([unit_return(j, h) for j in controls]))
            nearby = float(np.mean([unit_return(j, h) for j in nearest]))
            record.update({f"selected{h}": selected, f"control{h}": ordinary, f"near{h}": nearby,
                           f"gap{h}": selected - ordinary, f"gap_near{h}": selected - nearby})
        records.append(record)

    # Preserve the sum of entry dollars when replacing adaptive sizing with a constant weight.
    weight = sum(r["cost"] for r in records) / sum(r["equity"] for r in records)
    bridge = defaultdict(float)
    for r in records:
        h = 5 if r["closed"] else 0
        budget = weight * r["equity"]
        selected = r[f"selected{h}"]
        stages = [0., budget * r[f"control{h}"], budget * selected, r["cost"] * selected,
                  r["exit_only"], r["actual"]]
        for name, a, b in zip(("matched_mu", "entry_selection", "initial_size", "exit_time", "within_trade"),
                              stages[:-1], stages[1:], strict=True):
            bridge[name] += b - a
    assert abs(sum(bridge.values()) - actual) < .005
    completed = [r for r in records if r["closed"]]
    comparable = [r for r in completed if "gap_caliper5" in r]
    strict_match = dict(n=len(comparable), difference=float(np.mean([r["gap_caliper5"] for r in comparable])),
                        ci=interval(comparable, "gap_caliper5"))
    hold_accounts = dict(constant_size_fixed_exit=hold_account(records, days, sessions, bars, initial, weight, False),
                         original_size_fixed_exit=hold_account(records, days, sessions, bars, initial, None, False),
                         original_size_original_exit=hold_account(records, days, sessions, bars, initial, None, True))
    events = {}
    for h in (1, 3, 5):
        keys = [f"{s}{h}" for s in ("selected", "control", "near", "gap", "gap_near")]
        events[h] = {k: float(np.mean([r[k] for r in completed])) for k in keys}
        events[h].update(gap_ci=interval(completed, f"gap{h}"), near_ci=interval(completed, f"gap_near{h}"))
    yearly = {}
    for year in sorted({r["day"][:4] for r in completed}):
        group = [r for r in completed if r["day"][:4] == year]
        yearly[year] = dict(n=len(group), gap5=float(np.mean([r["gap5"] for r in group])))
    result = dict(header=HEADER, model=MODEL, first=days[0], last=days[-1], initial=initial,
                  final=daily[-1]["equity"], benchmark_final=benchmark["account_daily"][-1]["equity"],
                  bars=len(points), fills=len(run["fills"]), closed=len(completed), events=events,
                  rejected=sum(o["rejected"] for o in opportunities),
                  unfilled_rejected=sum(o["rejected"] and o["price"] is None for o in opportunities),
                  quarters=len({(d[:4], (int(d[5:7])-1)//3) for d in days}), yearly=yearly, strict_match=strict_match,
                  avg_capital_weighted_entry=weight, pnl_by_clock=dict(pnl), bridge=dict(bridge),
                  hold_accounts=hold_accounts, previous_session_down=sum(r["inputs"]["prior_return"] < 0 for r in records),
                  median_prior_log_return_pct=float(np.median([r["inputs"]["prior_return"] for r in records])),
                  first_half_hour_up=sum(r["inputs"]["bar_return"] > 0 for r in records), records=records)
    (HERE / "result.json").write_text(json.dumps(result, ensure_ascii=False, allow_nan=False,
                                                 indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in result.items() if k != "records"}, indent=2))


if __name__ == "__main__":
    main()
