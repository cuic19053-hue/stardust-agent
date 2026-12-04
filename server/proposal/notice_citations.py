"""Reconcile reviewed notice links without revoking an independently saved reference."""
import re


def official_citation_lines(sources):
    """Visible bibliographic text shared by both Word renderers."""
    for index, source in enumerate(sources, 1):
        if isinstance(source, dict):
            published = source.get("published_at") or source.get("year") or "发布日期待核"
            yield (f"[{index}] {source.get('title', '官方通知')} — {published} — "
                   f"{source.get('url', '')} （请核对通知年份和适用范围）")


def notice_url(text):
    match = re.search(r"\[来源链接\]\s*(https://\S+)", text or "")
    return match.group(1) if match else None


def document_citation(source, prior_url=None):
    if not isinstance(source, dict) or not isinstance(source.get("url"), str):
        return False
    if source.get("source_type") == "official":
        # The multipart/import confirmation endpoint formerly wrote exactly
        # title, url and source_type. The manual endpoint stores fuller metadata.
        return (isinstance(source.get("title"), str)
                and ("document_id" not in source or isinstance(source["document_id"], str))
                and source.keys() <= {"title", "url", "source_type", "document_id"})
    return (source["url"] == prior_url and source.keys() <= {"title", "url"}
            and ("title" not in source or isinstance(source["title"], str)))


def notice_citation_state(state, documents, previous_text=None):
    existing = state.get("official_sources", [])
    entries = existing if isinstance(existing, list) else [existing]
    prior_url = notice_url(previous_text)
    manual_urls = {source["url"] for source in entries if isinstance(source, dict)
                   and isinstance(source.get("url"), str) and not document_citation(source, prior_url)}
    wanted = {}
    for document in documents:  # Confirmed user reviews, oldest first with ID as tie-breaker.
        url = notice_url(document["extracted_text"])
        if url and url not in manual_urls and url not in wanted:
            wanted[url] = {"title": document["original_name"].removesuffix(".txt"), "url": url,
                           "source_type": "official", "document_id": document["id"]}
    if not wanted and not isinstance(existing, list):
        return state
    result = []
    for source in entries:
        if not document_citation(source, prior_url):
            result.append(source)
        elif source["url"] in wanted:
            result.append(wanted.pop(source["url"]))
    result.extend(wanted.values())
    return state if result == existing else {**state, "official_sources": result}
