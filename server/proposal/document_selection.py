"""Project fields affected by removal of a document from that project."""
from typing import Any
from .notice_citations import document_citation, notice_url


def document_removal_fields(project: dict[str, Any], document: dict[str, Any], *, notice_links_managed=False) -> dict[str, Any]:
    """Compute a patch from the current project snapshot. An empty patch needs no write."""
    document_id = document["id"]
    template_id = project.get("template_document_id")
    fields: dict[str, Any] = {}
    state = dict(project["state"])

    if template_id == document_id:
        fields["template_document_id"] = None
    # The cloud foreign key can already have cleared the ID. The upload writes
    # this exact answer; a student's own template preference can outlive a file.
    if (document["kind"] == "template" and template_id in (None, document_id)
            and state.get("template_answer") == f"已上传模板：{document['original_name']}"):
        del state["template_answer"]
        if state.get("template_preference") == "has_template":
            state["template_preference"] = "not_asked"

    facts = state.get("confirmed_facts", {})
    selected_photo = state.get("leader_photo")
    confirmed_photo = facts.get("leader_photo")
    if selected_photo == document_id:
        del state["leader_photo"]
    if confirmed_photo == document_id:
        state["confirmed_facts"] = facts.copy()
        del state["confirmed_facts"]["leader_photo"]
    # Older projects may have only one of the two photo references. The source
    # has no document ID of its own, so keep it if a different photo survives.
    if document_id in (selected_photo, confirmed_photo):
        sources = state.get("fact_sources", {})
        if ("leader_photo" in sources and not state.get("leader_photo")
                and not state.get("confirmed_facts", {}).get("leader_photo")):
            state["fact_sources"] = sources.copy()
            del state["fact_sources"]["leader_photo"]

    if document["kind"] == "official" and not notice_links_managed:
        url = notice_url(document["extracted_text"])
        if url and "official_sources" in state:
            state["official_sources"] = [
                source for source in state["official_sources"]
                if not (document_citation(source, url) and source["url"] == url)
            ]

    if state != project["state"]:
        fields["state"] = state
    return fields
