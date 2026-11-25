"""Run the registered S019-v1 versus ridge entry experiment."""
import argparse
from dataclasses import asdict, replace
from datetime import date, datetime, time
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import perf_counter
from zoneinfo import ZoneInfo

import numpy as np
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from czsc_trader import research_tools as d
from czsc_trader.application import RepositoryContext, publish_evidence
from dataflows import BarFrequency, EquityProduct, TimeInterval
from strategy_runtime import EquityStrategyCandidate, StepDataWindow, equity_source_hash
from strategy_runtime.deployment import validate_release_package
from strategy_runtime.equity_definition import EquityStrategyDefinition

from entry_rule import FEATURE_NAMES, score


WORK = Path(__file__).resolve().parents[1]
ROOT = WORK.parents[3]
SCRATCH = ROOT / ".tmp/s019-entry-model-comparison"
sys.path.insert(0, str(WORK.parent / "EX003_20261110/src"))
from data_window import FIRST, HISTORY_START, INSTRUMENTS, LAST, SOURCE, load, replay_context  # noqa: E402

NY = ZoneInfo("America/New_York")
MODEL_START = date(2024, 1, 1)
COHORTS = 7
FEE = 0.001
CASH = 100_000.0


def stamp(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), tzinfo=NY)


def parse(value):
    return datetime.fromisoformat(value).astimezone(NY)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def save(path, value):
    pending = SCRATCH / f"{path.name}.pending"
    pending.write_text(encode(value) + "\n", encoding="utf-8")
    pending.replace(path)


def variant_source(source_root):
    """Derive an isolated source closure, leaving the release byte-for-byte intact."""
    dest = SCRATCH / "variant"
    dest.mkdir(exist_ok=True)
    source = (source_root / "strategy.py").read_text(encoding="utf-8")
    patches = (
        ("from zoneinfo import ZoneInfo\nfrom bisect",
         "from .entry_rule import decision as choose_entry, explain as explain_entry, features as entry_features\n"
         "from zoneinfo import ZoneInfo\nfrom bisect"),
        (
            '        enter = enter and allocation > 0\n        entry_atr = _daily_atr((mu_daily,))',
            '        entry_atr = _daily_atr((mu_daily,))\n'
            '        inputs = entry_features(mu_daily, mu_return, price, anchor, sector_return,\n'
            '            relative63, participation, prior_participation, entry_atr)\n'
            '        enter, score = choose_entry(p["entry_policy"], ctx.session.session_date.isoformat(), inputs)\n'
            '        enter = enter and allocation > 0\n'
            '        facts.update(entry_inputs=inputs, entry_score=score)',
        ),
        ('    explanation = describe(target, reason, facts, active is not None, p)',
         '    explanation = (explain_entry(target, facts) if "entry_inputs" in facts\n'
         '                   else describe(target, reason, facts, active is not None, p))'),
    )
    for old, new in patches:
        if source.count(old) != 1:
            raise ValueError("Frozen source has drifted from the entry intervention")
        source = source.replace(old, new, 1)
    (dest / "strategy.py").write_text(source, encoding="utf-8", newline="\n")
    (dest / "execution_text.py").write_bytes((source_root / "execution_text.py").read_bytes())
    (dest / "entry_rule.py").write_bytes((WORK / "src/entry_rule.py").read_bytes())
    return dest


def variant(base, root, candidate_id, policy):
    files = tuple(sorted((*base.definition.source_files, "entry_rule.py")))
    schema = json.loads(base.definition.parameter_schema_json)
    parameters = json.loads(base.definition.parameters_json)
    schema["entry_policy"] = {"type": "string"}
    parameters["entry_policy"] = encode(policy)
    definition = replace(base.definition, source_files=files, source_sha256=equity_source_hash(root, files),
                         parameter_schema_json=encode(schema), parameters_json=encode(parameters))
    return EquityStrategyCandidate("S019", candidate_id, definition, root)


def request(experiment, candidate, first, fee):
    grants = tuple(StepDataWindow(item.name, HISTORY_START, LAST)
                   for item in candidate.definition.step_data_inputs)
    return d.EquityEvaluationRequest(experiment, candidate, TimeInterval(stamp(first, 9, 30), stamp(LAST, 16)),
        HISTORY_START, d.EquitySources(SOURCE, SOURCE, SOURCE), CASH, fee, benchmark=None,
        window_id="ENTRY_COMPARISON", scenario_id="STANDARD" if fee == FEE else "STRESS",
        measurement_tier="FORMAL" if fee == FEE else "STRESS",
        drawdown_basis="SESSION_CLOSE", concentration_basis="MAX_SINGLE", step_data_windows=grants)


def account(result):
    doc, = (artifact for artifact in result.artifacts if artifact.kind == "equity_account")
    return json.loads(doc.content)["run"]


def evaluate(context, execution, jobs):
    prepared = tuple(context.evaluation.prepare(job, execution=execution) for job in jobs)
    outcomes = context.evaluation.evaluate_many(prepared, execution=execution)
    output = []
    for job, handle, outcome in zip(jobs, prepared, outcomes, strict=True):
        if outcome.result is None:
            raise RuntimeError(f"{job.candidate.candidate_id}: {outcome.error}")
        output.append((handle, outcome.result))
    return output


def extract_labels(run, dates, result_hash, cohort):
    expected = set(dates)
    trades = {trade["cycle_id"]: trade for trade in run["trades"]}
    orders = {order["order_id"]: order for order in run["orders"]}
    first_buys = {}
    for fill in run["fills"]:
        if fill["side"] == "BUY":
            first_buys.setdefault(fill["cycle_id"], fill)
    buys = {orders[fill["order_id"]]["decision_id"]: fill for fill in first_buys.values()}
    rows = {}
    for decision_row in run["decisions"]:
        opened = parse(decision_row["decision_at"])
        day = opened.date().isoformat()
        if day not in expected or opened.time() != time(10):
            continue
        if day in rows or decision_row["target"] <= 0:
            raise ValueError(f"Cohort did not make exactly one positive offer for {day}")
        explanation = decision_row["explanation"]
        calculation = explanation.get("calculation")
        if calculation is None or set(calculation["inputs"]) != set(FEATURE_NAMES):
            raise ValueError(f"Cohort did not enter from flat state on {day}")
        values = calculation["inputs"]
        observed = parse(decision_row["observed_through"])
        if observed != opened or parse(decision_row["execution_start"]) != opened:
            raise ValueError(f"Unexpected entry information clock for {day}")
        decision_id = decision_row["decision_id"]
        first_buy = buys.get(decision_id)
        trade = None if first_buy is None else trades.get(first_buy["cycle_id"])
        if first_buy is None:
            status, known, target = "UNFILLED", decision_row["execution_end"], 0.0
        elif trade is None:
            status, known, target = "OPEN_AT_END", None, None
        else:
            status, known, target = "CLOSED", trade["exit_at"], trade["net_return"]
            if not opened <= parse(first_buy["executed_at"]) < parse(known):
                raise ValueError(f"Label exit does not follow its entry for {day}")
        if known is not None and parse(known) <= observed:
            raise ValueError(f"Label is available at or before its feature time for {day}")
        rows[day] = {"day": day, "decision_at": decision_row["decision_at"], "known_at": known,
                     "features": [float(values[name]) for name in FEATURE_NAMES], "net_return": target,
                     "status": status, "decision_id": decision_id, "cohort": cohort,
                     "buy": first_buy, "trade": trade, "replay_result_sha256": result_hash}
    if rows.keys() != expected:
        raise ValueError(f"Missing label offers: {sorted(expected - rows.keys())}")
    return list(rows.values())


def fit_models(labels, dates, evaluation_start, pilot):
    effective = {}
    for day in dates:
        if day >= evaluation_start:
            key = (day.year, (day.month - 1) // 3) if not pilot else (day.year, 0)
            effective.setdefault(key, day)
    models = []
    for first in effective.values():
        cutoff = stamp(first, 9, 30)
        train = [row for row in labels if row["known_at"] is not None and parse(row["known_at"]) < cutoff]
        if len(train) < (3 if pilot else 400) or any(parse(row["decision_at"]) >= cutoff for row in train):
            raise ValueError(f"Insufficient chronological training labels for {first}")
        x = np.array([row["features"] for row in train], dtype=float)
        y = np.array([row["net_return"] for row in train], dtype=float)
        pipeline = make_pipeline(StandardScaler(), Ridge(alpha=10.0, solver="svd"))
        pipeline.fit(x, y)
        scaler, ridge = pipeline.steps[0][1], pipeline.steps[1][1]
        model = {"effective": first.isoformat(), "cutoff": cutoff.isoformat(), "train_count": len(train),
                 "last_label_time": max(train, key=lambda row: parse(row["known_at"]))["known_at"],
                 "training_sha256": sha256(encode(train).encode()).hexdigest(),
                 "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist(),
                 "coefficient": ridge.coef_.tolist(), "intercept": float(ridge.intercept_)}
        np.testing.assert_allclose(pipeline.predict(x), [score(model, row) for row in x], rtol=0, atol=1e-12)
        models.append(model)
    if not models:
        raise ValueError("No chronological evaluation models were created")
    return models


def measure(run, dates):
    daily = run["account_daily"]
    if [row["session"] for row in daily] != [day.isoformat() for day in dates]:
        raise ValueError("Account daily coverage differs from the evaluation calendar")
    closes = np.array([row["equity"] for row in daily], dtype=float)
    if not np.isfinite(closes).all() or (closes <= 0).any():
        raise ValueError("Nonpositive or missing account equity")
    equity = np.r_[CASH, closes]
    nav = closes[-1] / CASH
    # Read the same account metrics used by the research engine.
    metrics = run["metrics"]
    annual, mdd = metrics["annualized_return"], metrics["daily_max_drawdown"]
    exit_days = {row["session"]: index for index, row in enumerate(daily)}
    exit_count = np.zeros(len(daily), dtype=int)
    for trade in run["trades"]:
        exit_count[exit_days[parse(trade["exit_at"]).date().isoformat()]] += 1
    frequency = np.convolve(exit_count, np.ones(60, dtype=int), mode="valid") if len(daily) >= 60 else []
    annual_slices = {}
    for index, day in enumerate(dates):
        first, _ = annual_slices.setdefault(day.year, (index, index))
        annual_slices[day.year] = (first, index)
    returns = {year: float(equity[end + 1] / equity[start] - 1)
               for year, (start, end) in annual_slices.items()}
    return {"sessions": len(daily), "annual_return": annual, "total_return": float(nav - 1),
            "maximum_drawdown": mdd, "calmar": annual / abs(mdd) if mdd else None,
            "closed_trades": len(run["trades"]), "fills": len(run["fills"]),
            "fees": sum(fill["fees"] for fill in run["fills"]),
            "annual_returns": returns, "ending_equity": float(closes[-1]),
            "exposure_days": sum(row["quantity"] > 0 for row in daily),
            "median_closed_60d": float(np.median(frequency)) if len(frequency) else None,
            "share_windows_at_least_3": float(np.mean(frequency >= 3)) if len(frequency) else None}


def compare(context, execution, experiment, base, learned, first, dates, pilot):
    fees = (FEE,) if pilot else (FEE, 2 * FEE)
    jobs = [(name, fee, request(experiment, candidate, first, fee))
            for fee in fees for name, candidate in (("frozen", base), ("ridge", learned))]
    print("ACCOUNT COMPARISON", len(jobs), flush=True)
    output = {}
    for (name, fee, _), (handle, result) in zip(jobs, evaluate(context, execution, tuple(x[2] for x in jobs)), strict=True):
        run = account(result)
        verification = sum(row["explanation"].get("calculation", {}).get("inputs", {}).get("predicted_net_return")
                           is not None for row in run["decisions"])
        if name == "ridge" and verification == 0:
            raise ValueError("The ridge rule did not run in the account")
        key = f"{name}_{'standard' if fee == FEE else 'stress'}"
        output[key] = {**measure(run, dates), "evaluated_model_opportunities": verification,
                       "input_ref": result.payload["input_ref"], "request_sha256": result.request_hash}
        if not pilot:
            ref = publish_evidence(context, d.EvaluationEvidenceWrite(experiment, key, handle, result), execution=execution)
            output[key]["evidence"] = ref.to_dict()
    for fee_name in ("standard",) if pilot else ("standard", "stress"):
        rule, model = (output[f"{name}_{fee_name}"] for name in ("frozen", "ridge"))
        if rule["input_ref"] != model["input_ref"]:
            raise ValueError("Paired accounts received different historical inputs")
    return output


def run_experiment(pilot):
    started = perf_counter()
    experiment = d.ExperimentRef.from_dict(json.loads((WORK / "experiment.json").read_bytes()))
    repo = RepositoryContext.discover(ROOT, explicit_root=ROOT)
    release = validate_release_package(repo.strategy_root, "S019-v1")
    definition = EquityStrategyDefinition.from_dict(dict(release.release.payload["equity_definition"]))
    base = EquityStrategyCandidate("S019", release.runtime_candidate_id, definition, release.source_root)
    source = variant_source(base.source_root)
    first = date(2026, 10, 12) if pilot else FIRST
    training_end = date(2026, 10, 23) if pilot else MODEL_START
    frames, _ = load()
    bars = frames[INSTRUMENTS[0], BarFrequency.DAILY, EquityProduct.BARS]
    dates = [day for day in bars.Date.dt.tz_convert(NY).dt.date if first <= day <= LAST]
    assert dates == sorted(set(dates)) and (pilot or len(dates) == 1212)
    context = replay_context(repo, base.definition.execution_spec)
    tag = "pilot" if pilot else "full"
    label_path = SCRATCH / f"{tag}-labels.json"
    label_metadata = {
        "release": release.release.release_hash,
        "code": {name: sha256(path.read_bytes()).hexdigest() for name, path in (
            ("runner", Path(__file__)), ("strategy", source / "strategy.py"), ("entry_rule", source / "entry_rule.py"))},
        "dates": [day.isoformat() for day in dates], "plan": sha256((WORK / "protocols/plan.md").read_bytes()).hexdigest()}
    with d.ResearchExecutionSession(context, experiment=experiment) as execution:
        if label_path.is_file():
            cached = json.loads(label_path.read_bytes())
            if cached["metadata"] != label_metadata:
                raise ValueError("Previously retained labels bind a different protocol or implementation")
            labels = cached["labels"]
        else:
            groups = tuple([day.isoformat() for day in dates[index::COHORTS]] for index in range(COHORTS))
            cohorts = tuple(variant(base, source, f"C{4480 + index}", {"kind": "cohort", "dates": group})
                            for index, group in enumerate(groups))
            print("LABEL REPLAY", tag, len(dates), len(cohorts), flush=True)
            label_results = evaluate(context, execution, tuple(request(experiment, item, first, FEE) for item in cohorts))
            labels = []
            for index, (group, (_, result)) in enumerate(zip(groups, label_results, strict=True)):
                labels.extend(extract_labels(account(result), group, result.result_hash, index))
            del label_results
            labels.sort(key=lambda row: row["day"])
            assert [row["day"] for row in labels] == label_metadata["dates"]
            save(label_path, {"metadata": label_metadata, "labels": labels})
        models = fit_models(labels, dates, training_end, pilot)
        print("TRAINED", len(models), "training counts", [model["train_count"] for model in models], flush=True)
        learned = variant(base, source, "C4487", {"kind": "ridge", "models": models})
        evaluation_dates = [day for day in dates if day >= training_end]
        results = compare(context, execution, experiment, base, learned, evaluation_dates[0], evaluation_dates, pilot)
        summary = {"mode": tag, "data": label_metadata, "features": list(FEATURE_NAMES),
            "label_counts": {state: sum(row["status"] == state for row in labels)
                             for state in ("CLOSED", "UNFILLED", "OPEN_AT_END")},
            "models": models, "accounts": results, "account_timings": asdict(execution.equity_statistics),
            "elapsed_seconds": perf_counter() - started}
        if not pilot:
            summary["label_evidence"] = publish_evidence(context, d.MaterialEvidenceWrite(
                experiment, "entry-opportunity-labels", label_path.read_bytes(), "application/json", "json"),
                execution=execution).to_dict()
        save(SCRATCH / f"{tag}-result.json" if pilot else WORK / "others/result.json", summary)
        print("RESULT", encode({key: {k: v for k, v in item.items() if k in (
            "annual_return", "maximum_drawdown", "calmar", "closed_trades", "total_return")}
            for key, item in results.items()}), flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--pilot", action="store_true")
    run_experiment(cli.parse_args().pilot)
