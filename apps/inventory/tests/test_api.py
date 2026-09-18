from decimal import Decimal

import pytest

from apps.accounts.tests.factories import EmployeeFactory
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.inventory.models import InventoryBalance, Restock, RestockItem, RestockStatus
from apps.inventory.services.stock import open_stock

from .factories import SupplierFactory

pytestmark = pytest.mark.django_db

SUPPLIERS = "/api/v1/suppliers/"
RESTOCKS = "/api/v1/restocks/"
INVENTORY = "/api/v1/inventory/"


class TestSupplierIsOwnerOnly:
    def test_employee_gets_403_on_suppliers(self, login_as, employee):
        assert login_as(employee).get(SUPPLIERS).status_code == 403

    def test_owner_can_create_supplier(self, login_as, owner, branch):
        res = login_as(owner).post(SUPPLIERS, {"name": "PaintCo", "phone": "0803"})
        assert res.status_code == 201
        assert res.json()["name"] == "PaintCo"

    def test_supplier_delete_blocked(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        assert login_as(owner).delete(f"{SUPPLIERS}{supplier.id}/").status_code == 405


class TestSupplierNameUniqueness:
    """Live bug: two suppliers named identically were indistinguishable in
    every picker that lists them by name alone (e.g. Restocking's supplier
    dropdown), risking a restock recorded against the wrong one. Matches the
    branch+name rule Category/Brand already enforce (apps/catalog/models.py)."""

    def test_rejects_an_exact_duplicate_name_on_the_same_branch(
        self, login_as, owner, branch
    ):
        SupplierFactory(branch=branch, name="Dulux Distributors")
        res = login_as(owner).post(SUPPLIERS, {"name": "Dulux Distributors"})
        assert res.status_code == 400
        assert "already exists" in res.json()["field_errors"]["name"][0]

    def test_rejects_a_duplicate_that_only_differs_by_case(
        self, login_as, owner, branch
    ):
        SupplierFactory(branch=branch, name="Dulux Distributors")
        res = login_as(owner).post(SUPPLIERS, {"name": "DULUX DISTRIBUTORS"})
        assert res.status_code == 400
        assert "already exists" in res.json()["field_errors"]["name"][0]

    def test_a_different_name_is_unaffected(self, login_as, owner, branch):
        SupplierFactory(branch=branch, name="Dulux Distributors")
        res = login_as(owner).post(SUPPLIERS, {"name": "Berger Paints Ltd"})
        assert res.status_code == 201

    def test_the_same_name_on_a_different_branch_is_allowed(self, login_as, owner):
        other_branch_supplier = SupplierFactory(name="Dulux Distributors")
        assert other_branch_supplier.branch_id != owner.branch_id
        res = login_as(owner).post(SUPPLIERS, {"name": "Dulux Distributors"})
        assert res.status_code == 201

    def test_updating_a_supplier_to_its_own_unchanged_name_still_works(
        self, login_as, owner, branch
    ):
        supplier = SupplierFactory(branch=branch, name="Dulux Distributors")
        res = login_as(owner).patch(
            f"{SUPPLIERS}{supplier.id}/", {"phone": "0809"}, format="json"
        )
        assert res.status_code == 200

    def test_renaming_a_supplier_onto_another_ones_name_is_still_rejected(
        self, login_as, owner, branch
    ):
        SupplierFactory(branch=branch, name="Dulux Distributors")
        other = SupplierFactory(branch=branch, name="Berger Paints Ltd")
        res = login_as(owner).patch(
            f"{SUPPLIERS}{other.id}/", {"name": "Dulux Distributors"}, format="json"
        )
        assert res.status_code == 400


def _create_draft(client, supplier, items):
    return client.post(
        RESTOCKS,
        {"supplier": str(supplier.id), "date": "2026-08-01", "items": items},
        format="json",
    )


class TestDraftRestockTotal:
    """``total_cost`` is the server-calculated purchase total of the delivery —
    the exact Decimal sum of every item's ``quantity * unit_cost`` — for a DRAFT
    just as for a CONFIRMED restock. It is not zero until confirmation."""

    def test_draft_total_cost_equals_the_sum_of_line_totals(
        self, login_as, owner, branch
    ):
        supplier = SupplierFactory(branch=branch)
        product = ProductFactory(branch=branch)
        v1 = ProductVariantFactory(product=product)
        v2 = ProductVariantFactory(product=product)
        client = login_as(owner)

        # the reproduction case: one line of 13 @ 1200.00 = 15600.00, plus another
        rid = _create_draft(
            client,
            supplier,
            [
                {"variant": str(v1.id), "quantity": 13, "unit_cost": "1200.00"},
                {"variant": str(v2.id), "quantity": 4, "unit_cost": "250.00"},
            ],
        ).json()["id"]

        body = client.get(f"{RESTOCKS}{rid}/").json()
        assert body["status"] == "DRAFT"
        line_sum = sum(Decimal(i["line_total"]) for i in body["items"])
        assert line_sum == Decimal("16600.00")
        assert Decimal(body["total_cost"]) == Decimal("16600.00")
        assert body["total_cost"] == "16600.00"

        # nothing moved while it is a draft
        assert not InventoryBalance.objects.filter(branch=branch).exists()

    def test_single_item_draft_total(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        variant = ProductVariantFactory(product=ProductFactory(branch=branch))
        client = login_as(owner)
        rid = _create_draft(
            client,
            supplier,
            [{"variant": str(variant.id), "quantity": 13, "unit_cost": "1200.00"}],
        ).json()["id"]
        assert client.get(f"{RESTOCKS}{rid}/").json()["total_cost"] == "15600.00"

    def test_draft_total_is_exact_decimal(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        product = ProductFactory(branch=branch)
        v1 = ProductVariantFactory(product=product)
        v2 = ProductVariantFactory(product=product)
        client = login_as(owner)
        rid = _create_draft(
            client,
            supplier,
            [
                {"variant": str(v1.id), "quantity": 7, "unit_cost": "1200.33"},
                {"variant": str(v2.id), "quantity": 3, "unit_cost": "0.01"},
            ],
        ).json()["id"]
        # 7 * 1200.33 = 8402.31 ; 3 * 0.01 = 0.03
        assert client.get(f"{RESTOCKS}{rid}/").json()["total_cost"] == "8402.34"

    def test_draft_total_survives_confirmation_unchanged(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        product = ProductFactory(branch=branch)
        v1 = ProductVariantFactory(product=product)
        v2 = ProductVariantFactory(product=product)
        client = login_as(owner)
        rid = _create_draft(
            client,
            supplier,
            [
                {"variant": str(v1.id), "quantity": 13, "unit_cost": "1200.00"},
                {"variant": str(v2.id), "quantity": 4, "unit_cost": "250.00"},
            ],
        ).json()["id"]
        draft_total = client.get(f"{RESTOCKS}{rid}/").json()["total_cost"]
        confirmed = client.post(f"{RESTOCKS}{rid}/confirm/").json()
        assert confirmed["total_cost"] == draft_total == "16600.00"

    def test_editing_draft_metadata_keeps_the_total(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        variant = ProductVariantFactory(product=ProductFactory(branch=branch))
        client = login_as(owner)
        rid = _create_draft(
            client,
            supplier,
            [{"variant": str(variant.id), "quantity": 13, "unit_cost": "1200.00"}],
        ).json()["id"]
        patched = client.patch(
            f"{RESTOCKS}{rid}/", {"supplier_invoice_number": "INV-9"}, format="json"
        )
        assert patched.status_code == 200, patched.content
        assert client.get(f"{RESTOCKS}{rid}/").json()["total_cost"] == "15600.00"

    def test_restock_totals_never_leak_to_an_employee(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        variant = ProductVariantFactory(product=ProductFactory(branch=branch))
        rid = _create_draft(
            login_as(owner),
            supplier,
            [{"variant": str(variant.id), "quantity": 13, "unit_cost": "1200.00"}],
        ).json()["id"]
        emp = EmployeeFactory(branch=branch)
        assert login_as(emp).get(f"{RESTOCKS}{rid}/").status_code == 403
        assert login_as(emp).get(RESTOCKS).status_code == 403


class TestRestockFlow:
    def test_create_draft_then_confirm(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        product = ProductFactory(branch=branch)
        v1 = ProductVariantFactory(product=product)
        v2 = ProductVariantFactory(product=product)
        client = login_as(owner)

        create = client.post(
            RESTOCKS,
            {
                "supplier": str(supplier.id),
                "date": "2026-08-01",
                "items": [
                    {"variant": str(v1.id), "quantity": 10, "unit_cost": "100.00"},
                    {"variant": str(v2.id), "quantity": 4, "unit_cost": "250.00"},
                ],
            },
            format="json",
        )
        assert create.status_code == 201, create.content
        restock_id = create.json()["id"]

        confirm = client.post(f"{RESTOCKS}{restock_id}/confirm/")
        assert confirm.status_code == 200
        assert confirm.json()["status"] == "CONFIRMED"
        assert confirm.json()["total_cost"] == "2000.00"

        assert InventoryBalance.objects.get(branch=branch, variant=v1).quantity == 10
        assert InventoryBalance.objects.get(branch=branch, variant=v2).quantity == 4

        # Second confirm is a conflict.
        again = client.post(f"{RESTOCKS}{restock_id}/confirm/")
        assert again.status_code == 409

    def test_confirmed_restock_cannot_be_edited(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        variant = ProductVariantFactory(product=ProductFactory(branch=branch))
        client = login_as(owner)
        rid = client.post(
            RESTOCKS,
            {
                "supplier": str(supplier.id),
                "date": "2026-08-01",
                "items": [
                    {"variant": str(variant.id), "quantity": 2, "unit_cost": "10.00"}
                ],
            },
            format="json",
        ).json()["id"]
        client.post(f"{RESTOCKS}{rid}/confirm/")
        res = client.patch(f"{RESTOCKS}{rid}/", {"supplier_invoice_number": "X"})
        assert res.status_code == 409

    def test_duplicate_variant_in_items_rejected(self, login_as, owner, branch):
        supplier = SupplierFactory(branch=branch)
        variant = ProductVariantFactory(product=ProductFactory(branch=branch))
        res = login_as(owner).post(
            RESTOCKS,
            {
                "supplier": str(supplier.id),
                "date": "2026-08-01",
                "items": [
                    {"variant": str(variant.id), "quantity": 1, "unit_cost": "5.00"},
                    {"variant": str(variant.id), "quantity": 2, "unit_cost": "6.00"},
                ],
            },
            format="json",
        )
        assert res.status_code == 400


class TestRestockSearch:
    """The frontend's restocks list has a "Search supplier or invoice" box
    (src/app/(app)/restocks/page.tsx) — it must actually filter, not silently
    return everything (DRF's SearchFilter is a no-op without search_fields)."""

    def _restock(self, owner, branch, *, supplier_name, invoice):
        supplier = SupplierFactory(branch=branch, name=supplier_name)
        variant = ProductVariantFactory(product=ProductFactory(branch=branch))
        restock = Restock.objects.create(
            branch=branch,
            supplier=supplier,
            supplier_invoice_number=invoice,
            date="2026-09-01",
            created_by=owner,
        )
        RestockItem.objects.create(
            restock=restock, variant=variant, quantity=1, unit_cost=Decimal("1")
        )
        return restock

    def test_search_matches_supplier_name(self, login_as, owner, branch):
        self._restock(
            owner, branch, supplier_name="Dulux Distributors", invoice="INV-1"
        )
        self._restock(owner, branch, supplier_name="Berger Paints Ltd", invoice="INV-2")

        body = login_as(owner).get(f"{RESTOCKS}?search=dulux").json()
        assert [r["supplier_invoice_number"] for r in body["results"]] == ["INV-1"]

    def test_search_matches_invoice_number(self, login_as, owner, branch):
        self._restock(
            owner, branch, supplier_name="Dulux Distributors", invoice="INV-7742"
        )
        self._restock(
            owner, branch, supplier_name="Berger Paints Ltd", invoice="INV-9001"
        )

        body = login_as(owner).get(f"{RESTOCKS}?search=7742").json()
        assert [r["supplier_invoice_number"] for r in body["results"]] == ["INV-7742"]


class TestInventoryVisibility:
    def test_employee_inventory_hides_cost(self, login_as, owner, branch):
        emp = EmployeeFactory(branch=branch)
        variant = ProductVariantFactory(product__branch=branch, product__is_active=True)
        open_stock(
            branch=branch,
            variant=variant,
            quantity=12,
            unit_cost=Decimal("900.00"),
            created_by=owner,
        )
        row = login_as(emp).get(INVENTORY).json()["results"][0]
        assert row["quantity"] == 12
        assert "average_unit_cost" not in row
        assert "stock_value" not in row

    def test_owner_inventory_shows_cost_and_selling_price(
        self, login_as, owner, branch
    ):
        from apps.catalog.services.pricing import set_active_price

        variant = ProductVariantFactory(product__branch=branch)
        open_stock(
            branch=branch,
            variant=variant,
            quantity=12,
            unit_cost=Decimal("900.00"),
            created_by=owner,
        )
        set_active_price(variant=variant, amount=Decimal("1500.00"), changed_by=owner)
        row = login_as(owner).get(INVENTORY).json()["results"][0]
        assert row["average_unit_cost"] == "900.00"
        assert row["stock_value"] == "10800.00"
        assert row["price"] == "1500.00"  # G26.2 — owner sees the sell price too

    def test_stock_value_is_owner_only(self, login_as, owner, branch):
        emp = EmployeeFactory(branch=branch)
        assert login_as(emp).get(f"{INVENTORY}stock-value/").status_code == 403
        assert login_as(owner).get(f"{INVENTORY}stock-value/").status_code == 200

    def test_low_stock_endpoint(self, login_as, owner, branch):
        low = ProductVariantFactory(product__branch=branch, low_stock_level=10)
        ok = ProductVariantFactory(product__branch=branch, low_stock_level=1)
        open_stock(
            branch=branch,
            variant=low,
            quantity=3,
            unit_cost=Decimal("1"),
            created_by=owner,
        )
        open_stock(
            branch=branch,
            variant=ok,
            quantity=50,
            unit_cost=Decimal("1"),
            created_by=owner,
        )
        body = login_as(owner).get(f"{INVENTORY}low-stock/").json()
        skus = {r["variant_sku"] for r in body["results"]}
        assert low.sku in skus and ok.sku not in skus

    def test_movements_endpoint_owner_only(self, login_as, owner, branch):
        emp = EmployeeFactory(branch=branch)
        variant = ProductVariantFactory(product__branch=branch)
        open_stock(
            branch=branch,
            variant=variant,
            quantity=5,
            unit_cost=Decimal("1"),
            created_by=owner,
        )
        assert (
            login_as(emp).get(f"{INVENTORY}movements/?variant={variant.id}").status_code
            == 403
        )
        res = login_as(owner).get(f"{INVENTORY}movements/?variant={variant.id}")
        assert res.status_code == 200
        row = res.json()["results"][0]
        assert row["movement_type"] == "OPENING"
        # The frontend ledger must show who made the change, not a raw user id.
        assert row["created_by_username"] == owner.username

    def test_movements_created_by_username_is_null_when_actor_is_unset(
        self, login_as, owner, branch
    ):
        variant = ProductVariantFactory(product__branch=branch)
        open_stock(
            branch=branch,
            variant=variant,
            quantity=5,
            unit_cost=Decimal("1"),
            created_by=None,
        )
        res = login_as(owner).get(f"{INVENTORY}movements/?variant={variant.id}")
        assert res.status_code == 200
        assert res.json()["results"][0]["created_by_username"] is None


class TestInventorySearchAndOrdering:
    """G26.1 — the ?search= / ?ordering= params the schema advertises on
    GET /api/v1/inventory/ actually filter and order the branch balances."""

    def _stock(self, owner, branch, *, sku, name, qty):
        v = ProductVariantFactory(
            product=ProductFactory(branch=branch, name=name), sku=sku
        )
        open_stock(
            branch=branch,
            variant=v,
            quantity=qty,
            unit_cost=Decimal("1"),
            created_by=owner,
        )
        return v

    def test_search_matches_sku_or_product_name(self, login_as, owner, branch):
        self._stock(owner, branch, sku="PNT-RED-1", name="Crimson Emulsion", qty=5)
        self._stock(owner, branch, sku="PNT-BLU-1", name="Ocean Gloss", qty=5)
        self._stock(owner, branch, sku="BRSH-2", name="Nylon Brush", qty=5)

        by_sku = login_as(owner).get(f"{INVENTORY}?search=PNT-BLU").json()["results"]
        assert {r["variant_sku"] for r in by_sku} == {"PNT-BLU-1"}

        by_name = login_as(owner).get(f"{INVENTORY}?search=emulsion").json()["results"]
        assert {r["variant_sku"] for r in by_name} == {"PNT-RED-1"}

        assert login_as(owner).get(f"{INVENTORY}?search=zzz").json()["results"] == []

    def test_ordering_by_quantity(self, login_as, owner, branch):
        self._stock(owner, branch, sku="A-1", name="A", qty=30)
        self._stock(owner, branch, sku="B-1", name="B", qty=10)
        self._stock(owner, branch, sku="C-1", name="C", qty=20)

        asc = login_as(owner).get(f"{INVENTORY}?ordering=quantity").json()["results"]
        assert [r["quantity"] for r in asc] == [10, 20, 30]
        desc = login_as(owner).get(f"{INVENTORY}?ordering=-quantity").json()["results"]
        assert [r["quantity"] for r in desc] == [30, 20, 10]

    def test_default_order_is_by_sku(self, login_as, owner, branch):
        self._stock(owner, branch, sku="Z-1", name="Z", qty=1)
        self._stock(owner, branch, sku="A-1", name="A", qty=1)
        rows = login_as(owner).get(INVENTORY).json()["results"]
        assert [r["variant_sku"] for r in rows] == ["A-1", "Z-1"]

    def test_search_is_branch_scoped(self, login_as, owner, branch):
        from apps.accounts.tests.factories import BranchFactory, OwnerFactory

        self._stock(owner, branch, sku="OWNBR-KW-1", name="Keyword Item", qty=5)
        other = BranchFactory(code="OTB1")
        self._stock(
            OwnerFactory(branch=other),
            other,
            sku="OTHBR-KW-1",
            name="Keyword Item",
            qty=5,
        )
        rows = login_as(owner).get(f"{INVENTORY}?search=keyword").json()["results"]
        assert {r["variant_sku"] for r in rows} == {"OWNBR-KW-1"}

    def test_opening_endpoint_rejects_second_call(self, login_as, owner, branch):
        variant = ProductVariantFactory(product__branch=branch)
        client = login_as(owner)
        payload = {"variant": str(variant.id), "quantity": 5, "unit_cost": "10.00"}
        assert client.post(f"{INVENTORY}opening/", payload).status_code == 201
        assert client.post(f"{INVENTORY}opening/", payload).status_code == 409


def test_restock_is_branch_scoped(login_as, owner):
    from apps.accounts.tests.factories import BranchFactory

    from .factories import RestockFactory

    other = RestockFactory(branch=BranchFactory(code="VS80"))
    res = login_as(owner).get(f"{RESTOCKS}{other.id}/")
    assert res.status_code == 404
    assert Restock.objects.filter(status=RestockStatus.DRAFT).exists()


class TestInventoryListPerformance:
    """`_BaseBalanceSerializer.get_price()` called `current_price(balance.
    variant)` for every row — one extra, unprefetched query per balance, so
    this list cost one query per row at any real stock-file size.
    `balances_for_branch()` must prefetch `variant__price_history` and
    `current_price()` must use that cache."""

    def _stocked_variant(self, owner, branch, *, sku, price):
        from apps.catalog.services.pricing import set_active_price

        v = ProductVariantFactory(product=ProductFactory(branch=branch), sku=sku)
        set_active_price(variant=v, amount=price, changed_by=owner)
        open_stock(
            branch=branch,
            variant=v,
            quantity=5,
            unit_cost=Decimal("1"),
            created_by=owner,
        )
        return v

    def test_inventory_list_query_count_is_constant(
        self, login_as, owner, branch, django_assert_max_num_queries
    ):
        for i in range(2):
            self._stocked_variant(owner, branch, sku=f"PERF-{i}", price="1000.00")
        oc = login_as(owner)
        oc.get(INVENTORY)  # warm-up: see the comment in the products list test
        with django_assert_max_num_queries(50) as ctx:
            r1 = oc.get(INVENTORY)
        assert r1.status_code == 200
        baseline = len(ctx.captured_queries)

        for i in range(6):
            self._stocked_variant(owner, branch, sku=f"PERF-MORE-{i}", price="2000.00")
        with django_assert_max_num_queries(baseline) as ctx2:
            r2 = oc.get(INVENTORY)
        assert r2.json()["count"] > r1.json()["count"]
        assert len(ctx2.captured_queries) == baseline
