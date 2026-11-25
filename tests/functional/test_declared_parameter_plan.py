# Risk ownership: TDR-14
"""Declared execution plans prepare and bind only the requested points."""
from dataclasses import replace
import json

import pytest

from czsc_trader.application import publish_evidence
from czsc_trader.research_tools import (
    MaterialEvidenceWrite, ParameterEvaluationPlan, build_assessment_evidence,
)
from czsc_trader.research_tools.parameter_evaluation import _plan_child
from strategy_evaluator import (
    AssessmentCandidate, DeclaredParameterPointSet, ParameterNeighborhoodRequest,
)
from strategy_evaluator import parameter_neighborhood
from strategy_evaluator.parameter_neighborhood import NamedParameterValue

from equity_parameter_support import equity_plan


def test_TDR_14_C04_declared_plan_covers_only_selected_points_and_binds_without_publication(tmp_path):
    with equity_plan(tmp_path) as (context, center, source, reference, children, execution):
        request = ParameterNeighborhoodRequest(source.design.center, source.design.protocol, source.design.space)
        values = source.design.points[1].values
        selected = DeclaredParameterPointSet.from_points(request, (values,), "d" * 64,
                                                         feasibility=lambda point: True)
        index, = selected.point_indices
        child = context.evaluation.prepare(replace(children[1].request, lineage=None), execution=execution)
        plan = ParameterEvaluationPlan.create(selected, center, (child,),
            mapping_evidence=source.mapping_evidence, feasibility_evidence=source.feasibility_evidence,
            dataflows=context.data, execution=execution)
        assert len(plan.children) == 1 < source.design.point_count
        assert _plan_child(plan, index).candidate.candidate_id == f"{child.candidate.strategy_id}-{child.candidate.candidate_id}"
        assert ParameterEvaluationPlan.from_dict(plan.to_dict()) == plan
        bound = plan.bind_point(reference, index, child, execution=execution)
        assert bound.request.lineage.parameter_binding.point == selected.bind_point(index)
        with pytest.raises(ValueError, match="point index"):
            plan.bind_point(reference, 1, child, execution=execution)


def test_TDR_14_X01_boolean_index_cannot_select_integer_key():
    from types import SimpleNamespace
    child = object()
    plan = SimpleNamespace(_children_by_point={1: child})
    with pytest.raises(ValueError, match="point index"):
        _plan_child(plan, True)


def test_twenty_axes_bind_only_declared_accounts_and_verify_runtime_payload(tmp_path, monkeypatch):
    with equity_plan(tmp_path) as (context, original, prior, _, _, execution):
        def unexpected(*args, **kwargs):
            pytest.fail("declared coordinates must not enumerate the source grid")

        monkeypatch.setattr(parameter_neighborhood, "_enumerate_domain", unexpected)
        prototype, = prior.design.space.axes
        axis_names = ("threshold", *(f"weight_{i}" for i in range(19)))
        axes = tuple(replace(prototype, name=name, payload_path=(name,)) for name in axis_names)
        center_definition = replace(original.candidate.definition,
            parameters_json=json.dumps(dict.fromkeys(axis_names, 10.0)),
            parameter_schema_json=json.dumps(dict.fromkeys(axis_names, {"type": "number"})))

        def prepare(candidate_id, definition):
            request = replace(original.request, candidate=replace(original.candidate,
                candidate_id=candidate_id, definition=definition))
            return context.evaluation.prepare(request, execution=execution)

        center = prepare("C0010", center_definition)
        geometry = ParameterNeighborhoodRequest(AssessmentCandidate("S999-C0010",
            center_definition.content_identity.content_sha256), prior.design.protocol,
            replace(prior.design.space, axes=axes))
        points = tuple(tuple(NamedParameterValue(axis.name, axis.legal_choices[option]) for axis in axes)
                       for option in (1, 2))
        selected = DeclaredParameterPointSet.from_points(geometry, points, "d" * 64,
                                                         feasibility=lambda values: True)

        children = tuple(prepare(f"C00{index}", replace(center_definition,
            parameters_json=json.dumps({value.name: value.value for value in point})))
            for index, point in enumerate(points, 11))

        def plan_for(proposed):
            return ParameterEvaluationPlan.create(selected, center, proposed,
                mapping_evidence=prior.mapping_evidence, feasibility_evidence=prior.feasibility_evidence,
                dataflows=context.data, execution=execution)

        with pytest.raises(ValueError, match="candidate parameters differ from declared point"):
            plan_for(tuple(reversed(children)))
        altered = json.loads(children[0].candidate.definition.parameters_json)
        altered["threshold"] = 10.0
        wrong = prepare("C0013", replace(center_definition, parameters_json=json.dumps(altered)))
        with pytest.raises(ValueError, match="candidate parameters differ from declared point"):
            plan_for((wrong, children[1]))

        plan = plan_for(children)
        assert selected.point_indices == ((3 ** 20 - 1) // 2, 3 ** 20 - 1)
        assert ParameterEvaluationPlan.from_dict(plan.to_dict()) == plan
        reference = publish_evidence(context, MaterialEvidenceWrite(center.experiment, "sparse-plan",
            json.dumps(plan.to_dict()).encode(), "application/json", "json"), execution=execution)
        bound = tuple(plan.bind_point(reference, index, child, execution=execution)
                      for index, child in zip(selected.point_indices, children, strict=True))
        outcomes = context.evaluation.evaluate_many(bound, execution=execution)
        for item, outcome, point_id, threshold in zip(bound, outcomes, selected.point_indices,
                                                       (9.5, 10.5), strict=True):
            assert outcome.result is not None, outcome.error
            facts, = build_assessment_evidence(item, outcome.result, execution=execution)
            assert facts.parameter_point == selected.bind_point(point_id)
            artifact = next(art for art in outcome.result.artifacts if art.kind == "equity_account")
            decision = json.loads(artifact.content)["run"]["decisions"][0]
            assert decision["target"] == float(threshold <= 10.0)
