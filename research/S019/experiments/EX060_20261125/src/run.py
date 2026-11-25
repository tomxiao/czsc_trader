"""Collect market-executed learning transitions and replay fixed policies."""

import argparse
from dataclasses import asdict, replace
from datetime import date, datetime, time, timezone
from hashlib import sha256
import json
from pathlib import Path
from shutil import copyfile
import sys
from time import perf_counter
from uuid import UUID

from czsc_trader import research_tools as d
from czsc_trader.application import RepositoryContext, create_research_context, publish_evidence
from dataflows import BarFrequency, EquityDataRequest, EquityProduct, EquityQuery, PreparePolicy, PreparedDataRef
from dataflows import PriceAdjustment, ProviderConfig, SourceRef, TimeInterval
from dataflows import canonical_frame_sha256
from dataflows.equity_data import sessions_from_metadata
from strategy_runtime import EquityStrategyCandidate, EquityStrategyDefinition, ExecutionResources, StateRecord
from strategy_runtime import StepDataWindow, equity_source_hash
from strategy_runtime.deployment import validate_release_package
from strategy_runtime.equity_replay import StateField, StateValueType, StrategyStateSchema

from fit import fit, transitions
from synthetic_market import NY, PRICE_COLUMNS, SCENARIOS, generate, providers


EXPERIMENT = Path(__file__).resolve().parents[1]
ROOT = EXPERIMENT.parents[3]
SCRATCH = ROOT / ".tmp/s019-end-to-end-model"
sys.path.insert(0, str(EXPERIMENT))
from src.policy import ACTIONS, FEATURES, basis  # noqa: E402


FIRST, LAST = date(2022, 1, 3), date(2026, 10, 30)
BASELINE_HASH = "2dfad85ed2ecdc91b70e10ffc64c99e5cfd2dde870df76f973689357110b4aac"
HISTORY = date(2021, 1, 1)
BEHAVIOR_SEEDS = (137, 271, 451, 613, 739, 827, 941, 1079)
VALIDATION_SEEDS = (17321, 80291, 64997)
FEES = (0.001, 0.002)
CASH = 100000.


def read(path):
    return json.loads(path.read_bytes())


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def save(path, value):
    pending = path.with_suffix(".pending")
    pending.write_text(encode(value) + "\n", encoding="utf-8", newline="\n")
    pending.replace(path)


def material(ctx, exp, file, name):
    return publish_evidence(ctx, d.MaterialEvidenceWrite(
        exp, name, file.read_bytes(), "application/json", "json")).to_dict()


def prepared_dict(ref):
    return {"space_id": str(ref.space_id), "preparation_id": str(ref.preparation_id),
            "manifest_sha256": ref.manifest_sha256}


def archived_market():
    path = EXPERIMENT.parent / "EX057_20261125/others/result.json"
    evidence = d.EvidenceRef.from_dict(read(path)["accounts"]["frozen_standard"]["evidence"])
    request = read(evidence.resolve(ROOT))["request"]
    ref = request["input_binding"]["prepared"]
    prepared = PreparedDataRef(UUID(ref["space_id"]), UUID(ref["preparation_id"]), ref["manifest_sha256"])
    source = SourceRef(**request["sources"]["bars"])
    assert date.fromisoformat(request["history_start"]) == HISTORY
    return prepared, source, evidence


def setup(providers_config, definition):
    repo = RepositoryContext.discover(ROOT)
    exp = d.ExperimentRef.from_dict(read(EXPERIMENT / "experiment.json"))
    context = create_research_context(repo, d.ResearchBatchRef("S019"),
        providers=providers_config, execution_spec=definition.execution_spec, resources=ExecutionResources(8))
    return context, exp


def baseline():
    release = validate_release_package(ROOT / "strategies", "S019-v1")
    if release.release.release_hash != BASELINE_HASH:
        raise ValueError("The frozen comparison baseline changed")
    return EquityStrategyCandidate("S019", release.runtime_candidate_id,
        EquityStrategyDefinition.from_dict(dict(release.release.payload["equity_definition"])), release.source_root)


def stage_source(destination, weights):
    destination.mkdir(exist_ok=True)
    copyfile(EXPERIMENT / "src/policy.py", destination / "policy.py")
    payload = "WEIGHTS = " + repr(weights) + "\n"
    (destination / "weights.py").write_text(payload, encoding="utf-8", newline="\n")
    return destination


def learned_candidate(base, source_root, candidate_id, seed):
    files = ("policy.py", "weights.py")
    definition = replace(base.definition, entrypoint="policy:step", source_files=files,
        source_sha256=equity_source_hash(source_root, files),
        parameters_json=encode({"behavior_seed": seed}),
        parameter_schema_json=encode({"behavior_seed": {"type": "integer"}}),
        state_schema=StrategyStateSchema((StateField("action", StateValueType.INT),), ()),
        initial_account=StateRecord((("action", 0),)), execution_explainer=None,
        step_data_inputs=tuple(item for item in base.definition.step_data_inputs if item.name != "soxx_intraday"))
    return EquityStrategyCandidate("S019", candidate_id, definition, source_root)


def source_candidate(base, source):
    definition = replace(base.definition, step_data_inputs=tuple(
        replace(item, source=source) for item in base.definition.step_data_inputs))
    return replace(base, definition=definition)


def evaluation(exp, candidate, source, prepared, history, start, end, fee, name):
    interval = TimeInterval(datetime.combine(start, time(9, 30), NY), datetime.combine(end, time(16), NY))
    grants = tuple(StepDataWindow(item.name, history, end) for item in candidate.definition.step_data_inputs)
    return d.EquityEvaluationRequest(exp, candidate, interval, history,
        d.EquitySources(source, source, source), CASH, fee, prepared, benchmark=None,
        drawdown_basis="SESSION_CLOSE", concentration_basis="MAX_SINGLE", step_data_windows=grants,
        window_id="E2E_" + name, scenario_id="STANDARD" if fee == FEES[0] else "STRESS",
        measurement_tier="FORMAL" if fee == FEES[0] else "STRESS")


def evaluate_batch(context, execution, evaluations):
    handles = tuple(context.evaluation.prepare(request, execution=execution) for request in evaluations)
    outcomes = context.evaluation.evaluate_many(handles, execution=execution)
    for handle, outcome in zip(handles, outcomes, strict=True):
        if outcome.result is None:
            raise RuntimeError(str(outcome.error))
        candidate, = (item for item in outcome.result.artifacts if item.kind == "equity_account")
        yield handle, outcome.result, json.loads(candidate.content)["run"]


def store_account(context, exp, execution, name, handle, result):
    return publish_evidence(context, d.EvaluationEvidenceWrite(exp, name, handle, result),
                            execution=execution).to_dict()


def hashes():
    return {name: sha256((EXPERIMENT / name).read_bytes()).hexdigest() for name in (
        "src/policy.py", "src/fit.py", "src/run.py", "src/synthetic_market.py", "protocols/plan.md")}


def train(base, workspace, pilot):
    started = perf_counter()
    prepared, source, origin = archived_market()
    context, exp = setup(ProviderConfig(bindings={}, equity_bindings={}), base.definition)
    seed_batch = BEHAVIOR_SEEDS[:2] if pilot else BEHAVIOR_SEEDS
    begin = date(2026, 10, 12) if pilot else FIRST
    proof = {"baseline": BASELINE_HASH, "from": begin.isoformat(), "through": LAST.isoformat(),
        "prepared": prepared_dict(prepared), "historical_origin": origin.to_dict(), "behavior_seeds": seed_batch,
        "source": asdict(source), "code": hashes()}
    pinned = workspace / "training-inputs.json"
    save(pinned, proof)
    input_evidence = None if pilot else material(context, exp, pinned, "end-to-end-training-contract")
    behavior_root = stage_source(workspace / "behavior", None)
    training_parts, references, input_refs = [], [], []
    with d.ResearchExecutionSession(context, experiment=exp) as execution:
        for offset in range(0, len(seed_batch), 4):
            chunk = seed_batch[offset:offset + 4]
            candidates = [learned_candidate(base, behavior_root, f"C{9710 + offset + i:04d}", seed)
                          for i, seed in enumerate(chunk)]
            requests = [evaluation(exp, candidate, source, prepared, HISTORY, begin, LAST, FEES[0], "TRAIN")
                        for candidate in candidates]
            for seed, (handle, result, run) in zip(chunk, evaluate_batch(context, execution, requests), strict=True):
                required = 195 if pilot else 15702
                if len(run["decisions"]) != required:
                    raise ValueError("Training decision inventory differs from the frozen development window")
                training_parts.append(transitions(run, ACTIONS, FEATURES, CASH))
                input_refs.append(result.payload["input_ref"])
                if not pilot:
                    references.append(store_account(context, exp, execution, f"behavior-{seed}", handle, result))
                print("BEHAVIOR", seed, len(training_parts[-1][0]), flush=True)
        assert all(value == input_refs[0] for value in input_refs)
        stats = asdict(execution.stats)
    trained = fit(training_parts, ACTIONS, basis)
    weights = {key: trained[key] for key in ("mean", "scale", "weight", "intercept")}
    fitted_root = stage_source(workspace / "fitted", weights)
    candidate = learned_candidate(base, fitted_root, "C9701", -1)
    output = {"training": proof, "model": trained, "actions": ACTIONS, "features": FEATURES,
              "candidate_id": candidate.candidate_id, "source_sha256": candidate.definition.source_sha256,
              "content_sha256": candidate.content_identity.content_sha256,
              "input_evidence": input_evidence, "accounts": references, "input_refs": input_refs,
              "stats": stats, "seconds": perf_counter() - started}
    save(workspace / "fitted.json", output)
    if not pilot:
        ref = material(context, exp, workspace / "fitted.json", "frozen-learned-target-policy")
        archived = {"frozen_at_utc": datetime.now(timezone.utc).isoformat(), "baseline": BASELINE_HASH,
            "model_evidence": ref, "source_sha256": candidate.definition.source_sha256,
            "content_sha256": candidate.content_identity.content_sha256,
            "fees": FEES, "real_validation_sessions": 252, "synthetic_seeds": VALIDATION_SEEDS,
            "validation_start_rule": "FIRST_FULL_MARKET_SESSION_AFTER_BOTH_POLICIES_LOCKED",
            "synthetic_generator_sha256": hashes()["src/synthetic_market.py"]}
        save(workspace / "freeze.json", archived)
        print("FROZEN", candidate.content_identity.content_sha256, flush=True)
    print("FIT", trained["transitions"], trained["coverage"], flush=True)


def measure(run, dates):
    daily = run["account_daily"]
    if tuple(row["session"] for row in daily) != tuple(day.isoformat() for day in dates):
        raise ValueError("Synthetic account has a different calendar")
    targets = [row["target"] for row in run["decisions"]]
    fractions = {str(level): targets.count(level) for level in ACTIONS}
    changes = sum(left != right for left, right in zip((0., *targets[:-1]), targets, strict=True))
    total = daily[-1]["equity"] / CASH - 1
    annual, drawdown = (run["metrics"][key] for key in ("annualized_return", "daily_max_drawdown"))
    return {"total_return": total, "annual_return": annual, "maximum_drawdown": drawdown,
        "calmar": annual / drawdown if drawdown else None, "closed_trades": len(run["trades"]),
        "fills": len(run["fills"]), "fees": sum(row["fees"] for row in run["fills"]),
        "turnover": sum(row["quantity"] * row["price"] for row in run["fills"]) / CASH,
        "mean_target": sum(targets) / len(targets), "target_changes": changes,
        "target_counts": fractions, "days_invested": sum(row["quantity"] > 0 for row in daily)}


def synthetic_paths(pilot):
    choices = [("repair", VALIDATION_SEEDS[0])] if pilot else [
        (name, seed) for name in SCENARIOS for seed in VALIDATION_SEEDS]
    paths = tuple(replace(path, source=SourceRef("synthetic", path.source.revision.replace("ex059", "ex060")))
                  for path in (generate(regime, seed, pilot) for regime, seed in choices))
    paired = {path.name: path for path in paths}
    for seed in VALIDATION_SEEDS:
        if f"volume-{seed}" not in paired:
            continue
        repair, volume = (paired[f"{key}-{seed}"] for key in ("repair", "volume"))
        assert all(frame[list(PRICE_COLUMNS)].equals(volume.frames[key][list(PRICE_COLUMNS)])
                   for key, frame in repair.frames.items())
    return paths


def synthetic(base, workspace, pilot):
    started = perf_counter()
    fitted = read(workspace / "fitted.json")
    archive = {} if pilot else read(workspace / "freeze.json")
    source_root = workspace / "fitted"
    learned = learned_candidate(base, source_root, "C9701", -1)
    assert learned.content_identity.content_sha256 == fitted["content_sha256"]
    if not pilot:
        assert archive["content_sha256"] == fitted["content_sha256"]
        assert tuple(archive["synthetic_seeds"]) == VALIDATION_SEEDS
    paths = synthetic_paths(pilot)
    context, exp = setup(providers(paths), base.definition)
    manifest = {path.name: {f"{symbol}-{freq.value}": canonical_frame_sha256(frame)
                            for (symbol, freq), frame in path.frames.items()} for path in paths}
    pin = workspace / "synthetic-inputs.json"
    save(pin, {"paths": manifest, "model": fitted["content_sha256"], "code": hashes()})
    manifest_evidence = None if pilot else material(context, exp, pin, "held-out-synthetic-paths")
    results = []
    with d.ResearchExecutionSession(context, experiment=exp) as execution:
        for path in paths:
            saved = workspace / f"{path.name}.json"
            if saved.is_file():
                results.append(read(saved))
                continue
            current = [source_candidate(candidate, path.source) for candidate in (base, learned)]
            args = (path.sessions[0].session_date, path.dates[0], path.dates[-1])
            primary = evaluation(exp, current[0], path.source, None, *args, FEES[0], "SYNTHETIC")
            prepared = context.data.prepare(primary.preparation_requests(base.definition.execution_spec),
                                            policy=PreparePolicy.REUSE)
            if not prepared.ready:
                raise RuntimeError([item.error for item in prepared.items if not item.ready])
            jobs = [(f"{key}-{kind}", evaluation(exp, rc, path.source, prepared.reference,
                     *args, fee, "SYNTHETIC")) for fee, kind in zip(FEES, ("standard", "stress"), strict=True)
                    for rc, key in zip(current, ("rule", "model"), strict=True)]
            accounts = {}
            for (name, _), (handle, result, run) in zip(jobs,
                    evaluate_batch(context, execution, tuple(job for _, job in jobs)), strict=True):
                item = measure(run, path.dates) | {"input_ref": result.payload["input_ref"]}
                if name.startswith("model") and sum(item["target_counts"].values()) != len(run["decisions"]):
                    raise ValueError("Learned target is outside the frozen action set")
                if not pilot:
                    item["evidence"] = store_account(context, exp, execution, f"{path.name}-{name}", handle, result)
                accounts[name] = item
            assert all(x["input_ref"] == accounts["rule-standard"]["input_ref"] for x in accounts.values())
            row = {"name": path.name, "regime": path.regime, "seed": path.seed, "accounts": accounts,
                   "prepared": prepared_dict(prepared.reference), "days": len(path.dates)}
            save(saved, row)
            results.append(row)
            print("SYNTHETIC", path.name, "PASS", flush=True)
        stats = asdict(execution.stats)
    save(workspace / "synthetic.json", {"paths": results, "stats": stats,
         "manifest_evidence": manifest_evidence, "seconds": perf_counter() - started})


def real(base, workspace, manifest_path):
    archive = read(workspace / "freeze.json")
    context, exp = setup(ProviderConfig(bindings={}, equity_bindings={}), base.definition)
    manifest = read(manifest_path)
    if set(manifest) != {"prepared", "source", "history_start", "end"}:
        raise ValueError("Real validation requires a prepared reference, source and coverage bounds")
    selected = manifest["prepared"]
    prepared = PreparedDataRef(UUID(selected["space_id"]), UUID(selected["preparation_id"]),
                               selected["manifest_sha256"])
    source = SourceRef(**manifest["source"])
    if source.provider != archived_market()[1].provider:
        raise ValueError("Real validation requires the study's approved data provider")
    history, end = (date.fromisoformat(manifest[key]) for key in ("history_start", "end"))
    frozen_at = datetime.fromisoformat(archive["frozen_at_utc"])
    learned = learned_candidate(base, workspace / "fitted", "C9701", -1)
    if (archive["content_sha256"] != learned.content_identity.content_sha256
            or archive["baseline"] != BASELINE_HASH or tuple(archive["fees"]) != FEES):
        raise ValueError("Model, rule or fees differ from the sealed comparison")
    calendar_query = EquityDataRequest(base.instrument, source,
        EquityQuery(EquityProduct.SESSIONS, history, end, BarFrequency.M30, PriceAdjustment.NONE))
    calendar = context.data.fetch(calendar_query, prepared=prepared)
    if not calendar.ready:
        raise ValueError("The validation trading calendar cannot be authenticated")
    sessions = sessions_from_metadata(calendar.identity.metadata)
    earlier = [item for item in sessions if item.segments[0].start <= frozen_at]
    chosen = [item for item in sessions if item.segments[0].start > frozen_at]
    if len(earlier) < 125 or len(chosen) != archive["real_validation_sessions"]:
        raise ValueError("Real validation requires 125 warmup sessions and exactly 252 eligible sessions")
    dates = tuple(item.session_date for item in chosen)
    if dates[-1] != end:
        raise ValueError("The prepared end must be the final eligible market session")
    requests = [(f"{key}-real-{kind}", evaluation(exp, source_candidate(candidate, source),
        source, prepared, history, dates[0], dates[-1], fee, "REAL"))
        for fee, kind in zip(FEES, ("standard", "stress"), strict=True)
        for candidate, key in ((base, "rule"), (learned, "model"))]
    accounts = {}
    with d.ResearchExecutionSession(context, experiment=exp) as execution:
        for (name, _), (handle, result, run) in zip(requests,
                evaluate_batch(context, execution, tuple(job for _, job in requests)), strict=True):
            ref = store_account(context, exp, execution, name, handle, result)
            accounts[name] = measure(run, dates) | {"evidence": ref, "input_ref": result.payload["input_ref"]}
    assert len({encode(value["input_ref"]) for value in accounts.values()}) == 1
    save(workspace / "real-result.json", {"start": dates[0].isoformat(), "end": dates[-1].isoformat(),
         "sessions": len(dates), "accounts": accounts, "prepared": selected})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("train", "synthetic", "real", "all"))
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--real-manifest", type=Path)
    flags = parser.parse_args()
    if flags.phase == "real" and (flags.pilot or flags.real_manifest is None):
        parser.error("real requires --real-manifest and the formally frozen policies")
    work = SCRATCH / ("pilot" if flags.pilot else "formal")
    work.mkdir(parents=True, exist_ok=True)
    frozen = baseline()
    if flags.phase in ("train", "all"):
        if (work / "freeze.json").exists():
            raise ValueError("Training has already been frozen")
        train(frozen, work, flags.pilot)
    if flags.phase in ("synthetic", "all"):
        synthetic(frozen, work, flags.pilot)
    if flags.phase == "real":
        real(frozen, work, flags.real_manifest)
