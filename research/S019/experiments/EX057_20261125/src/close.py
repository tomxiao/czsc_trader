"""Audit the paired outcomes and publish experiment evidence."""
import argparse
from collections import Counter
from datetime import time
from hashlib import sha256
import json
import math
from statistics import mean

from czsc_trader import research_tools as d
from czsc_trader.application import RepositoryContext, create_research_context, publish_evidence, validate_experiment
from dataflows import ProviderConfig

from entry_rule import FEATURE_NAMES, score
from run import ROOT, WORK, encode, parse, save


def read(path):
    return json.loads(path.read_bytes())


def read_ref(value):
    ref = d.EvidenceRef.from_dict(value)
    return ref, read(ref.resolve(ROOT))


def account(ref, header):
    digest = header["candidate_ref"]["sha256"]
    content = ref.resolve(ROOT).with_name(f"{digest}.json").read_bytes()
    if sha256(content).hexdigest() != digest:
        raise ValueError("Account artifact differs from its published reference")
    return json.loads(content)["run"]


def selected_model(models, day):
    return next(model for model in reversed(models) if model["effective"] <= day)


def diagnosis(summary):
    _, label_evidence = read_ref(summary["label_evidence"])
    labels = label_evidence["labels"]
    by_day = {row["day"]: row for row in labels}
    if len(by_day) != len(labels) or label_evidence["metadata"] != summary["data"]:
        raise ValueError("Label coverage or identity differs")
    models = summary["models"]
    for model in models:
        train = [row for row in labels if row["known_at"] is not None
                 and parse(row["known_at"]) < parse(model["cutoff"])]
        if len(train) != model["train_count"] or sha256(encode(train).encode()).hexdigest() != model["training_sha256"]:
            raise ValueError(f"Model training rows differ for {model['effective']}")
        if max(parse(row["known_at"]) for row in train) != parse(model["last_label_time"]):
            raise ValueError("Last usable training outcome differs")

    opportunity = {}
    for row in labels:
        day = row["day"]
        if day < models[0]["effective"]:
            continue
        prior_day, opening, gap, *_ = row["features"]
        frozen = prior_day < 0 and opening > 0 and gap < 0
        prediction = score(selected_model(models, day), row["features"])
        opportunity[day] = (frozen, prediction)
    groups = {}
    for day, (frozen, prediction) in opportunity.items():
        key = ("both" if prediction > 0 else "frozen_only") if frozen else (
               "ridge_only" if prediction > 0 else "neither")
        groups.setdefault(key, []).append(by_day[day])
    opportunity_summary = {}
    for key, rows in groups.items():
        realized = [row["net_return"] for row in rows if row["net_return"] is not None]
        opportunity_summary[key] = {
            "days": len(rows), "realized_labels": len(realized),
            "mean_net_return": mean(realized) if realized else None,
        }

    accounts = {}
    for name, aggregate in summary["accounts"].items():
        ref, header = read_ref(aggregate["evidence"])
        if header["input_ref"] != aggregate["input_ref"] or header["request_hash"] != aggregate["request_sha256"]:
            raise ValueError(f"Account identity differs for {name}")
        rows = account(ref, header)
        entry_days = {}
        for fill in rows["fills"]:
            if fill["side"] == "BUY":
                entry_days.setdefault(fill["cycle_id"], parse(fill["interval_start"]).date().isoformat())
        key_metrics = rows["metrics"]
        if any(key_metrics[key] != aggregate[field] for key, field in (
            ("annualized_return", "annual_return"), ("daily_max_drawdown", "maximum_drawdown"),
            ("closed_cycles", "closed_trades"), ("sessions", "sessions"),
        )):
            raise ValueError(f"Published account metrics differ for {name}")
        observed = 0
        accepted = 0
        for decision in rows["decisions"]:
            when = parse(decision["decision_at"])
            calculation = decision["explanation"].get("calculation", {})
            inputs = calculation.get("inputs", {})
            if "predicted_net_return" not in inputs:
                continue
            day = when.date().isoformat()
            expected = opportunity[day][1]
            value = inputs["predicted_net_return"]
            fitted = selected_model(models, day)
            # TDR serializes decision numbers with pandas' default ten decimal places.
            slope = sum(abs(weight / scale) for weight, scale in zip(
                fitted["coefficient"], fitted["scale"], strict=True))
            tolerance = 5.1e-11 * (1 + slope) + 1e-12
            if when.time() != time(10) or not math.isclose(value, expected, abs_tol=tolerance, rel_tol=0):
                raise ValueError(f"Live replay of the score differs on {day}")
            if not all(math.isclose(float(inputs[feature]), want, abs_tol=1e-12, rel_tol=0)
                       for feature, want in zip(FEATURE_NAMES, by_day[day]["features"], strict=True)):
                raise ValueError(f"Replay used different feature values on {day}")
            if (decision["target"] > 0) != (value > 0):
                raise ValueError(f"Replay entry threshold differs on {day}")
            observed += 1
            accepted += value > 0
        if observed != aggregate["evaluated_model_opportunities"]:
            raise ValueError(f"Model coverage differs for {name}")
        accounts[name] = {
            "entry_fills": len(entry_days), "open_at_end": len(entry_days) - len(rows["trades"]),
            "accepted_model_opportunities": accepted, "score_checks": observed,
            "entry_fills_by_year": dict(Counter(day[:4] for day in entry_days.values())),
        }
    return {"chronological_fit_checks": len(models), "label_rows": len(labels),
            "opportunity_groups": opportunity_summary, "accounts": accounts}


def publish(summary, diagnostics):
    repo = RepositoryContext.discover(ROOT, explicit_root=ROOT)
    exp = d.ExperimentRef.from_dict(read(WORK / "experiment.json"))
    context = create_research_context(repo, d.ResearchBatchRef("S019"),
        providers=ProviderConfig(bindings={}, equity_bindings={}))
    results = (WORK / "others/result.json").read_bytes()
    material = publish_evidence(context, d.MaterialEvidenceWrite(
        exp, "entry-model-comparison", results, "application/json", "json"))
    diagnostics_ref = publish_evidence(context, d.MaterialEvidenceWrite(
        exp, "entry-model-independent-readback", (encode(diagnostics) + "\n").encode(),
        "application/json", "json"))
    refs = (material, diagnostics_ref, d.EvidenceRef.from_dict(summary["label_evidence"]),
            *(d.EvidenceRef.from_dict(item["evidence"]) for item in summary["accounts"].values()))
    draft = (WORK / "report.md").read_bytes()
    report = publish_evidence(context, d.ExperimentReportWrite(
        exp, sha256(draft).hexdigest(), d.ExperimentOutcome.COMPLETED, refs))
    paths = ("protocols/plan.md", "src/entry_rule.py", "src/run.py", "src/close.py",
             "others/result.json", "others/diagnostics.json")
    artifacts = tuple(d.ExperimentArtifactRef(exp, path, sha256((WORK / path).read_bytes()).hexdigest())
                      for path in paths)
    check = validate_experiment(repo, d.ExperimentValidationRequest(
        exp, d.ExperimentValidationScope.REPORT_PUBLICATION, artifacts))
    if check.status.value != "PASS" or check.report != report:
        raise ValueError(check.to_dict())
    save(WORK / "others/publication.json", {"report": report.to_dict(), "validation": check.to_dict()})
    print("REPORT_PUBLICATION", check.status.value, report.sha256, flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--publish", action="store_true")
    args = cli.parse_args()
    summary = read(WORK / "others/result.json")
    if args.publish:
        publish(summary, read(WORK / "others/diagnostics.json"))
    else:
        diagnostics = diagnosis(summary)
        save(WORK / "others/diagnostics.json", diagnostics)
        print(encode(diagnostics), flush=True)
