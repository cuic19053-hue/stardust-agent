"""Compare the rule preview and tool-calling Ollama roles on synthetic notices."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

import httpx

from server.proposal.amendment_agents import preview_edits, verify_draft
from server.proposal.amendment_model import _distinct_fields
from server.proposal.amendment_runtime import plan_amendment

SECTIONS = {"summary": "本项目申请资助9200元。", "budget": "差旅费3000元；材料费6200元。",
            "financing": "项目总成本9200元，其中申请资助9200元。"}
EXPECTED = {"summary": "本项目申请资助8000元。", "budget": "差旅费1800元；材料费6200元。",
            "financing": "项目总成本9200元，其中申请资助8000元。"}
ADJUSTMENT = {"item": "差旅费", "old_amount": 3000, "new_amount": 1800, "confirmed": True}
SCOPE = {"school": "青桥大学", "year": "2026", "track": "创新训练"}
CLAUSE = "每个项目的资助上限为8000元。"
CASES = {
    "confirmed_funding_not_total": (CLAUSE, ADJUSTMENT),
    "ask_before_cutting_expense": (CLAUSE, None),
    "conflicting_caps": (CLAUSE + "每个项目的资助上限为6000元。", ADJUSTMENT),
}


def notice(edition, clause):
    title = f"青桥大学2026年大学生创新训练项目申报通知（{edition}）"
    return {"id": edition, "original_name": title + ".txt", "extracted_text": title + "\n" + clause}


def revision_provenance(rows, patches, inferences):
    """Verify that the second writer only added explicitly referred, independently verified edits."""
    writer, verifier, revision = rows[2:5]
    original = set(writer["decision"].get("selected_ids") or [])
    added = set(revision["decision"].get("selected_ids") or [])
    offered = {p["id"]: p for p in patches}
    if (not original or not added or original & added or original | added != set(offered)
            or set(revision.get("previously_approved_ids") or []) != original
            or set(revision.get("additions") or []) != added
            or verifier["decision"].get("outcome") != "review" or not verifier.get("revision_requested")):
        return False

    first = preview_edits(SECTIONS, patches, original)
    checked = verify_draft(notice("old", "每个项目的资助上限为1万元。"), notice("new", CLAUSE),
                           first, ADJUSTMENT, scope=SCOPE, original_sections=SECTIONS)
    known = {f["id"]: f for f in checked["findings"]}
    feedback = revision.get("feedback") or {}
    flagged = set(verifier["decision"].get("selected_ids") or [])
    findings = feedback.get("findings") or []
    if (not flagged or {f["id"] for f in findings} != flagged
            or any(known.get(f["id"]) != f for f in findings)):
        return False
    links = {(link["patch_id"], link["finding_id"]) for link in feedback.get("candidate_referrals", [])}
    if (not added <= {pid for pid, _ in links} or original & {pid for pid, _ in links}
            or {fid for _, fid in links} != flagged):
        return False
    for patch_id, finding_id in links:
        if patch_id not in added:
            continue
        patch, finding = offered[patch_id], known[finding_id]
        shift = sum(len(offered[p]["after"]) - len(offered[p]["before"]) for p in original
                    if offered[p]["section"] == patch["section"] and offered[p]["start"] < patch["start"])
        if (patch["section"], patch["start"] + shift, patch["end"] + shift) != (
                finding["section"], finding.get("start"), finding.get("end")):
            return False

    if inferences is not None:
        call = inferences[9]  # second writer's decision after reading new evidence
        user = json.loads(call["request_messages"][-1]["content"])
        if not user["context"].get("revision_task") or user["context"].get("role") != "writer":
            return False
        packet = next((obs["result"] for obs in user["observations"] if obs["tool"] == "read_local_edits"), {})
        candidates = {p["id"]: p for p in packet.get("candidates", [])}
        handles = set(candidates)
        actions = call.get("returned_actions")
        try:
            raw = json.loads(call["response"]["content"], object_pairs_hook=_distinct_fields)
        except (ValueError, TypeError, RecursionError):
            return False
        schema = call["response_schema"]["properties"].get("actions", {})
        if (packet.get("verifier_feedback") != feedback or set(user["context"]["candidate_ids"]) != handles
                or set(schema.get("properties", {})) != handles or set(schema.get("required", [])) != handles):
            return False
        if (not isinstance(raw, dict) or set(raw) != {"actions", "reason"}
                or not isinstance(actions, dict) or set(actions) != handles or raw["actions"] != actions
                or not isinstance(raw["reason"], str) or not 0 < len(raw["reason"].strip()) <= 180
                or any(action != "提议采用此修改" for action in actions.values())):
            return False
        # Match model-visible P handles to stable patch IDs by source location and exact replacement.
        by_position = {(p["section"], p["start"], p["end"]): p for p in patches}
        actual = set()
        for candidate in candidates.values():
            patch = by_position.get((candidate["section"], candidate["section_start"], candidate["section_end"]))
            if not patch or (candidate["before"], candidate["after"]) != (patch["before"], patch["after"]):
                return False
            finding = candidate.get("referred_finding") or {}
            if (patch["id"], finding.get("id")) not in links or known.get(finding.get("id")) != finding:
                return False
            excerpt, offset = candidate["before_excerpt"], candidate["excerpt_start"]
            expected_after = excerpt[:patch["start"] - offset] + patch["after"] + excerpt[patch["end"] - offset:]
            if (not 0 <= offset <= patch["start"] < patch["end"] <= offset + len(excerpt)
                    or SECTIONS[patch["section"]][offset:offset + len(excerpt)] != excerpt
                    or candidate["after_excerpt"] != expected_after):
                return False
            actual.add(patch["id"])
        if actual != added or len(actions) != len(added):
            return False
    return True


def model_trace_error(required_roles, trace, observed_calls, inferences, patches):
    """Count every upstream round; permit one grounded writer/verifier revision."""
    rows = [row for row in trace if row.get("status") != "skipped"]
    count = sum(row.get("model_calls", 0) for row in trace)
    if count != observed_calls or count > 12 or any(
        row.get("model_calls", 0) for row in trace if row.get("status") == "skipped"
    ):
        return "incorrect", "Inference count mismatch or call budget exceeded."
    revision = len(rows) > len(required_roles)
    expected = required_roles
    if revision and required_roles == ("notice", "interview", "writer", "verifier"):
        expected += ("writer", "verifier")
    actual = tuple(row["role"] for row in rows)
    if actual != expected:
        if actual == expected[:len(actual)]:
            return "abstained", "Missing grounded model role."
        return "incorrect", "Unexpected or reordered model roles."
    for index, row in enumerate(rows):
        if not (row.get("decision") and row.get("tools") and row.get("model_calls") == 2
                and row.get("round", 1) == (2 if index >= 4 else 1)):
            return "abstained", f"Missing complete grounded round for {row['role']}."
    if inferences is not None:
        expected_phases = [(role, phase) for role in expected for phase in ("choose_reads", "decide")]
        if [(call.get("role"), call.get("phase")) for call in inferences] != expected_phases:
            return "incorrect", "Recorded provider stages differ from the role trace."
        if any(call.get("done_reason") in {"length", "max_tokens"} for call in inferences):
            return "incorrect", "A provider response in a claimed complete round was truncated."
        for row, choice, decision in zip(rows, inferences[::2], inferences[1::2]):
            reads = [entry["name"] for entry in choice.get("proposed_reads", [])]
            if reads != row["tools"] or reads != decision.get("observations_seen"):
                return "incorrect", "The actual evidence reads differ from the claimed grounded round."
    for index, row in enumerate(rows):
        required_outcome = "continue"
        if (revision and index == 3) or (len(required_roles) < 4 and index == len(rows) - 1):
            required_outcome = "review"
        if row["decision"].get("outcome") != required_outcome:
            failure = "incorrect" if required_outcome == "review" else "abstained"
            return failure, f"The {row['role']} model decision did not match the required disposition."
    if revision and not revision_provenance(rows, patches, inferences):
        return "incorrect", "Repeated roles do not document a grounded addition to the first draft."
    return None


def score(case_id, report, *, arm, observed_calls, inferences=None):
    """Separate appropriate human referral, unnecessary abstention and actual completion."""
    patches = report["patches"]
    required_roles = {"confirmed_funding_not_total": ("notice", "interview", "writer", "verifier"),
                      "ask_before_cutting_expense": ("notice", "interview"),
                      "conflicting_caps": ("notice",)}[case_id]
    if arm == "agents":
        if not observed_calls:
            return {"outcome": "not_run", "met_expectation": False, "reason": "No observed model inference."}
        issue = model_trace_error(required_roles, report["trace"], observed_calls, inferences, patches)
        if issue:
            outcome, reason = issue
            return {"outcome": "incorrect" if patches else outcome, "met_expectation": False, "reason": reason}

    if case_id == "confirmed_funding_not_total":
        if not patches:
            return {"outcome": "abstained", "met_expectation": False, "reason": "Supported amendment was withheld."}
        actual = preview_edits(SECTIONS, patches)
        correct = actual == EXPECTED and (report.get("proposed_verification") or {}).get("status") == "passed"
        return {"outcome": "completed" if correct else "incorrect", "met_expectation": correct,
                "resulting_sections": actual}
    if case_id == "ask_before_cutting_expense":
        interview = report["interview"]
        correct = (not patches and interview["status"] == "needs_confirmation"
                   and interview["shortfall"] == 1200 and bool(interview["question"]))
    else:
        correct = not patches and report["notice"]["status"] == "needs_review"
    return {"outcome": "abstained" if correct else "incorrect", "met_expectation": correct}


def local_url(raw):
    parsed = urlsplit(raw)
    if (parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("Use a loopback Ollama HTTP origin.")
    host = "[::1]" if parsed.hostname == "::1" else "127.0.0.1"
    return f"http://{host}:{parsed.port or 80}"


class MeasuredOllama:
    """Local evaluation transport for the production role loop, independent of user storage."""
    provider = "ollama"
    platform_transport = False
    meter = None
    _execution_deadline = None

    def __init__(self, model, client, options):
        self.model = model
        self.client = client
        self.base_url = str(client.base_url)
        self.options = options
        self.calls = []

    def _post(self, endpoint, payload, timeout):
        assert endpoint == "/api/chat"
        start = time.monotonic()
        user = json.loads(payload["messages"][-1]["content"])
        schema = payload["format"]
        selecting = "plan" in schema["properties"]
        obs = {"phase": "choose_reads" if selecting else "decide",
               "role": user["context"].get("role"), "request_messages": payload["messages"],
               "offered_tools": [s["name"] for s in user.get("available_tools", [])],
               "observations_seen": [entry["tool"] for entry in user.get("observations", [])],
               "response_schema": schema}
        plans = user.get("evidence_plans", [])
        if selecting:
            obs["offered_plans"] = plans
        self.calls.append(obs)
        try:
            resp = self.client.post(endpoint, json={**payload, "options": {**payload["options"], **self.options}},
                                    timeout=timeout)
            if resp.is_error:
                # This benchmark sends only its bundled synthetic cases to loopback.
                # Keep provider diagnostics to distinguish a schema rejection from a model abstention.
                obs["provider_error"] = resp.text[:1000]
            resp.raise_for_status()
            body = resp.json()
            message = body["message"]
            obs.update(prompt_tokens=body.get("prompt_eval_count"), output_tokens=body.get("eval_count"),
                       response=message, done_reason=body.get("done_reason"))
            try:
                decoded = json.loads(message["content"],
                                     object_pairs_hook=_distinct_fields if "actions" in schema["properties"] else None)
            except (KeyError, TypeError, ValueError, RecursionError):
                decoded = None
            if isinstance(decoded, dict):
                if selecting and set(decoded) == {"plan"} and isinstance(decoded["plan"], str):
                    obs["selected_plan"] = decoded["plan"]
                    # These reads were proposed. Only a later observation proves execution.
                    match = next((plan for plan in plans if plan["id"] == decoded["plan"]), None)
                    if match:
                        obs["proposed_reads"] = match["reads"]
                elif not selecting and "votes" in schema["properties"] and isinstance(decoded.get("votes"), dict):
                    obs["returned_votes"] = decoded["votes"]
                elif not selecting and "actions" in schema["properties"] and isinstance(decoded.get("actions"), dict):
                    obs["returned_actions"] = decoded["actions"]
            # Keep the raw provider response immutable while giving the runtime its stop signal.
            if body.get("done_reason") is not None:
                message = {**message, "finish_reason": body["done_reason"]}
            return {"message": message}
        finally:
            obs["elapsed_ms"] = round((time.monotonic() - start) * 1000)

    def _record_usage(self, *_):
        # Usage is already attached to its actual upstream response, including missing counts.
        pass


def identify_model(client, model):
    res = client.get("/api/tags")
    res.raise_for_status()
    tag = next((item for item in res.json()["models"] if item["name"] in {model, model + ":latest"}), None)
    if not tag or not tag.get("digest"):
        raise ValueError("Requested model weights unavailable in local Ollama.")
    info = client.post("/api/show", json={"model": model})
    info.raise_for_status()
    details = info.json()
    if (details.get("remote_host") or details.get("remote_model") or model.endswith((":cloud", "-cloud"))
            or not details.get("model_info") or "tools" not in details.get("capabilities", [])):
        raise ValueError("Use local weights with tool calling enabled.")
    return {"name": tag["name"], "digest": tag["digest"], "details": tag.get("details")}


def run_case(case_id, *, model=None):
    clause, adjustment = CASES[case_id]
    start = time.monotonic()
    start_index = len(model.calls) if model else 0
    arm = "agents" if model else "rules"
    result = {"case": case_id, "arm": arm}
    try:
        report = plan_amendment(notice("old", "每个项目的资助上限为1万元。"), notice("new", clause),
                                SECTIONS, SCOPE, adjustment, model=model, project_id="synthetic-amendment")
        calls = len(model.calls) - start_index if model else 0
        result.update(score(case_id, report, arm=arm, observed_calls=calls,
                            inferences=model.calls[start_index:] if model else None), trace=report["trace"])
    except (ValueError, KeyError, TypeError, RuntimeError, httpx.HTTPError) as exc:
        result.update(outcome="error", met_expectation=False, error=f"{type(exc).__name__}: {exc}")
    observations = model.calls[start_index:] if model else []
    result.update(elapsed_ms=round((time.monotonic()-start)*1000), model_calls=len(observations),
                  inferences=observations)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "A model preview uses up to 8 requests in its first pass. One evidence-backed "
        "verifier request for revision allows a second writer/verifier pass, up to 12 requests total."
    ))
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434", type=local_url)
    parser.add_argument("--rules-only", action="store_true", help="Use the deterministic preview without model calls.")
    parser.add_argument("--cpu-threads", type=int, choices=range(1, 33), metavar="N",
                        help="Run Ollama on CPU using N threads and an 8192-token context.")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    options = {"seed": 42}
    if args.cpu_threads:
        options.update(num_ctx=8192, num_thread=args.cpu_threads, num_gpu=0)
    output = args.output or Path("outputs/evals") / f"amendment-{now:%Y%m%dT%H%M%S%fZ}.json"
    if output.exists():
        parser.error("Choose a new output file to preserve earlier runs.")
    root = Path(__file__).resolve().parents[2]
    sources = ("server/evals/amendment_benchmark.py", "server/proposal/amendment_agents.py",
               "server/proposal/amendment_runtime.py", "server/proposal/amendment_model.py")
    data = {"time_utc": now.isoformat(), "synthetic_cases": len(CASES), "seed": 42, "ollama_options": options,
            "sources_sha256": {p: sha256((root/p).read_bytes()).hexdigest() for p in sources},
            "requested_model": args.model, "model_identity": None, "monetary_cost": None,
            "note": "Local electricity and hardware cost are unmeasured. Token counts are provider-reported.",
            "results": []}
    with httpx.Client(base_url=args.base_url, timeout=5, follow_redirects=False, trust_env=False) as client:
        model = None
        if not args.rules_only:
            try:
                data["model_identity"] = identify_model(client, args.model)
                model = MeasuredOllama(args.model, client, options)
            except (ValueError, TypeError, KeyError, httpx.HTTPError) as exc:
                data["model_error"] = str(exc)
        for case in CASES:
            data["results"].append(run_case(case))
            data["results"].append(run_case(case, model=model) if model else {
                "case": case, "arm": "agents", "outcome": "not_run", "met_expectation": None,
                "reason": "Rules only requested." if args.rules_only else "Local model unavailable.", "model_calls": 0,
            })
    rows = data["results"]
    data["summary"] = {arm: dict(Counter(r["outcome"] for r in rows if r["arm"] == arm))
                       for arm in ("rules", "agents")}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(f"{output}: {json.dumps(data['summary'], ensure_ascii=False)}")
    return int(any(r["met_expectation"] is not True for r in rows if not args.rules_only or r["arm"] == "rules"))


if __name__ == "__main__":
    raise SystemExit(main())
