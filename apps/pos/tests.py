from datetime import date
from decimal import Decimal

import pytest

from apps.accounting.models import Account, Journal, JournalEntry
from apps.accounting.setup import set_up_company
from apps.catalog.models import PriceList, PriceListItem, Product, ProductCategory, UnitOfMeasure
from apps.inventory.models import StockBalance, StockMove, StockStatus
from apps.inventory.services import move
from apps.partners.models import Customer
from apps.pos.models import Register, Sale, SalePayment, Shift
from apps.sales.models import Invoice, SalesSettings

pytestmark = pytest.mark.django_db

REG = "/api/v1/pos/registers/"
SHIFTS = "/api/v1/pos/shifts/"
SALES = "/api/v1/pos/sales/"


@pytest.fixture
def books(kuwait):
    set_up_company(kuwait, 2026)


@pytest.fixture
def walk_in(kuwait):
    return Customer.objects.create(company=kuwait, code="KW-CUS-00001", name="Walk-in customer")


@pytest.fixture
def downlight(db):
    family = ProductCategory.objects.create(code="dl", name="Downlights")
    return Product.objects.create(
        sku="MS-DL-10W",
        name="Downlight 10W",
        barcode="6291234567890",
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
def retail(kuwait, downlight, install_service):
    price_list = PriceList.objects.create(
        company=kuwait, code="retail", name="Retail", currency_id="KWD", is_default=True
    )
    PriceListItem.objects.create(
        price_list=price_list, product=downlight, unit_price=Decimal("4.500")
    )
    PriceListItem.objects.create(
        price_list=price_list, product=install_service, unit_price=Decimal("10")
    )
    return price_list


@pytest.fixture
def stocked(kuwait, books, warehouses, downlight):
    """20 downlights in the Showroom 1 warehouse at 2.000 each."""
    move(
        kuwait,
        warehouses["kw_sr1"],
        downlight,
        StockStatus.AVAILABLE,
        Decimal(20),
        on_date=date(2026, 3, 1),
        move_type=StockMove.MoveType.ADJUSTMENT,
        affects_cost=True,
        unit_cost=Decimal("2"),
    )
    return warehouses["kw_sr1"]


@pytest.fixture
def register(kuwait, books, showroom1, stocked, retail, walk_in):
    return Register.objects.create(
        company=kuwait,
        branch=showroom1,
        code="SR1-T1",
        name="Showroom 1 till",
        warehouse=stocked,
        price_list=retail,
        cash_journal=Journal.objects.get(company=kuwait, code="CS"),
        card_journal=Journal.objects.get(company=kuwait, code="BK"),
        walk_in_customer=walk_in,
        cash_difference_account=Account.objects.get(company=kuwait, code="6900"),
        receipt_footer="Thank you",
    )


@pytest.fixture
def admin_api(api, make_user):
    api.force_authenticate(make_user(is_superuser=True))
    return api


@pytest.fixture
def shift(admin_api, register):
    response = admin_api.post(
        f"{SHIFTS}open/", {"register": register.id, "opening_cash": "50"}, format="json"
    )
    assert response.status_code == 201, response.json()
    return response.json()


def cart(shift_id, lines, payments, **extra):
    return {"shift": shift_id, "lines": lines, "payments": payments, **extra}


def journal_lines(entry_id):
    entry = JournalEntry.objects.get(pk=entry_id)
    return {(ln.account.code, str(ln.debit), str(ln.credit)) for ln in entry.lines.all()}


def qty(warehouse, product, status="available"):
    row = StockBalance.objects.filter(warehouse=warehouse, product=product, status=status).first()
    return row.quantity if row else Decimal(0)


# --- Registers and catalogue ---------------------------------------------------------------------


def test_register_needs_cash_or_bank_journals(
    admin_api, kuwait, books, showroom1, stocked, walk_in
):
    payload = {
        "company": kuwait.id,
        "branch": showroom1.id,
        "code": "T2",
        "name": "Till 2",
        "warehouse": stocked.id,
        "cash_journal": Journal.objects.get(company=kuwait, code="JV").id,
        "card_journal": Journal.objects.get(company=kuwait, code="BK").id,
        "walk_in_customer": walk_in.id,
    }
    response = admin_api.post(REG, payload, format="json")
    assert response.status_code == 400 and "cash_journal" in response.json()["fields"]
    payload["cash_journal"] = Journal.objects.get(company=kuwait, code="CS").id
    response = admin_api.post(REG, payload, format="json")
    assert response.status_code == 201, response.json()
    assert response.json()["open_shift"] is None and response.json()["is_active"] is True


def test_catalog_shows_price_stock_and_barcode_match(
    admin_api, register, downlight, install_service
):
    body = admin_api.get(f"{REG}{register.id}/catalog/").json()
    assert body["price_list"]["name"] == "Retail" and body["currency"] == "KWD"
    assert Decimal(body["tax_rate"]) == 0  # the till's VAT comes with the catalogue
    assert [c["name"] for c in body["categories"]] == ["Downlights"]
    by_sku = {p["sku"]: p for p in body["products"]}
    assert by_sku["MS-DL-10W"]["price"] == "4.500" and by_sku["MS-DL-10W"]["stock"] == "20"
    assert by_sku["INSTALL"]["stock"] is None  # services carry no stock

    scanned = admin_api.get(f"{REG}{register.id}/catalog/", {"search": "6291234567890"}).json()
    assert [p["sku"] for p in scanned["products"]] == ["MS-DL-10W"]


# --- Shifts --------------------------------------------------------------------------------------


def test_one_open_shift_per_register(admin_api, register, shift):
    assert shift["number"] == f"KW-SHF-{date.today().year}-00001" and shift["status"] == "open"
    assert shift["totals"]["expected_cash"] == "50.000"
    again = admin_api.post(
        f"{SHIFTS}open/", {"register": register.id, "opening_cash": "0"}, format="json"
    )
    assert again.status_code == 400 and "already" in again.json()["fields"]["register"]
    assert admin_api.get(f"{REG}{register.id}/").json()["open_shift"]["id"] == shift["id"]


# --- Checkout ------------------------------------------------------------------------------------


def test_cash_sale_with_change(admin_api, kuwait, register, shift, downlight, walk_in):
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "cash", "amount": "10"}],
        ),
        format="json",
    )
    assert response.status_code == 201, response.json()
    sale = response.json()
    assert sale["number"] == f"KW-INV-{date.today().year}-00001" and sale["status"] == "completed"
    assert sale["total"] == "9.000" and sale["tendered"] == "10.000"
    assert sale["change_given"] == "1.000"
    assert sale["customer_name"] == "Walk-in customer" and sale["receipt_footer"] == "Thank you"
    assert [(p["method"], p["amount"]) for p in sale["payments"]] == [("cash", "9.000")]
    assert sale["lines"][0]["unit_price"] == "4.500"

    invoice = Invoice.objects.get(pk=sale["invoice"])
    assert invoice.status == "paid" and invoice.amount_paid == Decimal("9.000")
    assert qty(register.warehouse, downlight) == Decimal(18)
    # Money went into the cash drawer, and the goods out of inventory at cost.
    receipt_entry = SalePayment.objects.get(sale_id=sale["id"]).receipt.journal_entry_id
    assert journal_lines(receipt_entry) == {
        ("1110", "9.000", "0.000"),
        ("1130", "0.000", "9.000"),
    }
    delivery_entry = invoice.deliveries.get().journal_entry_id
    assert journal_lines(delivery_entry) == {
        ("5100", "4.000", "0.000"),
        ("1140", "0.000", "4.000"),
    }
    totals = admin_api.get(f"{SHIFTS}{shift['id']}/").json()["totals"]
    assert totals["sales_count"] == "1" and totals["expected_cash"] == "59.000"


def test_split_knet_and_cash_with_service_line(
    admin_api, register, shift, downlight, install_service
):
    sale = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [
                {"product": downlight.id, "quantity": "1"},
                {"product": install_service.id, "quantity": "2"},
            ],
            [
                {"method": "knet", "amount": "20", "reference": "KNET-7781"},
                {"method": "cash", "amount": "5"},
            ],
        ),
        format="json",
    ).json()
    assert sale["total"] == "24.500" and sale["change_given"] == "0.500"
    assert {(p["method"], p["amount"]) for p in sale["payments"]} == {
        ("knet", "20.000"),
        ("cash", "4.500"),
    }
    knet = SalePayment.objects.get(sale_id=sale["id"], method="knet")
    assert knet.receipt.journal.code == "BK" and knet.receipt.reference == "KNET-7781"
    assert qty(register.warehouse, downlight) == Decimal(19)


def test_checkout_rejections(admin_api, kuwait, register, shift, downlight, uae, warehouses):
    url = f"{SALES}checkout/"
    card_over = admin_api.post(
        url,
        cart(shift["id"], [{"product": downlight.id}], [{"method": "card", "amount": "9"}]),
        format="json",
    )
    assert card_over.status_code == 400 and "card" in card_over.json()["fields"]["payments"]

    assert Sale.objects.count() == 0 and qty(register.warehouse, downlight) == Decimal(20)

    unpriced = Product.objects.create(
        sku="NOPRICE", name="No price", category=downlight.category, uom=downlight.uom
    )
    none = admin_api.post(
        url,
        cart(shift["id"], [{"product": unpriced.id}], [{"method": "cash", "amount": "9"}]),
        format="json",
    )
    assert none.status_code == 400 and "no price" in none.json()["fields"]["lines"]

    SalesSettings.objects.update_or_create(
        company=kuwait, defaults={"max_line_discount_percent": Decimal("10")}
    )
    other = Customer.objects.create(company=uae, code="AE-1", name="Dubai customer")
    wrong = admin_api.post(
        url,
        cart(
            shift["id"],
            [{"product": downlight.id}],
            [{"method": "cash", "amount": "9"}],
            customer=other.id,
        ),
        format="json",
    )
    assert wrong.status_code == 400 and "customer" in wrong.json()["fields"]


def test_till_gives_any_discount_without_a_manager(
    api, make_role, make_user, kuwait, showroom1, register, downlight
):
    SalesSettings.objects.update_or_create(
        company=kuwait, defaults={"max_line_discount_percent": Decimal("10")}
    )
    cashier = make_role(
        "cashier", "pos.sale.view", "pos.sale.create", "pos.shift.view", "pos.shift.open"
    )
    api.force_authenticate(make_user((cashier, kuwait, showroom1)))
    shift = api.post(
        f"{SHIFTS}open/", {"register": register.id, "opening_cash": "0"}, format="json"
    ).json()
    big = api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "discount_percent": "25"}],
            [{"method": "cash", "amount": "9"}],
        ),
        format="json",
    )
    assert big.status_code == 201 and big.json()["total"] == "3.375"
    fine = api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "discount_percent": "10"}],
            [{"method": "cash", "amount": "9"}],
        ),
        format="json",
    )
    assert fine.status_code == 201 and fine.json()["total"] == "4.050"


# --- Void --------------------------------------------------------------------------------------


def test_void_returns_stock_and_refunds_money(admin_api, kuwait, register, shift, downlight):
    sale = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "knet", "amount": "9"}],
        ),
        format="json",
    ).json()
    missing = admin_api.post(f"{SALES}{sale['id']}/void/", {"reason": ""}, format="json")
    assert missing.status_code == 400
    voided = admin_api.post(f"{SALES}{sale['id']}/void/", {"reason": "Wrong item"}, format="json")
    assert voided.status_code == 200, voided.json()
    body = voided.json()
    assert (
        body["status"] == "voided"
        and body["credit_note_number"] == f"KW-CN-{date.today().year}-00001"
    )
    assert {(p["method"], p["amount"]) for p in body["payments"]} == {
        ("knet", "9.000"),
        ("knet", "-9.000"),
    }
    assert qty(register.warehouse, downlight) == Decimal(18)
    assert qty(register.warehouse, downlight, "returned") == Decimal(2)
    invoice = Invoice.objects.get(pk=sale["invoice"])
    assert invoice.amount_credited == Decimal("9.000") and invoice.amount_paid == Decimal(0)
    refund = SalePayment.objects.get(sale_id=sale["id"], amount__lt=0)
    assert journal_lines(refund.journal_entry_id) == {
        ("1130", "9.000", "0.000"),
        ("1120", "0.000", "9.000"),
    }
    totals = admin_api.get(f"{SHIFTS}{shift['id']}/").json()["totals"]
    assert totals["net_total"] == "0.000" and totals["voided_count"] == "1"
    assert totals["by_method"]["knet"] == "0.000"
    again = admin_api.post(f"{SALES}{sale['id']}/void/", {"reason": "x"}, format="json")
    assert again.status_code == 400


# --- Close -------------------------------------------------------------------------------------


def test_close_shift_books_cash_short(admin_api, kuwait, register, shift, downlight):
    admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [{"product": downlight.id}], [{"method": "cash", "amount": "4.5"}]),
        format="json",
    )
    unexplained = admin_api.post(
        f"{SHIFTS}{shift['id']}/close/", {"closing_cash": "54"}, format="json"
    )
    assert unexplained.status_code == 400 and "notes" in unexplained.json()["fields"]
    closed = admin_api.post(
        f"{SHIFTS}{shift['id']}/close/",
        {"closing_cash": "54", "notes": "1 KD short"},
        format="json",
    )
    assert closed.status_code == 200, closed.json()
    body = closed.json()
    assert body["status"] == "closed" and body["expected_cash"] == "54.500"
    assert body["cash_difference"] == "-0.500" and body["sales_total"] == "4.500"
    assert journal_lines(body["difference_entry"]) == {
        ("6900", "0.500", "0.000"),
        ("1110", "0.000", "0.500"),
    }
    # A sale on the closed shift can't be voided any more.
    sale_id = Sale.objects.get().pk
    assert (
        admin_api.post(f"{SALES}{sale_id}/void/", {"reason": "late"}, format="json").status_code
        == 400
    )
    assert admin_api.get(f"{REG}{register.id}/").json()["open_shift"] is None
    # A till still showing the closed shift keeps selling: the sale opens a new one.
    later = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [{"product": downlight.id}], [{"method": "cash", "amount": "9"}]),
        format="json",
    )
    assert later.status_code == 201, later.json()
    assert later.json()["shift"] != shift["id"] and later.json()["shift_status"] == "open"


def test_close_with_exact_cash_books_nothing(admin_api, register, shift):
    body = admin_api.post(
        f"{SHIFTS}{shift['id']}/close/", {"closing_cash": "50"}, format="json"
    ).json()
    assert body["cash_difference"] == "0.000" and body["difference_entry"] is None
    assert Shift.objects.get(pk=shift["id"]).status == "closed"


def test_till_sells_without_anyone_opening_a_shift(
    api, make_role, make_user, kuwait, showroom1, register, downlight
):
    salesman = make_role("salesman", "pos.register.view", "pos.sale.create")
    api.force_authenticate(make_user((salesman, kuwait, showroom1)))
    assert not register.shifts.exists()

    def sell():
        return api.post(
            f"{SALES}checkout/",
            {
                "register": register.id,
                "lines": [{"product": downlight.id}],
                "payments": [{"method": "cash", "amount": "4.5"}],
            },
            format="json",
        )

    first, second = sell(), sell()
    assert first.status_code == 201, first.json()
    assert second.status_code == 201, second.json()
    # Both sales went on one session, opened by the first sale with no float.
    assert first.json()["shift"] == second.json()["shift"]
    opened = Shift.objects.get()
    assert opened.status == "open" and opened.opening_cash == Decimal(0)
    assert opened.register_id == register.id


def test_till_needs_the_till_or_a_shift(admin_api, downlight):
    response = admin_api.post(
        f"{SALES}checkout/",
        {"lines": [{"product": downlight.id}], "payments": [{"method": "cash", "amount": "9"}]},
        format="json",
    )
    assert response.status_code == 400 and "register" in response.json()["fields"]


# --- Access ------------------------------------------------------------------------------------


def test_branch_cashier_sees_own_branch_only(
    api, make_role, make_user, kuwait, showroom1, showroom2, register, warehouses, walk_in
):
    other = Register.objects.create(
        company=kuwait,
        branch=showroom2,
        code="SR2-T1",
        name="Showroom 2 till",
        warehouse=warehouses["kw_sr2"],
        cash_journal=register.cash_journal,
        card_journal=register.card_journal,
        walk_in_customer=walk_in,
    )
    cashier = make_role("cashier", "pos.register.view", "pos.shift.view", "pos.shift.open")
    api.force_authenticate(make_user((cashier, kuwait, showroom1)))
    assert [r["code"] for r in api.get(REG).json()["results"]] == ["SR1-T1"]
    denied = api.post(f"{SHIFTS}open/", {"register": other.id, "opening_cash": "0"}, format="json")
    assert denied.status_code == 403
    assert api.post(f"{SALES}checkout/", {}, format="json").status_code == 403
    # Selling on another branch's till is refused even without a shift there.
    seller = make_role("seller", "pos.register.view", "pos.sale.create")
    api.force_authenticate(make_user((seller, kuwait, showroom1)))
    sold = api.post(
        f"{SALES}checkout/",
        {"register": other.id, "lines": [], "payments": []},
        format="json",
    )
    assert sold.status_code == 403 and not other.shifts.exists()


# --- Coupons and gift cards ---------------------------------------------------------------------


def test_coupon_gives_its_discount_once(admin_api, kuwait, shift, downlight):
    made = admin_api.post(
        "/api/v1/pos/coupons/",
        {"company": kuwait.id, "code": "eid25", "discount_percent": "25", "max_uses": 1},
        format="json",
    )
    assert made.status_code == 201, made.json()
    assert made.json()["code"] == "EID25"
    checked = admin_api.get("/api/v1/pos/coupons/check/", {"company": kuwait.id, "code": "eid25"})
    assert checked.json() == {"code": "EID25", "discount_percent": "25.00"}

    sale = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "cash", "amount": "6.750"}],
            coupon="EID25",
        ),
        format="json",
    )
    assert sale.status_code == 201, sale.json()
    assert sale.json()["total"] == "6.750"  # 2 × 4.500 less 25%
    again = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "1"}],
            [{"method": "cash", "amount": "5"}],
            coupon="EID25",
        ),
        format="json",
    )
    assert again.status_code == 400 and "coupon" in again.json()["fields"]
    unknown = admin_api.get("/api/v1/pos/coupons/check/", {"company": kuwait.id, "code": "nope"})
    assert unknown.status_code == 400


def test_gift_card_is_sold_spent_and_refunded(admin_api, kuwait, shift, downlight):
    from apps.pos.models import GiftCard

    cash = Journal.objects.get(company=kuwait, code="CS")
    sold = admin_api.post(
        "/api/v1/pos/gift-cards/",
        {"company": kuwait.id, "code": "gc-001", "amount": "10", "paid_into": cash.id},
        format="json",
    )
    assert sold.status_code == 201, sold.json()
    card = GiftCard.objects.get(code="GC-001")
    assert card.balance == Decimal("10.000")
    assert journal_lines(card.journal_entry_id) == {
        ("1110", "10.000", "0.000"),  # cash in
        ("2120", "0.000", "10.000"),  # held as a customer advance
    }

    sale = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "gift_card", "amount": "9", "reference": "gc-001"}],
        ),
        format="json",
    )
    assert sale.status_code == 201, sale.json()
    card.refresh_from_db()
    assert card.balance == Decimal("1.000")
    too_much = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "1"}],
            [{"method": "gift_card", "amount": "4.5", "reference": "GC-001"}],
        ),
        format="json",
    )
    assert too_much.status_code == 400

    # The gift card journal is not cash: it stays out of the cash and bank list.
    accounts = admin_api.get("/api/v1/accounting/money-accounts/", {"company": kuwait.id}).json()
    assert "GC" not in {row["code"] for row in accounts}

    voided = admin_api.post(
        f"{SALES}{sale.json()['id']}/void/", {"reason": "Changed mind"}, format="json"
    )
    assert voided.status_code == 200, voided.json()
    card.refresh_from_db()
    assert card.balance == Decimal("10.000")  # back on the card


# --- Several stores, discount as an amount -------------------------------------------------------


def test_big_order_takes_stock_from_several_stores(
    admin_api, kuwait, register, shift, downlight, warehouses
):
    move(
        kuwait,
        warehouses["kw_main"],
        downlight,
        StockStatus.AVAILABLE,
        Decimal(10),
        on_date=date(2026, 3, 1),
        move_type=StockMove.MoveType.ADJUSTMENT,
        affects_cost=True,
        unit_cost=Decimal("2"),
    )
    stores = admin_api.get(f"{REG}{register.id}/stock/", {"product": downlight.id}).json()
    assert stores[0]["is_register_store"] and stores[0]["free"] == "20"
    assert {row["code"]: row["free"] for row in stores} == {"SR1": "20", "MAIN": "10", "SR2": "0"}

    line = {
        "product": downlight.id,
        "quantity": "25",
        "sources": [
            {"warehouse": warehouses["kw_sr1"].id, "quantity": "18"},
            {"warehouse": warehouses["kw_main"].id, "quantity": "7"},
        ],
    }
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [line], [{"method": "cash", "amount": "112.500"}]),
        format="json",
    )
    assert response.status_code == 201, response.json()
    sale = response.json()
    assert qty(warehouses["kw_sr1"], downlight) == Decimal(2)
    assert qty(warehouses["kw_main"], downlight) == Decimal(3)
    assert [(s["warehouse_name"], s["quantity"]) for s in sale["stock_sources"]] == [
        ("SR1", "18"),
        ("Main", "7"),
    ]
    assert Invoice.objects.get(pk=sale["invoice"]).deliveries.count() == 2
    # The invoice shows which store each part of the line came from.
    invoice = admin_api.get(f"/api/v1/sales/invoices/{sale['invoice']}/").json()
    taken = invoice["lines"][0]["taken_from"]
    assert [(row["warehouse_name"], row["quantity"], row["status"]) for row in taken] == [
        ("SR1", "18.0000", "posted"),
        ("Main", "7.0000", "posted"),
    ]
    assert all(row["delivery_number"] for row in taken)

    # The store quantities must add up to the line.
    line["sources"][1]["quantity"] = "5"
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [line], [{"method": "cash", "amount": "112.500"}]),
        format="json",
    )
    assert response.status_code == 400
    assert "add up to 23" in response.json()["fields"]["lines"]


def test_discount_given_as_an_amount_is_exact(admin_api, register, shift, downlight):
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "3", "discount_amount": "1.100"}],
            [{"method": "cash", "amount": "12.400"}],
        ),
        format="json",
    )
    assert response.status_code == 201, response.json()
    sale = response.json()
    assert sale["total"] == "12.400"  # 3 × 4.500 − 1.100
    assert sale["lines"][0]["discount_percent"] == "8.148148"

    too_much = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "1", "discount_amount": "5"}],
            [{"method": "cash", "amount": "1"}],
        ),
        format="json",
    )
    assert too_much.status_code == 400


# --- The old system's till: shipping, sample invoice, notes, Link, balance due ------------------


def test_shipping_is_added_to_the_bill_and_booked_to_sales(admin_api, shift, downlight):
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "cash", "amount": "11.000"}],
            shipping="2.000",
            sale_note="Leave at the gate",
            staff_note="Packed by Ravi",
            payment_note="Paid in coins",
        ),
        format="json",
    )
    assert response.status_code == 201, response.json()
    sale = response.json()
    assert sale["total"] == "11.000"  # 2 × 4.500 + 2.000 shipping
    assert sale["shipping"] == "2.000"
    assert (sale["sale_note"], sale["staff_note"]) == ("Leave at the gate", "Packed by Ravi")
    invoice = Invoice.objects.get(pk=sale["invoice"])
    assert [ln.product.sku for ln in invoice.lines.order_by("sequence")] == [
        "MS-DL-10W",
        "SHIPPING",
    ]
    assert "Paid in coins" in SalePayment.objects.get(sale_id=sale["id"]).receipt.notes


def test_sample_invoice_keeps_prices_and_totals_zero(admin_api, shift, downlight, stocked):
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [{"product": downlight.id, "quantity": "3"}], [], sample=True),
        format="json",
    )
    assert response.status_code == 201, response.json()
    sale = response.json()
    assert (sale["total"], sale["is_sample"]) == ("0.000", True)
    line = Invoice.objects.get(pk=sale["invoice"]).lines.get()
    assert (line.unit_price, line.discount_percent) == (Decimal("4.500"), Decimal(100))
    assert qty(stocked, downlight) == Decimal(17)  # the goods still leave the store


def test_only_a_manager_gives_a_sample_invoice(api, make_user, make_role, shift, downlight, kuwait):
    cashier = make_user((make_role("cashier-x", "pos.sale.create", "pos.sale.view"), kuwait, None))
    api.force_authenticate(cashier)
    response = api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [{"product": downlight.id, "quantity": "1"}], [], sample=True),
        format="json",
    )
    assert response.status_code == 400
    assert "sample" in response.json()["fields"]


def test_any_customer_may_leave_a_balance_due(admin_api, shift, downlight, kuwait):
    short = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "cash", "amount": "5"}],
        ),
        format="json",
    )
    assert short.status_code == 201, short.json()
    assert Invoice.objects.get(pk=short.json()["invoice"]).amount_due == Decimal("4.000")

    buyer = Customer.objects.create(
        company=kuwait, code="KW-CUS-9", name="Contractor", mobile="+965 1"
    )
    on_account = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "link", "amount": "5", "reference": "PL-1"}],
            customer=buyer.id,
        ),
        format="json",
    )
    assert on_account.status_code == 201, on_account.json()
    invoice = Invoice.objects.get(pk=on_account.json()["invoice"])
    assert (invoice.amount_paid, invoice.amount_due) == (Decimal("5.000"), Decimal("4.000"))
    assert on_account.json()["payments"][0]["method"] == "link"


def test_stores_and_today_for_the_toolbar(admin_api, shift, register, downlight):
    stores = admin_api.get(f"{REG}{register.id}/stores/", {"products": str(downlight.id)}).json()
    assert stores[str(downlight.id)][0]["is_register_store"] is True
    assert stores[str(downlight.id)][0]["free"] == "20"

    admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "cash", "amount": "9"}],
        ),
        format="json",
    )
    today = admin_api.get(f"{REG}{register.id}/today/").json()
    # 9.000 sold, goods cost 2 × 2.000 → 5.000 profit
    assert (today["sales_count"], today["sales_total"], today["profit"]) == (1, "9.000", "5.000")
    assert today["month_target"] is None
    register.branch.monthly_target = 90
    register.branch.save()
    today = admin_api.get(f"{REG}{register.id}/today/").json()
    assert today["month_target"] == "90.000" and Decimal(today["month_total"]) > 0


def test_goods_no_store_has_go_below_zero_in_the_chosen_store(
    admin_api, kuwait, register, shift, downlight, warehouses
):
    # 20 in the till's store and none anywhere else: 23 can still be sold, the store shows -3.
    line = {"product": downlight.id, "quantity": "23"}
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [line], [{"method": "cash", "amount": "103.500"}]),
        format="json",
    )
    assert response.status_code == 201, response.json()
    assert qty(warehouses["kw_sr1"], downlight) == Decimal(-3)


def test_the_chosen_store_goes_below_zero_even_when_another_store_has_the_goods(
    admin_api, kuwait, register, shift, downlight, warehouses
):
    move(
        kuwait,
        warehouses["kw_main"],
        downlight,
        StockStatus.AVAILABLE,
        Decimal(10),
        on_date=date(2026, 3, 1),
        move_type=StockMove.MoveType.ADJUSTMENT,
        affects_cost=True,
        unit_cost=Decimal("2"),
    )
    line = {"product": downlight.id, "quantity": "23"}
    response = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [line], [{"method": "cash", "amount": "103.500"}]),
        format="json",
    )
    assert response.status_code == 201
    assert qty(warehouses["kw_sr1"], downlight) == Decimal(-3)
    assert qty(warehouses["kw_main"], downlight) == Decimal(10)


def test_till_takes_the_price_the_salesperson_types(
    api, make_role, make_user, kuwait, showroom1, register, downlight
):
    """Prices are agreed at the counter, and a product listed at zero needs one typed."""
    from apps.catalog.models import PriceListItem

    salesman = make_role("salesman", "pos.register.view", "pos.sale.create")
    api.force_authenticate(make_user((salesman, kuwait, showroom1)))

    def sell(**line):
        return api.post(
            f"{SALES}checkout/",
            {
                "register": register.id,
                "lines": [{"product": downlight.id, "quantity": "2", **line}],
                "payments": [{"method": "cash", "amount": "50"}],
            },
            format="json",
        )

    typed = sell(unit_price="7.250")
    assert typed.status_code == 201, typed.json()
    assert typed.json()["lines"][0]["unit_price"] == "7.250"
    assert Decimal(typed.json()["total"]) == Decimal("14.500")

    PriceListItem.objects.filter(product=downlight).update(unit_price=0)
    unpriced = sell()
    assert unpriced.status_code == 400 and "type the price" in str(unpriced.json())
    assert sell(unit_price="3").status_code == 201


def test_a_till_sale_is_changed_afterwards(admin_api, kuwait, register, shift, downlight):
    """Editing a paid till sale: stock follows, more goods leave a balance to pay, fewer goods
    give money back the way it was paid."""
    from apps.sales.models import Invoice

    sale = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{"product": downlight.id, "quantity": "2"}],
            [{"method": "cash", "amount": "9"}],
        ),
        format="json",
    )
    assert sale.status_code == 201, sale.json()
    sale = sale.json()
    assert qty(register.warehouse, downlight) == Decimal(18)
    url = f"/api/v1/sales/invoices/{sale['invoice']}/amend/"
    row = {"product": downlight.id, "unit_price": "4.500", "discount_percent": "0", "tax_rate": "0"}

    more = admin_api.patch(url, {"lines": [{**row, "quantity": "5"}]}, format="json")
    assert more.status_code == 200, more.json()
    assert more.json()["number"] == sale["number"]
    assert more.json()["total"] == "22.500" and more.json()["amount_due"] == "13.500"
    assert qty(register.warehouse, downlight) == Decimal(15)
    assert Sale.objects.get(pk=sale["id"]).total == Decimal("22.500")

    fewer = admin_api.patch(url, {"lines": [{**row, "quantity": "1"}]}, format="json")
    assert fewer.status_code == 200, fewer.json()
    assert fewer.json()["total"] == "4.500" and fewer.json()["status"] == "paid"
    assert qty(register.warehouse, downlight) == Decimal(19)
    invoice = Invoice.objects.get(pk=sale["invoice"])
    assert invoice.amount_paid == Decimal("4.500")
    paid = [p.amount for p in Sale.objects.get(pk=sale["id"]).payments.order_by("id")]
    assert paid == [Decimal("9.000"), Decimal("-4.500")]


def test_a_walk_in_sale_can_be_left_unpaid_and_paid_later(
    admin_api, kuwait, register, shift, downlight
):
    sale = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [{"product": downlight.id, "quantity": "2"}], []),
        format="json",
    )
    assert sale.status_code == 201, sale.json()
    from apps.sales.models import Invoice

    invoice = Invoice.objects.get(pk=sale.json()["invoice"])
    assert invoice.status == "posted" and invoice.amount_due == Decimal("9.000")
    assert qty(register.warehouse, downlight) == Decimal(18)


def test_adding_stock_can_start_a_minus_quantity_from_zero(
    admin_api, kuwait, register, shift, downlight, warehouses
):
    """A store at minus 2 that adds 10 shows 8, or 10 when the minus is not to be taken off."""
    from apps.inventory.stock_entry import add_stock
    from apps.users.models import User

    user = User.objects.filter(is_superuser=True).first()
    store = warehouses["kw_main"]
    line = {
        "product": downlight.id,
        "quantity": "2",
        "sources": [{"warehouse": store.id, "quantity": "2"}],
    }
    sold = admin_api.post(
        f"{SALES}checkout/",
        cart(shift["id"], [line], [{"method": "cash", "amount": "9"}]),
        format="json",
    )
    assert sold.status_code == 201, sold.json()
    assert qty(store, downlight) == Decimal(-2)
    entry = [
        {"warehouse": store.id, "product": downlight.id, "quantity": Decimal(10), "unit_cost": None}
    ]
    add_stock(user, date(2026, 3, 12), "correction", "", entry)
    assert qty(store, downlight) == Decimal(8)

    sold = admin_api.post(
        f"{SALES}checkout/",
        cart(
            shift["id"],
            [{**line, "quantity": "10", "sources": [{"warehouse": store.id, "quantity": "10"}]}],
            [{"method": "cash", "amount": "45"}],
        ),
        format="json",
    )
    assert sold.status_code == 201 and qty(store, downlight) == Decimal(-2)
    add_stock(user, date(2026, 3, 12), "correction", "", entry, ignore_minus=True)
    assert qty(store, downlight) == Decimal(10)


def test_till_bill_on_an_earlier_date(admin_api, kuwait, register, downlight):
    """The till's date field: the bill, its delivery and its payment carry the chosen day."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.sales.models import Invoice

    day = timezone.localdate() - timedelta(days=2)

    def sell(on):
        return admin_api.post(
            f"{SALES}checkout/",
            {
                "register": register.id,
                "date": on.isoformat(),
                "lines": [{"product": downlight.id}],
                "payments": [{"method": "cash", "amount": "4.5"}],
            },
            format="json",
        )

    sold = sell(day)
    assert sold.status_code == 201, sold.json()
    assert sold.json()["date"] == day.isoformat()
    invoice = Invoice.objects.get(pk=sold.json()["invoice"])
    assert invoice.date == day
    assert all(note.date == day for note in invoice.deliveries.all())
    assert sell(timezone.localdate() + timedelta(days=1)).status_code == 400


def test_till_adds_a_product_not_in_the_catalogue(admin_api, register, downlight):
    """Sold at the till before it was ever set up: it joins the catalogue with its price, and
    the pieces in hand are booked into the till's store at the cost given."""
    offered = admin_api.get(f"{REG}{register.id}/manual-product/", {"list": "categories"}).json()
    assert [c["name"] for c in offered["results"]] == ["Downlights"]
    units = admin_api.get(f"{REG}{register.id}/manual-product/", {"list": "units"}).json()
    assert downlight.uom_id in [u["id"] for u in units["results"]]
    made = admin_api.post(
        f"{REG}{register.id}/manual-product/",
        {
            "name": "Garden spike 7W",
            "category": downlight.category_id,
            "uom": downlight.uom_id,
            "quantity": "3",
            "unit_cost": "1.250",
            "price": "4.000",
        },
        format="json",
    )
    assert made.status_code == 201, made.json()
    product = made.json()["product"]
    assert product["sku"] == "GARDEN-SPIKE-7W"
    assert product["price"] == "4.000" and product["stock"] == "3"
    move = StockMove.objects.get(product_id=product["id"])
    assert move.warehouse_id == register.warehouse_id and move.value == Decimal("3.750")
    listed = admin_api.get(f"{REG}{register.id}/catalog/", {"search": "garden"}).json()
    assert [p["sku"] for p in listed["products"]] == ["GARDEN-SPIKE-7W"]
