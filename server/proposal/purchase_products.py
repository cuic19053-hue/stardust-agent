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
    shared_workspace: bool


PRODUCTS = MappingProxyType({
    "complete_project": PurchaseProduct(
        code="complete_project", price_fen=990, entitlement="one_project",
        includes_images=True, unlimited_revisions=True, shared_workspace=False,
    ),
    "five_projects": PurchaseProduct(
        code="five_projects", price_fen=3990, entitlement="five_projects",
        includes_images=True, unlimited_revisions=True, shared_workspace=False,
    ),
    "shared_lifetime": PurchaseProduct(
        code="shared_lifetime", price_fen=19990, entitlement="lifetime_unlimited",
        includes_images=True, unlimited_revisions=True, shared_workspace=True,
    ),
})


def purchase_product(code: str) -> PurchaseProduct:
    """Look up the authoritative price; never accept a price from the client."""
    try:
        return PRODUCTS[code]
    except (KeyError, TypeError):
        raise ValueError("未知商品") from None
