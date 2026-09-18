"""Optimised catalogue reads."""

from __future__ import annotations

from apps.catalog.models import PriceHistory, Product, ProductVariant


def current_price(variant: ProductVariant) -> PriceHistory | None:
    """The variant's open (``valid_to is None``) price row, if any.

    List views serialize many variants at once and prefetch each one's
    ``price_history`` for exactly this — read the cache Django already
    populated instead of running one more query per variant (was a real N+1:
    a page of 25 variants cost 25 extra queries here alone). Falls back to a
    direct query for the single-variant callers (checkout, discounts, sales)
    that never prefetch it.
    """
    if "price_history" in getattr(variant, "_prefetched_objects_cache", {}):
        open_rows = [r for r in variant.price_history.all() if r.valid_to is None]
        return max(open_rows, key=lambda r: r.valid_from, default=None)
    return (
        PriceHistory.objects.filter(variant=variant, valid_to__isnull=True)
        .order_by("-valid_from")
        .first()
    )


def variants_for_branch(branch_id, *, active_only=False):
    queryset = (
        ProductVariant.objects.select_related(
            "product", "product__brand", "product__category"
        )
        .filter(product__branch_id=branch_id)
        .prefetch_related("price_history")
    )
    if active_only:
        queryset = queryset.filter(is_active=True, product__is_active=True)
    return queryset


def products_for_branch(branch_id, *, active_only=False):
    queryset = (
        Product.objects.select_related("brand", "category")
        .filter(branch_id=branch_id)
        .prefetch_related("variants")
    )
    if active_only:
        queryset = queryset.filter(is_active=True)
    return queryset
