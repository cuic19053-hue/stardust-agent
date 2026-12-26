"""Private entitlement schema tests against the disposable PostgreSQL fixture."""
from test_material_postgres import OTHER, ROOT, UID, sql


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
