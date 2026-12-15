-- Read-only. Return only totals and counts. Never call a settlement or reconciliation procedure.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='15s';
WITH v AS (
 SELECT t.id,t.user_id,t.delta_micro_cny,t.kind,
 EXISTS(SELECT FROM public.workbench_card_redemptions r WHERE r.transaction_id=t.id AND r.user_id=t.user_id
       AND r.status='credited' AND r.face_value_micro_cny=t.delta_micro_cny) AS matched_card,
 EXISTS(SELECT FROM public.workbench_vouchers r WHERE r.transaction_id=t.id AND r.redeemed_by=t.user_id
       AND r.status='redeemed' AND r.face_value_micro_cny=t.delta_micro_cny) AS matched_voucher
 FROM public.workbench_credit_transactions t WHERE kind IN ('card_redeem','payment_credit')
)
SELECT 'credits', count(*),count(distinct user_id),round(sum(delta_micro_cny)/1000000.0,2),
       count(*) FILTER(WHERE matched_card),count(*) FILTER(WHERE matched_voucher),
       count(*) FILTER(WHERE kind='card_redeem' AND NOT matched_card AND NOT matched_voucher)
FROM v;
WITH holds AS (
 SELECT e.user_id,e.request_id,e.reserved_micro_cny,
        e.provider_request_id IS NOT NULL AS acknowledged,
        q.last_result='provider_unavailable' AS unavailable,
        EXISTS(SELECT 1 FROM billing_private.direct_receipts d WHERE d.request_id=e.request_id) AS has_local_receipt
 FROM public.workbench_usage_events e LEFT JOIN billing_private.reconciliation_queue q USING(request_id)
 WHERE e.status='reserved'
)
SELECT 'holds',count(*),count(distinct user_id),round(sum(reserved_micro_cny)/1000000.0,2),
       count(*) FILTER(WHERE unavailable),count(*) FILTER(WHERE acknowledged),
       count(*) FILTER(WHERE has_local_receipt)
FROM holds;
WITH frozen AS (
 SELECT user_id,sum(reserved_micro_cny) AS held FROM public.workbench_usage_events WHERE status='reserved' GROUP BY user_id
)
SELECT 'wallets',count(*), count(*) FILTER(WHERE total_credited_micro_cny-total_spent_micro_cny-
       balance_micro_cny<>coalesce(held,0)),sum(total_credited_micro_cny),sum(balance_micro_cny),sum(total_spent_micro_cny)
FROM public.workbench_credit_wallets LEFT JOIN frozen USING(user_id);
SELECT 'queued',count(*) FILTER(WHERE e.status='reserved'),count(*) FILTER(WHERE e.status='settled'),
       count(*) FILTER(WHERE e.status='refunded')
FROM billing_private.reconciliation_queue q LEFT JOIN public.workbench_usage_events e USING(request_id);
SELECT 'codes',count(*) FILTER(WHERE status='pending'),count(*) FILTER(WHERE status='needs_review')
FROM public.workbench_card_redemptions;
COMMIT;
