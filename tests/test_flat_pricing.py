import server.app  # Initialise the proposal module path.
from proposal import flat_pricing


def test_flat_price_includes_both_ends_and_uses_hundredth_point_steps(monkeypatch):
    seen = []
    monkeypatch.setattr(flat_pricing.secrets, "randbelow", lambda n: seen.append(n) or 0)
    assert flat_pricing.choose_chat_price_micro() == 80_000
    monkeypatch.setattr(flat_pricing.secrets, "randbelow", lambda n: seen.append(n) or 40)
    assert flat_pricing.choose_chat_price_micro() == 120_000
    assert seen == [41, 41]
