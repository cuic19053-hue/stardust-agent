from __future__ import annotations

import io
import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest

import server.app  # loads the server's proposal module path
from proposal.storage import InsufficientCreditsError, Store
from proposal.supabase_store import SupabaseStore, request_identity
from proposal.workbench_metering import WorkbenchMeter
from proposal.wopally_usage import UsageUnavailable, WopallyUsage
from proposal.wopally_transport import wopally_urlopen
from proposal.official_pricing import official_v1_charge


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def provider_page(rows, *, total=None):
    return json.dumps({"code": 0, "data": {"items": rows, "total": len(rows) if total is None else total,
                                            "page": 1, "page_size": 1000}}).encode()


def test_usage_matches_unique_marker_and_key_and_uses_exact_decimal(monkeypatch):
    request_id = "b" * 32
    def open_request(request, timeout):
        return FakeResponse(provider_page([
            {"id": 55, "api_key_id": 684, "model": "deepseek-v4-flash",
             "user_agent": f"StardustWorkbench/{request_id}", "actual_cost": "0.00000025"},
        ]))

    monkeypatch.setattr("proposal.wopally_transport.urllib.request.urlopen", open_request)
    assert WopallyUsage(token="test-only").find(request_id, 684, "deepseek-v4-flash") == (1, "55")
    with pytest.raises(UsageUnavailable, match="归属不符"):
        WopallyUsage(token="test-only").find(request_id, 999, "deepseek-v4-flash")


def test_new_requests_charge_official_two_times(monkeypatch, tmp_path):
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "paid-test-event-1", 1_000_000)
    meter = WorkbenchMeter(store, "alice", 684)
    request_id = meter.reserve("deepseek-v4-flash")
    assert request_id.startswith("o2x1_")

    def open_request(request, timeout):
        return FakeResponse(provider_page([
            {"id": 55, "api_key_id": 684, "model": "deepseek-v4-flash",
             "user_agent": f"StardustWorkbench/{request_id}", "actual_cost": "999",
             "input_tokens": 10000, "output_tokens": 10000, "cache_read_tokens": 0,
             "input_cost": ".02", "output_cost": ".08", "cache_read_cost": 0,
             "total_cost": ".10"},
        ]))

    monkeypatch.setattr("proposal.wopally_transport.urllib.request.urlopen", open_request)
    assert WopallyUsage(token="test-only").find(request_id, 684, "deepseek-v4-flash") == (200_000, "55")
    meter.usage = WopallyUsage(token="test-only")
    meter.settle(request_id, "deepseek-v4-flash")
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 800_000


@pytest.mark.parametrize(("legacy_request_id", "expected"), [
    ("a" * 32, 30_000), ("m12_" + "a" * 32, 120_000),
])
def test_pending_pre_change_request_keeps_original_price(monkeypatch, legacy_request_id, expected):

    def open_request(request, timeout):
        return FakeResponse(provider_page([
            {"id": 56, "api_key_id": 684, "model": "deepseek-v4-flash",
             "user_agent": f"StardustWorkbench/{legacy_request_id}", "actual_cost": "0.01"},
        ]))

    monkeypatch.setattr("proposal.wopally_transport.urllib.request.urlopen", open_request)
    assert WopallyUsage(token="test-only").find(legacy_request_id, 684, "deepseek-v4-flash") == (expected, "56")


@pytest.mark.parametrize("duplicate", [True, False])
def test_immediate_settlement_refuses_ambiguous_or_truncated_receipts(monkeypatch, tmp_path, duplicate):
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "paid-test-unsafe-lookup", 1_000_000)
    meter = WorkbenchMeter(store, "alice", 684)
    request_id = meter.reserve("deepseek-v4-flash")
    row = {"id": 55, "api_key_id": 684, "model": "deepseek-v4-flash",
           "user_agent": f"StardustWorkbench/{request_id}", "input_tokens": 10000,
           "output_tokens": 10000, "cache_read_tokens": 0, "input_cost": ".02",
           "output_cost": ".08", "cache_read_cost": "0", "total_cost": ".10"}
    rows = [row, {**row, "id": 56}] if duplicate else [row]
    body = provider_page(rows, total=len(rows) if duplicate else 1001)
    monkeypatch.setattr("proposal.wopally_transport.urllib.request.urlopen",
                        lambda request, timeout: FakeResponse(body))
    meter.usage = WopallyUsage(token="test-only")
    assert meter.settle(request_id, "deepseek-v4-flash") is None
    with store.connect() as db:
        event = db.execute("SELECT status FROM workbench_usage_events WHERE request_id=?", (request_id,)).fetchone()
    assert event["status"] == "reserved"


def test_official_image_standard_token_prices_and_fixed_fx():
    row = {"input_tokens": 1000, "output_tokens": 1650, "image_output_tokens": 1650,
           "image_count": 1}
    # ($0.005 + $0.0495) * 6.705025 * 0.9, rounded up to micro-CNY.
    assert official_v1_charge(row, "gpt-image-2") == 328882
    row.pop("image_output_tokens")
    with pytest.raises(KeyError):
        official_v1_charge(row, "gpt-image-2")


@pytest.mark.parametrize("model", ["deepseek-v4-flash", "deepseek-v4.1-flash"])
def test_official_deepseek_off_peak_and_tariff_validation(model):
    row = {"input_tokens": 10000, "output_tokens": 10000, "cache_read_tokens": 10000,
           "input_cost": ".01", "output_cost": ".04", "cache_read_cost": ".0002",
           "total_cost": ".0502"}
    assert official_v1_charge(row, model) == 45180
    row["total_cost"] = ".1"
    with pytest.raises(ValueError, match="tariff"):
        official_v1_charge(row, model)


@pytest.mark.parametrize("value", [None, -1, 1.5, True, "1000"])
def test_official_price_rejects_unverified_usage(value):
    with pytest.raises((ValueError, KeyError)):
        official_v1_charge({"input_tokens": value}, "gpt-image-2")


def test_meter_reserves_once_then_refunds_difference_without_cross_user_spend(tmp_path):
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "paid-test-event-1", 500_000)
    meter = WorkbenchMeter(store, "alice", 684)
    request_id = meter.reserve("deepseek-v4-flash")
    with pytest.raises(InsufficientCreditsError):
        WorkbenchMeter(store, "bob", 684).reserve("deepseek-v4-flash")
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 300_000
    meter.usage.find = lambda *args: (150_000, "provider-log-55")
    meter.settle(request_id, "deepseek-v4-flash")
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 350_000
    assert store.get_workbench_credit_balance("bob")["balance_micro_cny"] == 0
    meter.settle(request_id, "deepseek-v4-flash")
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 350_000


def test_supabase_narrow_capability_uses_verified_user_jwt(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBENCH_BACKEND_SECRET", "test-server-capability")
    store = SupabaseStore(
        "https://project.example.test", "public-test-key",
        data_dir=tmp_path, service_role_key="",
    )
    seen = {}

    def fake_open(request, timeout):
        seen["url"] = request.full_url
        seen["authorization"] = request.get_header("Authorization")
        seen["body"] = json.loads(request.data)
        return FakeResponse(b'{"status":"reserved","balance_micro_cny":0}')

    monkeypatch.setattr("proposal.supabase_store.supabase_urlopen", fake_open)
    context = request_identity.set({"access_token": "signed-user-jwt", "user_id": "alice"})
    try:
        store.reserve_workbench_usage("alice", "request-12345", "deepseek-v4-flash", 1_000_000, 692)
    finally:
        request_identity.reset(context)
    assert seen["url"].endswith("/rpc/workbench_backend_reserve_usage")
    assert seen["authorization"] == "Bearer signed-user-jwt"
    assert seen["body"]["p_server_secret"] == "test-server-capability"
    assert seen["body"]["p_user_id"] == "alice"


def test_supabase_existing_balance_code_completion_uses_narrow_capability(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBENCH_BACKEND_SECRET", "test-server-capability")
    store = SupabaseStore("https://project.example.test", "public-test-key",
                          data_dir=tmp_path, service_role_key="")
    seen = {}

    def fake_open(request, timeout):
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data)
        return FakeResponse(b'{"status":"credited","balance_micro_cny":1000000}')

    monkeypatch.setattr("proposal.supabase_store.supabase_urlopen", fake_open)
    context = request_identity.set({"access_token": "signed-user-jwt", "user_id": "alice"})
    try:
        store.complete_workbench_card_redemption("intent-123", 1_000_000, 9001)
    finally:
        request_identity.reset(context)
    assert seen["url"].endswith("/rpc/workbench_backend_complete_card_redemption")
    assert seen["body"]["p_server_secret"] == "test-server-capability"
    assert seen["body"]["p_face_value_micro_cny"] == 1_000_000


def test_pinned_origin_rejects_other_hosts_and_private_ips(monkeypatch):
    monkeypatch.setenv("WOPALLY_ORIGIN_IP", "138.91.107.2")
    with pytest.raises(ValueError, match="verified HTTPS host"):
        wopally_urlopen(urllib.request.Request("https://example.com/v1/models"))
    monkeypatch.setenv("WOPALLY_ORIGIN_IP", "127.0.0.1")
    with pytest.raises(ValueError, match="public IP"):
        wopally_urlopen(urllib.request.Request("https://api.wopally.cn/health"))


@pytest.mark.parametrize("failure", ["tcp", "tls", "read"])
def test_pinned_chat_only_marks_errors_before_the_post(monkeypatch, failure):
    import socket
    import ssl
    import http.client
    from unittest.mock import Mock
    from proposal.wopally_transport import RelayConnectionNotEstablished

    monkeypatch.setenv("WOPALLY_ORIGIN_IP", "138.91.107.2")
    sock = Mock()
    def connect(address, timeout, source):
        assert timeout == 5
        if failure == "tcp":
            raise TimeoutError()
        return sock

    def handshake(context, raw, server_hostname):
        assert raw is sock and server_hostname == "api.wopally.cn"
        if failure == "tls":
            raise ssl.SSLError()
        return sock

    def interrupted_read(response):
        raise ConnectionResetError()

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", handshake)
    monkeypatch.setattr(http.client.HTTPResponse, "begin", interrupted_read)
    req = urllib.request.Request("https://api.wopally.cn/v1/chat/completions", data=b"test")
    with pytest.raises(OSError) as err:
        wopally_urlopen(req, timeout=40)
    assert isinstance(err.value, RelayConnectionNotEstablished) == (failure != "read")
    if failure == "read":
        assert sock.sendall.called
        sock.settimeout.assert_called_with(40)
    else:
        sock.sendall.assert_not_called()


def test_official_2x_pricing():
    from proposal.official_pricing import official_2x_charge
    row_text = {"input_tokens": 10000, "output_tokens": 10000, "cache_read_tokens": 10000,
                "input_cost": ".01", "output_cost": ".04", "cache_read_cost": ".0002",
                "total_cost": ".0502"}
    assert official_2x_charge(row_text, "deepseek-v4-flash") == 100400

    row_img = {"input_tokens": 1000, "output_tokens": 1650, "image_output_tokens": 1650, "image_count": 1}
    assert official_2x_charge(row_img, "gpt-image-2") == 730848


@pytest.mark.parametrize("status", ["reserved", "needs_review"])
def test_unresolved_receipt_does_not_lock_user_or_auto_refund(tmp_path, status):
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "payment-nonblocking", 1_000_000)
    store.reserve_workbench_usage("alice", "old-request", "model-a", 200_000, 692)
    if status == "needs_review":
        store.settle_workbench_usage("old-request", 250_000, "provider-old")
    with store.connect() as db:
        db.execute("UPDATE workbench_usage_events SET created_at='2020-01-01T00:00:00+00:00'")
    assert store.reserve_workbench_usage(
        "alice", "next-request", "model-a", 200_000, 692
    )["status"] == "reserved"
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 600_000
    with store.connect() as db:
        assert db.execute(
            "SELECT status FROM workbench_usage_events WHERE request_id='old-request'"
        ).fetchone()["status"] == status
        assert db.execute(
            "SELECT COUNT(*) FROM workbench_credit_transactions WHERE kind='usage_refund'"
        ).fetchone()[0] == 0


def test_delayed_receipt_does_not_interrupt_agent_tool_loop(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "payment-tool-loop", 1_000_000)
    meter = WorkbenchMeter(store, "alice", 692)
    monkeypatch.setattr("proposal.workbench_metering.time.sleep", lambda _: None)
    meter.usage.find = lambda *args: None
    first = meter.reserve("deepseek-v4-flash")
    assert meter.settle(first, "deepseek-v4-flash") is None
    second = meter.reserve("deepseek-v4-flash")
    assert second != first
    meter.usage.find = lambda *args: (50_000, "provider-delayed")
    assert meter.settle(first, "deepseek-v4-flash")["status"] == "settled"
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 750_000


def test_concurrent_reservations_still_cannot_overdraw_or_double_charge(tmp_path):
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "payment-concurrent", 1_000_000)

    def reserve(index):
        try:
            return store.reserve_workbench_usage(
                "alice", f"parallel-{index}", "model-a", 200_000, 692
            )
        except InsufficientCreditsError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(12)))
    assert sum(result is not None for result in results) == 5
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 0
    with store.connect() as db:
        request_id = db.execute("SELECT request_id FROM workbench_usage_events LIMIT 1").fetchone()[0]
    assert store.reserve_workbench_usage("alice", request_id, "model-a", 200_000, 692)["duplicate"]
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 0


def test_background_enabled_bounds_inline_lookup_and_keeps_unverified_hold(monkeypatch, tmp_path):
    monkeypatch.setenv("BILLING_BACKGROUND_RECONCILIATION", "true")
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "payment-fast-check", 1_000_000)
    meter = WorkbenchMeter(store, "alice", 692)
    assert meter.usage.timeout == 2 and meter.usage.max_pages == 1
    calls = []
    meter.usage.find = lambda *args: calls.append(args) or None
    monkeypatch.setattr("proposal.workbench_metering.time.sleep",
                        lambda *_: pytest.fail("inline lookup must not retry"))
    request_id = meter.reserve("deepseek-v4-flash")
    assert meter.settle(request_id, "deepseek-v4-flash") is None
    assert len(calls) == 1
    assert store.pending_workbench_usage("alice")[0]["request_id"] == request_id
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 800_000


def test_worker_settles_actual_standby_receipt_after_primary_refund(tmp_path):
    store = Store(tmp_path)
    store.grant_workbench_payment_credits("alice", "standby-test", 500_000)
    primary = WorkbenchMeter(store, "alice", 17)
    backup = WorkbenchMeter(store, "alice", 23)
    model = "deepseek-v4-flash"
    assert primary.refund(primary.reserve(model))["status"] == "refunded"
    request_id = backup.reserve(model)
    looked_up = []

    def find(marker, key_id, expected_model):
        assert (marker, expected_model) == (request_id, model)
        looked_up.append(key_id)
        return (28_000, "provider-standby-23") if key_id == 23 else None

    primary.usage.find = find
    assert primary.settle(request_id, model, alternate_key_id=23)["status"] == "settled"
    assert looked_up == [17, 23]
    assert store.get_workbench_credit_balance("alice")["balance_micro_cny"] == 472_000


@pytest.mark.parametrize(("timestamp", "expected"), [
    ("2026-12-02T09:00:00+08:00", 968), ("2026-12-02T12:00:00+08:00", 484),
    ("2026-12-02T14:00:00+08:00", 968), ("2026-12-02T18:00:00+08:00", 484),
    ("2026-10-01T10:00:00+08:00", 484), ("2026-12-05T10:00:00+08:00", 484),
])
def test_official_flash_time_of_use_cost(timestamp, expected):
    from datetime import datetime
    from proposal.official_pricing import direct_flash_receipt
    row = {"model": "deepseek-flash", "id": "response123",
           "created": int(datetime.fromisoformat(timestamp).timestamp()),
           "usage": {"prompt_cache_hit_tokens": 100, "prompt_cache_miss_tokens": 200,
                     "prompt_tokens": 300, "completion_tokens": 10, "total_tokens": 310}}
    assert direct_flash_receipt(row) == (expected, "deepseek_response123")
    row["usage"]["prompt_tokens"] = 299
    with pytest.raises(ValueError):
        direct_flash_receipt(row)
