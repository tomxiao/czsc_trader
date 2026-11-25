"""Authenticate logged transitions and synthetic accounts, then publish the sealed-stage report."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from shutil import copyfile
from statistics import median
import sys

import numpy as np

from czsc_trader import research_tools as d
from czsc_trader.application import publish_evidence, validate_experiment
from dataflows import ProviderConfig

WORK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORK / "src"))
from run import (  # noqa: E402
    ACTIONS, FEATURES, SCRATCH, baseline, basis, encode, learned_candidate, material, read, save, setup, stage_source,
)
from synthetic_market import SCENARIOS  # noqa: E402


LOCAL = SCRATCH / "formal"
NAMES = {"repair": "急跌后修复", "continuation": "下跌延续", "divergence": "板块与个股背离", "volume": "量能失真"}


def _account(root, raw, inputs):
    source = d.EvidenceRef.from_dict(raw)
    header = source.resolve(root)
    data = read(header)
    inp = data["input_ref"]["sha256"]
    if inp not in inputs:
        value = (header.parent / f"{inp}.json").read_bytes()
        assert sha256(value).hexdigest() == inp
        inputs.add(inp)
    digest = data["candidate_ref"]["sha256"]
    content = (header.parent / f"{digest}.json").read_bytes()
    assert sha256(content).hexdigest() == digest
    return source, data, json.loads(content)["run"]


def movement(decisions):
    totals = Counter()
    previous = 0.
    for row in decisions:
        target = row["target"]
        if target == previous:
            name = "hold" if target else "cash"
        elif not previous:
            name = "entry"
        elif not target:
            name = "exit"
        else:
            name = "increase" if target > previous else "reduce"
        totals[name] += 1
        previous = target
    return totals


def audit(root, trained, synthetic, base, frozen):
    inputs, sources = set(), []
    movements = {"standard": Counter(), "stress": Counter()}
    model_actions = {"standard": Counter(), "stress": Counter()}
    checked = Counter()
    weights = trained["model"]
    mean, scale, coef, intercept = (np.asarray(weights[key]) for key in ("mean", "scale", "weight", "intercept"))
    for raw in trained["accounts"]:
        reference, header, ledger = _account(root, raw, inputs)
        sources.append(reference)
        assert len(ledger["decisions"]) == 15702
        assert header["request"]["window_id"] == "E2E_TRAIN"
        assert header["request"]["input_binding"]["prepared"] == trained["training"]["prepared"]
        checked["training_accounts"] += 1
        checked["training_transitions"] += sum(row["signal_status"] == "EVALUATED"
                                                for row in ledger["decisions"])
    assert checked["training_accounts"] == 8
    assert checked["training_transitions"] == trained["model"]["transitions"]
    assert len(synthetic["paths"]) == 12
    for path in synthetic["paths"]:
        assert path["days"] == 200 and len(path["accounts"]) == 4
        for name, account in path["accounts"].items():
            reference, header, ledger = _account(root, account["evidence"], inputs)
            sources.append(reference)
            assert header["input_ref"] == account["input_ref"]
            assert header["request"]["input_binding"]["prepared"] == path["prepared"]
            assert len(ledger["decisions"]) == 2600 and len(ledger["account_daily"]) == 200
            assert ledger["metrics"]["annualized_return"] == account["annual_return"]
            assert ledger["metrics"]["daily_max_drawdown"] == account["maximum_drawdown"]
            checked["synthetic_accounts"] += 1
            definition = header["request"]["candidate_definition"]
            if name.startswith("rule"):
                assert definition["source_sha256"] == base.definition.source_sha256
                continue
            assert definition["source_sha256"] == frozen["source_sha256"]
            fee = name.split("-")[1]
            movements[fee].update(movement(ledger["decisions"]))
            model_actions[fee].update(row["target"] for row in ledger["decisions"])
            for row in ledger["decisions"]:
                if row["signal_status"] != "EVALUATED":
                    continue
                calc = row["explanation"]["calculation"]
                values = np.asarray([calc["inputs"][key] for key in FEATURES])
                scores = coef @ basis(values, mean, scale) + intercept
                action = int(calc["result"])
                assert row["target"] == ACTIONS[action]
                if action != np.argmax(scores):
                    # Historical JSON stores feature inputs rounded to ten decimal places.
                    assert scores.max() - scores[action] < 1.e-5
                    checked["roundoff_ties"] += 1
                checked["model_decisions"] += 1
    assert len(inputs) == 13 and checked["synthetic_accounts"] == 48
    assert len(set(sources)) == 56
    return dict(checked), movements, model_actions, tuple(sources)


def aggregate(payload):
    result = {}
    for regime in SCENARIOS:
        paths = [path for path in payload["paths"] if path["regime"] == regime]
        assert len(paths) == 3
        result[regime] = {}
        for fee in ("standard", "stress"):
            pairs = [(path["accounts"]["rule-" + fee], path["accounts"]["model-" + fee]) for path in paths]
            metrics = ("annual_return", "maximum_drawdown", "calmar", "turnover", "mean_target", "target_changes")
            medians = {}
            for index, side in enumerate(("rule", "model")):
                medians[side] = {}
                for key in metrics:
                    known = [pair[index][key] for pair in pairs if pair[index][key] is not None]
                    medians[side][key] = median(known) if known else None
            result[regime][fee] = {
                **medians, "annual_wins": sum(b["annual_return"] > a["annual_return"] for a, b in pairs),
                "joint_wins": sum(b["annual_return"] > a["annual_return"] and
                                  b["maximum_drawdown"] < a["maximum_drawdown"] for a, b in pairs)}
    return result


def cash_comparison(payload):
    result = {}
    for fee in ("standard", "stress"):
        result[fee] = {}
        for policy in ("rule", "model"):
            rows = [path["accounts"][policy + "-" + fee] for path in payload["paths"]]
            returns = [row["total_return"] for row in rows]
            result[fee][policy] = {"above_cash": sum(value > 0 for value in returns),
                "equal_cash": sum(value == 0 for value in returns),
                "below_cash": sum(value < 0 for value in returns),
                "median_target": median(row["mean_target"] for row in rows),
                "median_exposure_days": median(row["days_invested"] for row in rows)}
    return result


def pct(value):
    return "—" if value is None else f"{value:.2%}"


def numeric(value):
    return "—" if value is None else f"{value:.2f}"


def report(checked, flows, action_counts, aggregate_results, trained, synthetic, frozen):
    totals = {fee: sum(row[fee]["annual_wins"] for row in aggregate_results.values())
              for fee in ("standard", "stress")}
    joint = {fee: sum(row[fee]["joint_wins"] for row in aggregate_results.values())
              for fee in ("standard", "stress")}
    cash = cash_comparison(synthetic)
    control = cash["standard"]
    out = [
        "# S019 端到端目标仓位学习对照", "",
        "**历史训练、模型封存和合成压力测试已完成。真实独立验证等待封存后的完整行情窗口。**",
        f"学习组在标准费下有 {totals['standard']}/12 条合成路径净年化跑赢规则，"
        f"双倍费下有 {totals['stress']}/12 条。净年化与回撤同时改善的路径，两档分别有 "
        f"{joint['standard']}/12 和 {joint['stress']}/12。", "",
        "## 训练与独立决策", "",
        f"在 2022-01-03 至 2026-10-30 的同一开发窗口，用 {checked['training_accounts']} 个行为账户、"
        f"{checked['training_transitions']:,} 条真实回放转移拟合五个动作的价值。"
        f"0%、25%、50%、75%、100% 的转移数依次为 {', '.join(format(v, ',') for v in trained['model']['coverage'])}。"
        "仓位目标由行情、确认持仓和上一目标共同驱动。奖励使用实际费用后的权益变化，并提高负增量权重。"
        "基线和学习组使用相同的订单规划、成交规则和记账。", "",
        f"标准费用下，学习组实际输出五档仓位的次数依次为 "
        f"{', '.join(format(action_counts['standard'].get(level, 0), ',') for level in ACTIONS)}。"
        f"从仓位目标变化看，有 {flows['standard']['entry']:,} 次入场、"
        f"{flows['standard']['increase']:,} 次加仓、{flows['standard']['reduce']:,} 次减仓和"
        f" {flows['standard']['exit']:,} 次退出。目标变化与实际成交分别留存。", "",
        "## 现金参照与风险暴露", "",
        "本账户模型的全程现金参照为初始本金，净收益与回撤均为零。合成价格生成器没有预设正漂移。",
        f"标准费下，规则在 {control['rule']['below_cash']}/12 条路径低于现金。"
        f"模型有 {control['model']['above_cash']} 条高于现金，{control['model']['equal_cash']} 条持平，"
        f"{control['model']['below_cash']} 条低于现金。双倍费结果同样为 "
        f"{cash['stress']['model']['above_cash']} / {cash['stress']['model']['equal_cash']} / "
        f"{cash['stress']['model']['below_cash']}。",
        f"模型平均目标仓位的路径中位数为 {pct(control['model']['median_target'])}，"
        f"规则为 {pct(control['rule']['median_target'])}。实际持仓日中位数分别为 "
        f"{int(control['model']['median_exposure_days'])} 和 {int(control['rule']['median_exposure_days'])} 日。"
        "这轮领先首先体现为极低的持仓暴露。主动择时收益还要看超过现金的幅度和真实窗口。", "",
        "## 合成账户结果", "",
        "每类三条新种子路径，每条 200 个验证交易日。下表为各情景三个种子的中位数。"
        "换手列以初始权益为单位，双向成交额均计入。", "",
        "| 情景 | 单侧费用 | 净年化 规则 / 模型 | MDD 规则 / 模型 | Calmar 规则 / 模型 | 换手倍数 规则 / 模型 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for regime in SCENARIOS:
        for fee, text in (("standard", "0.1%"), ("stress", "0.2%")):
            a, b = (aggregate_results[regime][fee][side] for side in ("rule", "model"))
            out.append(f"| {NAMES[regime]} | {text} | {pct(a['annual_return'])} / {pct(b['annual_return'])} | "
                f"{pct(a['maximum_drawdown'])} / {pct(b['maximum_drawdown'])} | "
                f"{numeric(a['calmar'])} / {numeric(b['calmar'])} | {a['turnover']:.2f} / {b['turnover']:.2f} |")
    out.extend(["", "## 冷读复核及真实验证", "",
        f"重新认证了 {checked['synthetic_accounts']} 个合成账户的输入与账本，"
        f"逐次重算 {checked['model_decisions']:,} 个模型动作。训练阶段耗时 {trained['seconds']:.1f} 秒，"
        f"合成阶段含发布耗时 {synthetic['seconds']:.1f} 秒。", "",
        f"策略在 `{frozen['frozen_at_utc']}` 封存。当前本地真实 MU 和 SOXX 的准备快照仅至 2026-10-30。"
        "正式真实对照从封存后首个完整交易日开始，累积 252 个交易日。"
        "源数据到齐后，按事前方案用 `src/run.py real --real-manifest` 与认证后的准备快照重放。"
        "该清单提供 prepared、source、history_start、end。合成结果只支持情景层面的判断。", "",
        "[事前方案](protocols/plan.md) · [模型封存](others/freeze.json) · [逐路径结果](others/synthetic.json)"
        " · [汇总和校验](others/summary.json)", ""])
    return "\n".join(out)


def restore():
    weights = read(WORK / "others/fitted.json")["model"]
    archived = read(WORK / "others/freeze.json")
    LOCAL.mkdir(parents=True, exist_ok=True)
    stage_source(LOCAL / "fitted", {key: weights[key] for key in ("mean", "scale", "weight", "intercept")})
    candidate = learned_candidate(baseline(), LOCAL / "fitted", "C9701", -1)
    assert candidate.content_identity.content_sha256 == archived["content_sha256"]
    copyfile(WORK / "others/freeze.json", LOCAL / "freeze.json")
    copyfile(WORK / "others/fitted.json", LOCAL / "fitted.json")


def main():
    base = baseline()
    ctx, exp = setup(ProviderConfig(bindings={}, equity_bindings={}), base.definition)
    trained, synthetic, frozen = (read(LOCAL / name) for name in ("fitted.json", "synthetic.json", "freeze.json"))
    candidate = learned_candidate(base, LOCAL / "fitted", "C9701", -1)
    assert candidate.definition.source_sha256 == frozen["source_sha256"]
    assert candidate.content_identity.content_sha256 == frozen["content_sha256"]
    checked, flows, choices, accounts = audit(ctx.repository.root, trained, synthetic, base, frozen)
    aggregate_results = aggregate(synthetic)
    output = WORK / "others"
    for name in ("fitted.json", "synthetic.json", "freeze.json"):
        copyfile(LOCAL / name, output / name)
    summary = {"checked": checked, "target_transitions": flows, "action_counts": choices,
               "regimes": aggregate_results, "cash_control": cash_comparison(synthetic),
               "real_validation": "PENDING_FULL_POST_LOCK_WINDOW"}
    save(output / "summary.json", summary)
    pending = material(ctx, exp, output / "freeze.json", "sealed-policy-and-validation-start")
    result = material(ctx, exp, output / "summary.json", "end-to-end-synthetic-summary")
    refs = tuple(d.EvidenceRef.from_dict(raw) for raw in (trained["input_evidence"],
        frozen["model_evidence"], synthetic["manifest_evidence"], pending, result))
    text = report(checked, flows, choices, aggregate_results, trained, synthetic, frozen)
    draft = WORK / "report.md"
    pointer = output / "publication.json"
    previous = d.EvidenceRef.from_dict(read(pointer)["report"]) if pointer.exists() else None
    draft.write_text(text, encoding="utf-8", newline="\n")
    snapshot = publish_evidence(ctx, d.ExperimentReportWrite(exp,
        sha256(draft.read_bytes()).hexdigest(), d.ExperimentOutcome.INCOMPLETE, refs + accounts, previous))
    check = validate_experiment(ctx.repository, d.ExperimentValidationRequest(
        exp, d.ExperimentValidationScope.REPORT_PUBLICATION))
    assert check.status.value == "PASS", check.issues
    save(output / "publication.json", {"report": snapshot.to_dict(), "report_validation": check.status.value})
    print("REPORT PASS", encode(checked), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore-frozen", action="store_true")
    restore() if parser.parse_args().restore_frozen else main()
