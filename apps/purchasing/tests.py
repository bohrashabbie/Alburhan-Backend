from datetime import date
from decimal import Decimal

import pytest

from apps.accounting.models import JournalEntry
from apps.accounting.setup import set_up_company
from apps.catalog.models import Product, ProductCategory, UnitOfMeasure
from apps.inventory.models import ProductCost, StockBalance
from apps.organization.models import ExchangeRate
from apps.partners.models import Supplier
from apps.purchasing.models import PurchaseOrder, SupplierInvoice

pytestmark = pytest.mark.django_db

DAY = "2026-03-10"
PO = "/api/v1/purchasing/orders/"
GRN = "/api/v1/purchasing/receipts/"
BILL = "/api/v1/purchasing/bills/"
PAY = "/api/v1/purchasing/payments/"


@pytest.fixture
def books(kuwait):
    set_up_company(kuwait, 2026)


@pytest.fixture
def china_supplier(kuwait):
    ExchangeRate.objects.create(
        currency_id="USD",
        to_currency_id="KWD",
        rate=Decimal("0.300"),
        effective_date=date(2026, 1, 1),
    )
    return Supplier.objects.create(
        company=kuwait,
        code="KW-SUP-00001",
        name="MS Lighting",
        currency_id="USD",
        payment_terms_days=30,
    )


@pytest.fixture
def local_supplier(kuwait):
    return Supplier.objects.create(
        company=kuwait, code="KW-SUP-00002", name="Gulf Freight", currency_id="KWD"
    )


@pytest.fixture
def downlight(db):
    family = ProductCategory.objects.create(code="dl", name="Downlights")
    return Product.objects.create(
        sku="MS-DL-10W",
        name="Downlight 10W",
        category=family,
        uom=UnitOfMeasure.objects.get(code="PCS"),
    )


@pytest.fixture
def freight_service(downlight):
    return Product.objects.create(
        sku="FREIGHT",
        name="Sea freight",
        category=downlight.category,
        uom=UnitOfMeasure.objects.get(code="PCS"),
        product_type="service",
    )


@pytest.fixture
def admin_api(api, make_user):
    api.force_authenticate(make_user(is_superuser=True))
    return api


def order_payload(kuwait, supplier, warehouse, lines, **extra):
    return {
        "company": kuwait.id,
        "date": DAY,
        "supplier": supplier.id,
        "warehouse": warehouse.id,
        "currency": supplier.currency_id,
        "lines": lines,
        **extra,
    }


def line(product, qty="1", cost="10.000", discount="0", tax="0"):
    return {
        "product": product.id,
        "quantity": qty,
        "unit_cost": cost,
        "discount_percent": discount,
        "tax_rate": tax,
    }


def journal_lines(entry_id):
    entry = JournalEntry.objects.get(pk=entry_id)
    return {(ln.account.code, str(ln.debit), str(ln.credit)) for ln in entry.lines.all()}


def qty(warehouse, product, status="available"):
    row = StockBalance.objects.filter(warehouse=warehouse, product=product, status=status).first()
    return row.quantity if row else Decimal(0)


@pytest.fixture
def sent_order(admin_api, kuwait, books, warehouses, china_supplier, downlight):
    """100 downlights at USD 10 each (KWD 3.000) from China, sent."""
    draft = admin_api.post(
        PO,
        order_payload(
            kuwait, china_supplier, warehouses["kw_main"], [line(downlight, "100", "10")]
        ),
        format="json",
    )
    assert draft.status_code == 201, draft.json()
    sent = admin_api.post(f"{PO}{draft.json()['id']}/send/")
    assert sent.status_code == 200, sent.json()
    return sent.json()


# --- Orders -------------------------------------------------------------------------------------


def test_order_in_supplier_currency_gets_rate_and_number(sent_order):
    assert sent_order["number"] == "KW-PO-2026-00001" and sent_order["status"] == "sent"
    assert sent_order["currency"] == "USD" and Decimal(sent_order["exchange_rate"]) == Decimal(
        "0.3"
    )
    assert sent_order["total"] == "1000.000" and sent_order["receipt_status"] == "pending"


def test_order_rules(admin_api, kuwait, books, warehouses, china_supplier, downlight, uae):
    bad = admin_api.post(
        PO,
        order_payload(kuwait, china_supplier, warehouses["ae_main"], [line(downlight)]),
        format="json",
    )
    assert bad.status_code == 400 and "warehouse" in bad.json()["fields"]
    bad = admin_api.post(
        PO,
        order_payload(kuwait, china_supplier, warehouses["kw_main"], [line(downlight, "0")]),
        format="json",
    )
    assert bad.status_code == 400 and "lines" in bad.json()["fields"]
    empty = admin_api.post(
        PO, order_payload(kuwait, china_supplier, warehouses["kw_main"], []), format="json"
    ).json()
    assert admin_api.post(f"{PO}{empty['id']}/send/").status_code == 400


# --- Goods receipt --------------------------------------------------------------------------------


def test_receive_with_landed_cost_books_inventory_and_grni(
    admin_api, kuwait, warehouses, sent_order, downlight
):
    rows = admin_api.get(f"{PO}{sent_order['id']}/receivable/").json()
    assert rows[0]["quantity"] == "100.0000"
    receipt = admin_api.post(
        GRN,
        {
            "company": kuwait.id,
            "date": DAY,
            "order": sent_order["id"],
            "warehouse": warehouses["kw_main"].id,
            "supplier_reference": "PL-778",
            "freight_cost": "50",
            "customs_cost": "10",
            "lines": [{"order_line": rows[0]["order_line"], "quantity": "60"}],
        },
        format="json",
    )
    assert receipt.status_code == 201, receipt.json()
    posted = admin_api.post(f"{GRN}{receipt.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    body = posted.json()
    assert body["number"] == "KW-GRN-2026-00001" and body["status"] == "posted"
    assert body["goods_value"] == "180.000"  # 60 × USD 10 × 0.3
    assert body["lines"][0]["unit_cost"] == "4.000"  # (180 + 60 landed) / 60
    assert qty(warehouses["kw_main"], downlight) == Decimal(60)
    assert ProductCost.objects.get(company=kuwait, product=downlight).average_cost == Decimal("4")
    assert journal_lines(body["journal_entry"]) == {
        ("1140", "240.000", "0.000"),  # inventory at landed cost
        ("2170", "0.000", "180.000"),  # goods received not invoiced
        ("5200", "0.000", "60.000"),  # landed-cost clearing
    }
    order = admin_api.get(f"{PO}{sent_order['id']}/").json()
    assert order["status"] == "partial" and order["lines"][0]["received_quantity"] == "60.0000"

    too_many = admin_api.post(
        GRN,
        {
            "company": kuwait.id,
            "date": DAY,
            "order": sent_order["id"],
            "warehouse": warehouses["kw_main"].id,
            "lines": [{"order_line": rows[0]["order_line"], "quantity": "50"}],
        },
        format="json",
    ).json()
    response = admin_api.post(f"{GRN}{too_many['id']}/post/")
    assert response.status_code == 400 and "between 0 and 40" in response.json()["fields"]["lines"]


def test_full_receipt_marks_order_received_and_close_works(
    admin_api, kuwait, warehouses, sent_order
):
    rows = admin_api.get(f"{PO}{sent_order['id']}/receivable/").json()
    receipt = admin_api.post(
        GRN,
        {
            "company": kuwait.id,
            "date": DAY,
            "order": sent_order["id"],
            "warehouse": warehouses["kw_main"].id,
            "lines": [{"order_line": rows[0]["order_line"], "quantity": "100"}],
        },
        format="json",
    ).json()
    admin_api.post(f"{GRN}{receipt['id']}/post/")
    assert admin_api.get(f"{PO}{sent_order['id']}/").json()["status"] == "received"
    assert admin_api.post(f"{PO}{sent_order['id']}/cancel/").status_code == 400
    assert admin_api.post(f"{PO}{sent_order['id']}/close/").json()["status"] == "closed"


# --- Supplier bill ---------------------------------------------------------------------------------


@pytest.fixture
def received(admin_api, kuwait, warehouses, sent_order):
    rows = admin_api.get(f"{PO}{sent_order['id']}/receivable/").json()
    receipt = admin_api.post(
        GRN,
        {
            "company": kuwait.id,
            "date": DAY,
            "order": sent_order["id"],
            "warehouse": warehouses["kw_main"].id,
            "lines": [{"order_line": rows[0]["order_line"], "quantity": "100"}],
        },
        format="json",
    ).json()
    return admin_api.post(f"{GRN}{receipt['id']}/post/").json()


def test_bill_clears_grni_and_books_payable(
    admin_api, kuwait, china_supplier, sent_order, received, downlight
):
    billable = admin_api.get(f"{PO}{sent_order['id']}/billable/").json()
    assert billable[0]["quantity"] == "100.0000" and billable[0]["unit_cost"] == "10.000"
    # The supplier bills USD 10.50 instead of 10: the difference is a price variance.
    draft = admin_api.post(
        BILL,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": china_supplier.id,
            "currency": "USD",
            "supplier_number": "MSL-2026-55",
            "order": sent_order["id"],
            "lines": [
                {
                    "product": downlight.id,
                    "quantity": "100",
                    "unit_cost": "10.50",
                    "receipt_line": billable[0]["receipt_line"],
                }
            ],
        },
        format="json",
    )
    assert draft.status_code == 201, draft.json()
    posted = admin_api.post(f"{BILL}{draft.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    body = posted.json()
    assert body["number"] == "KW-BILL-2026-00001" and body["status"] == "posted"
    assert body["due_date"] == "2026-04-09" and body["amount_due"] == "1050.000"
    assert journal_lines(body["journal_entry"]) == {
        ("2170", "300.000", "0.000"),  # GRNI cleared at order value
        ("5200", "15.000", "0.000"),  # price variance 50 USD × 0.3
        ("2110", "0.000", "315.000"),  # payable 1050 USD × 0.3
    }
    again = admin_api.get(f"{PO}{sent_order['id']}/billable/").json()
    assert again == []
    order = admin_api.get(f"{PO}{sent_order['id']}/").json()
    assert order["lines"][0]["invoiced_quantity"] == "100.0000"


def test_bill_rules(
    admin_api, kuwait, books, china_supplier, local_supplier, downlight, freight_service
):
    stock_without_receipt = admin_api.post(
        BILL,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": china_supplier.id,
            "currency": "USD",
            "lines": [{"product": downlight.id, "quantity": "1", "unit_cost": "10"}],
        },
        format="json",
    ).json()
    response = admin_api.post(f"{BILL}{stock_without_receipt['id']}/post/")
    assert response.status_code == 400 and "receive it first" in response.json()["fields"]["lines"]

    service = admin_api.post(
        BILL,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "currency": "KWD",
            "lines": [
                {"product": freight_service.id, "quantity": "1", "unit_cost": "75", "tax_rate": "0"}
            ],
        },
        format="json",
    ).json()
    posted = admin_api.post(f"{BILL}{service['id']}/post/").json()
    assert journal_lines(posted["journal_entry"]) == {
        ("5200", "75.000", "0.000"),  # freight & customs expense (default for services)
        ("2110", "0.000", "75.000"),
    }
    assert (
        admin_api.patch(f"{BILL}{service['id']}/", {"reference": "x"}, format="json").status_code
        == 400
    )


def test_cancel_unpaid_bill_reverses(admin_api, kuwait, books, local_supplier, freight_service):
    bill = admin_api.post(
        BILL,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "currency": "KWD",
            "lines": [{"product": freight_service.id, "quantity": "1", "unit_cost": "20"}],
        },
        format="json",
    ).json()
    admin_api.post(f"{BILL}{bill['id']}/post/")
    cancelled = admin_api.post(f"{BILL}{bill['id']}/cancel/", {"date": DAY}, format="json")
    assert cancelled.status_code == 200, cancelled.json()
    assert cancelled.json()["status"] == "cancelled"
    assert JournalEntry.objects.filter(reversal_of__isnull=False).count() == 1


# --- Payments ---------------------------------------------------------------------------------------


def test_payment_allocates_and_holds_advance(
    admin_api, kuwait, books, local_supplier, freight_service
):
    bill = admin_api.post(
        BILL,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "currency": "KWD",
            "lines": [{"product": freight_service.id, "quantity": "1", "unit_cost": "100"}],
        },
        format="json",
    ).json()
    admin_api.post(f"{BILL}{bill['id']}/post/")
    from apps.accounting.models import Journal

    bank = Journal.objects.get(company=kuwait, code="BK")
    payment = admin_api.post(
        PAY,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "method": "bank_transfer",
            "journal": bank.id,
            "currency": "KWD",
            "amount": "140",
            "reference": "TT-1",
            "allocations": [{"invoice": bill["id"], "amount": "100"}],
        },
        format="json",
    )
    assert payment.status_code == 201, payment.json()
    posted = admin_api.post(f"{PAY}{payment.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    body = posted.json()
    assert body["number"] == "KW-SP-2026-00001" and body["unallocated_amount"] == "40.000"
    assert journal_lines(body["journal_entry"]) == {
        ("2110", "100.000", "0.000"),
        ("1150", "40.000", "0.000"),  # advance to supplier
        ("1120", "0.000", "140.000"),
    }
    assert SupplierInvoice.objects.get(pk=bill["id"]).status == "paid"
    balance = admin_api.get(f"/api/v1/purchasing/suppliers/{local_supplier.id}/balance/").json()
    assert balance == {
        "open_bills": 0,
        "amount_due": "0.000",
        "advances": "40.000",
        "currency": "KWD",
    }

    over = admin_api.post(
        PAY,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "journal": bank.id,
            "currency": "KWD",
            "amount": "10",
            "allocations": [{"invoice": bill["id"], "amount": "10"}],
        },
        format="json",
    ).json()
    assert admin_api.post(f"{PAY}{over['id']}/post/").status_code == 400


# --- Access ---------------------------------------------------------------------------------------


def test_branch_buyer_sees_own_branch_orders(
    api,
    make_role,
    make_user,
    kuwait,
    books,
    showroom1,
    showroom2,
    warehouses,
    local_supplier,
    downlight,
):
    PurchaseOrder.objects.create(
        company=kuwait,
        date=DAY,
        supplier=local_supplier,
        warehouse=warehouses["kw_sr1"],
        branch=showroom1,
        currency_id="KWD",
    )
    PurchaseOrder.objects.create(
        company=kuwait,
        date=DAY,
        supplier=local_supplier,
        warehouse=warehouses["kw_sr2"],
        branch=showroom2,
        currency_id="KWD",
    )
    buyer = make_role("buyer", "purchasing.order.view", "purchasing.order.create")
    api.force_authenticate(make_user((buyer, kuwait, showroom1)))
    rows = api.get(PO).json()["results"]
    assert [row["branch"] for row in rows] == [showroom1.id]
    denied = api.post(
        PO,
        order_payload(
            kuwait, local_supplier, warehouses["kw_sr2"], [line(downlight)], branch=showroom2.id
        ),
        format="json",
    )
    assert denied.status_code == 403


def test_bill_in_foreign_currency_with_uneven_amounts(
    admin_api, kuwait, china_supplier, sent_order, received, downlight
):
    """KWD has 3 decimals and USD 2: converted amounts like 0.3 × 10.37 must still post."""
    billable = admin_api.get(f"{PO}{sent_order['id']}/billable/").json()
    draft = admin_api.post(
        BILL,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": china_supplier.id,
            "currency": "USD",
            "lines": [
                {
                    "product": downlight.id,
                    "quantity": "37",
                    "unit_cost": "10.37",
                    "receipt_line": billable[0]["receipt_line"],
                }
            ],
        },
        format="json",
    ).json()
    posted = admin_api.post(f"{BILL}{draft['id']}/post/")
    assert posted.status_code == 200, posted.json()
    lines = journal_lines(posted.json()["journal_entry"])
    debit = sum(Decimal(dr) for _, dr, _ in lines)
    credit = sum(Decimal(cr) for _, _, cr in lines)
    assert debit == credit == Decimal("115.107")  # 37 × 10.37 USD × 0.3


# --- Purchase returns ------------------------------------------------------------------------------

RET = "/api/v1/purchasing/returns/"


def test_purchase_return_takes_stock_out_and_settles_the_bill(
    admin_api, kuwait, books, warehouses, local_supplier, downlight
):
    main = warehouses["kw_main"]
    order = admin_api.post(
        PO,
        order_payload(kuwait, local_supplier, main, [line(downlight, "20", "2.000")]),
        format="json",
    ).json()
    admin_api.post(f"{PO}{order['id']}/send/")
    order_line = admin_api.get(f"{PO}{order['id']}/").json()["lines"][0]
    receipt = admin_api.post(
        GRN,
        {
            "company": kuwait.id,
            "date": DAY,
            "order": order["id"],
            "warehouse": main.id,
            "lines": [{"order_line": order_line["id"], "quantity": "20"}],
        },
        format="json",
    )
    assert receipt.status_code == 201, receipt.json()
    assert admin_api.post(f"{GRN}{receipt.json()['id']}/post/").status_code == 200
    receipt_line = admin_api.get(f"{GRN}{receipt.json()['id']}/").json()["lines"][0]
    bill = admin_api.post(
        BILL,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "currency": "KWD",
            "order": order["id"],
            "lines": [{**line(downlight, "20", "2.000"), "receipt_line": receipt_line["id"]}],
        },
        format="json",
    )
    assert bill.status_code == 201, bill.json()
    assert admin_api.post(f"{BILL}{bill.json()['id']}/post/").status_code == 200
    assert qty(main, downlight) == 20

    draft = admin_api.post(
        RET,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "currency": "KWD",
            "warehouse": main.id,
            "invoice": bill.json()["id"],
            "lines": [line(downlight, "5", "2.000")],
        },
        format="json",
    )
    assert draft.status_code == 201, draft.json()
    posted = admin_api.post(f"{RET}{draft.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    body = posted.json()
    assert body["number"] == "KW-PRN-2026-00001" and body["total"] == "10.000"
    assert qty(main, downlight) == 15
    assert journal_lines(body["journal_entry"]) == {
        ("2110", "10.000", "0.000"),  # we owe the supplier less
        ("1140", "0.000", "10.000"),  # stock out
    }
    after = admin_api.get(f"{BILL}{bill.json()['id']}/").json()
    assert after["amount_due"] == "30.000" and after["status"] == "partially_paid"

    # More than is in stock: refused, nothing changes.
    too_many = admin_api.post(
        RET,
        {
            "company": kuwait.id,
            "date": DAY,
            "supplier": local_supplier.id,
            "currency": "KWD",
            "warehouse": main.id,
            "lines": [line(downlight, "99", "2.000")],
        },
        format="json",
    ).json()
    assert admin_api.post(f"{RET}{too_many['id']}/post/").status_code == 400
    assert qty(main, downlight) == 15


# --- One-screen purchase --------------------------------------------------------------------------

QUICK = f"{PO}quick/"


def quick_payload(supplier, warehouse, lines, **extra):
    return {
        "date": DAY,
        "supplier": supplier.id,
        "warehouse": warehouse.id,
        "lines": lines,
        **extra,
    }


def test_quick_purchase_received_raises_stock_and_what_we_owe(
    admin_api, kuwait, books, warehouses, local_supplier, downlight
):
    response = admin_api.post(
        QUICK,
        quick_payload(
            local_supplier,
            warehouses["kw_main"],
            [{"product": downlight.id, "quantity": "7", "unit_cost": "3.000", "discount": "0.500"}],
            discount="0.500",
            shipping="1.400",
        ),
        format="json",
    )
    assert response.status_code == 201, response.json()
    body = response.json()
    assert body["status"] == "received"
    assert body["receipt_number"] and body["bill_number"]
    # 7 × 3.000 = 21.000, less 0.500 on the line and 0.500 on the purchase: exactly 20.000
    assert (body["total"], body["bill_total"], body["bill_due"]) == ("20.000", "20.000", "20.000")
    assert qty(warehouses["kw_main"], downlight) == Decimal(7)
    bill = SupplierInvoice.objects.get(order_id=body["id"])
    assert bill.status == SupplierInvoice.Status.POSTED
    # Shipping is part of the goods' cost: (20.000 + 1.400) / 7
    cost = ProductCost.objects.get(company=kuwait, product=downlight)
    assert round(cost.average_cost, 3) == Decimal("3.057")
    balance = admin_api.get(f"/api/v1/purchasing/suppliers/{local_supplier.id}/balance/")
    if balance.status_code == 200:
        assert balance.json()["amount_due"] == "20.000"


def test_quick_purchase_ordered_only_sends_the_order(
    admin_api, kuwait, books, warehouses, local_supplier, downlight
):
    response = admin_api.post(
        QUICK,
        quick_payload(
            local_supplier,
            warehouses["kw_main"],
            [{"product": downlight.id, "quantity": "5", "unit_cost": "2.000"}],
            status="ordered",
        ),
        format="json",
    )
    assert response.status_code == 201, response.json()
    body = response.json()
    assert (body["status"], body["receipt_number"], body["bill_number"]) == ("sent", None, None)
    assert qty(warehouses["kw_main"], downlight) == Decimal(0)
    assert not SupplierInvoice.objects.exists()

    paid_early = admin_api.post(
        QUICK,
        quick_payload(
            local_supplier,
            warehouses["kw_main"],
            [{"product": downlight.id, "quantity": "5", "unit_cost": "2.000"}],
            status="ordered",
            paid_amount="1",
        ),
        format="json",
    )
    assert paid_early.status_code == 400
    assert PurchaseOrder.objects.count() == 1  # nothing half-saved


def test_quick_purchase_paid_now_reduces_the_due(
    admin_api, kuwait, books, warehouses, local_supplier, downlight
):
    from apps.accounting.models import Journal

    cash = Journal.objects.get(company=kuwait, code="CS")
    response = admin_api.post(
        QUICK,
        quick_payload(
            local_supplier,
            warehouses["kw_main"],
            [{"product": downlight.id, "quantity": "10", "unit_cost": "2.000"}],
            paid_amount="12.000",
            paid_from=cash.id,
        ),
        format="json",
    )
    assert response.status_code == 201, response.json()
    body = response.json()
    assert body["payment_number"]
    assert (body["bill_total"], body["bill_due"]) == ("20.000", "8.000")
    assert (body["paid_amount"], body["due_amount"]) == ("12.000", "8.000")
    bill = SupplierInvoice.objects.get(order_id=body["id"])
    assert bill.status == SupplierInvoice.Status.PARTIALLY_PAID
