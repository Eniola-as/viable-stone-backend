import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.tests.factories import BranchFactory, EmployeeFactory, OwnerFactory
from apps.sales.models import Customer, Sale
from apps.sales.services.sales import CartLine, PaymentLine, create_sale

from .factories import stocked_variant

pytestmark = pytest.mark.django_db

SALES = "/api/v1/sales/"
CUSTOMERS = "/api/v1/customers/"


def _payload(variant, qty, amount, **extra):
    body = {
        "client_sale_id": str(uuid.uuid4()),
        "items": [{"variant": str(variant.id), "quantity": qty}],
        "payments": [{"method": "CASH", "amount": amount, "tendered_amount": amount}],
    }
    body.update(extra)
    return body


class TestCreateSaleApi:
    def test_employee_creates_cash_sale(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1200.00", quantity=10)
        res = login_as(emp).post(SALES, _payload(variant, 2, "2400.00"), format="json")
        assert res.status_code == 201, res.content
        body = res.json()
        assert body["status"] == "COMPLETED"
        assert body["total"] == "2400.00"
        assert body["receipt_number"]
        assert body["items"][0]["unit_price_snapshot"] == "1200.00"

    def test_employee_sale_response_hides_cost(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1000.00", quantity=5)
        body = (
            login_as(emp)
            .post(SALES, _payload(variant, 1, "1000.00"), format="json")
            .json()
        )
        assert "unit_cost_snapshot" not in body["items"][0]
        assert str(body).find("cost") == -1

    def test_owner_sale_response_includes_cost_snapshot(self, login_as, branch, owner):
        variant = stocked_variant(
            branch, owner, price="1000.00", quantity=5, unit_cost="640.00"
        )
        body = (
            login_as(owner)
            .post(SALES, _payload(variant, 1, "1000.00"), format="json")
            .json()
        )
        assert body["items"][0]["unit_cost_snapshot"] == "640.00"

    def test_split_payment_via_api(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1000.00", quantity=5)
        payload = {
            "client_sale_id": str(uuid.uuid4()),
            "items": [{"variant": str(variant.id), "quantity": 3}],
            "payments": [
                {"method": "POS", "amount": "1500.00", "reference": "POS-9"},
                {"method": "TRANSFER", "amount": "1500.00", "reference": "TRX-9"},
            ],
        }
        res = login_as(emp).post(SALES, payload, format="json")
        assert res.status_code == 201
        assert len(res.json()["payments"]) == 2

    def test_payment_mismatch_returns_400_envelope(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1000.00", quantity=5)
        res = login_as(emp).post(SALES, _payload(variant, 2, "1999.99"), format="json")
        assert res.status_code == 400
        assert res.json()["code"] == "payment_mismatch"

    def test_insufficient_stock_returns_409(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1000.00", quantity=1)
        res = login_as(emp).post(SALES, _payload(variant, 5, "5000.00"), format="json")
        assert res.status_code == 409
        assert res.json()["code"] == "stock_not_available"
        assert not Sale.objects.exists()

    def test_idempotent_retry_same_key_returns_same_sale(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1000.00", quantity=10)
        body = _payload(variant, 2, "2000.00")
        first = login_as(emp).post(SALES, body, format="json")
        second = login_as(emp).post(SALES, body, format="json")
        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json()["id"] == second.json()["id"]
        assert Sale.objects.count() == 1

    def test_sale_with_walk_in_customer_creates_no_customer_row(
        self, login_as, branch, owner
    ):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1000.00", quantity=5)
        payload = _payload(variant, 1, "1000.00", customer={"name": "", "phone": ""})
        res = login_as(emp).post(SALES, payload, format="json")
        assert res.status_code == 201
        assert res.json()["customer"] is None
        assert not Customer.objects.exists()

    def test_sale_with_named_customer(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        variant = stocked_variant(branch, owner, price="1000.00", quantity=5)
        payload = _payload(
            variant, 1, "1000.00", customer={"name": "Ada", "phone": "0803 111 2222"}
        )
        res = login_as(emp).post(SALES, payload, format="json")
        assert res.status_code == 201
        customer = Customer.objects.get()
        assert customer.name == "Ada"
        assert customer.phone == "08031112222"


class TestSaleVisibility:
    def _make_sale(self, branch, cashier, owner):
        variant = stocked_variant(branch, owner, price="500.00", quantity=20)
        return create_sale(
            branch=branch,
            cashier=cashier,
            cart=[CartLine(variant_id=variant.id, quantity=1)],
            payments=[
                PaymentLine(method="CASH", amount="500.00", tendered_amount="500.00")
            ],
            client_sale_id=uuid.uuid4(),
        )

    def test_cashier_sees_only_their_own_sales(self, login_as, branch, owner):
        me = EmployeeFactory(branch=branch, username="me")
        other = EmployeeFactory(branch=branch, username="other")
        mine = self._make_sale(branch, me, owner)
        theirs = self._make_sale(branch, other, owner)

        body = login_as(me).get(SALES).json()
        ids = {row["id"] for row in body["results"]}
        assert str(mine.id) in ids
        assert str(theirs.id) not in ids

    def test_owner_sees_all_branch_sales(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        self._make_sale(branch, emp, owner)
        self._make_sale(branch, owner, owner)
        assert login_as(owner).get(SALES).json()["count"] == 2

    def test_cross_branch_sale_id_is_404(self, login_as, branch, owner):
        other_branch = BranchFactory(code="VS61")
        other_owner = OwnerFactory(branch=other_branch)
        other_emp = EmployeeFactory(branch=other_branch)
        outside = self._make_sale(other_branch, other_emp, other_owner)
        assert login_as(owner).get(f"{SALES}{outside.id}/").status_code == 404

    def test_sales_are_not_deletable(self, login_as, branch, owner):
        emp = EmployeeFactory(branch=branch)
        sale = self._make_sale(branch, emp, owner)
        assert login_as(owner).delete(f"{SALES}{sale.id}/").status_code == 405


class TestSaleSearch:
    """The frontend's sales history page has a "Receipt or customer" search box
    (src/app/(app)/sales/page.tsx) — it must actually filter (DRF's SearchFilter
    is a silent no-op without search_fields)."""

    def _sale(self, branch, cashier, owner, *, customer_name=None):
        variant = stocked_variant(branch, owner, price="500.00", quantity=20)
        customer = (
            Customer.objects.create(branch=branch, name=customer_name)
            if customer_name
            else None
        )
        return create_sale(
            branch=branch,
            cashier=cashier,
            cart=[CartLine(variant_id=variant.id, quantity=1)],
            payments=[
                PaymentLine(method="CASH", amount="500.00", tendered_amount="500.00")
            ],
            client_sale_id=uuid.uuid4(),
            customer=customer,
        )

    def test_search_matches_receipt_number(self, login_as, branch, owner):
        target = self._sale(branch, owner, owner)
        self._sale(branch, owner, owner)

        body = login_as(owner).get(f"{SALES}?search={target.receipt_number}").json()
        assert {r["id"] for r in body["results"]} == {str(target.id)}

    def test_search_matches_customer_name(self, login_as, branch, owner):
        target = self._sale(branch, owner, owner, customer_name="Adaeze Okafor")
        self._sale(branch, owner, owner, customer_name="Chidi Eze")

        body = login_as(owner).get(f"{SALES}?search=adaeze").json()
        assert {r["id"] for r in body["results"]} == {str(target.id)}


class TestSalePeriodFilter:
    """The cashier dashboard's "My sales" tile has a Today/Week/Month control
    (src/app/(app)/dashboard/page.tsx) — /sales/ must actually support
    ?period= for it to have any effect.

    Dates are built relative to the real "now" (never frozen) — DRF's
    throttle timer and freezegun don't mix, so every other API-level test in
    this module avoids freeze_time around the actual request too."""

    def _sale_backdated(self, branch, cashier, owner, created_at):
        variant = stocked_variant(branch, owner, price="500.00", quantity=20)
        sale = create_sale(
            branch=branch,
            cashier=cashier,
            cart=[CartLine(variant_id=variant.id, quantity=1)],
            payments=[
                PaymentLine(method="CASH", amount="500.00", tendered_amount="500.00")
            ],
            client_sale_id=uuid.uuid4(),
        )
        Sale.objects.filter(pk=sale.pk).update(created_at=created_at)
        return sale

    def test_period_today_excludes_an_earlier_sale(self, login_as, branch, owner):
        now = timezone.now()
        self._sale_backdated(branch, owner, owner, now - timedelta(days=3))
        today_sale = self._sale_backdated(branch, owner, owner, now)

        body = login_as(owner).get(f"{SALES}?period=today").json()
        assert {r["id"] for r in body["results"]} == {str(today_sale.id)}

    def test_period_week_excludes_a_sale_from_over_a_week_ago(
        self, login_as, branch, owner
    ):
        now = timezone.now()
        self._sale_backdated(branch, owner, owner, now - timedelta(days=8))
        this_week_sale = self._sale_backdated(branch, owner, owner, now)

        body = login_as(owner).get(f"{SALES}?period=week").json()
        assert {r["id"] for r in body["results"]} == {str(this_week_sale.id)}

    def test_period_month_excludes_a_sale_from_over_a_month_ago(
        self, login_as, branch, owner
    ):
        now = timezone.now()
        self._sale_backdated(branch, owner, owner, now - timedelta(days=35))
        this_month_sale = self._sale_backdated(branch, owner, owner, now)

        body = login_as(owner).get(f"{SALES}?period=month").json()
        assert {r["id"] for r in body["results"]} == {str(this_month_sale.id)}

    def test_invalid_period_is_a_validation_error(self, login_as, owner):
        res = login_as(owner).get(f"{SALES}?period=nope")
        assert res.status_code == 400
        assert res.json()["code"] == "validation_error"

    def test_period_composes_with_cashier_scoping(self, login_as, branch, owner):
        now = timezone.now()
        cashier = EmployeeFactory(branch=branch)
        mine = self._sale_backdated(branch, cashier, owner, now)
        self._sale_backdated(branch, owner, owner, now)

        body = login_as(cashier).get(f"{SALES}?period=today").json()
        assert {r["id"] for r in body["results"]} == {str(mine.id)}


class TestCustomerApi:
    def test_customer_list_masks_phone_for_employee(self, login_as, branch):
        emp = EmployeeFactory(branch=branch)
        Customer.objects.create(branch=branch, name="Ada", phone="08031112222")
        row = login_as(emp).get(CUSTOMERS).json()["results"][0]
        assert row["phone"] == "*******2222"  # 11 digits -> 7 masked + last 4

    def test_owner_customer_list_shows_full_phone(self, login_as, branch, owner):
        Customer.objects.create(branch=branch, name="Ada", phone="08031112222")
        row = login_as(owner).get(CUSTOMERS).json()["results"][0]
        assert row["phone"] == "08031112222"

    def test_blank_customer_rejected(self, login_as, branch):
        emp = EmployeeFactory(branch=branch)
        res = login_as(emp).post(CUSTOMERS, {"name": "", "phone": ""})
        assert res.status_code == 400
