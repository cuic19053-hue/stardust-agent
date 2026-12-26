"""Server-owned product definitions; purchasing is not enabled here."""
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class PurchaseProduct:
    code: str
    price_fen: int
    entitlement: str
    includes_images: bool
    unlimited_revisions: bool
    shared_account: bool


PRODUCTS = MappingProxyType({
    "complete_project": PurchaseProduct(
        code="complete_project", price_fen=990, entitlement="one_project",
        includes_images=True, unlimited_revisions=True, shared_account=False,
    ),
    "shared_lifetime": PurchaseProduct(
        code="shared_lifetime", price_fen=19990, entitlement="lifetime_unlimited",
        includes_images=True, unlimited_revisions=True, shared_account=True,
    ),
})


def purchase_product(code: str) -> PurchaseProduct:
    """Look up the authoritative price; never accept a price from the client."""
    try:
        return PRODUCTS[code]
    except (KeyError, TypeError):
        raise ValueError("未知商品") from None
