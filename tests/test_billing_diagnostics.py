from fastapi.testclient import TestClient
import pytest
import server.app as app_module
from proposal.billing_diagnostics import inspect_receipt

RID = "o2x1_" + "a" * 32


class UsageClient:
    def __init__(self, rows):
        self.rows = rows
        self.paths = []

    def _request(self, path):
        self.paths.append(path)
        return {"items": self.rows, "total": len(self.rows), "page": 1, "page_size": 1000}


def receipt(**changes):
    return {
        "id": 999, "api_key_id": 692, "model": "deepseek-v4-flash",
        "user_agent": f"StardustWorkbench/{RID}",
        "input_tokens": 10000, "output_tokens": 10000, "cache_read_tokens": 0,
        "input_cost": ".02", "output_cost": ".08", "cache_read_cost": "0",
        "total_cost": ".10", "prompt": "never expose", "api_key": "secret",
        **changes,
    }


def test_receipt_confirms_exact_cost_without_content_or_secrets():
    client = UsageClient([receipt()])
    result = inspect_receipt(RID, 692, client)
    assert result["status"] == "confirmed"
    assert result["actual_micro_cny"] == 200000
    assert "secret" not in str(result) and "never expose" not in str(result)
    assert client.paths == ["/api/v1/usage?page=1&page_size=1000&api_key_id=692&sort_by=id&sort_order=asc"]


@pytest.mark.parametrize(("rows", "status"), [
    ([], "receipt_not_found"),
    ([receipt(), receipt(id=1000)], "ambiguous_receipts"),
    ([receipt(api_key_id=111)], "ownership_mismatch"),
    ([receipt(api_key_id=692.0)], "ownership_mismatch"),
    ([receipt(total_cost=".99")], "invalid_receipt_pricing"),
    ([receipt(model="arbitrary")], "unsupported_model"),
])
def test_receipt_never_guesses_a_charge(rows, status):
    result = inspect_receipt(RID, 692, UsageClient(rows))
    assert result["status"] == status
    assert "actual_micro_cny" not in result


def test_new_text_model_uses_the_same_verified_tariff():
    old = inspect_receipt(RID, 692, UsageClient([receipt()]))
    new = inspect_receipt(RID, 692, UsageClient([receipt(model="deepseek-v4.1-flash")]))
    assert new["status"] == "confirmed"
    assert new["actual_micro_cny"] == old["actual_micro_cny"]
    bad = inspect_receipt(RID, 692, UsageClient([receipt(model="deepseek-v4.1-flash", total_cost=".99")]))
    assert bad["status"] == "invalid_receipt_pricing"


def test_diagnostics_endpoint_requires_separate_secret_and_never_writes(monkeypatch):
    client = TestClient(app_module.app)
    monkeypatch.setenv("BILLING_DIAGNOSTIC_TOKEN", "test-only-probe")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "692")
    calls = []

    def inspect(request_id, key_id):
        calls.append((request_id, key_id))
        return {"status": "receipt_not_found"}

    monkeypatch.setattr("proposal.billing_diagnostics.inspect_receipt", inspect)
    assert client.post("/api/admin/provider-usage", json={"request_id": RID}).status_code == 403
    assert calls == []
    response = client.post("/api/admin/provider-usage", json={"request_id": RID},
                           headers={"x-billing-probe-token": "test-only-probe"})
    assert response.status_code == 200
    assert calls == [(RID, 692)]
    assert client.post("/api/admin/provider-usage", json={"request_id": "http://evil"},
                       headers={"x-billing-probe-token": "test-only-probe"}).status_code == 422


@pytest.mark.parametrize(("request_id", "multiplier"), [("a" * 32, 3), ("m12_" + "a" * 32, 12)])
def test_historical_receipt_uses_its_original_price(request_id, multiplier):
    row = receipt(user_agent=f"StardustWorkbench/{request_id}", actual_cost=".01")
    assert inspect_receipt(request_id, 692, UsageClient([row]))["actual_micro_cny"] == 10000 * multiplier


@pytest.mark.parametrize("response", [
    {"items": [receipt()] + [{"id": n} for n in range(1000, 1999)], "total": 1001, "page": 1, "page_size": 1000},
    {"items": [receipt()], "total": 1, "page": 1, "page_size": 100},
    {"items": [receipt()], "total": 2, "page": 1, "page_size": 1000},
    {"items": [receipt()], "page": 1, "page_size": 1000},
    {"items": [receipt()], "total": 1, "page": 2, "page_size": 1000},
    {"items": [receipt(), receipt()], "total": 2, "page": 1, "page_size": 1000},
])
def test_incomplete_or_silently_capped_snapshot_never_settles(response):
    class Snapshot:
        def _request(self, path):
            return response
    assert inspect_receipt(RID, 692, Snapshot())["status"] == "incomplete_scan"


def test_unique_receipt_after_first_500_rows_can_be_reconciled():
    rows = [{"id": n} for n in range(1, 502)] + [receipt()]
    assert inspect_receipt(RID, 692, UsageClient(rows))["status"] == "confirmed"


class PagedUsageClient:
    def __init__(self, rows, *, mutation=None):
        self.rows = rows
        self.mutation = mutation
        self.paths = []

    def _request(self, path):
        from urllib.parse import parse_qs, urlparse
        self.paths.append(path)
        page = int(parse_qs(urlparse(path).query)["page"][0])
        rows = [dict(row) for row in self.rows[(page - 1) * 1000:page * 1000]]
        total = len(self.rows)
        if self.mutation == "total" and page == 2:
            total += 1
        if self.mutation == "marker" and len(self.paths) > 2 and page == 1:
            rows[0]["user_agent"] = f"StardustWorkbench/{RID}"
        if self.mutation == "price" and len(self.paths) > 2 and page == 2:
            rows[49]["total_cost"] = ".11"
        return {"items": rows, "total": total, "page": page, "page_size": 1000}


def many_receipts():
    rows = [{"id": n} for n in range(1, 1102)]
    rows[1049] = receipt(id=1050)
    return rows


def test_multi_page_receipt_requires_two_identical_complete_scans():
    client = PagedUsageClient(many_receipts())
    result = inspect_receipt(RID, 692, client)
    assert result["status"] == "confirmed" and result["actual_micro_cny"] == 200000
    assert len(client.paths) == 4


def test_multi_page_duplicate_is_never_settled():
    rows = many_receipts()
    rows[0] = receipt(id=1)
    assert inspect_receipt(RID, 692, PagedUsageClient(rows))["status"] == "ambiguous_receipts"


@pytest.mark.parametrize("mutation", ["total", "marker", "price"])
def test_multi_page_changes_during_scan_are_deferred(mutation):
    assert inspect_receipt(RID, 692, PagedUsageClient(many_receipts(), mutation=mutation))["status"] == "incomplete_scan"


def test_multi_page_sorting_and_limit_fail_closed():
    rows = many_receipts()
    rows[0], rows[1] = rows[1], rows[0]
    assert inspect_receipt(RID, 692, PagedUsageClient(rows))["status"] == "incomplete_scan"
    assert inspect_receipt(RID, 692, PagedUsageClient(many_receipts()), max_pages=1)["status"] == "incomplete_scan"
    assert inspect_receipt(RID, 692, PagedUsageClient([{"id": n} for n in range(1, 5002)]))["status"] == "incomplete_scan"


def test_usage_worker_does_not_depend_on_card_redemption_configuration(monkeypatch):
    from proposal.billing_diagnostics import UsageOnlyClient
    monkeypatch.delenv("WOPALLY_CARD_REDEEM_PATH", raising=False)
    monkeypatch.delenv("WOPALLY_CARD_REDEEM_HISTORY_PATH", raising=False)
    client = UsageOnlyClient(base_url="https://api.wopally.cn", access_token="test", timeout=3)
    assert client.is_configured
    with pytest.raises(ValueError, match="read-only"):
        client._request("/api/v1/cards/redeem", "POST", {})
    with pytest.raises(ValueError, match="read-only"):
        client._request("/api/v1/usage?page=6&page_size=1000&api_key_id=692&sort_by=id&sort_order=asc")


def test_background_worker_settles_only_confirmed_matched_model():
    from proposal.billing_reconcile import run_once
    calls = []

    def rpc(_store, action, args=None):
        calls.append((action, args))
        if action == "claim":
            return {"status": "claimed", "request_id": RID, "model": "deepseek-v4-flash",
                    "api_key_id": 692, "lease_id": "lease"}
        if action == "complete":
            return {"status": "settled"}
        if action == "alerts":
            return {"alert_count": 0}
        return {"status": "deferred"}

    receipt_data = {"status": "confirmed", "model": "deepseek-v4-flash",
                    "actual_micro_cny": 123, "provider_request_id": "receipt"}
    assert run_once(object(), rpc, lambda *_: receipt_data) == {"status": "settled", "alert_count": 0}
    assert [call[0] for call in calls] == ["claim", "complete", "alerts"]
    calls.clear()
    receipt_data["model"] = "gpt-image-2"
    assert run_once(object(), rpc, lambda *_: receipt_data)["status"] == "deferred"
    assert calls[1][1]["reason"] == "model_mismatch"
    calls.clear()
    assert run_once(object(), rpc, lambda *_: {"status": "receipt_not_found"})["status"] == "deferred"
    assert calls[1][1]["reason"] == "receipt_not_found"


def test_background_endpoint_requires_secret(monkeypatch):
    client = TestClient(app_module.app)
    monkeypatch.setenv("BILLING_DIAGNOSTIC_TOKEN", "test-only-probe")
    monkeypatch.setattr("proposal.billing_reconcile.run_batch",
                        lambda _, **kw: {"status": "idle", "alert_count": 0,
                                         "include_alerts": kw["include_alerts"]})
    assert client.post("/api/admin/reconcile-usage").status_code == 403
    response = client.post("/api/admin/reconcile-usage",
                           headers={"x-billing-probe-token": "test-only-probe"})
    assert response.json() == {"status": "idle", "alert_count": 0, "include_alerts": True}
    response = client.post("/api/admin/reconcile-usage", headers={
        "x-billing-probe-token": "test-only-probe", "x-billing-scheduler-mode": "background"
    })
    assert response.json()["include_alerts"] is False
    assert client.post("/api/admin/configure-reconcile-scheduler").status_code == 403


def test_short_lived_scheduler_signature_and_replay_fence(monkeypatch):
    import hashlib
    import hmac
    from proposal.billing_reconcile import verify_scheduler_tick
    tick = 1_800_000_000  # minute-aligned
    secret = "a" * 64
    signature = hmac.new(secret.encode(), f"stardust-billing-tick:{tick}".encode(),
                         hashlib.sha256).hexdigest()
    assert verify_scheduler_tick(str(tick), signature, secret, now=tick + 5)
    assert not verify_scheduler_tick(str(tick), signature, secret, now=tick + 91)
    assert not verify_scheduler_tick(str(tick), "f" * 64, secret, now=tick + 5)
    assert not verify_scheduler_tick(str(tick + 1), signature, secret, now=tick + 5)
    monkeypatch.setenv("BILLING_DIAGNOSTIC_TOKEN", secret)
    monkeypatch.setattr("proposal.billing_reconcile.time.time", lambda: tick + 5)
    monkeypatch.setattr("proposal.billing_reconcile.worker_rpc", lambda *_: {"status": "accepted"})
    monkeypatch.setattr("proposal.billing_reconcile.run_batch",
                        lambda _, **kw: {"status": "idle", "alert_count": 0,
                                         "include_alerts": kw["include_alerts"]})
    client = TestClient(app_module.app)
    headers = {"x-billing-scheduler-timestamp": str(tick),
               "x-billing-scheduler-signature": signature}
    assert client.post("/api/admin/reconcile-usage", headers=headers).json()["include_alerts"] is False
    monkeypatch.setattr("proposal.billing_reconcile.worker_rpc", lambda *_: {"status": "duplicate"})
    assert client.post("/api/admin/reconcile-usage", headers=headers).json()["processed"] == 0
    headers["x-billing-scheduler-signature"] = "f" * 64
    assert client.post("/api/admin/reconcile-usage", headers=headers).status_code == 403


def test_background_batch_bounds_work_and_preserves_alerts(monkeypatch):
    from proposal.billing_reconcile import run_batch
    calls = []

    def one(*_args, **_kwargs):
        calls.append(1)
        return {"status": "deferred", "alert_count": 1 if len(calls) == 1 else 0}

    monkeypatch.setattr("proposal.billing_reconcile.run_once", one)
    ticks = iter([0, 16])
    assert run_batch(object(), clock=lambda: next(ticks)) == {
        "status": "deferred", "processed": 1, "alert_count": 1,
    }
    calls.clear()
    assert run_batch(object(), clock=lambda: 0) == {
        "status": "deferred", "processed": 5, "alert_count": 1,
    }


def test_balance_never_waits_for_provider_when_background_worker_enabled(monkeypatch, tmp_path):
    from proposal.storage import Store
    store = Store(tmp_path)
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module, "CLOUD_MODE", True)
    monkeypatch.setattr(app_module, "_current_user_id", lambda _: "alice")
    monkeypatch.setattr(app_module, "_platform_bundle_ready", lambda: True)
    monkeypatch.setenv("BILLING_BACKGROUND_RECONCILIATION", "true")
    monkeypatch.setattr(store, "pending_workbench_usage",
                        lambda *_: pytest.fail("balance must not query the provider"))
    assert app_module.get_user_balance(None)["user_id"] == "alice"


def test_scheduled_worker_uses_identifiable_user_agent_without_leaking_secret(monkeypatch, capsys):
    import io
    from scripts import run_billing_reconciliation

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

    def open_request(request, timeout):
        assert request.get_header("User-agent") == "StardustBillingReconciler/1.0"
        assert request.get_header("X-billing-probe-token") == "test-secret"
        return Response(b'{"status":"idle","processed":0,"alert_count":0}')

    monkeypatch.setenv("BILLING_RECONCILIATION_TOKEN", "test-secret")
    monkeypatch.setattr(run_billing_reconciliation.urllib.request, "urlopen", open_request)
    assert run_billing_reconciliation.main() == 0
    assert "test-secret" not in capsys.readouterr().out
