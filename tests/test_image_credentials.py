import base64
import io
import json
from types import SimpleNamespace

import pytest

import server.app  # initialise the proposal module path
import importlib
from proposal.agent import ModelUnavailable
from proposal import workbench_images


def test_image_request_uses_image_key_and_matching_meter(monkeypatch):
    monkeypatch.setenv("WOPALLY_IMAGE_API_KEY", "image-secret")
    monkeypatch.setenv("WOPALLY_IMAGE_API_KEY_ID", "42")
    monkeypatch.setenv("WOPALLY_MODEL_BASE_URL", "https://example.test/v1")
    seen = {}
    class Meter:
        api_key_id = 42
        def reserve(self, model, amount, *, input_text):
            seen["reservation"] = (model, amount)
            return "test-request"
        def complete_interaction(self, *args):
            pass
    png = b"\x89PNG\r\n\x1a\nexample"
    def send(request, timeout):
        seen["authorization"] = request.get_header("Authorization")
        return io.BytesIO(json.dumps({"data": [{"b64_json": base64.b64encode(png).decode()}]}).encode())
    monkeypatch.setattr(workbench_images, "wopally_urlopen", send)
    assert workbench_images.generate_image_deferred("test", Meter())[0] == png
    assert seen == {"reservation": ("gpt-image-2", 2_000_000), "authorization": "Bearer image-secret"}


def test_image_credentials_fail_closed_before_reserving(monkeypatch):
    monkeypatch.setenv("WOPALLY_IMAGE_API_KEY", "image-secret")
    monkeypatch.setenv("WOPALLY_IMAGE_API_KEY_ID", "42")
    with pytest.raises(ModelUnavailable, match="不匹配"):
        workbench_images.generate_image_deferred("test", SimpleNamespace(api_key_id=7))
    monkeypatch.delenv("WOPALLY_IMAGE_API_KEY_ID")
    with pytest.raises(ModelUnavailable, match="不完整"):
        workbench_images.image_credentials()


def test_image_credentials_preserve_legacy_configuration(monkeypatch):
    monkeypatch.delenv("WOPALLY_IMAGE_API_KEY", raising=False)
    monkeypatch.delenv("WOPALLY_IMAGE_API_KEY_ID", raising=False)
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY", "legacy-secret")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "17")
    assert workbench_images.image_credentials() == ("legacy-secret", 17)


def test_direct_project_image_uses_project_reservation_and_settles_same_call(monkeypatch):
    app = importlib.import_module("server.app")
    owner, project = "buyer", "a" * 32
    image = b"\x89PNG\r\n\x1a\nexample"
    calls = []

    class Store:
        def reserve_workbench_project_image(self, user, scope, request_id, key_id):
            calls.append(("reserve", user, scope, request_id, key_id))
            return {"status": "reserved", "duplicate": False, "purchase_covered": True}

        def settle_workbench_usage(self, request_id, amount, provider_id):
            calls.append(("settle", request_id, amount, provider_id))
            return {"status": "settled", "duplicate": False, "purchase_covered": True}

    def provider(request, timeout):
        calls.append(("provider", request.get_header("User-agent")))
        return io.BytesIO(json.dumps({"data": [{"b64_json": base64.b64encode(image).decode()}]}).encode())

    monkeypatch.setenv("WOPALLY_IMAGE_API_KEY", "fixture")
    monkeypatch.setenv("WOPALLY_IMAGE_API_KEY_ID", "42")
    monkeypatch.setenv("WOPALLY_MODEL_BASE_URL", "https://example.test/v1")
    monkeypatch.setattr(app, "store", Store())
    monkeypatch.setattr(app.cloud_business, "enabled", lambda: True)
    monkeypatch.setattr(app, "_current_user_id", lambda request: owner)
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda: True)
    monkeypatch.setattr(workbench_images, "wopally_urlopen", provider)
    monkeypatch.setattr("proposal.workbench_metering.WopallyUsage.find",
                        lambda self, request_id, key_id, model: (17, "fixture_image"))

    payload = app.EngineProjectImage(project_id=project, request={"prompt": "项目示意图"})
    assert base64.b64decode(app.direct_project_image(payload, None)["content_base64"]) == image
    request_id = calls[0][3]
    assert calls == [("reserve", owner, project, request_id, 42),
                     ("provider", f"StardustWorkbench/{request_id}"),
                     ("settle", request_id, 17, "fixture_image")]
