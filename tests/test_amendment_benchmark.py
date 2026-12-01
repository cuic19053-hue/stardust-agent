"""The paired development benchmark distinguishes success, abstention, and no inference."""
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
