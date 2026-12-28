import pytest
import server.app  # Initialise the proposal module path.

from proposal.purchase_products import PRODUCTS, purchase_product


def test_complete_project_price_and_scope():
    item = purchase_product("complete_project")
    assert (item.price_fen, item.entitlement) == (990, "one_project")
    assert item.includes_images and item.unlimited_revisions
    assert not item.shared_workspace


def test_shared_lifetime_price_and_scope():
    item = purchase_product("shared_lifetime")
    assert (item.price_fen, item.entitlement) == (19990, "lifetime_unlimited")
    assert item.includes_images and item.unlimited_revisions and item.shared_workspace


def test_product_prices_cannot_be_overwritten_or_supplied_by_the_client():
    with pytest.raises(TypeError):
        PRODUCTS["complete_project"] = None
    with pytest.raises(ValueError):
        purchase_product("other")
