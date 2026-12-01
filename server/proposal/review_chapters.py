"""Build one budgeted request at a time over a run's immutable sections."""
from __future__ import annotations

import json
import re

from .review_evidence import retrieve_claim_evidence


def fits(content, schema, model):
    check = getattr(model, "accepts_input", None)
    return len(json.dumps(content, ensure_ascii=False)) <= 26_000 and (not check or check(content, schema))


def chapter_request(state, sid, start, model, schema, store, embedder):
    project = state["snapshot"]["project"]
    body = project["sections"][sid]
    title = next((s.get("title", sid) for s in project["outline"] if s["id"] == sid), sid)
    content = {"sections": {}, "outline": [{"id": sid, "title": title}], "school": project["school"],
               "facts": {}, "priority_claims": [], "evidence": []}

    def length_fits(length):
        content["sections"] = {sid: body[start:start + length]}
        return fits(content, schema, model)

    upper = min(8000, len(body) - start)
    length = upper
    if not length_fits(upper):
        lo, hi = 0, upper
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if length_fits(mid):
                lo = mid
            else:
                hi = mid - 1
        # Leave space for relevant evidence where possible.
        length = max(1, lo * 2 // 3) if lo else 0
    if not length:
        return None, len(body)
    if start + length < len(body):
        endings = list(re.finditer(r"[。！？；\n]", body[start + length // 2:start + length]))
        if endings:
            length = length // 2 + endings[-1].end()
    excerpt = body[start:start + length]
    content["sections"] = {sid: excerpt}
    scoped = {**state["snapshot"], "project": {**project, "sections": content["sections"], "outline": content["outline"]}}
    claims, hits = retrieve_claim_evidence(scoped, store, embedder)
    for hit in hits:
        candidate = {**content, "evidence": [*content["evidence"], hit]}
        if fits(candidate, schema, model):
            content = candidate
    for claim in claims[:12]:
        candidate = {**content, "priority_claims": [*content["priority_claims"],
                     {k: claim[k] for k in ("section_id", "quote", "type")}]}
        if fits(candidate, schema, model):
            content = candidate
    facts = project.get("state") or {}
    for key in ("confirmed_facts", "problem", "target_user", "method", "foundation", "budget"):
        if key in facts:
            candidate = {**content, "facts": {**content["facts"], key: facts[key]}}
            if fits(candidate, schema, model):
                content = candidate
    return content, start + length
