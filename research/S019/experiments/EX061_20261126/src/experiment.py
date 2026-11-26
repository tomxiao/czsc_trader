"""Rebuild fitted forests, then run the two predeclared TDR account panels."""
from collections import Counter
from dataclasses import replace
from datetime import date
from hashlib import sha256
import importlib.util
import itertools
import json
from pathlib import Path
from shutil import copyfile
import sys

import numpy as np
import sklearn
from sklearn.ensemble import ExtraTreesRegressor

EXP = Path(__file__).resolve().parents[1]
OLD = EXP.parent / "EX060_20261125"
sys.path.insert(0, str(OLD / "src"))
from run import (FIRST, LAST, HISTORY, FEATURES, ROOT, archived_market, baseline, d, evaluation,
                 learned_candidate, read, save, setup, store_account, ProviderConfig)
from czsc_trader.backtesting.benchmark_contracts import EquityBuyHold, EvaluationBenchmark
from strategy_evaluator.equity_assessment import equity_performance

CONFIGS = tuple(itertools.product((13, 39), (5, 9)))
WEIGHTS = np.linspace(0., 1., 5)
OUT = EXP / "others"
SCRATCH = ROOT / ".tmp" / EXP.name
PRIOR = "26a20717095877c3da03b5d370d7715a1db2d539ccf4640c59d278e1782550da"


def archived(digest):
    path = OLD.parents[1] / "assets/evidence" / OLD.name / (digest + ".json")
    data = path.read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"Changed archived object {digest}")
    return json.loads(data)


def training_market():
    header = archived(PRIOR)
    decisions = archived(header["candidate_ref"]["sha256"])["run"]["decisions"]
    bars = archived(header["input_ref"]["sha256"])["products"]["bars"]
    prices = {b["BarStart"]: b["Open"] for b in bars}
    times = [row["execution_start"] for row in decisions]
    assert len(times) == len(set(times)) == 15702 and times == sorted(times)
    assert all(row["observed_through"] <= row["decision_at"] <= row["execution_start"] for row in decisions)
    assert times == sorted(t for t in prices if str(FIRST) <= t[:10] <= str(LAST))
    x = np.asarray([[row["explanation"]["calculation"]["inputs"][name] for name in FEATURES[:11]]
                    for row in decisions], dtype=np.float32)
    return x, np.asarray([prices[t] for t in times]), times


def load_policy(directory):
    spec = importlib.util.spec_from_file_location("fitcheck_" + directory.name, directory / "policy.py",
                                                   submodule_search_locations=[str(directory)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def train_models():
    x, prices, times = training_market()
    manifest = []
    for group, cutoff, offset in (("early", "2024-12-31", 8200), ("full", str(LAST), 8210)):
        n = sum(t[:10] <= cutoff for t in times)
        for i, (h, depth) in enumerate(CONFIGS):
            paths = np.lib.stride_tricks.sliding_window_view(prices[:n], h + 1)
            relative = paths / paths[:, :1] - 1.
            path_nav = 1. + relative[:, :, None] * WEIGHTS
            peaks = np.maximum.accumulate(path_nav, axis=1)
            max_dd = np.max(1. - path_nav / peaks, axis=1)
            labels = np.log(path_nav[:, -1]) - 2. * max_dd ** 2
            model = ExtraTreesRegressor(n_estimators=12, max_depth=depth, min_samples_leaf=35,
                                        random_state=61019, n_jobs=1).fit(x[:n-h], labels)
            cid = f"C{offset+i}"
            directory = SCRATCH / cid
            directory.mkdir(parents=True, exist_ok=True)
            copyfile(EXP / "src/policy.py", directory / "policy.py")
            trees = []
            for estimator in model.estimators_:
                tree = estimator.tree_
                trees.append([(-1, tree.value[k, :, 0].tolist()) if left == -1 else
                              (int(left), int(tree.children_right[k]), int(tree.feature[k]), float(tree.threshold[k]))
                              for k, left in enumerate(tree.children_left)])
            (directory / "weights.py").write_text("TREES = " + repr(trees) + "\n", encoding="utf-8", newline="\n")
            module = load_policy(directory)
            test = x[::17]
            np.testing.assert_allclose([module.utilities(row, module.TREES) for row in test],
                                       model.predict(test), atol=1e-14, rtol=0.)
            candidate = make_candidate(cid)
            manifest.append(dict(id=cid, group=group, h=h, depth=depth, samples=n-h, cutoff=cutoff,
                first_observation=times[0], last_observation=times[n-h-1], last_label=times[n-1],
                source_sha256=candidate.definition.source_sha256, content_sha256=candidate.content_identity.content_sha256))
    save(OUT / "training.json", dict(sklearn=sklearn.__version__, numpy=np.__version__, input_account=PRIOR,
                                     rows=manifest))


def make_candidate(cid):
    obj = learned_candidate(baseline(), SCRATCH / cid, cid, -1)
    return replace(obj, definition=replace(obj.definition, parameters_json="{}", parameter_schema_json="{}"))


def metrics(assessment, run):
    annual, dd = equity_performance(assessment)
    buy_annual, buy_dd = equity_performance(assessment, benchmark=True)
    exits = Counter(c.exit_session for c in assessment.closed_cycles)
    sessions = [s.session for s in assessment.account]
    assert sessions == [r["session"] for r in run["account_daily"]]
    assert sum(exits.values()) == len(run["trades"]) and set(exits) <= set(sessions)
    windows = np.convolve([exits[day] for day in sessions], np.ones(60, dtype=int), mode="valid")
    frequency, coverage = float(np.median(windows)), float(np.mean(windows >= 3))
    calmar = annual / dd if dd > 0 else None
    gates = [annual >= .55, calmar is not None and calmar >= 5., dd <= .25, dd <= .8 * buy_dd,
             frequency >= 6., coverage >= .9]
    return dict(annual=annual, drawdown=dd, calmar=calmar, frequency=frequency, coverage=coverage,
                closed=len(run["trades"]), covered_windows=int(sum(windows >= 3)), windows=len(windows),
                decisions=len(run["decisions"]), targets=dict(Counter(str(r["target"]) for r in run["decisions"])),
                sessions=len(sessions), start=sessions[0], end=sessions[-1], benchmark_annual=buy_annual,
                benchmark_drawdown=buy_dd, gates=gates, passed=all(gates))


def replay():
    manifest = read(OUT / "training.json")["rows"]
    prep, source, _ = archived_market()
    ctx, _ = setup(ProviderConfig(bindings={}, equity_bindings={}), baseline().definition)
    exp = d.ExperimentRef.from_dict(read(EXP / "experiment.json"))
    file = OUT / "accounts.json"
    done = read(file) if file.exists() else {}
    for group, start in (("early", date(2025, 1, 2)), ("full", FIRST)):
        pending = [r for r in manifest if r["group"] == group and r["id"] not in done]
        if not pending:
            continue
        with d.ResearchExecutionSession(ctx, experiment=exp) as execution:
            handles = []
            for row in pending:
                candidate = make_candidate(row["id"])
                assert candidate.content_identity.content_sha256 == row["content_sha256"]
                job = evaluation(exp, candidate, source, prep, HISTORY, start, LAST, .001, group.upper())
                job = replace(job, benchmark=EvaluationBenchmark(EquityBuyHold(candidate.definition.execution_spec)))
                handles.append(ctx.evaluation.prepare(job, execution=execution))
            print("START", group, [r["id"] for r in pending], flush=True)
            outcomes = ctx.evaluation.evaluate_many(tuple(handles), execution=execution)
            for row, handle, outcome in zip(pending, handles, outcomes, strict=True):
                if outcome.result is None:
                    raise RuntimeError(outcome.error)
                result = outcome.result
                evidence = store_account(ctx, exp, execution, row["id"] + "-account", handle, result)
                facts, = d.build_assessment_evidence(handle, result, execution=execution)
                ledger = next(a for a in result.artifacts if a.sha256 == result.payload["candidate_ref"]["sha256"])
                stats = metrics(facts, json.loads(ledger.content)["run"])
                assert stats["start"] == str(start) and stats["end"] == str(LAST)
                if group == "full":
                    assert stats["sessions"] == 1212 and stats["windows"] == 1153
                done[row["id"]] = dict(**stats, account=evidence, evaluation_id=result.payload["evaluation_id"])
                save(file, done)
                print("DONE", row["id"], stats, flush=True)


if __name__ == "__main__":
    train_models()
    replay()

