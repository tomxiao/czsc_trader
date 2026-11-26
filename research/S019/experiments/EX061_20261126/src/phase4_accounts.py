"""Replay the predeclared 80-point grouped forest neighborhood, fee stress and two forecast years."""

from dataclasses import replace
from datetime import date
from hashlib import sha256
from itertools import product
import json
from shutil import copyfile
from time import perf_counter

from experiment import (
    EXP,
    OUT,
    SCRATCH,
    FIRST,
    LAST,
    HISTORY,
    ProviderConfig,
    d,
    setup,
    archived_market,
    evaluation,
    EquityBuyHold,
    EvaluationBenchmark,
    make_candidate,
    read,
    save,
    train_one,
    training_market,
    store_account,
    metrics,
)
from run import encode
from audit import load_object
from czsc_trader.application import publish_evidence, publish_evidence_many
from strategy_runtime import equity_source_hash
from strategy_evaluator import (
    AssessmentCandidate,
    BoundedLocalStep,
    DeclaredParameterPointSet,
    NamedParameterValue,
    ParameterAxis,
    ParameterNeighborhoodProtocol,
    ParameterNeighborhoodRequest,
    ParameterNeighborhoodSpace,
    RealDomain,
    RelativeChangeLimit,
)

FOLDER = OUT / "phase4"
NAMES = ("return_threshold", "activity_threshold", "clock_threshold", "leaf_utility")
GROUP = (0, 1, 1, 0, 0, 0, 0, 0, 0, 1, 2)
ADAPTER = """
from functools import lru_cache


@lru_cache(maxsize=1)
def scaled_trees(scales):
    groups = (0, 1, 1, 0, 0, 0, 0, 0, 0, 1, 2)
    return [[(-1, [v * scales[3] for v in n[1]]) if n[0] == -1 else
             (n[0], n[1], n[2], n[3] * scales[groups[n[2]]]) for n in tree] for tree in TREES]
"""


def centers():
    path = SCRATCH / "C8211"
    path.mkdir(exist_ok=True, parents=True)
    copyfile(OUT / "C8211_weights.py", path / "weights.py")
    copyfile(EXP / "src/policy.py", path / "policy.py")
    old = make_candidate("C8211")
    assert old.content_identity.content_sha256 == read(OUT / "publication.json")["registration"]
    dest = SCRATCH / "C8250"
    dest.mkdir(exist_ok=True)
    copyfile(path / "weights.py", dest / "weights.py")
    text = (path / "policy.py").read_text("utf-8")
    original = "utilities(values, TREES)"
    assert text.count(original) == 1
    scale = "tuple(ctx.parameters[name] for name in " + repr(NAMES) + ")"
    (dest / "policy.py").write_text(
        text.replace(original, "utilities(values, scaled_trees(" + scale + "))") + ADAPTER,
        encoding="utf-8",
        newline="\n",
    )
    schema = {name: dict(type="number", minimum=0.95, maximum=1.05) for name in NAMES}
    new = replace(
        old,
        candidate_id="C8250",
        source_root=dest,
        definition=replace(
            old.definition,
            source_sha256=equity_source_hash(dest, old.definition.source_files),
            parameters_json=encode(dict.fromkeys(NAMES, 1.0)),
            parameter_schema_json=encode(schema),
        ),
    )
    return old, new


def build_plan(ctx, exp, execution, center):
    def material(name, payload):
        return publish_evidence(
            ctx,
            d.MaterialEvidenceWrite(exp, name, encode(payload).encode(), "application/json", "json"),
            execution=execution,
        )

    axes = tuple(
        ParameterAxis(
            n, 1.0, RealDomain(0.95, 1.05), BoundedLocalStep(RelativeChangeLimit(0.05)), (n,), "ratio"
        )
        for n in NAMES
    )
    mapping = material(
        "c8211-axis-mapping",
        dict(
            names=NAMES,
            feature_groups=GROUP,
            leaf_group=3,
            approval="用户批准 80 点分组检验",
            candidate="C8211",
            adapter=center.candidate.content_identity.content_sha256,
        ),
    )
    feasibility = material("c8211-axis-domain", dict(scales=[0.95, 1.0, 1.05], exclude_all_centers=True))
    parent = AssessmentCandidate("S019-C8250", center.candidate.content_identity.content_sha256)
    req = ParameterNeighborhoodRequest(
        parent,
        ParameterNeighborhoodProtocol(),
        ParameterNeighborhoodSpace(axes, mapping.sha256, feasibility.sha256),
    )
    points = tuple(
        tuple(NamedParameterValue(n, v) for n, v in zip(NAMES, vec, strict=True))
        for vec in product(*[a.legal_choices for a in axes])
        if vec != (1.0,) * 4
    )
    assert len(points) == 80
    design = DeclaredParameterPointSet.from_points(
        req,
        points,
        sha256(encode([[p.to_dict() for p in row] for row in points]).encode()).hexdigest(),
        feasibility=lambda values: True,
    )
    children = []
    for i, p in enumerate(design.points, 8600):
        child = replace(
            center.candidate,
            candidate_id=f"C{i}",
            definition=replace(
                center.candidate.definition, parameters_json=encode({v.name: v.value for v in p.values})
            ),
        )
        children.append(ctx.evaluation.prepare(replace(center.request, candidate=child), execution=execution))
    plan = d.ParameterEvaluationPlan.create(
        design,
        center,
        tuple(children),
        mapping_evidence=mapping,
        feasibility_evidence=feasibility,
        dataflows=ctx.data,
        execution=execution,
    )
    ref = material("c8211-grouped-plan", plan.to_dict())
    return ref, [
        plan.bind_point(ref, idx, h, execution=execution)
        for idx, h in zip(design.point_indices, children, strict=True)
    ]


def equivalence(old, new):
    fields = dict(
        decisions=(
            "observed_through",
            "execution_start",
            "target",
            "target_quantity",
            "quantity",
            "side",
            "limit_price",
            "explanation",
        ),
        fills=("executed_at", "side", "price", "quantity", "fees"),
        account_points=("time", "cash", "receivable", "equity", "quantity"),
        account_daily=("session", "cash", "equity", "quantity"),
        trades=("entry_at", "exit_at", "net_pnl", "cost", "income"),
    )
    for name, keys in fields.items():
        for a, b in zip(old[name], new[name], strict=True):
            assert all(a[key] == b[key] for key in keys), name
    assert old["metrics"] == new["metrics"] and len(new["decisions"]) == 15702
    return {k: len(new[k]) for k in fields}


def main():
    started = perf_counter()
    FOLDER.mkdir(exist_ok=True)
    file = FOLDER / "accounts.json"
    state = read(file) if file.exists() else {"neighbors": {}}
    old, adapter = centers()
    ctx, _ = setup(ProviderConfig(bindings={}, equity_bindings={}), old.definition)
    ctx.evaluation.resources = None
    exp = d.ExperimentRef.from_dict(read(EXP / "experiment.json"))
    prep, src, _ = archived_market()

    def job(candidate, start, end, fee, window):
        return replace(
            evaluation(exp, candidate, src, prep, HISTORY, start, end, fee, window),
            benchmark=EvaluationBenchmark(EquityBuyHold(candidate.definition.execution_spec)),
        )

    with d.ResearchExecutionSession(ctx, experiment=exp) as execution:
        center = ctx.evaluation.prepare(job(adapter, FIRST, LAST, 0.001, "FULL"), execution=execution)
        if "fixed" not in state:
            market = training_market()
            fixed = [
                ("adapter", center),
                (
                    "adapter_stress",
                    ctx.evaluation.prepare(job(adapter, FIRST, LAST, 0.002, "FULL"), execution=execution),
                ),
                ("stress", ctx.evaluation.prepare(job(old, FIRST, LAST, 0.002, "FULL"), execution=execution)),
            ]
            fits = []
            for year, cid, start in [(2023, "C8231", date(2023, 1, 3)), (2024, "C8232", date(2024, 1, 2))]:
                fit = train_one(market, f"{year - 1}-12-31", 13, 9, cid, "forward-year")
                assert fit["last_label"][:10] < str(start)
                fits.append(fit)
                fixed.append(
                    (
                        str(year),
                        ctx.evaluation.prepare(
                            job(make_candidate(cid), start, LAST, 0.001, "YEAR" + str(year)),
                            execution=execution,
                        ),
                    )
                )
            std = read(OUT / "accounts.json")["C8211"]
            std_header = load_object(std["account"])
            rows = {}
            for (name, h), o in zip(
                fixed,
                ctx.evaluation.evaluate_many(tuple(h for _, h in fixed), execution=execution),
                strict=True,
            ):
                if o.result is None:
                    raise RuntimeError(o.error)
                r = o.result
                ref = store_account(ctx, exp, execution, "phase4-" + name, h, r)
                run = json.loads(
                    next(a.content for a in r.artifacts if a.sha256 == r.payload["candidate_ref"]["sha256"])
                )["run"]
                (facts,) = d.build_assessment_evidence(h, r, execution=execution)
                rows[name] = dict(account=ref, metrics=metrics(facts, run))
                if name == "adapter":
                    state["equivalence"] = equivalence(load_object(std_header["candidate_ref"])["run"], run)
                if name in ("adapter", "adapter_stress", "stress"):
                    assert r.payload["input_ref"] == std_header["input_ref"]
                if name == "stress":
                    state["stress_equivalence"] = equivalence(
                        load_object(load_object(rows["adapter_stress"]["account"])["candidate_ref"])["run"],
                        run,
                    )
            state.update(fixed=rows, fits=fits)
            save(file, state)
            print("FIXED", rows["stress"]["metrics"], flush=True)
        plan, jobs = build_plan(ctx, exp, execution, center)
        assert state.get("plan", plan.to_dict()) == plan.to_dict()
        state["plan"] = plan.to_dict()
        pending = [h for h in jobs if h.candidate.candidate_id not in state["neighbors"]]
        for offset in range(0, len(pending), 8):
            batch = pending[offset : offset + 8]
            updates = []
            for h, o in zip(
                batch, ctx.evaluation.evaluate_many(tuple(batch), execution=execution), strict=True
            ):
                if o.result is None:
                    raise RuntimeError(o.error)
                r = o.result
                (facts,) = d.build_assessment_evidence(
                    h, r, execution=execution, projection=d.AssessmentProjection.PARAMETER_PERFORMANCE
                )
                p = facts.performance
                updates.append(
                    (
                        h.candidate.candidate_id,
                        dict(
                            nar=p.annual_return,
                            mdd=p.drawdown,
                            calmar=p.annual_return / p.drawdown,
                            bench_mdd=p.benchmark_drawdown,
                            point=facts.parameter_point.to_dict(),
                            facts=facts.to_dict(),
                        ),
                        d.EvaluationEvidenceWrite(exp, "phase4-" + h.candidate.candidate_id, h, r),
                    )
                )
            writes = publish_evidence_many(ctx, tuple(u[2] for u in updates), execution=execution)
            for (cid, row, _), outcome in zip(updates, writes, strict=True):
                if outcome.reference is None:
                    raise RuntimeError(outcome.error)
                state["neighbors"][cid] = row | {"account": outcome.reference.to_dict()}
            save(file, state)
            print("NEIGHBORS", len(state["neighbors"]), round(perf_counter() - started, 1), flush=True)


if __name__ == "__main__":
    main()
