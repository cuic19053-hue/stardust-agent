import base64
import io
import json
from types import SimpleNamespace

import pytest

import server.app  # initialise the proposal module path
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
