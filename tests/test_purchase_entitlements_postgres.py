"""Private entitlement schema tests against the disposable PostgreSQL fixture."""
from concurrent.futures import ThreadPoolExecutor
import json

from test_material_postgres import OTHER, ROOT, UID, as_user, sql


def test_purchase_entitlements_are_private_priced_and_idempotent(sql):
    migration = next((ROOT / "supabase/migrations").glob("*_prepare_purchase_entitlements.sql"))
    sql(migration.read_text())
    for role in ("anon", "authenticated"):
        sql(f"set role {role}; select * from purchase_private.entitlements", ok=False)
        sql(f"set role {role}; select purchase_private.can_generate('{UID}','p')", ok=False)
        sql(f"set role {role}; insert into purchase_private.entitlements(payment_event_id,buyer_id,beneficiary_id,product,price_fen,project_id) "
            f"values('forged','{UID}','{UID}','complete_project',990,'p')", ok=False)
    prefix = "insert into purchase_private.entitlements(payment_event_id,buyer_id,beneficiary_id,product,price_fen,project_id) values"
    sql(f"{prefix}('paid-project','{UID}','{UID}','complete_project',990,'p')")
    sql(f"{prefix}('paid-project','{UID}','{UID}','complete_project',990,'other')", ok=False)
    sql(f"{prefix}('duplicate-project','{UID}','{UID}','complete_project',990,'p')", ok=False)
    sql(f"{prefix}('wrong-price','{UID}','{UID}','complete_project',1,'other')", ok=False)
    sql(f"{prefix}('wrong-owner','{UID}','{OTHER}','complete_project',990,'other')", ok=False)
    assert sql(f"select purchase_private.can_generate('{UID}','p')") == "t"
    assert sql(f"select purchase_private.can_generate('{UID}','other')") == "f"
    sql(f"{prefix}('lifetime-one','{UID}','{OTHER}','shared_lifetime',19990,null)")
    sql(f"{prefix}('lifetime-two','{OTHER}','{OTHER}','shared_lifetime',19990,null)")
    sql(f"{prefix}('lifetime-wrong-price','{UID}','{OTHER}','shared_lifetime',1999,null)", ok=False)
    assert sql("select count(*) from purchase_private.entitlements") == "3"
    assert sql(f"select purchase_private.can_generate('{OTHER}','any-project')") == "t"
    sql("update purchase_private.entitlements set status='revoked' where product='shared_lifetime'")
    assert sql(f"select purchase_private.can_generate('{OTHER}','any-project')") == "f"


def test_confirmed_purchase_grants_and_concurrent_project_binding(sql):
    secret = "a" * 64
    sql(f"""
      create role service_role;
      create table public.workbench_backend_capability(secret_hash bytea);
      revoke all on public.workbench_backend_capability from public, anon, authenticated;
      insert into public.workbench_backend_capability values (sha256(convert_to('{secret}','UTF8')));
    """)
    backend = (ROOT / "supabase/migrations/20261012120000_workbench_backend_capability.sql").read_text()
    verifier = backend.split("create or replace function public.workbench_check_backend", 1)[1].split(
        "create or replace function public.workbench_backend_lookup_paired_voucher", 1
    )[0]
    sql("create or replace function public.workbench_check_backend" + verifier)
    for suffix in ("prepare_purchase_entitlements", "grant_purchase_entitlements"):
        sql(next((ROOT / "supabase/migrations").glob(f"*_{suffix}.sql")).read_text())
    sql(f"insert into public.projects(id, owner_id) select 'pack-' || n, '{UID}' from generate_series(1, 7) n")

    def grant(event, product, amount, project=None, lifetime=None, ok=True):
        project_arg = "null" if project is None else f"'{project}'"
        lifetime_arg = "null" if lifetime is None else f"'{lifetime}'"
        call = f"select public.workbench_grant_purchase('{event}','{UID}','{product}',{amount},{project_arg},{lifetime_arg})"
        return sql(f"set role service_role; {call}", ok=ok)

    def state(project=None, uid=UID, ok=True):
        args = "" if project is None else f"'{project}'"
        output = sql(as_user(f"select public.workbench_purchase_entitlements({args})", uid), ok=ok)
        return json.loads(output) if output else None

    def bind(project, ok=True):
        output = sql(as_user(f"select public.workbench_bind_purchased_project('{project}')"), ok=ok)
        return json.loads(output) if output else None

    raw = f"select public.workbench_grant_purchase('untrusted','{UID}','five_projects',3990)"
    sql(as_user(raw), ok=False)
    sql("set role anon; select public.workbench_purchase_entitlements()", ok=False)
    sql("set role authenticated; select public.workbench_purchase_entitlements()", ok=False)
    sql(as_user("select * from purchase_private.entitlements"), ok=False)
    sql(as_user("select * from purchase_private.project_bindings"), ok=False)
    sql(as_user("select public.workbench_backend_grant_purchase('wrong','untrusted','five_projects',3990)"), ok=False)
    grant("wrong-price", "five_projects", 990, ok=False)
    grant("wrong-owner", "complete_project", 990, "other", ok=False)
    grant("self-issued-lifetime", "shared_lifetime", 19990, ok=False)
    assert grant("paid:single", "complete_project", 990, "p") == "active"
    assert grant("paid:single", "complete_project", 990, "p") == "active"
    grant("paid:single", "complete_project", 990, "pack-1", ok=False)

    confirm = f"select public.workbench_backend_grant_purchase('{secret}','paid:pack','five_projects',3990)"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(sql, [as_user(confirm)] * 2)) == ["active", "active"]
    sql(as_user(confirm, OTHER), ok=False)
    assert state()["available_projects"] == 5
    assert state("p")["project_covered"]
    assert bind("p")["available_projects"] == 5
    bind("other", ok=False)
    state("p", uid=OTHER, ok=False)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(item["project_covered"] for item in pool.map(bind, ["pack-1"] * 4))
    assert state()["available_projects"] == 4
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(bind, [f"pack-{n}" for n in range(2, 8)]))
    assert sum(item["project_covered"] for item in results) == 4
    assert state()["available_projects"] == 0
    assert sql("select count(*) from purchase_private.project_bindings") == "5"

    sql("delete from public.projects where id in ('p','pack-1')")
    assert grant("paid:single", "complete_project", 990, "p") == "active"
    assert state()["available_projects"] == 0
    assert grant("paid:lifetime", "shared_lifetime", 19990, lifetime=OTHER) == "active"
    assert state()["lifetime_purchased"] and not state()["lifetime_access"]
    assert state("other", uid=OTHER)["project_covered"]
    assert state(uid=OTHER)["lifetime_access"] and not state(uid=OTHER)["lifetime_purchased"]

    sql("update purchase_private.entitlements set status='revoked' where payment_event_id in ('paid:pack','paid:lifetime')")
    assert sql(as_user(confirm)) == "revoked"
    assert grant("paid:lifetime", "shared_lifetime", 19990, lifetime=OTHER) == "revoked"
    assert not state(uid=OTHER)["lifetime_access"]
    assert not any(state(f"pack-{n}")["project_covered"] for n in range(2, 8))


def test_single_project_card_redeems_once_and_confirmed_refund_revokes_only_its_grant(sql):
    sql("create role service_role; create function public.workbench_check_backend(text) "
        "returns boolean language sql as $$ select false $$;")
    for suffix in ("prepare_purchase_entitlements", "grant_purchase_entitlements",
                   "deliver_purchased_entitlements", "redeem_single_project_cards"):
        sql(next((ROOT / "supabase/migrations").glob(f"*_{suffix}.sql")).read_text())
    sql(f"insert into public.projects(id, owner_id) values ('second','{UID}'),('third','{UID}')")

    def issue():
        return sql("select purchase_private.issue_single_project_card()")

    def redeem(code, project="p", user=UID, ok=True):
        result = sql(as_user(f"select public.workbench_redeem_single_project_card('{code}','{project}')", user), ok=ok)
        return json.loads(result) if ok else None

    def refund(code, reference, ok=True):
        return sql(f"select purchase_private.refund_single_project_card('{code}','{reference}')", ok=ok)

    def covered(project):
        result = sql(as_user(f"select public.workbench_purchase_entitlements('{project}')"))
        return json.loads(result)["project_covered"]

    card, unused, other = issue(), issue(), issue()
    call = f"select public.workbench_redeem_single_project_card('{card}','p')"
    sql(f"set role anon; {call}", ok=False)
    sql(as_user("select purchase_private.issue_single_project_card()"), ok=False)
    sql(as_user(f"select purchase_private.refund_single_project_card('{card}','forged')"), ok=False)
    sql(as_user("select * from purchase_private.single_project_cards"), ok=False)
    redeem(card, "other", ok=False)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(redeem, [card, card.lower()]))
    assert sorted(result["duplicate"] for result in results) == [False, True]
    assert all(result["project_id"] == "p" for result in results)
    assert covered("p")
    redeem(card, "second", ok=False)
    redeem(card, "other", user=OTHER, ok=False)

    redeem(other, "second")
    redeem(unused, ok=False)
    assert refund(card, "refund-redeemed") == "refunded"
    assert refund(card, "refund-redeemed") == "refunded"
    refund(card, "conflicting-refund", ok=False)
    assert not covered("p") and covered("second")
    redeem(card, ok=False)
    refund(unused, "refund-redeemed", ok=False)
    assert refund(unused, "refund-unused") == "refunded"
    redeem(unused, "third", ok=False)
    assert not covered("third")
    assert json.loads(sql("select jsonb_agg(jsonb_build_array(product, price_fen, status) order by project_id) "
                          "from purchase_private.entitlements")) == [
        ["complete_project", 990, "revoked"], ["complete_project", 990, "active"],
    ]


def test_account_cards_credit_each_purchase_and_revoke_only_the_refunded_rights(sql):
    sql("create role service_role; create function public.workbench_check_backend(text) "
        "returns boolean language sql as $$ select false $$;")
    for suffix in ("prepare_purchase_entitlements", "grant_purchase_entitlements",
                   "deliver_purchased_entitlements", "redeem_single_project_cards", "support_account_purchase_cards"):
        sql(next((ROOT / "supabase/migrations").glob(f"*_{suffix}.sql")).read_text())
    sql(f"insert into public.projects(id,owner_id) select 'pack-' || x, '{UID}' from generate_series(1,7) x")
    pack, reserve_pack, lifetime, second_lifetime = [
        sql(f"select purchase_private.issue_account_purchase_card('{sku}')")
        for sku in ("five_projects", "five_projects", "shared_lifetime", "shared_lifetime")
    ]
    single = sql("select purchase_private.issue_single_project_card()")

    def redeem(code, uid=UID, ok=True):
        result = sql(as_user(f"select public.workbench_redeem_account_purchase_card('{code}')", uid), ok=ok)
        return json.loads(result) if ok else None

    def refund(code, reference, ok=True):
        return sql(f"select purchase_private.refund_project_card('{code}','{reference}')", ok=ok)

    def state(project=None):
        arg = f"'{project}'" if project else ""
        return json.loads(sql(as_user(f"select public.workbench_purchase_entitlements({arg})")))

    def bind(project):
        result = sql(as_user(f"select public.workbench_bind_purchased_project('{project}')"))
        return json.loads(result)["project_covered"]

    sql(f"set role anon; select public.workbench_redeem_account_purchase_card('{pack}')", ok=False)
    sql(as_user(f"select purchase_private.refund_project_card('{pack}','forged')"), ok=False)
    sql(as_user("select purchase_private.issue_account_purchase_card('five_projects')"), ok=False)
    sql(as_user(f"select public.workbench_redeem_single_project_card('{pack}','p')"), ok=False)
    redeem(single, ok=False)
    sql(as_user(f"select public.workbench_redeem_single_project_card('{single}','p')"))
    assert state("p")["project_covered"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(redeem, [pack, pack.lower()]))
    assert sorted(result["duplicate"] for result in results) == [False, True]
    assert all(result["product"] == "five_projects" for result in results)
    assert state()["available_projects"] == 5
    assert bind("p") and state()["available_projects"] == 5
    redeem(pack, OTHER, ok=False)
    for index in range(1, 6):
        assert bind(f"pack-{index}")
    assert bind("pack-1") and not bind("pack-6")
    assert state()["available_projects"] == 0

    assert redeem(reserve_pack)["product"] == "five_projects"
    assert bind("pack-6") and state()["available_projects"] == 4
    assert refund(pack, "pack-order-refund") == "refunded"
    assert refund(pack, "pack-order-refund") == "refunded"
    refund(pack, "wrong-refund-id", ok=False)
    assert not state("pack-1")["project_covered"]
    assert state("pack-6")["project_covered"] and state("p")["project_covered"]
    assert state()["available_projects"] == 4
    redeem(pack, ok=False)

    assert redeem(lifetime)["product"] == "shared_lifetime"
    assert state("pack-7")["project_covered"] and state()["lifetime_access"]
    assert json.loads(sql(as_user("select public.workbench_shared_workspace('list')"))) == {"items": []}
    redeem(second_lifetime, ok=False)
    assert refund(lifetime, "lifetime-order-refund") == "refunded"
    assert not state()["lifetime_purchased"] and not state("pack-7")["project_covered"]
    assert state("pack-6")["project_covered"]
    sql(as_user("select public.workbench_shared_workspace('list')"), ok=False)
    assert refund(second_lifetime, "unused-lifetime-refund") == "refunded"
    redeem(second_lifetime, OTHER, ok=False)
    sql(f"select purchase_private.refund_single_project_card('{single}','legacy-refund')")
    assert not state("p")["project_covered"]


def test_storefront_orders_issue_once_after_matching_payment_and_refund_by_receipt(sql):
    from hashlib import sha256

    secret = "a" * 64
    sql("create role service_role; create function public.workbench_check_backend(text) "
        "returns boolean language sql as $$ select false $$;")
    for suffix in ("prepare_purchase_entitlements", "grant_purchase_entitlements",
                   "deliver_purchased_entitlements", "redeem_single_project_cards",
                   "support_account_purchase_cards", "verified_storefront_delivery"):
        sql(next((ROOT / "supabase/migrations").glob(f"*_{suffix}.sql")).read_text())
    sql(f"insert into purchase_private.backend_capability(secret_hash) values(sha256(convert_to('{secret}','UTF8')))")

    def call(action, fields, capability=secret, ok=True):
        data = json.dumps(fields)
        result = sql(f"set role anon; select workbench_storefront_backend('{capability}','{action}','{data}')", ok=ok)
        return json.loads(result) if ok else None

    for i, (key, prefix, fen) in enumerate((
        ("u5gPOyZQ", "SDP", 990), ("uNLUlU2Qg", "SDF", 3990), ("u8U19I5T7", "SDL", 19990),
    )):
        order = dict(order_no=f"ORDER-{i}", product_key=key, plan_key="plan-1")
        code = f"{prefix}-" + "a" * 32
        encrypted = "r" * 87
        issue = dict(**order, code_hash=sha256(code.lower().encode()).hexdigest(), encrypted_code=encrypted)
        paid = dict(**order, event_id=f"event-{i}", payment_id=f"pay-{i}", amount_fen=fen, currency="CNY")
        call("paid", paid, capability="wrong", ok=False)
        assert call("issue", issue)["status"] == "awaiting_payment"
        call("paid", {**paid, "amount_fen": fen - 1}, ok=False)
        assert call("issue", issue)["status"] == "awaiting_payment"
        assert call("paid", paid)["status"] == "recorded"
        assert call("paid", paid)["status"] == "recorded"
        call("paid", {**paid, "payment_id": f"other-{i}"}, ok=False)
        call("issue", {**issue, "plan_key": "other"}, ok=False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda data: call("issue", data), [issue] * 2))
        assert results == [{"status": "issued", "encrypted_code": encrypted}] * 2
        redeem = (f"workbench_redeem_single_project_card('{code}','p')" if i == 0
                  else f"workbench_redeem_account_purchase_card('{code}')")
        sql(as_user("select " + redeem))
        refund = f"select purchase_private.refund_storefront_order('ORDER-{i}','pay-{i}','refund-{i}',{fen})"
        sql(as_user(refund), ok=False)
        assert sql(refund) == sql(refund) == "refunded"
        assert call("issue", issue)["status"] == "refunded"
        sql(as_user("select " + redeem), ok=False)
    assert sql("select count(*) from purchase_private.single_project_cards") == "3"
    assert sql("select count(*) from purchase_private.storefront_orders where card_id is not null and encrypted_code is null") == "3"
    assert sql("select count(*) from purchase_private.entitlements where status='revoked'") == "3"
