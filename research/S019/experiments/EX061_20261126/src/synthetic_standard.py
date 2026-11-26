"""Compare the fixed C8211 and released S019-v1 on EX060's saved standard-fee inputs."""
from datetime import date
from hashlib import sha256
import json
from shutil import copyfile
from statistics import median
from uuid import UUID

from experiment import EXP, OLD, OUT, ROOT, SCRATCH, baseline, d, make_candidate, read, save, setup
from run import (BASELINE_HASH, CASH, FEES, ProviderConfig, PreparedDataRef, SourceRef,
                 evaluate_batch, evaluation, measure, source_candidate, store_account)


def verified(path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f"Changed evidence object {digest}")
    return json.loads(raw)


def reference(row, base):
    archived = row["accounts"]["rule-standard"]
    ref = d.EvidenceRef.from_dict(archived["evidence"])
    path = ref.resolve(ROOT)
    header = verified(path, ref.sha256)
    req = header["request"]
    source = SourceRef(**req["sources"]["bars"])
    assert source_candidate(base, source).content_identity.content_sha256 == req["content_sha256"]
    assert req["initial_cash"] == CASH and req["fee_rate"] == FEES[0]
    assert header["input_ref"] == archived["input_ref"]
    digest = header["candidate_ref"]["sha256"]
    run = verified(path.with_name(digest + ".json"), digest)["run"]
    dates = tuple(date.fromisoformat(x["session"]) for x in run["account_daily"])
    stats = measure(run, dates)
    assert len(dates) == row["days"] == 200 and all(archived[k] == v for k, v in stats.items())
    times = [r["execution_start"] for r in run["decisions"]]
    assert len(set(times)) == len(times) == 2600
    return req, source, dates, times, stats | {"evidence": ref.to_dict()}


def calmar_ranking(rows):
    scores = {}
    for key in ("model", "rule"):
        ratios = []
        for row in rows:
            account = row[key]
            ratio = account["annual_return"] / account["maximum_drawdown"]
            assert ratio == account["calmar"]
            ratios.append(ratio)
        scores[key] = dict(median_calmar=median(ratios),
                           wins=sum(ratio > row["rule" if key == "model" else "model"]["calmar"]
                                    for ratio, row in zip(ratios, rows, strict=True)))
    return sorted((dict(strategy=k, **v) for k, v in scores.items()), key=lambda r: -r["median_calmar"])


def main():
    fit, = [r for r in read(OUT / "training.json")["rows"] if r["id"] == "C8211"]
    directory = SCRATCH / "C8211"
    directory.mkdir(parents=True, exist_ok=True)
    copyfile(EXP / "src/policy.py", directory / "policy.py")
    copyfile(OUT / "C8211_weights.py", directory / "weights.py")
    model, base = make_candidate("C8211"), baseline()
    assert model.content_identity.content_sha256 == fit["content_sha256"] == read(OUT / "publication.json")["registration"]
    source_rows = read(OLD / "others/synthetic.json")["paths"]
    assert len(source_rows) == len({(r["regime"], r["seed"]) for r in source_rows}) == 12
    ctx, _ = setup(ProviderConfig(bindings={}, equity_bindings={}), base.definition)
    exp = d.ExperimentRef.from_dict(read(EXP / "experiment.json"))
    rows = []
    with d.ResearchExecutionSession(ctx, experiment=exp) as execution:
        for i in range(0, len(source_rows), 4):
            metadata, jobs = [], []
            for row in source_rows[i:i+4]:
                req, source, dates, times, stats = reference(row, base)
                p = row["prepared"]
                assert req["input_binding"]["prepared"] == p
                prep = PreparedDataRef(UUID(p["space_id"]), UUID(p["preparation_id"]), p["manifest_sha256"])
                job = evaluation(exp, source_candidate(model, source), source, prep, date.fromisoformat(req["history_start"]),
                                 dates[0], dates[-1], FEES[0], "SYNTHETIC")
                jobs.append(job)
                metadata.append((row, dates, times, stats))
            for (row, dates, times, rule), (handle, result, run) in zip(
                    metadata, evaluate_batch(ctx, execution, jobs), strict=True):
                assert result.payload["input_ref"] == row["accounts"]["rule-standard"]["input_ref"]
                assert times == [r["execution_start"] for r in run["decisions"]]
                stats = measure(run, dates)
                assert sum(stats["target_counts"].values()) == len(times)
                evidence = store_account(ctx, exp, execution, row["name"] + "-c8211-standard", handle, result)
                rows.append(dict(name=row["name"], regime=row["regime"], seed=row["seed"], prepared=row["prepared"],
                                 input_ref=result.payload["input_ref"], days=len(dates), decisions=len(times),
                                 rule=rule, model=stats | {"evidence": evidence}))
                print(row["name"], rule["total_return"], stats["total_return"], flush=True)
    save(OUT / "synthetic_standard.json", dict(training=fit, baseline_release=BASELINE_HASH, fee=FEES[0],
                                              initial_cash=CASH, calmar_ranking=calmar_ranking(rows), paths=rows))


if __name__ == "__main__":
    main()
