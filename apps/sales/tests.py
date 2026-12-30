from datetime import date
from decimal import Decimal

import pytest

from apps.accounting.models import Journal, JournalEntry
from apps.accounting.setup import set_up_company
from apps.catalog.models import Product, ProductCategory, UnitOfMeasure
from apps.inventory.models import StockBalance, StockMove, StockStatus
from apps.inventory.services import move
from apps.partners.models import Customer
from apps.sales.models import Invoice, Quotation, SalesSettings

pytestmark = pytest.mark.django_db

DAY = "2026-03-10"
QT = "/api/v1/sales/quotations/"
INV = "/api/v1/sales/invoices/"
DN = "/api/v1/sales/deliveries/"
RCT = "/api/v1/sales/receipts/"
CN = "/api/v1/sales/credit-notes/"


@pytest.fixture
def books(kuwait):
    set_up_company(kuwait, 2026)


@pytest.fixture
def customer(kuwait):
    return Customer.objects.create(
        company=kuwait, code="KW-CUS-00001", name="Ahmad Al-Sabah", credit_limit=Decimal("0")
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
def install_service(downlight):
    return Product.objects.create(
        sku="INSTALL",
        name="Installation",
        category=downlight.category,
        uom=UnitOfMeasure.objects.get(code="HR"),
        product_type="service",
    )


@pytest.fixture
def stocked(kuwait, books, warehouses, downlight):
    """50 downlights in the main warehouse at 2.000 each."""
    move(
        kuwait,
        warehouses["kw_main"],
        downlight,
        StockStatus.AVAILABLE,
        Decimal(50),
        on_date=date(2026, 3, 1),
        move_type=StockMove.MoveType.ADJUSTMENT,
        affects_cost=True,
        unit_cost=Decimal("2"),
    )
    return warehouses["kw_main"]


@pytest.fixture
def admin_api(api, make_user):
    api.force_authenticate(make_user(is_superuser=True))
    return api


def invoice_payload(kuwait, showroom1, customer, lines, **extra):
    return {
        "company": kuwait.id,
        "date": DAY,
        "branch": showroom1.id,
        "customer": customer.id,
        "currency": "KWD",
        "lines": lines,
        **extra,
    }


def line(product, qty="1", price="10.000", discount="0", tax="0"):
    return {
        "product": product.id,
        "quantity": qty,
        "unit_price": price,
        "discount_percent": discount,
        "tax_rate": tax,
    }


def journal_lines(entry_id):
    entry = JournalEntry.objects.get(pk=entry_id)
    return {(ln.account.code, str(ln.debit), str(ln.credit)) for ln in entry.lines.all()}


def qty(warehouse, product, status="available"):
    row = StockBalance.objects.filter(warehouse=warehouse, product=product, status=status).first()
    return row.quantity if row else Decimal(0)


# --- Quotation → invoice -----------------------------------------------------------------------


def test_quotation_totals_send_and_convert(
    admin_api, kuwait, books, showroom1, customer, downlight
):
    draft = admin_api.post(
        QT,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "10", "4.500", "10")]),
        format="json",
    )
    assert draft.status_code == 201, draft.json()
    body = draft.json()
    assert (body["subtotal"], body["tax_total"], body["total"]) == (
        "40.500",
        "0.000",
        "40.500",
    )  # 45 − 10%
    assert body["number"] == "" and body["status"] == "draft"

    sent = admin_api.post(f"{QT}{body['id']}/send/").json()
    assert sent["status"] == "sent" and sent["number"] == "KW-QT-2026-00001"
    assert sent["valid_until"] == "2026-04-09"  # 30 days by default

    converted = admin_api.post(f"{QT}{body['id']}/convert/")
    assert converted.status_code == 201, converted.json()
    invoice = converted.json()
    assert invoice["status"] == "draft" and invoice["total"] == "40.500"
    assert invoice["lines"][0]["discount_percent"] == "10.00"
    assert admin_api.get(f"{QT}{body['id']}/").json()["status"] == "accepted"

    again = admin_api.post(f"{QT}{body['id']}/convert/")
    assert again.status_code == 400


def test_vat_applies_per_line(admin_api, kuwait, books, showroom1, customer, downlight):
    body = admin_api.post(
        QT,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "2", "100", "0", "5")]),
        format="json",
    ).json()
    assert (body["subtotal"], body["tax_total"], body["total"]) == ("200.000", "10.000", "210.000")


def test_any_discount_is_allowed_without_approval(
    api, make_role, make_user, kuwait, books, showroom1, customer, downlight
):
    SalesSettings.objects.update_or_create(
        company=kuwait, defaults={"max_line_discount_percent": Decimal("15")}
    )
    seller = make_role("seller", "sales.quotation.view", "sales.quotation.create")
    api.force_authenticate(make_user((seller, kuwait, showroom1)))
    fine = api.post(
        QT,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "100", "60")]),
        format="json",
    )
    assert fine.status_code == 201

    manager = make_role(
        "manager", "sales.quotation.view", "sales.quotation.create", "sales.discount.approve"
    )
    api.force_authenticate(make_user((manager, kuwait, showroom1)))
    assert (
        api.post(
            QT,
            invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "100", "40")]),
            format="json",
        ).status_code
        == 201
    )


def test_line_rules(admin_api, kuwait, books, showroom1, customer, downlight):
    for bad in (
        line(downlight, "0"),
        line(downlight, "2.5"),
        line(downlight, "1", "-1"),
        line(downlight, "1", "1", "101"),
    ):
        response = admin_api.post(
            QT, invoice_payload(kuwait, showroom1, customer, [bad]), format="json"
        )
        assert response.status_code == 400, bad


# --- Invoice posting -------------------------------------------------------------------------------


def test_post_invoice_books_receivable_and_sales(
    admin_api, kuwait, books, showroom1, customer, downlight
):
    draft = admin_api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "10", "4.500", "0", "5")]),
        format="json",
    ).json()
    posted = admin_api.post(f"{INV}{draft['id']}/post/")
    assert posted.status_code == 200, posted.json()
    body = posted.json()
    assert body["number"] == "KW-INV-2026-00001" and body["status"] == "posted"
    assert body["amount_due"] == "47.250" and body["delivery_status"] == "pending"
    assert journal_lines(body["journal_entry"]) == {
        ("1130", "47.250", "0.000"),  # receivable
        ("4100", "0.000", "45.000"),  # sales
        ("2130", "0.000", "2.250"),  # VAT payable
    }
    entry = JournalEntry.objects.get(pk=body["journal_entry"])
    assert entry.lines.get(account__code="1130").customer == customer


def test_posted_invoice_is_locked(admin_api, kuwait, books, showroom1, customer, downlight):
    draft = admin_api.post(
        INV, invoice_payload(kuwait, showroom1, customer, [line(downlight)]), format="json"
    ).json()
    admin_api.post(f"{INV}{draft['id']}/post/")
    assert (
        admin_api.patch(f"{INV}{draft['id']}/", {"reference": "x"}, format="json").status_code
        == 400
    )
    assert admin_api.delete(f"{INV}{draft['id']}/").status_code == 400


def test_credit_limit_blocks_posting(admin_api, kuwait, books, showroom1, customer, downlight):
    customer.credit_limit = Decimal("100")
    customer.save()
    first = admin_api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "80")]),
        format="json",
    ).json()
    assert admin_api.post(f"{INV}{first['id']}/post/").status_code == 200
    second = admin_api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "30")]),
        format="json",
    ).json()
    response = admin_api.post(f"{INV}{second['id']}/post/")
    assert response.status_code == 400 and "Credit limit" in response.json()["fields"]["customer"]


def test_cancel_unpaid_invoice_reverses_entry(
    admin_api, kuwait, books, showroom1, customer, downlight
):
    draft = admin_api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "50")]),
        format="json",
    ).json()
    admin_api.post(f"{INV}{draft['id']}/post/")
    cancelled = admin_api.post(f"{INV}{draft['id']}/cancel/", {"date": DAY})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert JournalEntry.objects.filter(reversal_of__isnull=False).count() == 1


# --- Delivery --------------------------------------------------------------------------------------


def post_invoice(admin_api, kuwait, showroom1, customer, lines, **extra):
    draft = admin_api.post(
        INV, invoice_payload(kuwait, showroom1, customer, lines, **extra), format="json"
    ).json()
    posted = admin_api.post(f"{INV}{draft['id']}/post/")
    assert posted.status_code == 200, posted.json()
    return posted.json()


def test_partial_delivery_issues_stock_and_cogs(
    admin_api, kuwait, stocked, showroom1, customer, downlight, install_service
):
    invoice = post_invoice(
        admin_api,
        kuwait,
        showroom1,
        customer,
        [line(downlight, "10", "5"), line(install_service, "2", "15")],
        warehouse=stocked.id,
    )
    product_line = next(ln for ln in invoice["lines"] if ln["sku"] == "MS-DL-10W")

    first = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "delivered_to": "Ahmad",
            "lines": [{"invoice_line": product_line["id"], "quantity": "6"}],
        },
        format="json",
    )
    assert first.status_code == 201, first.json()
    posted = admin_api.post(f"{DN}{first.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    assert posted.json()["number"] == "KW-DN-2026-00001"
    assert qty(stocked, downlight) == 44
    assert journal_lines(posted.json()["journal_entry"]) == {
        ("5100", "12.000", "0.000"),
        ("1140", "0.000", "12.000"),
    }  # 6 × 2.000

    refreshed = admin_api.get(f"{INV}{invoice['id']}/").json()
    assert refreshed["delivery_status"] == "partial"
    assert (
        next(ln for ln in refreshed["lines"] if ln["sku"] == "MS-DL-10W")["delivered_quantity"]
        == "6.0000"
    )

    too_many = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [{"invoice_line": product_line["id"], "quantity": "5"}],
        },
        format="json",
    ).json()
    assert admin_api.post(f"{DN}{too_many['id']}/post/").status_code == 400

    rest = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [{"invoice_line": product_line["id"], "quantity": "4"}],
        },
        format="json",
    ).json()
    admin_api.post(f"{DN}{rest['id']}/post/")
    assert admin_api.get(f"{INV}{invoice['id']}/").json()["delivery_status"] == "delivered"


def test_delivery_needs_posted_invoice_and_stock(
    admin_api, kuwait, books, warehouses, showroom1, customer, downlight
):
    draft = admin_api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "5")]),
        format="json",
    ).json()
    response = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": draft["id"],
            "warehouse": warehouses["kw_main"].id,
            "lines": [{"invoice_line": draft["lines"][0]["id"], "quantity": "1"}],
        },
        format="json",
    )
    assert response.status_code == 400 and "invoice" in response.json()["fields"]

    invoice = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "1", "5")])
    delivery = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": warehouses["kw_main"].id,
            "lines": [{"invoice_line": invoice["lines"][0]["id"], "quantity": "1"}],
        },
        format="json",
    ).json()
    no_stock = admin_api.post(f"{DN}{delivery['id']}/post/")
    assert no_stock.status_code == 400 and "free" in no_stock.json()["fields"]["lines"]


# --- Receipts --------------------------------------------------------------------------------------


def test_receipt_settles_invoices_and_holds_advance(
    admin_api, kuwait, books, showroom1, customer, downlight
):
    inv1 = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "1", "100")])
    inv2 = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "1", "50")])
    cash = Journal.objects.get(company=kuwait, code="CS")

    receipt = admin_api.post(
        RCT,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "customer": customer.id,
            "method": "knet",
            "journal": cash.id,
            "currency": "KWD",
            "amount": "170.000",
            "allocations": [
                {"invoice": inv1["id"], "amount": "100.000"},
                {"invoice": inv2["id"], "amount": "30.000"},
            ],
        },
        format="json",
    )
    assert receipt.status_code == 201, receipt.json()
    posted = admin_api.post(f"{RCT}{receipt.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    body = posted.json()
    assert body["number"] == "KW-RCT-2026-00001" and body["unallocated_amount"] == "40.000"
    assert journal_lines(body["journal_entry"]) == {
        ("1110", "170.000", "0.000"),
        ("1130", "0.000", "100.000"),
        ("1130", "0.000", "30.000"),
        ("2120", "0.000", "40.000"),  # customer advance
    }
    assert admin_api.get(f"{INV}{inv1['id']}/").json()["status"] == "paid"
    second = admin_api.get(f"{INV}{inv2['id']}/").json()
    assert second["status"] == "partially_paid" and second["amount_due"] == "20.000"

    balance = admin_api.get(f"/api/v1/sales/customers/{customer.id}/balance/").json()
    assert (balance["open_invoices"], balance["amount_due"], balance["advances"]) == (
        1,
        "20.000",
        "40.000",
    )


def test_receipt_cannot_overpay(admin_api, kuwait, books, showroom1, customer, downlight):
    inv = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "1", "100")])
    cash = Journal.objects.get(company=kuwait, code="CS")
    receipt = admin_api.post(
        RCT,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "customer": customer.id,
            "journal": cash.id,
            "currency": "KWD",
            "amount": "150",
            "allocations": [{"invoice": inv["id"], "amount": "150"}],
        },
        format="json",
    ).json()
    response = admin_api.post(f"{RCT}{receipt['id']}/post/")
    assert (
        response.status_code == 400
        and "allocate between" in response.json()["fields"]["allocations"]
    )


def test_receipt_journal_must_be_cash_or_bank(admin_api, kuwait, books, showroom1, customer):
    general = Journal.objects.get(company=kuwait, code="JV")
    response = admin_api.post(
        RCT,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "customer": customer.id,
            "journal": general.id,
            "currency": "KWD",
            "amount": "10",
        },
        format="json",
    )
    assert response.status_code == 400 and "journal" in response.json()["fields"]


# --- Credit notes ------------------------------------------------------------------------------------


def test_credit_note_returns_goods_and_reduces_due(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    invoice = post_invoice(
        admin_api,
        kuwait,
        showroom1,
        customer,
        [line(downlight, "4", "10", "0", "5")],
        warehouse=stocked.id,
    )
    inv_line = invoice["lines"][0]
    delivery = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [{"invoice_line": inv_line["id"], "quantity": "4"}],
        },
        format="json",
    ).json()
    admin_api.post(f"{DN}{delivery['id']}/post/")

    note = admin_api.post(
        CN,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "customer": customer.id,
            "currency": "KWD",
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "reason": "Wrong colour",
            "lines": [
                {
                    **line(downlight, "1", "10", "0", "5"),
                    "invoice_line": inv_line["id"],
                    "restock": True,
                }
            ],
        },
        format="json",
    )
    assert note.status_code == 201, note.json()
    posted = admin_api.post(f"{CN}{note.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    body = posted.json()
    assert body["number"] == "KW-CN-2026-00001" and body["total"] == "10.500"
    assert qty(stocked, downlight, "returned") == 1
    assert journal_lines(body["journal_entry"]) == {
        ("4400", "10.000", "0.000"),  # sales returns
        ("2130", "0.500", "0.000"),  # VAT back
        ("1130", "0.000", "10.500"),  # receivable down
        ("1140", "2.000", "0.000"),  # stock back at cost
        ("5100", "0.000", "2.000"),
    }
    refreshed = admin_api.get(f"{INV}{invoice['id']}/").json()
    assert refreshed["amount_credited"] == "10.500" and refreshed["amount_due"] == "31.500"

    too_many = admin_api.post(
        CN,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "customer": customer.id,
            "currency": "KWD",
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [{**line(downlight, "4", "10"), "invoice_line": inv_line["id"]}],
        },
        format="json",
    ).json()
    assert admin_api.post(f"{CN}{too_many['id']}/post/").status_code == 400


# --- Access ------------------------------------------------------------------------------------------


def test_showroom_seller_sees_only_own_branch(
    api, make_role, make_user, kuwait, books, showroom1, showroom2, customer, downlight
):
    seller = make_role("seller", "sales.invoice.view", "sales.invoice.create", "sales.invoice.post")
    api.force_authenticate(make_user((seller, kuwait, showroom1)))
    own = api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "5")]),
        format="json",
    )
    other = api.post(
        INV,
        invoice_payload(kuwait, showroom2, customer, [line(downlight, "1", "5")]),
        format="json",
    )
    assert own.status_code == 201 and other.status_code == 403
    assert api.get(INV).json()["count"] == 1
    assert api.post(f"{INV}{own.json()['id']}/post/").status_code == 200


def test_posting_needs_post_permission(
    api, make_role, make_user, kuwait, books, showroom1, customer, downlight
):
    clerk = make_role("clerk", "sales.invoice.view", "sales.invoice.create")
    api.force_authenticate(make_user((clerk, kuwait, showroom1)))
    draft = api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "5")]),
        format="json",
    ).json()
    assert api.post(f"{INV}{draft['id']}/post/").status_code == 403


def test_settings_created_on_first_read(admin_api, kuwait):
    body = admin_api.get(f"/api/v1/sales/settings/{kuwait.id}/").json()
    assert body["default_tax_rate"] == "0.00" and body["quotation_valid_days"] == 30
    updated = admin_api.patch(
        f"/api/v1/sales/settings/{kuwait.id}/", {"default_tax_rate": "5.00"}, format="json"
    )
    assert updated.status_code == 200 and updated.json()["default_tax_rate"] == "5.00"


def test_quotation_model_str(kuwait, showroom1, customer):
    quotation = Quotation.objects.create(
        company=kuwait,
        date=date(2026, 3, 1),
        branch=showroom1,
        customer=customer,
        currency_id="KWD",
    )
    assert str(quotation).startswith("Draft quotation")
    assert Invoice.Status.PAID == "paid"


# --- Delivery schedule ---------------------------------------------------------------------------


def test_delivery_schedule_respects_the_daily_limit(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    invoice = post_invoice(
        admin_api, kuwait, showroom1, customer, [line(downlight, "10", "5")], warehouse=stocked.id
    )
    line_id = invoice["lines"][0]["id"]

    def note(quantity):
        made = admin_api.post(
            DN,
            {
                "company": kuwait.id,
                "date": DAY,
                "invoice": invoice["id"],
                "warehouse": stocked.id,
                "lines": [{"invoice_line": line_id, "quantity": quantity}],
            },
            format="json",
        )
        assert made.status_code == 201, made.json()
        return made.json()

    first, second = note("4"), note("3")
    assert first["schedule_status"] == "pending" and first["scheduled_date"] is None
    stocked.daily_delivery_limit = 1
    stocked.save()

    plan = {
        "scheduled_date": "2026-03-12",
        "scheduled_time": "10:30",
        "schedule_status": "scheduled",
    }
    done = admin_api.post(f"{DN}{first['id']}/schedule/", plan, format="json")
    assert done.status_code == 200, done.json()
    assert done.json()["scheduled_time"] == "10:30:00"
    # The warehouse takes one delivery a day: the second must pick another day.
    full = admin_api.post(f"{DN}{second['id']}/schedule/", plan, format="json")
    assert full.status_code == 400 and "scheduled_date" in full.json()["fields"]
    other_day = admin_api.post(
        f"{DN}{second['id']}/schedule/", {**plan, "scheduled_date": "2026-03-13"}, format="json"
    )
    assert other_day.status_code == 200
    no_date = admin_api.post(
        f"{DN}{second['id']}/schedule/",
        {"scheduled_date": None, "schedule_status": "scheduled"},
        format="json",
    )
    assert no_date.status_code == 400

    listed = admin_api.get(DN, {"company": kuwait.id, "scheduled_from": "2026-03-13"}).json()
    assert [row["id"] for row in listed["results"]] == [second["id"]]
    # Posting the note (goods handed over) marks the schedule delivered.
    posted = admin_api.post(f"{DN}{first['id']}/post/")
    assert posted.json()["schedule_status"] == "delivered"


# --- Pro-forma ("dummy") invoices and frozen stock -------------------------------------------------


def test_proforma_quotation_and_frozen_stock(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    from apps.inventory.services import reserved_quantity

    made = admin_api.post(
        QT,
        invoice_payload(
            kuwait, showroom1, customer, [line(downlight, "10", "5")], is_proforma=True
        ),
        format="json",
    )
    assert made.status_code == 201, made.json()
    quote = made.json()
    assert quote["is_proforma"] is True
    listed = admin_api.get(QT, {"company": kuwait.id, "is_proforma": "true"}).json()
    assert listed["count"] == 1
    assert admin_api.get(QT, {"company": kuwait.id, "is_proforma": "false"}).json()["count"] == 0

    # Hold its stock: 10 of the 50 in the showroom are no longer free for anyone else.
    frozen = admin_api.post(f"{QT}{quote['id']}/freeze/", {"warehouse": stocked.id}, format="json")
    assert frozen.status_code == 200, frozen.json()
    assert frozen.json()["frozen_warehouse"] == stocked.id and frozen.json()["number"]
    assert reserved_quantity(stocked, downlight) == 10
    twice = admin_api.post(f"{QT}{quote['id']}/freeze/", {"warehouse": stocked.id}, format="json")
    assert twice.status_code == 400

    released = admin_api.post(f"{QT}{quote['id']}/unfreeze/").json()
    assert released["frozen_warehouse"] is None and reserved_quantity(stocked, downlight) == 0

    # Not enough stock: nothing is held.
    big = admin_api.post(
        QT,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "500", "5")]),
        format="json",
    ).json()
    short = admin_api.post(f"{QT}{big['id']}/freeze/", {"warehouse": stocked.id}, format="json")
    assert short.status_code == 400 and reserved_quantity(stocked, downlight) == 0

    # Turning it into an invoice makes it a real sale.
    admin_api.post(f"{QT}{quote['id']}/freeze/", {"warehouse": stocked.id}, format="json")
    assert admin_api.post(f"{QT}{quote['id']}/convert/").status_code == 201
    after = admin_api.get(f"{QT}{quote['id']}/").json()
    assert after["frozen_warehouse"] is None and after["is_proforma"] is False
    # What was held for the customer stays held, now for the invoice.
    assert reserved_quantity(stocked, downlight) == 10
    invoice = admin_api.get(f"{INV}{after['invoice']}/").json()
    assert invoice["frozen_warehouse"] == stocked.id


def test_paid_invoice_can_still_be_found_and_delivered(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    """A paid invoice (e.g. paid at the till) still lists for delivery notes and returns."""
    invoice = post_invoice(
        admin_api, kuwait, showroom1, customer, [line(downlight, "3", "5")], warehouse=stocked.id
    )
    draft = admin_api.post(
        INV, invoice_payload(kuwait, showroom1, customer, [line(downlight)]), format="json"
    ).json()
    Invoice.objects.filter(pk=invoice["id"]).update(status=Invoice.Status.PAID)

    def ids(**query):
        return {
            row["id"]
            for row in admin_api.get(INV, {"company": kuwait.id, **query}).json()["results"]
        }

    assert invoice["id"] in ids(issued="true") and draft["id"] not in ids(issued="true")
    assert invoice["id"] not in ids(open="true")
    made = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [{"invoice_line": invoice["lines"][0]["id"], "quantity": "3"}],
        },
        format="json",
    )
    assert made.status_code == 201, made.json()
    assert admin_api.post(f"{DN}{made.json()['id']}/post/").status_code == 200


def test_only_an_administrator_deletes_invoices(
    api, make_role, make_user, kuwait, books, showroom1, customer, downlight
):
    from apps.access.catalog import ADMIN_ROLE_CODE
    from apps.access.models import Role

    shop = make_role("shop", "sales.invoice.view", "sales.invoice.create", "sales.invoice.delete")
    api.force_authenticate(make_user((shop, kuwait, None)))
    draft = api.post(
        INV,
        invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "5")]),
        format="json",
    ).json()
    refused = api.delete(f"{INV}{draft['id']}/")
    assert refused.status_code == 403
    assert refused.json()["message"] == "Only an administrator can delete invoices."

    admin = Role.objects.get(code=ADMIN_ROLE_CODE)
    api.force_authenticate(make_user((admin, kuwait, None)))
    assert api.delete(f"{INV}{draft['id']}/").status_code == 204


def test_quotation_downloads_as_excel_in_the_house_layout(
    admin_api, kuwait, books, showroom1, customer, downlight
):
    from io import BytesIO

    from openpyxl import load_workbook

    payload = invoice_payload(
        kuwait, showroom1, customer, [line(downlight, "4", "8.500", discount="10")]
    )
    quotation = admin_api.post("/api/v1/sales/quotations/", payload, format="json").json()
    response = admin_api.get(f"/api/v1/sales/quotations/{quotation['id']}/xlsx/")
    assert response.status_code == 200
    assert response["Content-Disposition"].endswith('.xlsx"')
    sheet = load_workbook(BytesIO(response.content)).active
    cells = {cell.value for row in sheet.iter_rows() for cell in row if cell.value}
    # The customer sees the model (the product's name), not the shop's stock code.
    assert {"QUOTATION", "Client", "Model No.", "Downlight 10W", "Terms & Condition"} <= cells
    assert "MS-DL-10W" not in cells
    assert "DISCOUNT GIVEN 10% (KD)" in cells
    assert "THIRTY DINARS & SIX HUNDRED FILS ONLY" in cells  # 4 × 8.500 − 10%


def test_one_invoice_list_holds_old_and_new_invoices(
    api,
    admin_api,
    make_role,
    make_user,
    kuwait,
    books,
    showroom1,
    showroom2,
    warehouses,
    customer,
    downlight,
):
    """The shop looks in one place: this system's invoices and the previous system's together."""
    from apps.reports.models import LegacyDocument

    ours = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "2")])
    old = {"company": kuwait, "kind": "sale", "status": "Completed"}
    LegacyDocument.objects.create(
        **old,
        number="inv-7",
        date=date(2026, 1, 5),
        party="Sara",
        phone="98883330",
        warehouse="SR1",
        payment_status="Paid",
        total=9,
        paid=9,
        due=0,
        details={"payments": ["2026-01-05 Knet 9.000"]},
    )
    LegacyDocument.objects.create(
        **old,
        number="inv-8",
        date=date(2026, 1, 6),
        party="Ali",
        phone="51617337",
        warehouse="SR2",
        payment_status="Pending",
        total=20,
        paid=5,
        due=15,
    )
    # inv-8 was unpaid at the move: its 15 is owed on an opening invoice here.
    opening = Product.objects.create(
        sku="OPENING-BALANCE",
        name="Opening balance",
        product_type="service",
        category=downlight.category,
        uom=downlight.uom,
    )
    debt = post_invoice(
        admin_api, kuwait, showroom2, customer, [line(opening, "1", "15.000")], reference="inv-8"
    )

    url, query = "/api/v1/sales/invoices/all/", {"company": kuwait.id}
    body = admin_api.get(url, query).json()
    assert body["count"] == 3
    assert [row["number"] for row in body["results"]] == [ours["number"], "inv-8", "inv-7"]
    carried = body["results"][1]
    assert (carried["source"], carried["status"], carried["live_invoice"]) == (
        "old",
        "posted",
        debt["id"],
    )
    assert Decimal(carried["amount_due"]) == 15 and Decimal(carried["amount_paid"]) == 5
    assert body["results"][0]["source"] == "new" and body["results"][2]["status"] == "paid"

    def numbers(**extra):
        return [row["number"] for row in admin_api.get(url, {**query, **extra}).json()["results"]]

    assert numbers(search="5161 7337") == ["inv-8"]
    assert numbers(status="paid") == ["inv-7"]
    assert numbers(status="posted") == [ours["number"], "inv-8"]
    assert numbers(branch=showroom1.id) == [ours["number"], "inv-7"]
    assert numbers(paid_by="knet") == ["inv-7"]
    assert numbers(date_to="2026-01-05") == ["inv-7"]
    assert numbers(page_size=1, page=2) == ["inv-8"]

    seller = make_role("seller", "sales.invoice.view")
    api.force_authenticate(make_user((seller, kuwait, showroom2)))
    assert [row["number"] for row in api.get(url, query).json()["results"]] == ["inv-8"]


# --- Changing and deleting posted invoices, as the previous system allowed -----------------------


def test_posted_invoice_is_changed_in_place_and_deleted(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    from apps.inventory.models import ProductCost

    invoice = post_invoice(
        admin_api, kuwait, showroom1, customer, [line(downlight, "10", "5")], warehouse=stocked.id
    )
    note = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [{"invoice_line": invoice["lines"][0]["id"], "quantity": "10"}],
        },
        format="json",
    ).json()
    assert admin_api.post(f"{DN}{note['id']}/post/").status_code == 200
    assert qty(stocked, downlight) == 40

    changed = admin_api.patch(
        f"{INV}{invoice['id']}/amend/", {"lines": [line(downlight, "4", "6")]}, format="json"
    )
    assert changed.status_code == 200, changed.json()
    body = changed.json()
    assert body["number"] == invoice["number"] and body["total"] == "24.000"
    assert body["status"] == "posted" and body["delivery_status"] == "delivered"
    assert qty(stocked, downlight) == 46
    cost = ProductCost.objects.get(company=kuwait, product=downlight)
    assert (cost.quantity, cost.value) == (Decimal(46), Decimal("92.000"))
    # The books: one receivable of 24 is left, and stock is down by the 4 pieces' cost.
    from django.db.models import Sum

    from apps.accounting.models import AccountingSettings, JournalLine

    accounts = AccountingSettings.objects.get(company=kuwait)

    def balance(account):
        sums = JournalLine.objects.filter(
            entry__company=kuwait, entry__status="posted", account=account
        ).aggregate(d=Sum("debit", default=Decimal(0)), c=Sum("credit", default=Decimal(0)))
        return sums["d"] - sums["c"]

    assert balance(accounts.receivable) == Decimal("24.000")
    assert balance(accounts.inventory) == Decimal("-8.000")  # 4 × 2.000 out

    # Deleting it brings the goods back and cancels it.
    assert admin_api.post(f"{INV}{invoice['id']}/remove/").status_code == 204
    assert qty(stocked, downlight) == 50
    assert Invoice.objects.get(pk=invoice["id"]).status == "cancelled"
    assert balance(accounts.receivable) == 0 and balance(accounts.inventory) == 0


def test_paid_invoice_total_cannot_go_below_what_is_paid_and_is_not_deleted(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    invoice = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "10", "5")])
    receipt = admin_api.post(
        RCT,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "currency": "KWD",
            "customer": customer.id,
            "journal": Journal.objects.get(company=kuwait, code="CS").id,
            "amount": "30.000",
            "allocations": [{"invoice": invoice["id"], "amount": "30.000"}],
        },
        format="json",
    )
    assert receipt.status_code == 201, receipt.json()
    assert admin_api.post(f"{RCT}{receipt.json()['id']}/post/").status_code == 200

    lower = admin_api.patch(
        f"{INV}{invoice['id']}/amend/", {"lines": [line(downlight, "4", "5")]}, format="json"
    )
    assert lower.status_code == 400 and "paid" in lower.json()["fields"]["lines"]
    assert Invoice.objects.get(pk=invoice["id"]).total == Decimal("50.000")  # nothing changed

    higher = admin_api.patch(
        f"{INV}{invoice['id']}/amend/", {"lines": [line(downlight, "12", "5")]}, format="json"
    )
    assert higher.status_code == 200, higher.json()
    assert higher.json()["status"] == "partially_paid" and higher.json()["amount_due"] == "30.000"
    assert admin_api.post(f"{INV}{invoice['id']}/remove/").status_code == 400


def test_old_system_invoice_is_corrected_and_deleted_by_an_administrator(admin_api, kuwait, books):
    from apps.reports.models import LegacyDocument

    doc = LegacyDocument.objects.create(
        company=kuwait, kind="sale", number="inv-9", party="Sara", phone="1", total=9, paid=9, due=0
    )
    url = f"{INV}old/{doc.pk}/?company={kuwait.id}"
    fixed = admin_api.patch(url, {"party": "Sara Ali", "phone": "98883330"}, format="json")
    assert fixed.status_code == 200, fixed.json()
    doc.refresh_from_db()
    assert (doc.party, doc.phone) == ("Sara Ali", "98883330")
    assert admin_api.delete(url).status_code == 204
    assert not LegacyDocument.objects.filter(pk=doc.pk).exists()


def test_dummy_invoice_list_holds_new_and_old_dummy_bills(
    admin_api, kuwait, books, showroom1, customer, downlight
):
    from apps.reports.models import LegacyDocument

    invoice = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "2")])
    made = admin_api.post(
        QT,
        invoice_payload(
            kuwait,
            showroom1,
            customer,
            [line(downlight, "2", "12")],
            is_proforma=True,
            reference=invoice["number"],
        ),
        format="json",
    )
    assert made.status_code == 201, made.json()
    LegacyDocument.objects.create(
        company=kuwait,
        kind="dummy_sale",
        number="inv-5",
        date=date(2026, 1, 5),
        party="Sara",
        phone="98883330",
        payment_status="Paid",
        total=9,
        paid=9,
        due=0,
    )
    LegacyDocument.objects.create(company=kuwait, kind="sale", number="inv-6", total=1)
    rows = admin_api.get(f"{QT}dummy/?company={kuwait.id}").json()
    assert rows["count"] == 2
    new, old = rows["results"]
    assert (new["source"], new["reference"], new["payment_status"]) == (
        "new",
        invoice["number"],
        "Due",
    )
    assert (old["source"], old["number"], old["paid"]) == ("old", "inv-5", "9.000")
    found = admin_api.get(f"{QT}dummy/?company={kuwait.id}&search=98883330").json()
    assert [row["number"] for row in found["results"] if row["source"] == "old"] == ["inv-5"]


def test_invoice_discount_shipping_and_staff_note_are_kept_and_edited(
    admin_api, kuwait, stocked, showroom1, customer, downlight, install_service
):
    """The Edit screen's Discount Type / Value, Shipping Cost and Staff Note, as on the previous
    system: the discount is spread over the lines, shipping is its own line."""
    payload = invoice_payload(
        kuwait,
        showroom1,
        customer,
        [line(downlight, "3", "3.333", discount="10"), line(install_service, "1", "7")],
        order_discount_type="flat",
        order_discount_value="1",
        shipping="2",
        staff_note="Call before delivery",
    )
    made = admin_api.post(INV, payload, format="json")
    assert made.status_code == 201, made.json()
    body = made.json()
    # 3 × 3.333 less 10% = 8.999, + 7.000 = 15.999, less 1.000, plus 2.000 shipping.
    assert body["order_discount"] == "1.000" and body["shipping"] == "2.000"
    assert body["total"] == "16.999" and body["staff_note"] == "Call before delivery"
    goods = [ln for ln in body["lines"] if ln["sku"] != "SHIPPING"]
    assert [Decimal(ln["line_discount_percent"]) for ln in goods] == [Decimal(10), Decimal(0)]
    assert sum(Decimal(ln["net_amount"]) for ln in goods) == Decimal("14.999")
    assert admin_api.post(f"{INV}{body['id']}/post/").status_code == 200

    # Edited afterwards: 10 percent on the whole invoice, no shipping.
    lines = [line(downlight, "3", "3.333", discount="10"), line(install_service, "1", "7")]
    changed = admin_api.patch(
        f"{INV}{body['id']}/amend/",
        {
            "lines": lines,
            "order_discount_type": "percent",
            "order_discount_value": "10",
            "shipping": "0",
            "staff_note": "",
        },
        format="json",
    )
    assert changed.status_code == 200, changed.json()
    body = changed.json()
    assert body["order_discount"] == "1.600" and body["shipping"] == "0"
    assert body["total"] == "14.399" and len(body["lines"]) == 2
    assert Decimal(body["lines"][0]["line_discount_percent"]) == Decimal(10)

    # A discount bigger than the invoice is refused.
    refused = admin_api.patch(
        f"{INV}{body['id']}/amend/",
        {"lines": lines, "order_discount_type": "flat", "order_discount_value": "500"},
        format="json",
    )
    assert refused.status_code == 400
    assert Invoice.objects.get(pk=body["id"]).total == Decimal("14.399")

    # A dummy bill made from the Edit screen carries the same discount and shipping.
    dummy = admin_api.post(
        QT,
        {
            **invoice_payload(kuwait, showroom1, customer, lines),
            "is_proforma": True,
            "order_discount_type": "flat",
            "order_discount_value": "1",
            "shipping": "2",
        },
        format="json",
    )
    assert dummy.status_code == 201, dummy.json()
    assert dummy.json()["total"] == "16.999" and len(dummy.json()["lines"]) == 3


def test_a_sent_quotation_is_still_edited(admin_api, kuwait, books, showroom1, customer, downlight):
    payload = invoice_payload(kuwait, showroom1, customer, [line(downlight, "2", "5")])
    quotation = admin_api.post(QT, payload, format="json").json()
    assert admin_api.post(f"{QT}{quotation['id']}/send/").status_code == 200
    changed = admin_api.patch(
        f"{QT}{quotation['id']}/", {"lines": [line(downlight, "3", "5")]}, format="json"
    )
    assert changed.status_code == 200, changed.json()
    assert changed.json()["total"] == "15.000" and changed.json()["status"] == "sent"
    assert admin_api.post(f"{QT}{quotation['id']}/cancel/").status_code == 200
    refused = admin_api.patch(
        f"{QT}{quotation['id']}/", {"lines": [line(downlight, "1", "5")]}, format="json"
    )
    assert refused.status_code == 400


def test_delivery_note_without_an_invoice(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    """As the previous system's "New delivery note (no invoice)": products are typed in and it
    prints. The goods leave the store, no invoice is made, and deleting the note puts them back."""
    url = "/api/v1/sales/loose-deliveries/"
    made = admin_api.post(
        url,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "warehouse": stocked.id,
            "customer": customer.id,
            "attention_to": "Mr Murtaza",
            "project": "STC",
            "lines": [{"product": downlight.id, "quantity": "24"}],
        },
        format="json",
    )
    assert made.status_code == 201, made.json()
    body = made.json()
    assert body["number"] and body["lines"][0]["sku"] == downlight.sku
    assert qty(stocked, downlight) == 26
    assert admin_api.get(INV, {"company": kuwait.id}).json()["count"] == 0
    changed = admin_api.patch(
        f"{url}{body['id']}/",
        {"lines": [{"product": downlight.id, "quantity": "30"}]},
        format="json",
    )
    assert changed.status_code == 200 and changed.json()["lines"][0]["quantity"].startswith("30")
    assert qty(stocked, downlight) == 20
    assert admin_api.get(url, {"company": kuwait.id, "search": "STC"}).json()["count"] == 1
    assert admin_api.delete(f"{url}{body['id']}/").status_code == 204
    assert qty(stocked, downlight) == 50


def test_two_products_on_a_delivery_note_without_an_invoice(
    admin_api, kuwait, stocked, showroom1, customer, downlight, install_service
):
    made = admin_api.post(
        "/api/v1/sales/loose-deliveries/",
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "warehouse": stocked.id,
            "customer": customer.id,
            "lines": [
                {"product": downlight.id, "quantity": "2"},
                {"product": install_service.id, "quantity": "1"},
                {"product": downlight.id, "quantity": "3"},
            ],
        },
        format="json",
    )
    assert made.status_code == 201, made.json()
    assert [ln["quantity"][:1] for ln in made.json()["lines"]] == ["2", "1", "3"]
    assert qty(stocked, downlight) == 45


def test_deleting_a_delivered_note_puts_the_goods_back(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    invoice = post_invoice(
        admin_api, kuwait, showroom1, customer, [line(downlight, "10", "5")], warehouse=stocked.id
    )
    note = admin_api.post(
        DN,
        {
            "company": kuwait.id,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [{"invoice_line": invoice["lines"][0]["id"], "quantity": "6"}],
        },
        format="json",
    ).json()
    assert admin_api.post(f"{DN}{note['id']}/post/").status_code == 200
    assert qty(stocked, downlight) == 44
    assert admin_api.delete(f"{DN}{note['id']}/").status_code == 204
    assert qty(stocked, downlight) == 50
    refreshed = admin_api.get(f"{INV}{invoice['id']}/").json()
    assert refreshed["delivery_status"] != "partial"
    assert refreshed["lines"][0]["delivered_quantity"] == "0.0000"


def test_every_delivery_note_in_one_list(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    """One list, as on the previous system: the notes written here and the old system's notes
    with their products."""
    from apps.reports.models import LegacyDocument

    admin_api.post(
        "/api/v1/sales/loose-deliveries/",
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "warehouse": stocked.id,
            "customer": customer.id,
            "lines": [{"product": downlight.id, "quantity": "2"}],
        },
        format="json",
    )
    LegacyDocument.objects.create(
        company=kuwait,
        kind="delivery",
        number="dn-1",
        date="2025-01-05",
        party="Old Client",
        warehouse=stocked.name,
        details={"invoice": "inv-9", "project": "Tower", "lines": [["A1 · Lamp", "4", "Pcs"]]},
    )
    url = "/api/v1/sales/loose-deliveries/all/"
    body = admin_api.get(url, {"company": kuwait.id}).json()
    assert body["count"] == 2
    assert [row["source"] for row in body["results"]] == ["loose", "old"]
    old = admin_api.get(url, {"company": kuwait.id, "search": "inv-9"}).json()["results"]
    assert len(old) == 1 and old[0]["id"] < 0 and old[0]["invoice_number"] == "inv-9"
    assert old[0]["doc"]["lines"] == [
        {"sku": "A1", "product_name": "Lamp", "description": "", "quantity": "4", "uom": "Pcs"}
    ]
    assert (
        admin_api.get(url, {"company": kuwait.id, "date_from": "2026-01-01"}).json()["count"] == 1
    )


def test_a_note_that_took_the_store_below_zero_is_deleted(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    """The store may go below zero on a delivery note, and deleting one of two such notes puts
    its goods back although the store is still below zero."""
    url = "/api/v1/sales/loose-deliveries/"
    ids = []
    for amount in ("40", "30", "30"):
        made = admin_api.post(
            url,
            {
                "company": kuwait.id,
                "date": DAY,
                "branch": showroom1.id,
                "warehouse": stocked.id,
                "customer": customer.id,
                "lines": [{"product": downlight.id, "quantity": amount}],
            },
            format="json",
        )
        assert made.status_code == 201, made.json()
        ids.append(made.json()["id"])
    assert qty(stocked, downlight) == -50
    assert admin_api.delete(f"{url}{ids[2]}/").status_code == 204
    assert qty(stocked, downlight) == -20
    assert admin_api.delete(f"{url}{ids[1]}/").status_code == 204
    assert qty(stocked, downlight) == 10
    assert admin_api.delete(f"{url}{ids[0]}/").status_code == 204
    assert qty(stocked, downlight) == 50


def test_delivery_note_return(admin_api, kuwait, stocked, showroom1, customer, downlight):
    """Like a sale return, for a delivery note without an invoice: the goods come back, not more
    than went out, and deleting the note afterwards puts back only what is still out."""
    url = "/api/v1/sales/loose-deliveries/"
    note = admin_api.post(
        url,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": showroom1.id,
            "warehouse": stocked.id,
            "customer": customer.id,
            "lines": [{"product": downlight.id, "quantity": "10"}],
        },
        format="json",
    ).json()
    line_id = note["lines"][0]["id"]
    assert qty(stocked, downlight) == 40
    back = admin_api.post(
        f"{url}{note['id']}/return/",
        {"date": DAY, "quantities": {str(line_id): "4"}, "note": "wrong colour"},
        format="json",
    )
    assert back.status_code == 200, back.json()
    assert back.json()["lines"][0]["returned_quantity"].startswith("4")
    assert back.json()["returns"][0]["number"]
    assert qty(stocked, downlight) == 44
    too_many = admin_api.post(
        f"{url}{note['id']}/return/", {"quantities": {str(line_id): "7"}}, format="json"
    )
    assert too_many.status_code == 400
    changed = admin_api.patch(
        f"{url}{note['id']}/",
        {"lines": [{"product": downlight.id, "quantity": "1"}]},
        format="json",
    )
    assert changed.status_code == 400
    assert admin_api.delete(f"{url}{note['id']}/").status_code == 204
    assert qty(stocked, downlight) == 50


def test_old_invoice_goods_can_be_returned(admin_api, kuwait, stocked, showroom1, downlight):
    """An invoice of the previous system is brought here once, as history, and its goods come
    back through the usual return. It adds nothing to sales and books no stock by itself."""
    from apps.inventory.models import StockMove
    from apps.reports.models import LegacyDocument
    from apps.sales.models import Invoice

    doc = LegacyDocument.objects.create(
        company=kuwait,
        kind="sale",
        number="inv-27728",
        date=date(2026, 12, 12),
        party="Hamad",
        phone="55501234",
        warehouse=stocked.name,
        total="9.800",
        paid="9.800",
        due=0,
        details={"lines": [[f"{downlight.sku} · Down light", 12, "pc", 0, 10]]},
    )
    moves_before = StockMove.objects.count()
    made = admin_api.post(f"{INV}old/{doc.pk}/adopt/?company={kuwait.id}")
    assert made.status_code == 200, made.json()
    invoice = made.json()
    assert invoice["number"] == "inv-27728"
    assert invoice["status"] == "history"
    assert Decimal(invoice["total"]) == Decimal("9.800")  # the 0.200 discount is in the lines
    assert Decimal(invoice["amount_due"]) == 0
    assert StockMove.objects.count() == moves_before
    again = admin_api.post(f"{INV}old/{doc.pk}/adopt/?company={kuwait.id}").json()
    assert again["id"] == invoice["id"]
    assert Invoice.objects.filter(number="inv-27728").count() == 1
    # Not a second copy in the invoice list: the old row is already there.
    listed = admin_api.get(f"{INV}all/?company={kuwait.id}&search=27728").json()
    assert [row["source"] for row in listed["results"]] == ["old"]

    inv_line = invoice["lines"][0]
    assert Decimal(inv_line["unit_price"]) == Decimal("0.833")
    assert Decimal(inv_line["net_amount"]) == Decimal("9.800")
    note = admin_api.post(
        CN,
        {
            "company": kuwait.id,
            "date": DAY,
            "branch": invoice["branch"],
            "customer": invoice["customer"],
            "currency": "KWD",
            "invoice": invoice["id"],
            "warehouse": stocked.id,
            "lines": [
                {
                    "invoice_line": inv_line["id"],
                    "product": downlight.id,
                    "quantity": "2",
                    "unit_price": inv_line["unit_price"],
                    "discount_percent": inv_line["discount_percent"],
                    "tax_rate": "0",
                    "restock": True,
                }
            ],
        },
        format="json",
    )
    assert note.status_code == 201, note.json()
    posted = admin_api.post(f"{CN}{note.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    assert StockMove.objects.count() == moves_before + 1
    assert Invoice.objects.get(pk=invoice["id"]).status == "history"


def test_old_delivery_note_can_be_returned(admin_api, kuwait, stocked, downlight):
    """A delivery note of the previous system (no invoice) is brought here without touching
    stock; its return puts the goods in, and deleting it takes them out again."""
    from apps.inventory.models import StockMove
    from apps.reports.models import LegacyDocument

    doc = LegacyDocument.objects.create(
        company=kuwait,
        kind="delivery",
        number="dn-20261217104251",
        date=date(2026, 12, 17),
        party="Hamad",
        phone="55501234",
        warehouse=stocked.name,
        details={"lines": [[f"{downlight.sku} · Down light", 5, "pc"]]},
    )
    base = "/api/v1/sales/loose-deliveries/"
    before = StockMove.objects.count()
    made = admin_api.post(f"{base}old/{doc.pk}/adopt/?company={kuwait.id}")
    assert made.status_code == 200, made.json()
    note = made.json()["doc"]
    assert note["number"] == "dn-20261217104251" and note["from_old"] is True
    assert StockMove.objects.count() == before
    again = admin_api.post(f"{base}old/{doc.pk}/adopt/?company={kuwait.id}").json()["doc"]
    assert again["id"] == note["id"]
    listed = admin_api.get(f"{base}all/?company={kuwait.id}&search=dn-20261217104251").json()
    assert [row["source"] for row in listed["results"]] == ["loose"]

    back = admin_api.post(
        f"{base}{note['id']}/return/",
        {"date": "2026-12-20", "quantities": {str(note["lines"][0]["id"]): "2"}},
        format="json",
    )
    assert back.status_code == 200, back.json()
    moves = StockMove.objects.order_by("id")
    assert moves.count() == before + 1 and moves.last().quantity == 2
    assert admin_api.delete(f"{base}{note['id']}/").status_code == 204
    assert StockMove.objects.count() == before + 2
    assert StockMove.objects.order_by("id").last().quantity == -2
    listed = admin_api.get(f"{base}all/?company={kuwait.id}&search=dn-20261217104251").json()
    assert [row["source"] for row in listed["results"]] == ["old"]


def test_invoice_list_totals_every_page(admin_api, kuwait, books, showroom1, customer, downlight):
    """Under the invoice list: grand total, returned, paid and due of everything the filters find,
    old invoices included with what the old system took back on them."""
    from apps.reports.models import LegacyDocument

    post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "2", "10")])
    LegacyDocument.objects.create(
        company=kuwait, kind="sale", number="inv-9", date=date(2026, 1, 5), total=20, paid=20, due=0
    )
    LegacyDocument.objects.create(
        company=kuwait,
        kind="sale_return",
        number="Ret-1",
        date=date(2026, 1, 6),
        total=5,
        details={"invoice": "inv-9"},
    )
    body = admin_api.get(f"{INV}all/?company={kuwait.id}&page_size=1").json()
    assert body["count"] == 2
    assert body["totals"] == {
        "total": "40.000",
        "returned": "5.000",
        "paid": "20.000",
        "due": "20.000",
    }
    old = admin_api.get(f"{INV}all/?company={kuwait.id}&search=inv-9").json()["results"][0]
    assert old["amount_credited"] == "5.000"


def test_return_of_part_of_a_piece_is_money_only(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    """Half a lamp can't go back on the shelf, but half its price can be given back."""
    invoice = post_invoice(
        admin_api, kuwait, showroom1, customer, [line(downlight, "2", "10")], warehouse=stocked.id
    )
    inv_line = invoice["lines"][0]

    def credit(restock):
        return admin_api.post(
            CN,
            {
                "company": kuwait.id,
                "date": DAY,
                "branch": showroom1.id,
                "customer": customer.id,
                "currency": "KWD",
                "invoice": invoice["id"],
                "warehouse": stocked.id,
                "reason": "Price correction",
                "lines": [
                    {
                        **line(downlight, "0.5", "10"),
                        "invoice_line": inv_line["id"],
                        "restock": restock,
                    }
                ],
            },
            format="json",
        )

    refused = credit(True)
    assert refused.status_code == 400
    assert "untick Return to stock" in str(refused.json())
    money_only = credit(False)
    assert money_only.status_code == 201, money_only.json()
    posted = admin_api.post(f"{CN}{money_only.json()['id']}/post/")
    assert posted.status_code == 200, posted.json()
    assert posted.json()["total"] == "5.000"


def test_invoice_reserves_stock_while_it_is_made(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    """Saved with `reserve_at`, an invoice holds its goods: others can't take them, its own
    delivery can, and what is delivered, changed or deleted is no longer held."""
    from apps.inventory.services import reserved_quantity

    def held():
        return reserved_quantity(stocked, downlight)

    def make(quantity, **extra):
        return admin_api.post(
            INV,
            invoice_payload(kuwait, showroom1, customer, [line(downlight, quantity, "5")], **extra),
            format="json",
        )

    # More than there is: neither the invoice nor a reservation is left behind.
    before = Invoice.objects.count()
    refused = make("60", reserve_at=stocked.id)
    assert refused.status_code == 400 and "reserve_at" in refused.json()["fields"]
    assert Invoice.objects.count() == before and held() == 0

    made = make("45", reserve_at=stocked.id)
    assert made.status_code == 201, made.json()
    mine = made.json()
    assert mine["frozen_warehouse"] == stocked.id and held() == 45

    # A changed draft holds what it now asks for.
    changed = admin_api.patch(
        f"{INV}{mine['id']}/", {"lines": [line(downlight, "40", "5")]}, format="json"
    )
    assert changed.status_code == 200, changed.json()
    assert held() == 40
    assert admin_api.post(f"{INV}{mine['id']}/post/").status_code == 200

    def deliver(invoice, quantity):
        note = admin_api.post(
            DN,
            {
                "company": kuwait.id,
                "date": DAY,
                "invoice": invoice["id"],
                "warehouse": stocked.id,
                "lines": [{"invoice_line": invoice["lines"][0]["id"], "quantity": quantity}],
            },
            format="json",
        )
        assert note.status_code == 201, note.json()
        return admin_api.post(f"{DN}{note.json()['id']}/post/")

    # Another invoice may take the 10 that are free, not the 40 that are held.
    other = post_invoice(admin_api, kuwait, showroom1, customer, [line(downlight, "20", "5")])
    assert deliver(other, "20").status_code == 400

    mine = admin_api.get(f"{INV}{mine['id']}/").json()
    assert deliver(mine, "15").status_code == 200
    assert held() == 25
    # Editing the posted invoice keeps the rest held.
    amended = admin_api.patch(f"{INV}{mine['id']}/amend/", {"notes": "Call first"}, format="json")
    assert amended.status_code == 200, amended.json()
    assert held() == 25 and amended.json()["frozen_warehouse"] == stocked.id
    assert deliver(amended.json(), "25").status_code == 200
    assert held() == 0
    assert admin_api.get(f"{INV}{mine['id']}/").json()["frozen_warehouse"] is None

    # A deleted draft lets its stock go; so does "release".
    draft = make("5", reserve_at=stocked.id).json()
    assert held() == 5
    assert admin_api.delete(f"{INV}{draft['id']}/").status_code == 204
    assert held() == 0
    draft = make("5", reserve_at=stocked.id).json()
    released = admin_api.post(f"{INV}{draft['id']}/unfreeze/").json()
    assert released["frozen_warehouse"] is None and held() == 0


def test_reserving_needs_its_own_permission(
    api, kuwait, stocked, showroom1, customer, downlight, make_role, make_user
):
    from apps.inventory.services import reserved_quantity

    codes = ["sales.invoice.view", "sales.invoice.create", "sales.quotation.view"]
    codes.append("sales.quotation.create")
    payload = invoice_payload(
        kuwait, showroom1, customer, [line(downlight, "4", "5")], reserve_at=stocked.id
    )
    api.force_authenticate(make_user((make_role("shop", *codes), kuwait, None)))
    assert api.post(INV, payload, format="json").status_code == 403
    assert Invoice.objects.count() == 0 and reserved_quantity(stocked, downlight) == 0
    assert api.post(INV, {**payload, "reserve_at": None}, format="json").status_code == 201

    engineer = make_role("eng", *codes, "sales.invoice.freeze", "sales.quotation.freeze")
    api.force_authenticate(make_user((engineer, kuwait, None)))
    assert api.post(INV, payload, format="json").status_code == 201
    assert api.post(QT, payload, format="json").status_code == 201
    assert reserved_quantity(stocked, downlight) == 8


def test_a_reserved_quotation_can_still_be_changed(
    admin_api, kuwait, stocked, showroom1, customer, downlight
):
    from apps.inventory.services import reserved_quantity

    payload = invoice_payload(kuwait, showroom1, customer, [line(downlight, "10", "5")])
    quote = admin_api.post(QT, {**payload, "reserve_at": stocked.id}, format="json").json()
    assert quote["frozen_warehouse"] == stocked.id and reserved_quantity(stocked, downlight) == 10
    url = f"{QT}{quote['id']}/"

    def change(quantity, **extra):
        return admin_api.patch(
            url, {"lines": [line(downlight, quantity, "5")], **extra}, format="json"
        )

    assert change("12").status_code == 400  # without saying what happens to the reservation
    assert change("12", reserve_at=stocked.id).status_code == 200
    assert reserved_quantity(stocked, downlight) == 12
    assert change("90", reserve_at=stocked.id).status_code == 400
    assert reserved_quantity(stocked, downlight) == 12  # refused: everything is as it was
    assert change("90", reserve_at=None).status_code == 200
    assert reserved_quantity(stocked, downlight) == 0


def test_deleting_a_draft_quotation_lets_its_stock_go(
    api, admin_api, kuwait, stocked, showroom1, showroom2, customer, downlight, make_role, make_user
):
    from apps.inventory.services import reserved_quantity

    def held_quote():
        body = invoice_payload(kuwait, showroom1, customer, [line(downlight, "10", "5")])
        quote = admin_api.post(QT, body, format="json").json()
        held = admin_api.post(
            f"{QT}{quote['id']}/freeze/", {"warehouse": stocked.id}, format="json"
        )
        assert held.status_code == 200, held.json()
        return quote["id"]

    first, second = held_quote(), held_quote()
    assert admin_api.post(f"{QT}{second}/send/").status_code == 200
    assert reserved_quantity(stocked, downlight) == 20

    role = make_role("eng", "sales.quotation.view", "sales.quotation.delete")
    api.force_authenticate(make_user((role, kuwait, showroom2)))
    assert api.delete(f"{QT}{first}/").status_code == 404  # another store's quotation
    api.force_authenticate(make_user((role, kuwait, showroom1)))
    assert api.delete(f"{QT}{first}/").status_code == 204
    assert reserved_quantity(stocked, downlight) == 10
    # One that was sent can't be deleted, and keeps its stock.
    assert api.delete(f"{QT}{second}/").status_code == 400
    assert reserved_quantity(stocked, downlight) == 10


def test_each_quotation_line_can_name_its_own_store(
    admin_api, kuwait, stocked, warehouses, showroom1, customer, downlight
):
    """The goods are held in the store chosen on the line, and stay so on the invoice."""
    from apps.inventory.services import reserved_quantity

    second = warehouses["kw_sr1"]
    move(
        kuwait,
        second,
        downlight,
        StockStatus.AVAILABLE,
        Decimal(8),
        on_date=date(2026, 3, 1),
        move_type=StockMove.MoveType.ADJUSTMENT,
        affects_cost=True,
        unit_cost=Decimal("2"),
    )

    def held():
        return reserved_quantity(stocked, downlight), reserved_quantity(second, downlight)

    lines = [line(downlight, "10", "5"), {**line(downlight, "6", "5"), "warehouse": second.id}]
    payload = invoice_payload(kuwait, showroom1, customer, lines)

    # Only noted: nothing is held until it is asked for.
    noted = admin_api.post(QT, payload, format="json").json()
    assert [ln["warehouse_name"] for ln in noted["lines"]] == [None, second.name]
    assert held() == (0, 0)

    other_country = {**line(downlight, "1", "5"), "warehouse": warehouses["ae_main"].id}
    assert (
        admin_api.post(QT, {**payload, "lines": [other_country]}, format="json").status_code == 400
    )

    # One line too many for its store: nothing at all is held.
    short = [lines[0], {**lines[1], "quantity": "9"}]
    refused = admin_api.post(
        QT, {**payload, "lines": short, "reserve_at": stocked.id}, format="json"
    )
    assert refused.status_code == 400 and second.name in str(refused.json())
    assert held() == (0, 0)

    quote = admin_api.post(QT, {**payload, "reserve_at": stocked.id}, format="json").json()
    assert quote["frozen_warehouse"] == stocked.id and held() == (10, 6)

    invoice = admin_api.post(f"{QT}{quote['id']}/convert/").json()
    assert [ln["warehouse"] for ln in invoice["lines"]] == [None, second.id]
    assert held() == (10, 6)
    assert admin_api.post(f"{INV}{invoice['id']}/post/").status_code == 200

    # Delivering from the second store settles that store's part only.
    note = admin_api.post(
        DN,
        {
            "company": kuwait.pk,
            "date": DAY,
            "invoice": invoice["id"],
            "warehouse": second.id,
            "lines": [{"invoice_line": invoice["lines"][1]["id"], "quantity": "4"}],
        },
        format="json",
    )
    assert note.status_code == 201, note.json()
    assert admin_api.post(f"{DN}{note.json()['id']}/post/").status_code == 200
    assert held() == (10, 2)

    # Every line in its own store: that store is the one shown as holding the goods.
    only = admin_api.post(
        QT,
        {**payload, "lines": [{**lines[1], "quantity": "1"}], "reserve_at": stocked.id},
        format="json",
    ).json()
    assert only["frozen_warehouse"] == second.id and held() == (10, 3)


def test_quotation_photos_are_for_reference_only(
    admin_api, kuwait, showroom1, customer, make_role, make_user, books
):
    from io import BytesIO

    from django.core.files.storage import default_storage
    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image
    from rest_framework.test import APIClient

    from apps.sales.models import QuotationPhoto

    def picture():
        data = BytesIO()
        Image.new("RGB", (20, 20), "navy").save(data, "JPEG")
        return SimpleUploadedFile("site.jpg", data.getvalue(), content_type="image/jpeg")

    # A photo can come first: a draft may be saved before its products are chosen.
    quote = admin_api.post(
        QT, invoice_payload(kuwait, showroom1, customer, []), format="json"
    ).json()
    url = f"{QT}{quote['id']}/"
    assert quote["photos"] == [] and admin_api.post(f"{url}send/").status_code == 400

    added = admin_api.post(f"{url}photos/", {"image": picture()}, format="multipart")
    assert added.status_code == 201, added.json()
    admin_api.post(f"{url}photos/", {"image": picture()}, format="multipart")
    after = admin_api.get(url).json()
    assert len(after["photos"]) == 2
    assert {k: v for k, v in after.items() if k != "photos"} == {
        k: v for k, v in quote.items() if k != "photos"
    }
    bad = SimpleUploadedFile("a.jpg", b"not a picture", content_type="image/jpeg")
    assert admin_api.post(f"{url}photos/", {"image": bad}, format="multipart").status_code == 400

    files = [photo.image.name for photo in QuotationPhoto.objects.all()]
    viewer = make_role("viewer", "sales.quotation.view")
    api = APIClient()
    api.force_authenticate(make_user((viewer, kuwait, None)))
    first = after["photos"][0]["id"]
    assert api.delete(f"{url}photos/{first}/").status_code == 403
    assert api.post(f"{url}photos/", {"image": picture()}, format="multipart").status_code == 403

    left = admin_api.delete(f"{url}photos/{first}/").json()["photos"]
    assert [photo["id"] for photo in left] == [after["photos"][1]["id"]]
    assert not default_storage.exists(files[0]) and default_storage.exists(files[1])
    assert admin_api.delete(url).status_code == 204
    assert not default_storage.exists(files[1])


def test_a_quotation_keeps_reference_pdfs(admin_api, kuwait, showroom1, customer, books):
    from django.core.files.storage import default_storage
    from django.core.files.uploadedfile import SimpleUploadedFile

    from apps.sales.models import QuotationPhoto

    quote = admin_api.post(
        QT, invoice_payload(kuwait, showroom1, customer, []), format="json"
    ).json()
    url = f"{QT}{quote['id']}/photos/"

    def send(name, content):
        return admin_api.post(url, {"file": SimpleUploadedFile(name, content)}, format="multipart")

    for bad in (
        send("list.pdf", b"not a pdf"),
        send("list.exe", b"%PDF-1.4"),
        send("big.pdf", b"%PDF-1.4" + b"0" * 5 * 1024 * 1024),
    ):
        assert bad.status_code == 400 and "file" in str(bad.json())
    saved = send("Customer list.pdf", b"%PDF-1.4 test")
    assert saved.status_code == 201, saved.json()
    (row,) = saved.json()["photos"]
    assert row["pdf_name"] == "Customer list.pdf" and ".pdf" in row["url"]
    stored = QuotationPhoto.objects.get().image.name
    assert admin_api.delete(f"{url}{row['id']}/").json()["photos"] == []
    assert not default_storage.exists(stored)


def test_any_document_keeps_photos_and_pdfs(
    admin_api,
    kuwait,
    showroom1,
    customer,
    downlight,
    make_role,
    make_user,
    books,
    django_capture_on_commit_callbacks,
):
    from io import BytesIO

    from django.core.files.storage import default_storage
    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image
    from rest_framework.test import APIClient

    from apps.core.models import Attachment

    data = BytesIO()
    Image.new("RGB", (20, 20), "navy").save(data, "JPEG")

    def picture():
        return SimpleUploadedFile("site.jpg", data.getvalue(), content_type="image/jpeg")

    payload = invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "5")])
    invoice = admin_api.post(INV, payload, format="json").json()
    url = f"{INV}{invoice['id']}/attachments/"
    assert admin_api.get(url).json() == []
    assert admin_api.post(url, {"image": picture()}, format="multipart").status_code == 201
    pdf = SimpleUploadedFile("Order.pdf", b"%PDF-1.4 test")
    rows = admin_api.post(url, {"file": pdf}, format="multipart").json()
    assert [row["pdf_name"] for row in rows] == ["", "Order.pdf"]
    fake = SimpleUploadedFile("a.pdf", b"no")
    assert admin_api.post(url, {"file": fake}, format="multipart").status_code == 400

    def as_(*codes, company=kuwait):
        api = APIClient()
        api.force_authenticate(make_user((make_role("-".join(codes)[:30], *codes), company, None)))
        return api

    viewer, maker = as_("sales.invoice.view"), as_("sales.invoice.view", "sales.invoice.create")
    assert len(viewer.get(url).json()) == 2
    assert viewer.post(url, {"image": picture()}, format="multipart").status_code == 403
    assert viewer.delete(f"{url}{rows[0]['id']}/").status_code == 403
    assert as_("sales.delivery.view").get(url).status_code == 403
    assert len(maker.post(url, {"image": picture()}, format="multipart").json()) == 3

    # The files stay with their own document, and leave with it.
    other = admin_api.post(INV, payload, format="json").json()
    assert admin_api.get(f"{INV}{other['id']}/attachments/").json() == []
    wrong = f"{INV}{other['id']}/attachments/{rows[0]['id']}/"
    assert admin_api.delete(wrong).status_code == 404
    first, second, _third = (row.file.name for row in Attachment.objects.all())
    assert len(admin_api.delete(f"{url}{rows[0]['id']}/").json()) == 2
    assert not default_storage.exists(first) and default_storage.exists(second)
    with django_capture_on_commit_callbacks(execute=True):
        Invoice.objects.get(pk=invoice["id"]).delete()
    assert not Attachment.objects.exists() and not default_storage.exists(second)


def test_one_line_can_come_from_two_stores(
    admin_api, kuwait, stocked, warehouses, showroom1, customer, downlight
):
    """What the first store hasn't is made up from another; the customer still sees one line."""
    from apps.inventory.services import reserved_quantity

    second = warehouses["kw_sr1"]
    move(
        kuwait,
        second,
        downlight,
        StockStatus.AVAILABLE,
        Decimal(30),
        on_date=date(2026, 3, 1),
        move_type=StockMove.MoveType.ADJUSTMENT,
        affects_cost=True,
        unit_cost=Decimal("2"),
    )

    def held():
        return reserved_quantity(stocked, downlight), reserved_quantity(second, downlight)

    def make(*more, quantity="66", first=stocked.id):
        row = {
            **line(downlight, quantity, "5"),
            "warehouse": first,
            "more_stores": [{"warehouse": store, "quantity": part} for store, part in more],
        }
        payload = invoice_payload(kuwait, showroom1, customer, [row], reserve_at=stocked.id)
        return admin_api.post(QT, payload, format="json")

    assert make().status_code == 400  # the first store has 50 only
    for bad in (
        make((second.id, "66")),
        make((second.id, "0")),
        make((second.id, "1.5")),
        make((stocked.id, "16")),
        make((second.id, "8"), (second.id, "8")),
        make((warehouses["ae_main"].id, "16")),
        make((second.id, "16"), first=None),
        make((second.id, "many")),
    ):
        assert bad.status_code == 400, bad.json()
    assert Quotation.objects.count() == 0 and held() == (0, 0)

    made = make((second.id, "16"))
    assert made.status_code == 201, made.json()
    quote = made.json()
    assert len(quote["lines"]) == 1 and held() == (50, 16)
    assert [(s["name"], Decimal(s["quantity"])) for s in quote["lines"][0]["from_stores"]] == [
        (stocked.name, 50),
        (second.name, 16),
    ]

    invoice = admin_api.post(f"{QT}{quote['id']}/convert/").json()
    assert len(invoice["lines"][0]["from_stores"]) == 2 and held() == (50, 16)
    assert admin_api.post(f"{INV}{invoice['id']}/post/").status_code == 200

    def deliver(store, quantity):
        note = admin_api.post(
            DN,
            {
                "company": kuwait.pk,
                "date": DAY,
                "invoice": invoice["id"],
                "warehouse": store.id,
                "lines": [{"invoice_line": invoice["lines"][0]["id"], "quantity": quantity}],
            },
            format="json",
        )
        return admin_api.post(f"{DN}{note.json()['id']}/post/")

    # From the wrong store: the message names the one the goods wait in.
    wrong = deliver(second, "50")
    assert wrong.status_code == 400 and f"in {stocked.name}: choose that" in str(wrong.json())
    assert deliver(second, "10").status_code == 200
    assert held() == (50, 6)
    assert deliver(stocked, "50").status_code == 200
    assert held() == (0, 6)
    assert deliver(second, "6").status_code == 200
    assert held() == (0, 0)


def test_an_outside_product_is_added_with_its_photo_while_quoting(
    kuwait, stocked, downlight, make_role, make_user
):
    from io import BytesIO

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image
    from rest_framework.test import APIClient

    data = BytesIO()
    Image.new("RGB", (20, 20), "navy").save(data, "JPEG")
    photo = SimpleUploadedFile("lamp.jpg", data.getvalue(), content_type="image/jpeg")
    url = f"{QT}outside-product/"
    body = {"name": "Outside lamp", "category": downlight.category_id, "uom": downlight.uom_id}
    viewer, seller = APIClient(), APIClient()
    viewer.force_authenticate(make_user((make_role("v", "sales.quotation.view"), kuwait, None)))
    seller.force_authenticate(make_user((make_role("s", "sales.quotation.create"), kuwait, None)))

    assert viewer.post(url, body, format="json").status_code == 403
    assert seller.get(url, {"list": "categories"}).json()["count"] >= 1
    assert seller.get(url, {"list": "units"}).json()["count"] >= 1
    made = seller.post(url, {**body, "image": photo}, format="multipart")
    assert made.status_code == 201, made.json()
    product = Product.objects.get(pk=made.json()["product"]["id"])
    assert product.sku == "OUTSIDE-LAMP" and product.image and made.json()["product"]["image_url"]
    assert not StockBalance.objects.filter(product=product).exists()
    plain = seller.post(url, {**body, "name": "No photo"}, format="json")
    assert plain.status_code == 201 and plain.json()["product"]["image_url"] is None
    bad = SimpleUploadedFile("a.jpg", b"no", content_type="image/jpeg")
    assert seller.post(url, {**body, "image": bad}, format="multipart").status_code == 400


def test_a_shop_turns_its_own_quotation_into_an_invoice(
    admin_api, kuwait, showroom1, showroom2, customer, downlight, make_role, make_user, books
):
    """The shops may not write invoices, but may convert a quotation and post what comes of it."""
    from rest_framework.test import APIClient

    def quote(branch):
        return admin_api.post(
            QT,
            invoice_payload(kuwait, branch, customer, [line(downlight, "1", "5")]),
            format="json",
        ).json()

    def shop(name, *codes):
        api = APIClient()
        view = ("sales.quotation.view", "sales.invoice.view")
        api.force_authenticate(make_user((make_role(name, *view, *codes), kuwait, showroom1)))
        return api

    own, other = quote(showroom1), quote(showroom2)
    assert shop("looks").post(f"{QT}{own['id']}/convert/").status_code == 403
    api = shop("converts", "sales.quotation.convert", "sales.invoice.post")
    assert api.post(f"{QT}{other['id']}/convert/").status_code == 404
    made = api.post(f"{QT}{own['id']}/convert/")
    assert made.status_code == 201, made.json()
    assert api.post(f"{INV}{made.json()['id']}/post/").status_code == 200
    payload = invoice_payload(kuwait, showroom1, customer, [line(downlight, "1", "5")])
    assert api.post(INV, payload, format="json").status_code == 403
