"""Compare the shipped workbench's browser URLs to the live Spring mapping registry.

Source groups follow the scripts loaded by server/static/index.html. Include
computed suffixes and SDK operations. Cloudflare upload routes and the legacy
local chapter controls have separate groups because their enablement differs.
The report checks registration, not controller behavior or UI visibility.
"""
import re

PROJECT = "/api/projects/{project}"
MATERIAL = PROJECT + "/material"
SECTION = PROJECT + "/sections/{section}"

# Each path segment in braces is a representative browser-supplied value.
GROUPS = {
    "app.js (bootstrap/accounts)": ("", """
        GET /api/config /api/skills /api/models/preset /api/health /api/user/balance /api/admin/usage-details /api/user/llm-config
        POST /api/route /api/pay/redeem /api/pay/card-fingerprint /api/model-config/test /api/user/llm-config
        DELETE /api/user/llm-config
    """),
    "app.js (Supabase SDK)": ("", """
        POST /api/auth/proxy/signup /api/auth/proxy/token /api/auth/proxy/logout /api/storage/proxy/object/stardust-project-files/{object}
        GET /api/auth/proxy/user /api/storage/proxy/object/stardust-project-files/{object} /api/storage/proxy/object/authenticated/stardust-project-files/{object}
    """),
    "app.js (project list and create)": ("", """
        GET /api/projects
        POST /api/projects /api/projects/conversation
    """),
    "app.js (project editor and chat)": (PROJECT, """
        GET . /chat-runs /chat-runs/{turn} /outline/recommend /chat-drafts /fact-update
        POST /skill /chat /chat-drafts/confirm /facts/propose /facts/confirm /fact-update /intake/propose /intake/confirm
        POST /search/knowledge /search/papers /search/official /search/materials /official/preview /official/import /references/confirm
        POST /diagrams/propose /diagrams /images/generate /validate /review
        GET /diagrams/{diagram}/preview
        PUT /outline /facts/form
        PATCH .
        DELETE . /diagrams/{diagram}
    """),
    "material-upload.js + app.js (documents)": ("", """
        POST /api/projects/{project}/documents /api/projects/{project}/documents/from-storage /api/projects/{project}/leader-photo
        POST /api/documents/{doc}/process
        PATCH /api/documents/{doc}/confirm
        DELETE /api/projects/{project}/leader-photo /api/documents/{doc}
        GET /api/documents/{doc}/file
    """),
    "section-edits.js + app.js (sections)": (SECTION, """
        PUT .
        GET /versions
        POST /versions/{version}/restore
    """),
    "material.js + word-export.js (worker)": (MATERIAL, """
        GET . /jobs/{job} /jobs/by-request/{request} /exports/by-request/{request}
        GET /jobs/{job}/files/proposal.docx /jobs/{job}/files/figure.png /jobs/{job}/files/page-001.png
        POST /jobs /acknowledge /jobs/{job}/apply /jobs/{job}/cancel /figures/{figure}/confirm-text
        PUT /requirements /plans
    """),
    "review.js + amendment-agents.js": ("", """
        GET /api/reviews/capabilities /api/projects/{project}/reviews
        POST /api/projects/{project}/reviews /api/projects/{project}/amendments/preview /api/projects/{project}/amendments/apply
    """),
}

# The direct UI suppresses exactly these method/path pairs. The browser
# assertions for legacy actions and recovery IDs live in
# tests/browser/direct-spring-workbench.cjs. These are not missing controllers.
DISABLED_IN_DIRECT = """
    POST /api/projects/{project}/sections/{section}/generate /api/projects/{project}/outline/generate /api/projects/{project}/export
    GET /api/projects/{project}/export/status/{request} /api/projects/{project}/download
    GET /api/innovation/quota /api/projects/{project}/chapter-jobs/active /api/projects/{project}/sections/{section}/jobs/{job}
    POST /api/projects/{project}/sections/{section}/jobs /api/projects/{project}/sections/{section}/jobs/{job}/cancel
    GET /uploads/health /uploads/object/{object}
    POST /uploads/resumable
    HEAD /uploads/resumable/{upload}
    PATCH /uploads/resumable/{upload}
"""

def mapping_matches(pattern, sample):
    # Match whole segments. Keep controller regex constraints (including {32}).
    parts = []
    for segment in pattern.split("/"):
        if segment == "**" or segment.startswith("{*"):
            parts.append(".*")
        elif segment == "*":
            parts.append("[^/]*")
        elif segment.startswith("{") and segment.endswith("}"):
            _, _, constraint = segment[1:-1].partition(":")
            parts.append("(?:" + (constraint or "[^/]+") + ")")
        else:
            parts.append(re.escape(segment))
    return re.fullmatch("/".join(parts), sample) is not None


def audit(log):
    routes = []
    for line in log.splitlines():
        # Spring's TRACE startup description, e.g. {POST [/api/x || /api/y]}.
        m = re.match(r"\s*\{(.*?)\[(/.*?)\](?:,.*?)?\}: ", line)
        if not m:
            continue
        methods = set(re.findall(r"GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS", m[1]))
        for path in m[2].split(" || "):
            routes.append((methods, path))
    if not any(path == "/v1/session" for _, path in routes):
        raise RuntimeError("Spring request mapping registry was not captured")
    for row in DISABLED_IN_DIRECT.strip().splitlines():
        method, *paths = row.split()
        print("Disabled in direct UI:", method, *paths)
    missing_count = 0
    for group, (base, rows) in GROUPS.items():
        missing = []
        total = 0
        for row in rows.strip().splitlines():
            method, *paths = row.split()
            for path in paths:
                total += 1
                full = base + ("" if path == "." else path)
                sample = full.replace("{object}", "0" * 32 + "/" + "1" * 32 + "/a.docx")
                sample = re.sub(r"\{[^}]+\}", "a" * 32, sample.replace("{version}", "1"))
                if not any((not methods or method in methods) and mapping_matches(pattern, sample)
                           for methods, pattern in routes):
                    missing.append(method + " " + full)
        print(f"{group}: {total - len(missing)}/{total} mapped", flush=True)
        for absent in missing:
            print("  UNMAPPED", absent)
        missing_count += len(missing)
    return missing_count
