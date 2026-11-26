"""Publish the assessment with the equivalence evidence linking the TDR adapter to C8211."""

from hashlib import sha256
from zipfile import ZipFile, ZIP_DEFLATED
import numpy as np
import strategy_evaluator as se
from strategy_evaluator import research_models as m
from strategy_evaluator.performance_assessment import (
    CandidatePerformanceAssessmentRequest,
    ParameterPerformanceEvidence,
)
from strategy_manager import CandidateEvidence, freeze_contracts as f
from czsc_trader.application import (
    assemble_delivery,
    publish_evidence,
    validate_delivery,
    validate_experiment,
    record_research_decision,
)
from czsc_trader.research_tools.experiment_artifacts import ExperimentReportSnapshot
from experiment import EXP, OUT, ROOT, SCRATCH, ProviderConfig, baseline, setup, d, read, save
from phase4_accounts import FOLDER
from phase4_statistics import BATCH, read_account, targets

asref = d.EvidenceRef.from_dict


def axis_responses(state):
    from collections import Counter

    _, center, _ = read_account(state["fixed"]["adapter"]["account"])

    def fill_signatures(run):
        return Counter((r["executed_at"], r["side"], r["quantity"], r["price"]) for r in run["fills"])

    original_fills = fill_signatures(center)
    responses = []
    for row in state["neighbors"].values():
        moved = [p for p in row["point"]["values"] if p["value"] != 1.0]
        if len(moved) != 1:
            continue
        _, run, _ = read_account(row["account"])
        matched = sum((original_fills & fill_signatures(run)).values())
        changed = 0
        for a, b in zip(center["decisions"], run["decisions"], strict=True):
            assert a["execution_start"] == b["execution_start"]
            changed += a["target"] != b["target"]
        responses.append(
            dict(
                axis=moved[0]["name"],
                scale=moved[0]["value"],
                changed_targets=changed,
                fills=len(run["fills"]),
                exact_center_fills_matched=matched,
                nar=row["nar"],
                mdd=row["mdd"],
            )
        )
    assert len(responses) == 8
    return responses


def assessment(state):
    standard, stress = (
        read_account(state["fixed"][name]["account"], facts=True) for name in ("adapter", "adapter_stress")
    )
    planref = asref(state["plan"])
    plan = d.ParameterEvaluationPlan.from_dict(read(planref.resolve(ROOT)))
    design = plan.design
    assert design.center == standard.candidate == stress.candidate
    pairs = sorted(state["neighbors"].values(), key=lambda v: v["point"]["point_index"])
    params = tuple(ParameterPerformanceEvidence.from_dict(v["facts"]) for v in pairs)
    assert tuple(p.parameter_point.point_index for p in params) == design.point_indices and len(params) == 80
    assert all(p.result_sha256 == v["account"]["sha256"] for p, v in zip(params, pairs, strict=True))
    protocol = m.CalmarSelfCheckProtocol(
        "s019-c8211-phase4",
        standard.window_id,
        standard.scenario_id,
        stress.scenario_id,
        252,
        21,
        m.QuantileMethod.LINEAR,
        1,
        10000,
        21,
        20261110,
        1e-8,
        design.protocol,
        frequency_min_closed_cycles=3,
    )
    links = tuple(
        m.PerturbationLink(p.parent, p.candidate, 1.0, p.derivation_sha256, p.parameter_point) for p in params
    )
    base = m.CandidateAssessmentRequest(
        (standard.candidate,), protocol, links, (standard, stress), parameter_designs=(design,)
    )
    request = CandidatePerformanceAssessmentRequest(base, params)
    panel = se.assess_candidates(request)
    ms = (*m.CALMAR_PARETO_METRICS, *m.CALMAR_V2_WITHIN_LAYER_METRICS, m.ResearchMetric.FREQUENCY_MEDIAN)
    policy = m.ComparisonPolicy(
        "s019-c8211-diagnostics",
        tuple(
            m.MetricBinSpec(
                k,
                1.0 if k is m.ResearchMetric.FREQUENCY_MEDIAN else 0.0001,
                0.0,
                m.BinRounding.NEAREST_HALF_EVEN,
            )
            for k in ms
        ),
        m.ParetoBasis.RAW,
        m.MissingEvidencePolicy.REQUIRE_COMPLETE,
        formula_version="research-ranking-v6",
    )
    contract = m.DeclaredPointSetComparisonContract(
        design.construction_sha256, m.CommonNeighborhoodComparisonContract(se.RelativeChangeLimit(0.05), ())
    )
    compare = m.CalmarComparisonRequest((standard.candidate,), targets(), panel, policy, (design,), contract)
    compared = se.compare_candidates(compare)
    (row,) = compared.rows
    (joint,) = (c for c in row.target_checks if hasattr(c, "joint_passes"))
    passes = sum(v["nar"] >= 0.50 and v["calmar"] >= 4.5 and v["mdd"] <= 0.9 * v["bench_mdd"] for v in pairs)
    worst = max(pairs, key=lambda v: v["mdd"])
    expected = passes >= 64 and worst["mdd"] <= 0.25
    assert joint.valid_points == 80 and joint.minimum_joint_passes == 64 and joint.joint_passes == passes
    assert expected == (joint.status is m.TargetCheckStatus.PASSED)
    assert all(check.status is not m.TargetCheckStatus.INDETERMINATE for check in row.target_checks)
    result = dict(
        status=row.acceptance_status.value,
        checks={c.target.target_id: c.status.value for c in row.target_checks},
        joint_pass=passes,
        required=64,
        total=80,
        risk_fail=sum(v["mdd"] > 0.25 for v in pairs),
        nar_min=min(v["nar"] for v in pairs),
        nar_q10=float(np.quantile([v["nar"] for v in pairs], 0.1)),
        mdd_q90=float(np.quantile([v["mdd"] for v in pairs], 0.9)),
        mdd_max=worst["mdd"],
        calmar_min=min(v["calmar"] for v in pairs),
        worst_point=worst["point"],
        root="C8211",
        technical_center=standard.candidate.to_dict(),
        request_sha256=request.sha256,
        panel_sha256=panel.sha256,
        axis_responses=axis_responses(state),
    )
    return request, panel, compare, compared, result


def interval(b, k):
    delta = b[k]
    mult = 1 if k == "calmar" else 100
    return f"{mult * delta['point_difference']:+.2f} [{mult * delta['lower_95']:+.2f}, {mult * delta['upper_95']:+.2f}]"


def report(a, r, t, fwd, sel):
    stress = a["fixed"]["stress"]["metrics"]
    center = read(OUT / "accounts.json")["C8211"]
    n = t["concentration"]
    sel = sel["result"]
    judgment = "通过" if r["status"] == "PASSED" else "未通过"
    lines = [
        "# S019 学习候选 C8211 阶段四自检",
        "",
        f"阶段四正式硬门{judgment}。历史参数扰动和费用压力检验的是在已见行情上的局部稳定性。"
        "跨年重训后，连续四个年度的净收益均低于各自同期 MU 买持，四次 Calmar 均低于 5。建议保留研究记录，暂缓阶段五。",
        "",
        "## 身份与硬门",
        "",
        "对象为 CANDIDATES/9 唯一候选 C8211。四组倍率接口使用技术中心 C8250。倍率全为 1 时，标准和压力费用下分别逐条与原版核对。"
        f"标准费用下核对 {a['equivalence']['decisions']:,} 次决策、{a['equivalence']['fills']} 笔成交及 1212 个日末账户，均一致。"
        "四组 80 点以用户确认的同组联动口径运行；组内独立变动与重训的风险需另行解释。",
        "",
        "| 场景 | 净年化 | 日终最大回撤 | 净 Calmar | 滚动60日闭合中位数 | 至少三次覆盖率 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, s in (("标准每侧 0.1%", center), ("压力每侧 0.2%", stress)):
        lines.append(
            f"| {name} | {s['annual']:.2%} | {s['drawdown']:.2%} | {s['calmar']:.2f} | {s['frequency']:.0f} | {s['coverage']:.2%} |"
        )
    lines += [
        "",
        f"压力同费用买持回撤 {stress['benchmark_drawdown']:.2%}。手续费翻倍后净年化减少 {(center['annual'] - stress['annual']) * 100:.2f} 个百分点。"
        f"局部联合条件通过 {r['joint_pass']}/80，至少需要 64 点；绝对回撤超限 {r['risk_fail']} 点。"
        f"邻域最低年化 {r['nar_min']:.2%}、净年化 Q10 {r['nar_q10']:.2%}、回撤 Q90 {r['mdd_q90']:.2%}、最大回撤 {r['mdd_max']:.2%}、最低 Calmar {r['calmar_min']:.2f}。",
        "",
        "## 时间稳健性与按年重新训练",
        "",
        "同窗列用完整开发窗拟合好的 C8211，在同一连续账户内按年切分；次年检验列每年用同一训练配置，只使用截至上年底的已结算标签，从十万美元空仓启动。"
        "2025、2026 复用既有早期拟合账户，2023、2024 各新增一个。2026 截至 10 月 30 日。",
        "",
        "| 观察年 | 完整窗拟合的区间收益 | 往年拟合的区间收益 | 同起点 MU 买持 | 往年拟合的回撤 | 往年拟合的 Calmar |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    lines.append(f"| 2022 | {t['years'][0]['metrics']['C8211']['total']:.2%} | 首个训练年 | — | — | — |")
    for yr, test in zip(t["years"][1:], fwd["years"], strict=True):
        lines.append(
            f"| {test['year']} | {yr['metrics']['C8211']['total']:.2%} | {test['model']['total']:.2%} | "
            f"{test['buyhold']['total']:.2%} | {test['model']['mdd']:.2%} | {test['model']['calmar']:.2f} |"
        )
    lines += [
        "",
        "完整窗模型的 46 个滚动一年窗口（252 日、步长 21 日）中，相对 MU 买持和固定 S018-v1 的净年化、Calmar 落后次数均为 0，最长连续落后均为 0。"
        "这些窗口相互重叠，所覆盖的行情都用于模型训练。"
        f"四个时间外年度拼接共 {fwd['days']} 日，模型净年化 {fwd['model']['nar']:.2%}、回撤 {fwd['model']['mdd']:.2%}、Calmar {fwd['model']['calmar']:.2f}；"
        f"同起点逐年重置的买持分别为 {fwd['buyhold']['nar']:.2%}、{fwd['buyhold']['mdd']:.2%}、{fwd['buyhold']['calmar']:.2f}。"
        "这组数字是年度重置账户日收益的拼接，年末不模拟跨年清仓费用，配置选型见过这些年度。",
        "",
        "## 收益集中性与统计不确定性",
        "",
        f"中心 {n['closed']} 个闭合周期中 {n['profitable']} 个盈利。按美元正闭合净盈利计，最大一笔占 {n['top_one']:.2%}，前五笔占 {n['top_five']:.2%}，最大一笔于 {n['max_exit'][:10]} 退出。"
        "美元贡献受后期复利资金规模影响。",
        "",
        "配对平稳区块重抽样共 10000 次，平均块长 21 个交易日。以下为差值及 95% 百分位区间。年化差和回撤改善以百分点计，回撤改善为正表示模型回撤较小。",
        "",
        "| 比较 | 净年化差 | 回撤改善 | Calmar 差 |",
        "|---|---:|---:|---:|",
    ]
    for name, b in [
        ("同窗 C8211 对 MU", t["bootstrap"]["MU"]),
        ("同窗 C8211 对 S018-v1", t["bootstrap"]["S018-v1"]),
        ("年度重训对同期 MU", fwd["bootstrap"]),
    ]:
        lines.append(
            "| " + " | ".join([name, *[interval(b, k) for k in ("cagr", "max_drawdown", "calmar")]]) + " |"
        )
    absolute = read(FOLDER / "absolute.json")
    center_ci = absolute["C8211"]["calmar"]
    forecast_ci = absolute["ANNUAL-FIT-RESET"]["calmar"]
    lines += [
        "",
        f"补充按相同块长估计绝对 Calmar 的 95% 区间。同窗中心为 [{center_ci['lower_95']:.2f}, {center_ci['upper_95']:.2f}]，"
        f"年度重训路径为 [{forecast_ci['lower_95']:.2f}, {forecast_ci['upper_95']:.2f}]。前者的区间下限高于门槛 5，后者的区间上限低于 5。"
        "该估计针对已观测日收益与约定重抽样方法，不能据此给出未来过门概率。",
        "",
        "同窗相对收益差与 Calmar 差的区间均高于零。年度重训样本中，两项差值区间均跨零。重抽样保留短期相关性，条件于既有模型和已见行情，无法消除全窗拟合偏差。"
        "年度版本是同一学习方法在不同截止日学到的不同参数；年度重置也改变了持仓起点。",
        "",
        f"对 EX061 预先声明的四种完整窗配置，逐年先过六门再按未舍入净年化选择；{sel['planned_windows']} 对年度中 {sel['selected_windows']} 对选出候选，"
        f"{sel['no_eligible_windows']} 对没有合格候选，选中后的下一年 {sel['passed_observations']} 次过门、{sel['failed_observations']} 次未过。"
        "四种配置的权重都见过下一年，故该统计只描述已拟合配置的排序稳定性。此前对奖励、特征和模型族的自适应选择造成的完整偏差未估计。",
        "",
        "## 研究判断",
        "",
        "同窗优势跨年份存在，四组小幅扰动和交易成本变化的结果需与训练时间隔离的证据一起阅读。"
        "在进入技术检验前，优先核对模型在只用往年训练时的仓位与收益来源，或预先锁定配置、参数和样本后再取得真正前瞻证据。",
    ]
    lines += [
        "",
        "## 八个单组端点的交易反应",
        "",
        "每次只移动一组，其余三组保持中心。目标变化数逐个对齐 15,702 个决策时点，成交匹配按执行时刻、方向、数量和价格核对。中心有 572 笔成交。",
        "",
        "| 参数组 | 倍率 | 目标仓位有变化的时点 | 成交笔数 | 与中心完全匹配的成交 | 净年化 | 最大回撤 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    names = dict(
        return_threshold="收益阈值",
        activity_threshold="波动与量能阈值",
        clock_threshold="时点阈值",
        leaf_utility="叶效用",
    )
    for row in sorted(r["axis_responses"], key=lambda x: (x["axis"], x["scale"])):
        lines.append(
            f"| {names[row['axis']]} | {row['scale']:.2f} | {row['changed_targets']} | {row['fills']} | "
            f"{row['exact_center_fills_matched']} | {row['nar']:.2%} | {row['mdd']:.2%} |"
        )
    return "\n".join(lines) + "\n"


def main():
    ctx, _ = setup(ProviderConfig(bindings={}, equity_bindings={}), baseline().definition)
    repo = ctx.repository
    exp = d.ExperimentRef.from_dict(read(EXP / "experiment.json"))
    pointer = OUT / "publication.json"
    info = read(pointer)
    if "phase4_delivery" in info:
        receipt = d.DeliveryReference.from_dict(info["phase4_delivery"])
        checked = validate_delivery(repo, receipt, scope=d.DeliveryValidationScope.INTEGRITY)
        valid = validate_experiment(
            repo, d.ExperimentValidationRequest(exp, d.ExperimentValidationScope.REPORT_PUBLICATION)
        )
        assert checked.status is valid.status is d.ValidationStatus.PASS
        print("VERIFIED_EXISTING", receipt.content_sha256)
        return
    state = read(FOLDER / "accounts.json")
    request, panel, compare, compared, result = assessment(state)
    time = read(FOLDER / "time_statistics.json")
    fw = read(FOLDER / "forward.json")
    sel = read(FOLDER / "selection.json")
    text = report(state, result, time, fw, sel)
    out = FOLDER / "report.md"
    out.write_text(text, encoding="utf-8", newline="\n")
    save(FOLDER / "checks.json", result)

    def material(path, name, mime):
        return publish_evidence(
            ctx, d.MaterialEvidenceWrite(exp, name, path.read_bytes(), mime, path.suffix[1:])
        )

    protocol = material(EXP / "protocols/phase4.md", "phase4-c8211-protocol", "text/markdown")
    approval_text = "用户批准 C8211 进入阶段四，并确认「沿用当前分支，批准 80 点分组检验」。"
    approval = publish_evidence(
        ctx,
        d.MaterialEvidenceWrite(exp, "phase4-c8211-approval", approval_text.encode(), "text/plain", "txt"),
    )
    previous = BATCH / "deliveries/CANDIDATES/9/receipt.json"
    decision = record_research_decision(
        repo,
        f.ResearchDecision(
            "S019-C8211-STAGE4-APPROVE-20261126",
            "S019",
            f.DecisionAction.APPROVE,
            f.StageAdvanceSubject(
                CandidateEvidence(
                    previous.relative_to(ROOT).as_posix(), sha256(previous.read_bytes()).hexdigest()
                ),
                "ASSESSMENT",
            ),
            CandidateEvidence(approval.resolve(ROOT).relative_to(ROOT).as_posix(), approval.sha256),
            approval_text,
        ),
    )
    save(FOLDER / "decision.json", decision.to_dict())
    source = SCRATCH / "phase4_sources.zip"
    with ZipFile(source, "w", ZIP_DEFLATED) as archive:
        for path in sorted((EXP / "src").glob("*.py")):
            archive.write(path, "src/" + path.name)
        for cid in ("C8211", "C8250", "C8231", "C8232"):
            for name in ("policy.py", "weights.py"):
                archive.write(SCRATCH / cid / name, cid + "/" + name)
    archive = material(source, "phase4-c8211-sources", "application/zip")
    files = tuple(
        material(FOLDER / (k + ".json"), "phase4-c8211-" + k, "application/json")
        for k in ("accounts", "time_statistics", "forward", "selection", "checks", "decision", "absolute")
    )
    report_ref = material(out, "phase4-c8211-conclusions", "text/markdown")
    plan = asref(state["plan"])
    refs = tuple(
        dict.fromkeys(
            (
                protocol,
                approval,
                archive,
                report_ref,
                *files,
                plan,
                asref(time["center"]),
                asref(time["s018"]),
                *(asref(v["account"]) for v in state["fixed"].values()),
                *(asref(v["account"]) for v in state["neighbors"].values()),
                *(asref(v["account"]) for v in fw["years"]),
                *(
                    asref(v["account"])
                    for k, v in read(OUT / "accounts.json").items()
                    if k.startswith("C821")
                ),
            )
        )
    )
    candidates = d.DeliveryReceipt.from_dict(read(previous)).reference
    mandate = d.DeliveryReceipt.from_dict(read(BATCH / "deliveries/MANDATE/2/receipt.json")).reference
    payload = d.CandidateAssessmentDelivery(
        candidates,
        mandate,
        request,
        panel,
        compare,
        compared,
        tuple(d.TargetMandateBinding(t.target_id, "targets") for t in compare.targets.requirements),
        "frequency-days",
        "m30-benchmark",
        "依据跨年训练证据，建议暂缓进入阶段五。",
        (files[2],),
        ("阶段五由用户决定。",),
        parameter_plans=(plan,),
    )
    deliver = assemble_delivery(
        repo,
        d.DeliveryDefinition(
            d.ResearchBatchRef("S019"),
            d.DeliveryStage.ASSESSMENT,
            4,
            (candidates, mandate),
            schema_version=15,
        ),
        d.DeliveryContent(payload, d.DeliveryStatus.COMPLETE, (), (), report=text, evidence=refs),
    )
    checked = validate_delivery(repo, deliver.receipt.reference, scope=d.DeliveryValidationScope.INTEGRITY)
    assert checked.status is d.ValidationStatus.PASS, checked.issues
    save(FOLDER / "receipt.json", deliver.receipt.to_dict())
    receipt = material(FOLDER / "receipt.json", "phase4-c8211-receipt", "application/json")
    oldref = asref(info["report"])
    prior = ExperimentReportSnapshot.from_dict(read(oldref.resolve(ROOT)))
    main_report = EXP / "report.md"
    appendix = (
        "\n\n## C8211 阶段四自检\n\n"
        + text.split("\n\n")[1]
        + " [完整自检](others/phase4/report.md) · [正式交付](../../deliveries/ASSESSMENT/4/report.md)\n"
    )
    main_report.write_text(prior.report.rstrip() + appendix, encoding="utf-8", newline="\n")
    published = publish_evidence(
        ctx,
        d.ExperimentReportWrite(
            exp,
            sha256(main_report.read_bytes()).hexdigest(),
            d.ExperimentOutcome.COMPLETED,
            tuple(dict.fromkeys((*prior.evidence, *refs, receipt))),
            oldref,
        ),
    )
    valid = validate_experiment(
        repo, d.ExperimentValidationRequest(exp, d.ExperimentValidationScope.REPORT_PUBLICATION)
    )
    assert valid.status is d.ValidationStatus.PASS, valid.issues
    save(
        pointer,
        {
            **info,
            "report": published.to_dict(),
            "report_validation": valid.status.value,
            "phase4_delivery": deliver.receipt.reference.to_dict(),
            "phase4_validation": checked.status.value,
        },
    )
    print("STAGE4_PUBLISHED", result["status"], result["joint_pass"], result["mdd_max"], flush=True)


if __name__ == "__main__":
    main()
