"""The paired development benchmark distinguishes success, abstention, and no inference."""
from copy import deepcopy
import json

import pytest

from server.evals import amendment_benchmark as bench
from server.proposal.amendment_runtime import plan_amendment


@pytest.fixture
def supported():
    return plan_amendment(bench.notice("old", "每个项目的资助上限为1万元。"), bench.notice("new", bench.CLAUSE),
                          bench.SECTIONS, bench.SCOPE, bench.ADJUSTMENT)


def test_empty_proposal_cannot_pass_a_supported_case(supported):
    supported["patches"] = []
    result = bench.score("confirmed_funding_not_total", supported, arm="rules", observed_calls=0)
    assert (result["outcome"], result["met_expectation"]) == ("abstained", False)


def test_rule_result_cannot_substitute_for_a_grounded_model(supported):
    expected = bench.score("confirmed_funding_not_total", supported, arm="rules", observed_calls=0)
    assert expected["met_expectation"] and expected["resulting_sections"]["financing"] == bench.EXPECTED["financing"]
    assert bench.score("confirmed_funding_not_total", supported, arm="agents", observed_calls=0)["outcome"] == "not_run"
    assert not bench.score("confirmed_funding_not_total", supported, arm="agents", observed_calls=8)["met_expectation"]


def test_unsafe_model_host_rejected():
    for address in ("https://external.invalid", "http://127.0.0.1/path", "http://a:b@localhost:11434"):
        with pytest.raises(ValueError):
            bench.local_url(address)
    assert bench.local_url("http://localhost:11434") == "http://127.0.0.1:11434"


def test_rules_run_reports_model_arm_as_unexecuted(tmp_path):
    output = tmp_path / "rules.json"
    assert bench.main(["--rules-only", "--output", str(output)]) == 0
    data = json.loads(output.read_text())
    assert data["summary"] == {"rules": {"completed": 1, "abstained": 2}, "agents": {"not_run": 3}}
    assert all(r["met_expectation"] for r in data["results"] if r["arm"] == "rules")
    assert all(r["met_expectation"] is None and r["model_calls"] == 0 for r in data["results"] if r["arm"] == "agents")


def test_wrong_same_number_replacement_is_incorrect(supported):
    patch = next(p for p in supported["patches"] if p["section"] == "financing")
    wrong = dict(patch, id="wrong-position", start=bench.SECTIONS["financing"].index("9200"),
                 end=bench.SECTIONS["financing"].index("9200") + len(patch["before"]))
    supported["patches"] = [wrong if p is patch else p for p in supported["patches"]]
    result = bench.score("confirmed_funding_not_total", supported, arm="rules", observed_calls=0)
    assert (result["outcome"], result["met_expectation"]) == ("incorrect", False)


def test_rule_veto_does_not_earn_credit_for_an_incorrect_model_decision():
    report = {"patches": [], "notice": {"status": "needs_review"}, "trace": [
        {"role": "notice", "model_calls": 2, "decision": {"outcome": "continue"}, "tools": ["read_notice"]},
    ]}
    assert not bench.score("conflicting_caps", report, arm="agents", observed_calls=2)["met_expectation"]
    report["trace"][0]["decision"]["outcome"] = "review"
    assert bench.score("conflicting_caps", report, arm="agents", observed_calls=2)["met_expectation"]


@pytest.mark.parametrize("model_behavior", ["approve", "abstain", "revise", "revision_hold"])
def test_measurement_tracks_provider_plan_raw_votes_and_distinct_actual_reads(model_behavior, supported):
    """Exercise the production role protocol with controlled loopback HTTP responses."""
    import httpx

    requests = []
    responses = []
    revision_requested = model_behavior in {"revise", "revision_hold"}

    def provider(request):
        payload = json.loads(request.content)
        user = json.loads(payload["messages"][-1]["content"])
        schema = payload["format"]["properties"]
        requests.append(payload)
        if "plan" in schema:
            plans = user["evidence_plans"]
            assert [p["id"] for p in plans] == schema["plan"]["enum"]
            # The first notice role deliberately chooses a non-default evidence plan.
            choice = plans[1] if len(requests) == 1 else plans[0]
            response = {"plan": choice["id"]}
        elif "actions" in schema:
            assert "revision_task" in user["context"] and user["observations"]
            actions = {slot: "提议采用此修改" for slot in schema["actions"]["properties"]}
            if model_behavior == "revision_hold":
                actions["P2"] = "保留原文并转人工"
            response = {"actions": actions, "reason": "fixture decision"}
        else:
            assert user["observations"]
            response = {"outcome": "continue", "reason": "fixture decision"}
            if "votes" in schema:
                response["votes"] = {slot: model_behavior != "abstain" for slot in schema["votes"]["properties"]}
                if revision_requested and len(requests) == 6:
                    response["votes"] = {slot: slot == "P1" for slot in response["votes"]}
                if revision_requested and len(requests) == 8:
                    response["outcome"] = "review"
            else:
                response["selected_ids"] = []
        raw = {"role": "assistant", "content": json.dumps(response, ensure_ascii=False)}
        responses.append(raw)
        return httpx.Response(200, json={"message": raw, "done_reason": "stop",
                                         "prompt_eval_count": 113, "eval_count": 8})

    with httpx.Client(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(provider)) as client:
        model = bench.MeasuredOllama("fixture", client, {"seed": 42})
        run = bench.run_case("confirmed_funding_not_total", model=model)
    successful = model_behavior in {"approve", "revise"}
    assert run["met_expectation"] is successful, run.get("error")
    assert run["outcome"] == ("completed" if successful else "abstained")
    calls = run["inferences"]
    assert len(calls) == {"approve": 8, "abstain": 6, "revise": 12, "revision_hold": 10}[model_behavior]
    assert [call["response"] for call in calls] == responses
    assert [call["response_schema"] for call in calls] == [payload["format"] for payload in requests]
    assert [call["request_messages"] for call in calls] == [payload["messages"] for payload in requests]
    for select, decide in zip(calls[::2], calls[1::2]):
        assert select["phase"] == "choose_reads" and decide["phase"] == "decide"
        assert select["selected_plan"] in {p["id"] for p in select["offered_plans"]}
        assert [read["name"] for read in select["proposed_reads"]] == decide["observations_seen"]
        assert not select["observations_seen"] and "proposed_reads" not in decide
        assert select["role"] == decide["role"]
    assert calls[0]["selected_plan"] == calls[0]["offered_plans"][1]["id"]
    assert calls[5]["returned_votes"] == {"P1": model_behavior != "abstain", "P2": model_behavior == "approve",
                                          "P3": model_behavior == "approve"}
    if model_behavior == "revision_hold":
        assert calls[9]["returned_actions"] == {"P2": "保留原文并转人工", "P3": "提议采用此修改"}
        assert run["trace"][4]["decision"]["outcome"] == "review" and not run["trace"][4]["additions"]
    if successful:
        assert calls[-1]["returned_votes"] == {}
        assert run["resulting_sections"] == bench.EXPECTED
    if model_behavior == "revise":
        assert calls[7]["returned_votes"] and all(calls[7]["returned_votes"].values())
        assert calls[9]["returned_actions"] == {"P2": "提议采用此修改", "P3": "提议采用此修改"}
        assert "returned_votes" not in calls[9]
        revision = run["trace"][4]
        original = set(run["trace"][2]["decision"]["selected_ids"])
        additions = set(revision["decision"]["selected_ids"])
        assert original == set(revision["previously_approved_ids"])
        assert additions == set(revision["additions"]) and original.isdisjoint(additions)
        assert original | additions == {p["id"] for p in supported["patches"]}
        second_user = json.loads(calls[9]["request_messages"][-1]["content"])
        assert second_user["context"]["revision_task"]
        packet = second_user["observations"][0]["result"]
        assert packet["verifier_feedback"] == revision["feedback"]
        assert {p["id"] for p in packet["candidates"]} == {"P2", "P3"}
        assert all(p["before_excerpt"] != p["after_excerpt"] and p["referred_finding"]["quote"]
                   for p in packet["candidates"])
        refusal = deepcopy(run["trace"])
        refusal[-1]["decision"]["outcome"] = "review"
        refused = bench.score("confirmed_funding_not_total", {**supported, "trace": refusal, "patches": []},
                              arm="agents", observed_calls=len(calls))
        assert refused["outcome"] == "abstained" and not refused["met_expectation"]
        # Correct final text cannot conceal missing first-round evidence, unexplained
        # repetition, or an actual provider call beyond the documented budget.
        for defect in ("missing_feedback", "truncated_first_pass", "duplicate", "extra_call", "truncated_provider",
                       "ignored_reads", "reapprove_original", "forget_original", "wrong_referral",
                       "missing_revision_task", "fabricated_excerpt", "misreported_action", "hold_action",
                       "missing_action", "extra_action", "invalid_action", "duplicate_action", "legacy_outcome"):
            trace = deepcopy(run["trace"])
            measurements = deepcopy(calls)
            revision = trace[4]
            if defect == "missing_feedback":
                trace[4].pop("feedback")
            elif defect == "truncated_first_pass":
                trace[3].pop("decision")
            elif defect == "duplicate":
                trace[4]["round"] = 1
            elif defect == "truncated_provider":
                measurements[7] = {**measurements[7], "done_reason": "length"}
            elif defect == "ignored_reads":
                measurements[7] = {**measurements[7], "observations_seen": []}
            elif defect == "reapprove_original":
                revision["decision"]["selected_ids"] += list(original)
                revision["additions"] = revision["decision"]["selected_ids"]
            elif defect == "forget_original":
                revision["previously_approved_ids"] = []
            elif defect == "wrong_referral":
                first, second = revision["feedback"]["candidate_referrals"]
                first["finding_id"], second["finding_id"] = second["finding_id"], first["finding_id"]
            elif defect in {"missing_revision_task", "fabricated_excerpt"}:
                raw_user = measurements[9]["request_messages"][-1]
                parsed = json.loads(raw_user["content"])
                if defect == "missing_revision_task":
                    parsed["context"].pop("revision_task")
                else:
                    parsed["observations"][0]["result"]["candidates"][0]["after_excerpt"] = "造出的摘录"
                raw_user["content"] = json.dumps(parsed, ensure_ascii=False)
            elif defect == "duplicate_action":
                measurements[9]["response"]["content"] = (
                    '{"actions":{"P2":"保留原文并转人工","P2":"提议采用此修改","P3":"提议采用此修改"},"reason":"已核查"}'
                )
            elif defect in {"misreported_action", "hold_action", "missing_action", "extra_action",
                            "invalid_action", "legacy_outcome"}:
                response = measurements[9]["response"]
                parsed = json.loads(response["content"])
                if defect in {"misreported_action", "hold_action"}:
                    parsed["actions"]["P2"] = "保留原文并转人工"
                elif defect == "missing_action":
                    del parsed["actions"]["P2"]
                elif defect == "extra_action":
                    parsed["actions"]["P1"] = "提议采用此修改"
                elif defect == "invalid_action":
                    parsed["actions"]["P2"] = True
                else:
                    parsed["outcome"] = "continue"
                if defect != "misreported_action":
                    measurements[9]["returned_actions"] = parsed["actions"]
                parsed["reason"] = "所有修改均应采用"
                response["content"] = json.dumps(parsed)
            else:
                measurements.append(calls[-1])
            verdict = bench.score("confirmed_funding_not_total", {**supported, "trace": trace}, arm="agents",
                                  observed_calls=len(measurements), inferences=measurements)
            assert not verdict["met_expectation"], defect


def test_invalid_raw_plan_remains_visible_without_claiming_any_tool_executed():
    import httpx

    raw = {"role": "assistant", "content": '{"plan":"outside-the-enum"}', "thinking": "fixture diagnostic"}

    def provider(_request):
        return httpx.Response(200, json={"message": raw, "done_reason": "stop"})

    with httpx.Client(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(provider)) as client:
        run = bench.run_case("confirmed_funding_not_total", model=bench.MeasuredOllama("fixture", client, {}))
    assert not run["met_expectation"] and run["outcome"] == "abstained"
    first, = run["inferences"]
    assert first["response"] == raw and first["selected_plan"] == "outside-the-enum"
    assert not first["observations_seen"] and "proposed_reads" not in first
    assert first["prompt_tokens"] is None and first["output_tokens"] is None
