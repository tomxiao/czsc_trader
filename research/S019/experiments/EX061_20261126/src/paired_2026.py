"""Paired 2026 account replays with identical model settings and two fit cutoffs."""
from dataclasses import replace
from datetime import date

import numpy as np
from audit import load_object
from experiment import (
    EXP, OUT, HISTORY, LAST, ProviderConfig, EquityBuyHold, EvaluationBenchmark,
    archived_market, baseline, d, evaluation, make_candidate, metrics, read, save, setup,
    store_account, train_one, training_market,
)

START = date(2026, 1, 2)
INITIAL = 100000.


def by_month(daily, decisions):
    previous = INITIAL
    monthly = {}
    for month in sorted({r["session"][:7] for r in daily}):
        equity = next(r["equity"] for r in reversed(daily) if r["session"].startswith(month))
        rows = [r for r in decisions if r["execution_start"].startswith(month)]
        monthly[month] = dict(net_return=equity / previous - 1., end_equity=equity)
        if rows:
            monthly[month]["confirmed_weight"] = mean_weight(rows)
        previous = equity
    return monthly


def mean_weight(decisions):
    return float(np.mean([r["explanation"]["calculation"]["inputs"]["confirmed_stock_weight"] for r in decisions]))


def balances(run):
    daily = run["account_daily"]
    return dict(net_return=daily[-1]["equity"] / INITIAL - 1., end_equity=daily[-1]["equity"],
                drawdown=run["metrics"]["daily_max_drawdown"])


def main():
    old = next(x for x in read(OUT / "training.json")["rows"] if x["id"] == "C8201")
    market = training_market()
    fits = [train_one(market, date_end, 13, 9, cid, "paired_2026")
            for date_end, cid in (("2024-12-31", "C8201"), ("2025-12-31", "C8220"))]
    assert fits[0]["content_sha256"] == old["content_sha256"]
    assert all(f["last_label"][:10] == f["cutoff"] < str(START) for f in fits)
    prep, source, _ = archived_market()
    ctx, _ = setup(ProviderConfig(bindings={}, equity_bindings={}), baseline().definition)
    exp = d.ExperimentRef.from_dict(read(EXP / "experiment.json"))
    results = {}
    common_days = common_prices = common_times = None
    with d.ResearchExecutionSession(ctx, experiment=exp) as execution:
        handles = []
        for fit in fits:
            c = make_candidate(fit["id"])
            job = evaluation(exp, c, source, prep, HISTORY, START, LAST, .001, "PAIRED_2026")
            job = replace(job, benchmark=EvaluationBenchmark(EquityBuyHold(c.definition.execution_spec)))
            handles.append(ctx.evaluation.prepare(job, execution=execution))
        outcomes = ctx.evaluation.evaluate_many(tuple(handles), execution=execution)
        for fit, handle, outcome in zip(fits, handles, outcomes, strict=True):
            if outcome.result is None:
                raise RuntimeError(outcome.error)
            result = outcome.result
            cid = fit["id"]
            ref = store_account(ctx, exp, execution, "paired-2026-" + cid, handle, result)
            header = load_object(ref)
            ledger = load_object(header["candidate_ref"])["run"]
            bench = load_object(header["benchmark_ref"])["run"]
            facts, = d.build_assessment_evidence(handle, result, execution=execution)
            stats = metrics(facts, ledger)
            daily, decisions = ledger["account_daily"], ledger["decisions"]
            assert header["request"]["initial_cash"] == INITIAL
            assert decisions[0]["explanation"]["calculation"]["inputs"]["confirmed_stock_weight"] == 0.
            assert (stats["start"], stats["end"], stats["sessions"]) == (str(START), str(LAST), 209)
            states = [(r["session"], r["equity"]) for r in bench["account_daily"]]
            times = [r["execution_start"] for r in decisions]
            if common_days is None:
                common_days, common_prices, common_times = states, header["input_ref"], times
            else:
                assert (common_days, common_prices, common_times) == (states, header["input_ref"], times)
            assert abs(stats["drawdown"] - ledger["metrics"]["daily_max_drawdown"]) < 1e-12
            results[cid] = dict(fit=fit, account=ref, confirmed_weight=mean_weight(decisions),
                net=balances(ledger), monthly=by_month(daily, decisions), metrics=stats,
                empty_decisions=sum(r["explanation"]["calculation"]["inputs"]["confirmed_stock_weight"] == 0. for r in decisions))
    save(OUT / "paired_2026.json", dict(start=str(START), end=str(LAST), initial_cash=INITIAL, fee=.001,
        results=results, benchmark=dict(**balances(bench), monthly=by_month(bench["account_daily"], [])),
        common_input=common_prices, benchmark_ref=header["benchmark_ref"]))


if __name__ == "__main__":
    main()
