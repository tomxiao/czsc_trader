"""Time stability and paired inference for the exact center and annual refits."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
from itertools import groupby
import numpy as np
import strategy_evaluator as se
from czsc_trader.application import RepositoryContext, project_selection_window_facts
from czsc_trader.research_tools.equity_replay import build_equity_assessment
from experiment import ROOT, OUT, read, save, d
from phase4_accounts import FOLDER

BATCH = ROOT / "research/S019"
AGREEMENT = BATCH / "materials/stage1_agreement.md"
ROLL, STEP = 252, 21
OPTIONS = dict(repetitions=10000, mean_block_length=21, seed=20261110)


def read_account(ref, *, facts=False):
    ref = d.EvidenceRef.from_dict(ref)
    path = ref.resolve(ROOT)

    def checked(p, digest):
        raw = p.read_bytes()
        assert sha256(raw).hexdigest() == digest
        return raw

    raw = checked(path, ref.sha256)
    header = json.loads(raw)

    def artifact(item):
        h = item["sha256"]
        return checked(path.with_name(h + ".json"), h)

    if facts:
        (item,) = build_equity_assessment(raw, artifact)
        assert item.result_sha256 == ref.sha256
        return item
    return (
        header,
        json.loads(artifact(header["candidate_ref"]))["run"],
        json.loads(artifact(header["benchmark_ref"]))["run"],
    )


def targets():
    items = read(BATCH / "assets/deliveries/MANDATE/2/delivery.json")["content"]["payload"]["items"]
    (req,) = (i["requirement"]["targets"] for i in items if i["item_id"] == "targets")
    return se.ResearchTargets.from_dict(
        dict(type="ResearchTargets", requirements=req, frequency_window_days=60)
    )


def metric(ret):
    r = se.performance_metrics(ret)
    return dict(nar=r.cagr, mdd=-r.max_drawdown, calmar=r.calmar, total=float(np.prod(1.0 + ret) - 1))


def returns(run):
    eq = np.array([100000.0, *[r["equity"] for r in run["account_daily"]]])
    return eq[1:] / eq[:-1] - 1


def comparison(a, b, label, benchmark):
    return asdict(se.paired_stationary_bootstrap(a, b, champion_id=label, comparator_id=benchmark, **OPTIONS))


def selection(accounts):
    plan = read(BATCH / "experiments/EX039_20261110/others/statistics_selection_projection.json")["request"][
        "plan"
    ]
    plan = replace(
        se.SelectionWindowPlan.from_dict(plan),
        limitations=(
            "Four complete-history forest configurations; each fit used its observation year. Diagnostic only.",
        ),
    )
    src = tuple(
        d.SelectionWindowSource(
            se.AssessmentCandidate("S019-" + r["id"], r["content_sha256"]),
            d.EvidenceRef.from_dict(accounts[r["id"]]["account"]),
        )
        for r in read(OUT / "training.json")["rows"]
        if r["group"] == "full"
    )
    request = d.SelectionWindowFactsRequest(
        src,
        plan,
        60,
        3,
        d.SelectionProjectionBudget(2 * len(src) * len(plan.windows), 2_000_000_000, 250_000_000),
    )
    projection = project_selection_window_facts(RepositoryContext.discover(ROOT), request)
    assert not projection.failures and len({r.context_sha256 for r in projection.sources}) == 1
    t = targets()
    gates = replace(t, requirements=tuple(r for r in t.requirements if r.target_id.startswith("center-")))
    rule = se.SelectionRule(
        "S019-original-center-gates-NAR-v1",
        sha256(AGREEMENT.read_bytes()).hexdigest(),
        gates,
        (se.SelectionMetricOrder(se.ResearchMetric.NET_ANNUAL_RETURN, se.SelectionDirection.MAXIMIZE),),
    )
    result = se.assess_selection_stability(
        se.SelectionStabilityRequest(plan, rule, projection.sources, projection.facts, gates)
    )
    return dict(
        request=request.to_dict(),
        rule=rule.to_dict(),
        result=result.to_dict(),
        full_selection_bias="NOT_ESTIMATED",
    )


def main():
    FOLDER.mkdir(exist_ok=True)
    accounts = read(OUT / "accounts.json")
    center = accounts["C8211"]["account"]
    s018 = read(BATCH / "experiments/EX003_20261110/others/reference_account.json")
    header, model, buy = read_account(center)
    ref_header, reference, _ = read_account(s018)
    sid = read(BATCH / "experiments/EX003_20261110/others/reference_identity.json")
    assert ref_header["request"]["candidate_definition"] == sid["evaluation_definition"]
    assert header["request"]["content_sha256"] == read(OUT / "publication.json")["registration"]
    sessions = np.array([r["session"] for r in model["account_daily"]])
    assert all(list(sessions) == [r["session"] for r in run["account_daily"]] for run in (buy, reference))
    curves = {k: returns(v) for k, v in (("C8211", model), ("MU", buy), ("S018-v1", reference))}

    def window(a, b):
        m = {k: metric(v[a:b]) for k, v in curves.items()}
        return dict(
            first=str(sessions[a]),
            last=str(sessions[b - 1]),
            days=b - a,
            metrics=m,
            diff={k: {s: m["C8211"][s] - m[k][s] for s in ("nar", "calmar")} for k in ("MU", "S018-v1")},
        )

    years = []
    for year in range(2022, 2027):
        idx = np.flatnonzero(np.char.startswith(sessions, str(year)))
        years.append(window(idx[0].item(), idx[-1].item() + 1))
    roll = [window(i, i + ROLL) for i in range(0, len(sessions) - ROLL + 1, STEP)]
    assert len(roll) == 46
    lag = {}
    for k in ("MU", "S018-v1"):
        lag[k] = {}
        for s in ("nar", "calmar"):
            a = [r["diff"][k][s] for r in roll]
            lag[k][s] = dict(
                behind=sum(v < 0 for v in a),
                longest=max((sum(1 for _ in g) for neg, g in groupby(v < 0 for v in a) if neg), default=0),
                q10=float(np.quantile(a, 0.1)),
                worst=min(a),
            )
    winners = sorted((t for t in model["trades"] if t["net_pnl"] > 0), key=lambda r: -r["net_pnl"])
    gross = sum(t["net_pnl"] for t in winners)
    concentration = dict(
        closed=len(model["trades"]),
        profitable=len(winners),
        top_one=winners[0]["net_pnl"] / gross,
        top_five=sum(t["net_pnl"] for t in winners[:5]) / gross,
        max_exit=winners[0]["exit_at"],
    )
    boot = {k: comparison(curves["C8211"], curves[k], "C8211", k) for k in ("MU", "S018-v1")}
    result = dict(
        center=center,
        s018=s018,
        full=window(0, len(sessions)),
        years=years,
        rolling=roll,
        lag=lag,
        concentration=concentration,
        bootstrap=boot,
        bootstrap_options=OPTIONS,
    )
    save(FOLDER / "time_statistics.json", result)
    print("TIME", lag, concentration, flush=True)
    save(FOLDER / "selection.json", selection(accounts))
    print("SELECTION ok", flush=True)


def forward():
    rows = read(FOLDER / "accounts.json")["fixed"]
    refs = {
        2023: rows["2023"]["account"],
        2024: rows["2024"]["account"],
        2025: read(OUT / "accounts.json")["C8201"]["account"],
        2026: read(OUT / "paired_2026.json")["results"]["C8220"]["account"],
    }
    segments = []
    joined = [[], []]
    for year, ref in refs.items():
        header, model, buy = read_account(ref)
        assert header["request"]["fee_rate"] == 0.001
        ds = [r["session"] for r in model["account_daily"]]
        assert ds == [r["session"] for r in buy["account_daily"]] and ds[0].startswith(str(year))
        n = sum(x.startswith(str(year)) for x in ds)
        a, b = returns(model)[:n], returns(buy)[:n]
        joined[0].extend(a)
        joined[1].extend(b)
        exits = {k: 0 for k in ds[:n]}
        for t in model["trades"]:
            if t["exit_at"][:10] in exits:
                exits[t["exit_at"][:10]] += 1
        counts = np.convolve(list(exits.values()), np.ones(60, dtype=int), "valid")
        m = metric(a)
        bm = metric(b)
        fm = float(np.median(counts))
        coverage = float(np.mean(counts >= 3))
        checks = (
            m["nar"] >= 0.55,
            m["calmar"] >= 5,
            m["mdd"] <= 0.25,
            m["mdd"] <= 0.8 * bm["mdd"],
            fm >= 6,
            coverage >= 0.9,
        )
        segments.append(
            dict(
                year=year,
                first=ds[0],
                end=ds[n - 1],
                days=n,
                id=header["request"]["candidate_id"],
                account=ref,
                model=m,
                buyhold=bm,
                frequency=fm,
                coverage=coverage,
                gates=checks,
            )
        )
    a, b = map(np.asarray, joined)
    assert len(a) == len(b) == 961
    result = dict(
        years=segments,
        days=len(a),
        model=metric(a),
        buyhold=metric(b),
        bootstrap=comparison(a, b, "ANNUAL-FIT-RESET", "MU-RESET"),
    )
    save(FOLDER / "forward.json", result)
    print("FORWARD", result["model"], result["buyhold"], flush=True)


def absolute():
    """Supplement paired contrasts with uncertainty relative to S019's fixed thresholds."""
    _, center, _ = read_account(read(OUT / "accounts.json")["C8211"]["account"])
    periods = read(FOLDER / "forward.json")["years"]
    observed = []
    for year in periods:
        _, run, _ = read_account(year["account"])
        observed.extend(returns(run)[: year["days"]])
    results = {
        label: asdict(se.stationary_bootstrap_performance(series, candidate_id=label, **OPTIONS))
        for label, series in (("C8211", returns(center)), ("ANNUAL-FIT-RESET", np.asarray(observed)))
    }
    save(FOLDER / "absolute.json", results)
    print(
        "ABSOLUTE",
        [(label, r["calmar"]["lower_95"], r["calmar"]["upper_95"]) for label, r in results.items()],
    )


if __name__ == "__main__":
    import sys

    if "--forward" in sys.argv:
        forward()
    elif "--absolute" in sys.argv:
        absolute()
    else:
        main()
