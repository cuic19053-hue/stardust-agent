"""Render an aggregate-only source query or compare two of its CSV results."""

import argparse
import csv
import io
import re
import sys
from pathlib import Path

from prepare import relation, require

# Only the exported business columns. Never use SELECT * on the identity tables.
FIELDS = {
    "agent_private.operations": "turn_id idx kind request_hash status result trial_operation_id",
    "agent_private.turns": "id project_id owner_id key_hash request_hash input_digest snapshot message status lease_hash lease_until result created_at",
    "auth.identities": "provider_id user_id identity_data provider last_sign_in_at created_at updated_at id",
    "auth.users": "id email email_confirmed_at last_sign_in_at raw_app_meta_data raw_user_meta_data created_at updated_at phone phone_confirmed_at banned_until deleted_at is_anonymous",
    "billing_private.direct_receipts": "request_id provider_id actual_micro_cny review_only",
    "billing_private.reconciliation_queue": "request_id attempts next_attempt_at lease_id lease_expires_at last_result last_alert_at",
    "legacy_section_private.jobs": "id project_id section_id status step attempt idempotency_key base_version result error_message created_at updated_at",
    "material_private.innovation_request_aliases": "owner_id project_id request_key job_id",
    "material_private.project_image_intents": "project_id owner_id request_key prompt_hash image_id claimed_at status preview mime content_base64",
    "material_private.user_trial_receipts": "owner_id operation_id consumed_remaining refunded_remaining",
    "public.chunks": "id project_id document_id source_name source_ref content embedding_json created_at",
    "public.documents": "id project_id original_name storage_path kind content_type extracted_text extraction_status extraction_warning low_confidence_count confirmed created_at confirmation_origin review_revision",
    "public.material_jobs": "id project_id owner_id kind target idempotency payload status step result error lease lease_until calls created_at updated_at trusted_submission",
    "public.material_revisions": "id project_id section_id content source review_card job_id created_at",
    "public.messages": "id project_id role content created_at",
    "public.projects": "id owner_id title level discipline school state_json outline_json sections_json diagrams_json template_document_id created_at updated_at material_revision",
    "public.rag_chunk_embeddings": "chunk_id model model_revision embedding",
    "public.rag_public_chunks": "id source_id source_ref content embedding_model embedding_revision embedding",
    "public.rag_public_sources": "id skill_id variant restrictions kind title source_url school application_year scope source_sha256 verified_at license rights_evidence_url rights_review_status rights_resolution_url approval_reference privacy_reviewed structure_reviewed example_structure example_match_type attribution published updated_at",
    "public.token_usages": "id project_id task_type model prompt_tokens completion_tokens total_tokens latency_ms key_fingerprint created_at",
    "public.user_model_configs": "owner_id ciphertext updated_at",
    "public.workbench_card_redemptions": "id user_id code_hash code_ciphertext status face_value_micro_cny provider_user_id provider_redeemed_at transaction_id safe_message created_at updated_at",
    "public.workbench_credit_transactions": "id user_id delta_micro_cny balance_after_micro_cny kind reference_id model request_id created_at",
    "public.workbench_credit_wallets": "user_id balance_micro_cny total_credited_micro_cny total_spent_micro_cny created_at updated_at free_chat_count",
    "public.workbench_model_interactions": "request_id user_id project_id model input_text output_text status error_code created_at updated_at",
    "public.workbench_usage_events": "id user_id request_id api_key_id model reserved_micro_cny actual_micro_cny provider_request_id status created_at settled_at direct_fallback",
    "public.workbench_vouchers": "id batch_id code_hash face_value_micro_cny status redeemed_by redeemed_at transaction_id created_at updated_at provider_code_ciphertext",
    "review_private.checkpoints": "run_id id parent_id body",
    "review_private.deliveries": "id run_id expires_at consumed",
    "review_private.events": "id run_id node duration_ms created_at",
    "review_private.model_parts": "run_id part result usage_request_id",
    "review_private.runs": "id project_id owner_id key_hash request_hash fingerprint snapshot mode model graph_version status step report error lease lease_until notified_until attempts model_state model_result usage_request_id created_at updated_at parent_id origin active_part",
    "review_private.writes": "run_id checkpoint_id task_id idx channel value",
    "storage.objects": "bucket_id name version created_at updated_at etag size mime",
}

METADATA = {
    "etag": "metadata->>'eTag' AS etag",
    "size": "(metadata->>'size')::bigint AS size",
    "mime": "metadata->>'mimetype' AS mime",
}
HEADER = ["source_table", "row_count", "rowset_sha256"]


def source_sql():
    queries = []
    for name, fields in FIELDS.items():
        table = relation(name)
        cols = [f'"{c}"' for c in fields.split()]
        where = ""
        if name == "storage.objects":
            cols = [METADATA.get(c, f'"{c}"') for c in fields.split()]
            where = " WHERE bucket_id='stardust-project-files'"
        queries.append(f"""SELECT '{name}' AS source_table, count(*) AS row_count,
          encode(sha256(convert_to(coalesce(string_agg(h,'' ORDER BY h COLLATE "C"),''),'UTF8')),'hex') AS rowset_sha256
          FROM (SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') h
                FROM (SELECT {", ".join(cols)} FROM {table}{where}) t) x
          HAVING NOT row_security_active('{table}'::regclass)""")
    return (
        """BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='60s';
SET LOCAL timezone='UTC';
SET LOCAL search_path=pg_catalog;
SET LOCAL datestyle='ISO, MDY';
"""
        + "\nUNION ALL\n".join(queries)
        + "\nORDER BY source_table;\nCOMMIT;\n"
    )


def parse_csv(text):
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")), strict=True)
    require(next(reader, None) == HEADER, "bad CSV header")
    data = {}
    for row in reader:
        require(len(row) == 3, "bad CSV width")
        name, n, digest = row
        require(name in FIELDS and name not in data, "unknown or duplicate table")
        require(
            re.fullmatch("[0-9]{1,19}", n) and re.fullmatch("[a-f0-9]{64}", digest),
            "invalid metric",
        )
        data[name] = (int(n), digest)
    require(data.keys() == FIELDS.keys(), "missing table or incomplete source access")
    return data


def differences(baseline, current):
    return {
        name: current[name][0] - baseline[name][0]
        for name in FIELDS
        if baseline[name] != current[name]
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--sql", action="store_true")
    group.add_argument("--compare", type=Path, nargs=2, metavar=("BASELINE", "CURRENT"))
    args = parser.parse_args()
    if args.sql:
        sys.stdout.write(source_sql())
    else:
        try:
            base, live = (
                parse_csv(file.read_text(encoding="utf-8")) for file in args.compare
            )
        except (OSError, RuntimeError, ValueError, csv.Error):
            sys.exit("incomplete or invalid input, comparison blocked")
        drift = differences(base, live)
        for name, delta in drift.items():
            print(name, "row delta", f"{delta:+d}", "content changed")
        print("checked", len(base), "tables, changed", len(drift))
        sys.exit(2 if drift else 0)
