"""Compare the two locked policies on fully closed November 2026 Futu sessions."""

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import sys

import pandas as pd

from czsc_trader import research_tools as d
from dataflows import EquityDataRequest, EquityProduct, MarketId, PreparePolicy, PriceAdjustment
from dataflows import ProviderBinding, ProviderConfig, ProviderKey, SourceRef, futu_equity_bindings
from dataflows.equity_data import equity_metadata, session_record, sessions_from_metadata

WORK = Path(__file__).resolve().parents[1]
ROOT = WORK.parents[3]
sys.path.insert(0, str(WORK / "src"))
from run import (  # noqa: E402
    FEES, NY, SCRATCH, baseline, evaluate_batch, evaluation, learned_candidate, measure,
    prepared_dict, read, save, setup, source_candidate, stage_source, store_account,
)
sys.path.insert(0, str(WORK.parent / "EX001_20261110/src"))
from prepare_data import open_quotes  # noqa: E402


HISTORY, START, END = date(2026, 4, 27), date(2026, 11, 2), date(2026, 11, 24)
SOURCE = SourceRef("futu", "s019-ex060-nov2026-through-24-v1")
WINDOW = "NOVEMBER_DIAGNOSTIC"


def binding(quote):
    bindings = futu_equity_bindings(source=SOURCE, quote_context=quote)
    session_fetch = bindings[ProviderKey(EquityProduct.SESSIONS, MarketId.US, SOURCE)].fetch
    def facts(request):
        p = request.parameters
        q = p.query
        cal = EquityDataRequest(p.instrument, p.source, replace(q, product=EquityProduct.SESSIONS,
            adjustment=PriceAdjustment.NONE, end=q.end + timedelta(days=8)))
        _, meta = session_fetch(cal)
        calendar = sessions_from_metadata(meta)
        sessions = tuple(s for s in calendar if s.session_date <= q.end)
        following = next(s for s in calendar if s.session_date > q.end)
        stamps = [bar.start for s in sessions for bar in s.bars(q.frequency)]
        values = pd.DataFrame({"Date": stamps, "AvailableDate": stamps, "Tradable": True,
            "PriceLimitLower": None, "PriceLimitUpper": None})
        metadata = equity_metadata(request, sessions, availability_basis="SESSION_ELIGIBILITY_RESEARCH_ASSUMPTION")
        metadata.update(rule_basis="RESEARCH_ASSUMPTIONS", historical_halt_coverage_verified=False,
            assumption="EX003 US research session eligibility and unbounded-price rules",
            following_session=session_record(following))
        return values, metadata

    bindings[ProviderKey(EquityProduct.TRADING_FACTS, MarketId.US, SOURCE)] = ProviderBinding(
        SOURCE.provider, SOURCE.revision, facts)
    return ProviderConfig(bindings={}, equity_bindings=bindings)


def audit_inputs(ctx, spec, request, reference):
    items = {}
    calendar = None
    for q in request.preparation_requests(spec):
        result = ctx.data.fetch(q, prepared=reference)
        if not result.ready:
            raise ValueError(result.error)
        p = q.parameters
        label = f"{p.instrument.symbol}:{p.query.frequency.value}:{p.query.product.value}"
        items[label] = {"content_sha256": result.identity.content_sha256, "rows": len(result.dataframe),
                        "source_revision": result.identity.metadata.get("source_revision")}
        if p.query.product is EquityProduct.SESSIONS and p.instrument == request.candidate.instrument:
            calendar = sessions_from_metadata(result.identity.metadata)
    assert calendar is not None
    samples = tuple(day.session_date for day in calendar if START <= day.session_date <= END)
    assert len(samples) == 17 and samples[0] == START and samples[-1] == END
    assert sum(day.session_date < START for day in calendar) >= 125
    return samples, items


def main():
    out = SCRATCH / "november2026"
    out.mkdir(exist_ok=True)
    base = baseline()
    frozen = read(WORK / "others/freeze.json")
    fitted = read(WORK / "others/fitted.json")
    fields = ("mean", "scale", "weight", "intercept")
    source = stage_source(out / "model", {key: fitted["model"][key] for key in fields})
    model = learned_candidate(base, source, "C9701", -1)
    assert model.content_identity.content_sha256 == frozen["content_sha256"]
    assert datetime.now(NY).date() > END
    rule, model = (source_candidate(strategy, SOURCE) for strategy in (base, model))
    quote = open_quotes()
    try:
        ctx, exp = setup(binding(quote), base.definition)
        spec = base.definition.execution_spec
        primary = evaluation(exp, rule, SOURCE, None, HISTORY, START, END, FEES[0], WINDOW)
        prepared = ctx.data.prepare(primary.preparation_requests(spec), policy=PreparePolicy.REUSE)
        if not prepared.ready:
            errors = [(item.request.symbol, item.request.frequency, item.error)
                      for item in prepared.items if not item.ready]
            raise RuntimeError(errors)
        dates, catalog = audit_inputs(ctx, spec, primary, prepared.reference)
    finally:
        quote.close()
    accounts = {}
    jobs = [(f"{label}-{cost}", evaluation(exp, strategy, SOURCE, prepared.reference,
        HISTORY, START, END, fee, WINDOW))
        for fee, cost in zip(FEES, ("standard", "stress"), strict=True)
        for strategy, label in ((rule, "rule"), (model, "model"))]
    with d.ResearchExecutionSession(ctx, experiment=exp) as execution:
        for (name, _), (handle, result, run) in zip(jobs,
                evaluate_batch(ctx, execution, tuple(job for _, job in jobs)), strict=True):
            reference = store_account(ctx, exp, execution, f"november-2026-{name}", handle, result)
            positions = [{"day": row["session"], "quantity": row["quantity"], "equity": row["equity"]}
                         for row in run["account_daily"]]
            actions = [{"time": row["decision_at"], "target": row["target"],
                        "reason": row["explanation"].get("judgment")} for row in run["decisions"] if row["target"] > 0]
            accounts[name] = measure(run, dates) | {"input_ref": result.payload["input_ref"],
                "evidence": reference, "positions": positions, "positive_decisions": actions,
                "fills_detail": [{key: row[key] for key in ("executed_at","side","quantity","price","fees")}
                                 for row in run["fills"]]}
        assert len({row["input_ref"]["sha256"] for row in accounts.values()}) == 1
    save(out / "result.json", {"kind": WINDOW, "initial_cash": 100000, "source": asdict(SOURCE),
        "first": START.isoformat(), "last": END.isoformat(), "sessions": [day.isoformat() for day in dates],
        "history_start": HISTORY.isoformat(), "frozen_model": frozen["content_sha256"],
        "baseline": frozen["baseline"], "prepared": prepared_dict(prepared.reference),
        "dataset_catalog": catalog, "source_script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "created_at": datetime.now(timezone.utc).isoformat(), "accounts": accounts})
    for name, row in accounts.items():
        print(name, row["total_return"], row["maximum_drawdown"], row["days_invested"], row["fills"], flush=True)


if __name__ == "__main__":
    main()
