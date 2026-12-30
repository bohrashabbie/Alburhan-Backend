"""Point-of-sale rules. A sale is rung up in one transaction: invoice → delivery → receipt(s).
If any step fails (no price, not enough stock, closed period…) nothing is saved."""

from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.access.services import companies_with
from apps.accounting.services import LineSpec, PostingError, create_and_post
from apps.catalog.models import (
    Brand,
    PriceList,
    PriceListItem,
    Product,
    ProductCategory,
    UnitOfMeasure,
)
from apps.catalog.services import active_price_list_q, get_unit_price
from apps.core.fields import round_money
from apps.core.images import image_url
from apps.inventory.models import Reservation, StockBalance, StockMove, StockStatus
from apps.organization.models import Warehouse
from apps.organization.services import currency_decimals, next_document_number
from apps.sales.models import (
    CreditNote,
    CreditNoteLine,
    DeliveryLine,
    DeliveryNote,
    Invoice,
    InvoiceLine,
    Receipt,
    ReceiptAllocation,
)
from apps.sales.services import (
    SalesError,
    _accounts,
    _refresh_invoice_status,
    _settings,
    post_credit_note,
    post_delivery,
    post_invoice,
    post_receipt,
    recompute,
)

from .models import Coupon, GiftCard, Register, Sale, SalePayment, Shift

ZERO = Decimal("0")


class PosError(Exception):
    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.message = message
        self.field = field


def _wrap(exc: SalesError | PostingError) -> PosError:
    return PosError(exc.message, getattr(exc, "field", None))


def _money(value: Decimal, decimals: int) -> str:
    return f"{round_money(value, decimals):.{decimals}f}"


def _qty(value: Decimal) -> str:
    return f"{value.normalize():f}"


# --- Price list and catalogue --------------------------------------------------------------------


def price_list_for(register: Register, on_date: date) -> PriceList | None:
    """The register's own list if valid today, otherwise the company default."""
    valid = PriceList.objects.filter(company=register.company_id).filter(
        active_price_list_q(on_date)
    )
    if register.price_list_id:
        own = valid.filter(pk=register.price_list_id).first()
        if own:
            return own
    return valid.filter(is_default=True).first()


def register_catalog(
    register: Register,
    search: str = "",
    category_id: int | None = None,
    limit: int = 60,
    brand_id: int | None = None,
    featured: bool = False,
) -> dict:
    """Products the register can sell (every active product), with the price and free stock in
    the register's warehouse. Barcode matches exactly; SKU / name match partly."""
    today = timezone.localdate()
    price_list = price_list_for(register, today)
    decimals = currency_decimals(register.company.currency_id)
    if price_list is None:
        return {
            "price_list": None,
            "currency": register.company.currency_id,
            "tax_rate": str(_settings(register.company).default_tax_rate),
            "categories": [],
            "brands": [],
            "products": [],
        }

    # Every active product can be sold, as the product list shows them: one that has no price
    # on the list yet shows at zero and the salesperson types the price.
    wanted = Product.objects.filter(is_active=True).exclude(
        sku__in=(SHIPPING_SKU, "OPENING-BALANCE")
    )
    category_ids = set(wanted.values_list("category_id", flat=True).distinct())
    categories = [
        {"id": c.pk, "name": c.name, "name_ar": c.name_ar, "image": image_url(c, "image")}
        for c in ProductCategory.objects.filter(pk__in=category_ids).order_by("name")
    ]
    brand_ids = set(wanted.values_list("brand_id", flat=True).distinct()) - {None}
    brands = [
        {"id": b.pk, "name": b.name, "name_ar": b.name_ar}
        for b in Brand.objects.filter(pk__in=brand_ids).order_by("name")
    ]

    search = search.strip()
    if search:
        wanted = wanted.filter(
            Q(barcode=search)
            | Q(sku__icontains=search)
            | Q(model_code__icontains=search)
            | Q(name__icontains=search)
            | Q(name_ar__icontains=search)
        )
    if category_id:
        wanted = wanted.filter(category_id=category_id)
    if brand_id:
        wanted = wanted.filter(brand_id=brand_id)
    if featured:
        wanted = wanted.filter(is_featured=True)
    found = list(wanted.select_related("uom", "category").order_by("name", "id")[:limit])

    # The base price is the row with the lowest minimum quantity.
    prices: dict[int, Decimal] = {}
    for product_id, unit_price in (
        PriceListItem.objects.filter(price_list=price_list, product__in=found)
        .order_by("product_id", "-min_quantity")
        .values_list("product_id", "unit_price")
    ):
        prices[product_id] = unit_price
    chosen = {product.pk: product for product in found}

    product_ids = list(chosen)
    on_hand = dict(
        StockBalance.objects.filter(
            warehouse=register.warehouse_id,
            product_id__in=product_ids,
            status=StockStatus.AVAILABLE,
        ).values_list("product_id", "quantity")
    )
    reserved = dict(
        Reservation.objects.filter(
            warehouse=register.warehouse_id,
            product_id__in=product_ids,
            status=Reservation.Status.ACTIVE,
        )
        .values("product_id")
        .annotate(total=Sum("quantity"))
        .values_list("product_id", "total")
    )

    products = []
    for product in chosen.values():
        is_stock = product.product_type == Product.ProductType.STOCK
        free = on_hand.get(product.pk, ZERO) - reserved.get(product.pk, ZERO)
        products.append(
            {
                "id": product.pk,
                "sku": product.sku,
                "barcode": product.barcode,
                "name": product.name,
                "name_ar": product.name_ar,
                "uom": product.uom.code,
                "allow_decimal": product.uom.allow_decimal,
                "product_type": product.product_type,
                "category": product.category_id,
                "brand": product.brand_id,
                "image": image_url(product, "image"),
                "price": _money(prices.get(product.pk, ZERO), decimals),
                "stock": _qty(max(free, ZERO)) if is_stock else None,
            }
        )
    return {
        "price_list": {"id": price_list.pk, "name": price_list.name},
        "currency": register.company.currency_id,
        # The till shows VAT as it rings up; cashiers can't read Sales settings themselves.
        "tax_rate": str(_settings(register.company).default_tax_rate),
        "categories": categories,
        "brands": brands,
        "products": products,
    }


# --- Shifts --------------------------------------------------------------------------------------


@transaction.atomic
def open_shift(register: Register, user, opening_cash: Decimal) -> Shift:
    register = Register.objects.select_for_update().select_related("company").get(pk=register.pk)
    if not register.is_active:
        raise PosError("This register is switched off.", "register")
    if register.shifts.filter(status=Shift.Status.OPEN).exists():
        raise PosError("This register already has an open shift.", "register")
    if opening_cash < 0:
        raise PosError("The opening float can't be negative.", "opening_cash")
    now = timezone.now()
    return Shift.objects.create(
        company=register.company,
        register=register,
        number=next_document_number(register.company, "SHF", timezone.localdate()),
        opened_by=user,
        opened_at=now,
        opening_cash=opening_cash,
        created_by=user,
        updated_by=user,
    )


@transaction.atomic
def till_shift(register: Register, user) -> Shift:
    """The open session a till sells on. Shop staff never open or close one: the first sale opens
    it (no float) and it stays open; the back office can still close it, and the next sale opens
    a new one."""
    locked = Register.objects.select_for_update().get(pk=register.pk)
    shift = locked.shifts.filter(status=Shift.Status.OPEN).first()
    return shift or open_shift(locked, user, ZERO)


def shift_totals(shift: Shift) -> dict:
    """Sales and money for a shift so far. Expected cash = float + cash kept − cash refunded."""
    decimals = currency_decimals(shift.company.currency_id)
    money = lambda value: round_money(value or ZERO, decimals)  # noqa: E731
    sales = Sale.objects.filter(shift=shift)
    gross = money(sales.aggregate(n=Sum("total", default=ZERO))["n"])
    refunds = money(
        sales.filter(status=Sale.Status.VOIDED).aggregate(n=Sum("total", default=ZERO))["n"]
    )
    by_method = {method: money(ZERO) for method in SalePayment.Method.values}
    for row in (
        SalePayment.objects.filter(sale__shift=shift).values("method").annotate(total=Sum("amount"))
    ):
        by_method[row["method"]] = money(row["total"])
    return {
        "sales_count": sales.filter(status=Sale.Status.COMPLETED).count(),
        "voided_count": sales.filter(status=Sale.Status.VOIDED).count(),
        "sales_total": gross,
        "refunds_total": refunds,
        "net_total": gross - refunds,
        "by_method": by_method,
        "expected_cash": money(shift.opening_cash + by_method[SalePayment.Method.CASH]),
    }


@transaction.atomic
def close_shift(shift: Shift, user, closing_cash: Decimal, notes: str = "") -> Shift:
    shift = (
        Shift.objects.select_for_update(of=("self",))
        .select_related(
            "company",
            "register",
            "register__branch",
            "register__cash_journal",
            "register__cash_journal__default_account",
            "register__cash_difference_account",
        )
        .get(pk=shift.pk)
    )
    if shift.status != Shift.Status.OPEN:
        raise PosError("This shift is already closed.")
    if closing_cash < 0:
        raise PosError("The counted cash can't be negative.", "closing_cash")
    totals = shift_totals(shift)
    # A cash difference is booked to the accounts, so it must be explained (a typo in the count
    # would otherwise show up as profit or loss).
    if closing_cash != totals["expected_cash"] and not notes.strip():
        raise PosError(
            "The count differs from the expected cash. Check it, or explain the difference in the notes.",
            "notes",
        )
    today = timezone.localdate()
    shift.closing_cash = closing_cash
    shift.expected_cash = totals["expected_cash"]
    shift.cash_difference = closing_cash - totals["expected_cash"]
    shift.sales_count = totals["sales_count"]
    shift.sales_total = totals["sales_total"]
    shift.refunds_total = totals["refunds_total"]
    register = shift.register
    difference_account = register.cash_difference_account
    drawer = register.cash_journal.default_account
    if shift.cash_difference != 0 and difference_account is not None and drawer is not None:
        amount = abs(shift.cash_difference)
        short = shift.cash_difference < 0
        description = f"Shift {shift.number} cash {'short' if short else 'over'}"
        try:
            shift.difference_entry = create_and_post(
                shift.company,
                register.cash_journal.code,
                today,
                [
                    LineSpec(
                        difference_account if short else drawer,
                        debit=amount,
                        branch=register.branch,
                        description=description,
                    ),
                    LineSpec(
                        drawer if short else difference_account,
                        credit=amount,
                        branch=register.branch,
                        description=description,
                    ),
                ],
                description=description,
                reference=shift.number,
                source_type=shift._meta.label_lower,
                source_id=shift.pk,
                user=user,
            )
        except PostingError as exc:
            raise _wrap(exc) from exc
    shift.status = Shift.Status.CLOSED
    shift.closed_by = user
    shift.closed_at = timezone.now()
    shift.notes = notes
    shift.updated_by = user
    shift.save()
    return shift


# --- Sales ---------------------------------------------------------------------------------------

PERCENT_STEP = Decimal("0.000001")


def _line_sources(company, register, product, quantity, line) -> list[tuple[Warehouse, Decimal]]:
    """Where a line's goods come from: [(warehouse, quantity)]. Empty `sources` = all from the
    till's own store. Quantities taken from several stores must add up to the line."""
    sources = [s for s in (line.get("sources") or []) if s["quantity"] > 0]
    if not sources:
        return [(register.warehouse, quantity)]
    taken = sum((s["quantity"] for s in sources), ZERO)
    if taken != quantity:
        raise PosError(
            f"{product.sku}: the store quantities add up to {_qty(taken)}, not {_qty(quantity)}.",
            "lines",
        )
    merged: dict[int, tuple[Warehouse, Decimal]] = {}
    for source in sources:
        warehouse = source["warehouse"]
        if warehouse.company_id != company.pk or not warehouse.is_active:
            raise PosError(f"{product.sku}: choose a store of this company.", "lines")
        before = merged.get(warehouse.pk, (warehouse, ZERO))[1]
        merged[warehouse.pk] = (warehouse, before + source["quantity"])
    return list(merged.values())


def stock_by_store(register: Register, product: Product, hidden=()) -> list[dict]:
    """Free stock of one product in every active store of the company, the till's own first,
    for taking a large order from several stores."""
    return stock_by_store_many(register, [product.pk], hidden)[product.pk]


def stock_by_store_many(
    register: Register, product_ids: list[int], hidden=()
) -> dict[int, list[dict]]:
    """Free stock of each product in every active store of the company, the till's own first:
    what the cashier chooses from when finalising a sale."""
    warehouses = list(
        Warehouse.objects.filter(company=register.company_id, is_active=True)
        .exclude(warehouse_type=Warehouse.WarehouseType.TRANSIT)
        .exclude(pk__in=hidden)
        .select_related("branch")
    )
    ids = [w.pk for w in warehouses]
    on_hand = {
        (warehouse, product): quantity
        for warehouse, product, quantity in StockBalance.objects.filter(
            warehouse_id__in=ids, product_id__in=product_ids, status=StockStatus.AVAILABLE
        ).values_list("warehouse_id", "product_id", "quantity")
    }
    reserved = {
        (row["warehouse_id"], row["product_id"]): row["total"]
        for row in Reservation.objects.filter(
            warehouse_id__in=ids, product_id__in=product_ids, status=Reservation.Status.ACTIVE
        )
        .values("warehouse_id", "product_id")
        .annotate(total=Sum("quantity"))
    }
    result: dict[int, list[dict]] = {}
    for product_id in product_ids:
        rows = [
            {
                "warehouse": w.pk,
                "code": w.code,
                "name": w.name,
                "name_ar": w.name_ar,
                "branch_name": w.branch.name if w.branch_id else None,
                "is_register_store": w.pk == register.warehouse_id,
                "free": _qty(
                    max(
                        on_hand.get((w.pk, product_id), ZERO)
                        - reserved.get((w.pk, product_id), ZERO),
                        ZERO,
                    )
                ),
            }
            for w in warehouses
        ]
        rows.sort(
            key=lambda row: (not row["is_register_store"], -Decimal(row["free"]), row["name"])
        )
        result[product_id] = rows
    return result


SHIPPING_SKU = "SHIPPING"


def shipping_product(user) -> Product:
    """The non-stock product a till's delivery charge is sold as (it books to sales)."""
    product = Product.objects.filter(sku=SHIPPING_SKU).first()
    if product is not None:
        return product
    category, _ = ProductCategory.objects.get_or_create(
        code="services",
        defaults={"name": "Services", "group": ProductCategory.Group.SERVICE},
    )
    uom = (
        UnitOfMeasure.objects.filter(code="PCS").first()
        or UnitOfMeasure.objects.order_by("pk").first()
    )
    return Product.objects.create(
        sku=SHIPPING_SKU,
        name="Shipping",
        name_ar="الشحن",
        category=category,
        uom=uom,
        product_type=Product.ProductType.NON_STOCK,
        notes="Delivery charge added at the till.",
        created_by=user,
        updated_by=user,
    )


def today_summary(register: Register) -> dict:
    """Today's completed sales on this register's store: count, total and profit (sales before
    VAT less the cost of the goods that left the stores)."""
    today = timezone.localdate()
    sales = Sale.objects.filter(
        company=register.company_id,
        shift__register=register,
        date=today,
        status=Sale.Status.COMPLETED,
    )
    totals = sales.aggregate(subtotal=Sum("subtotal"), total=Sum("total"))
    deliveries = DeliveryNote.objects.filter(invoice__pos_sale__in=sales).values_list(
        "pk", flat=True
    )
    cost = (
        StockMove.objects.filter(
            source_type=DeliveryNote._meta.label_lower, source_id__in=list(deliveries)
        ).aggregate(value=Sum("value"))["value"]
        or ZERO
    )
    decimals = currency_decimals(register.company.currency_id)
    subtotal = totals["subtotal"] or ZERO
    return {
        "date": today.isoformat(),
        "sales_count": sales.count(),
        "sales_total": _money(totals["total"] or ZERO, decimals),
        "profit": _money(subtotal + cost, decimals),  # issue moves are negative
        **_shop_target(register, today, decimals),
    }


def _shop_target(register: Register, today, decimals: int) -> dict:
    """The shop's target of the month and what it sold so far, once a target is set."""
    from apps.reports.services import month_of, shop_month

    branch = register.branch
    if branch is None or not branch.monthly_target:
        return {"month_target": None, "month_total": None, "month_returned": None}
    month = shop_month(branch, *month_of(today))
    return {
        "month_target": _money(branch.monthly_target, decimals),
        "month_total": _money(month["sold"], decimals),  # after returns
        "month_returned": _money(month["returned"], decimals),
    }


def _check_payments(
    payments: list[dict], total: Decimal, allow_due: bool = False
) -> tuple[Decimal, Decimal]:
    """Returns (cash kept, change). Card/KNET can't be more than the bill; cash can (change).
    A named customer may pay part (or none) and owe the rest on the invoice."""
    if not payments and total > 0 and not allow_due:
        raise PosError("Add a payment.", "payments")
    for payment in payments:
        if payment["amount"] <= 0:
            raise PosError("Payment amounts must be greater than zero.", "payments")
    paid = sum((p["amount"] for p in payments), ZERO)
    non_cash = sum((p["amount"] for p in payments if p["method"] != SalePayment.Method.CASH), ZERO)
    if non_cash > total:
        raise PosError(
            "KNET, card and gift card payments can't be more than the total.", "payments"
        )
    if paid < total and not allow_due:
        raise PosError(
            f"Payment is short by {total - paid}. Choose the customer to leave the rest due.",
            "payments",
        )
    change = max(paid - total, ZERO)
    cash = paid - non_cash
    return cash - change, change


@transaction.atomic
def make_sale(
    shift: Shift,
    user,
    lines: list[dict],
    payments: list[dict],
    customer=None,
    reference: str = "",
    coupon: str = "",
    shipping: Decimal = ZERO,
    sample: bool = False,
    sale_note: str = "",
    staff_note: str = "",
    payment_note: str = "",
    on_date: date | None = None,
) -> Sale:
    """Ring up a sale. `lines`: [{product, quantity, discount_percent, unit_price}], priced from
    the register's price list unless a price was typed. `payments`: [{method, amount, reference}], cash may exceed the bill."""
    shift = (
        Shift.objects.select_for_update()
        .select_related(
            "company",
            "register",
            "register__branch",
            "register__warehouse",
            "register__walk_in_customer",
            "register__cash_journal",
            "register__card_journal",
        )
        .get(pk=shift.pk)
    )
    if shift.status != Shift.Status.OPEN:
        raise PosError("Open a shift first.", "shift")
    register = shift.register
    company = shift.company
    if not register.is_active:
        raise PosError("This register is switched off.", "shift")
    if not lines:
        raise PosError("The cart is empty.", "lines")

    customer = customer or register.walk_in_customer
    if customer.company_id != company.pk:
        raise PosError("Choose a customer of this company.", "customer")
    if not customer.is_active:
        raise PosError("This customer is inactive.", "customer")

    # A bill may be dated on an earlier day: its invoice, delivery and payment carry that date.
    today = timezone.localdate()
    if on_date and on_date > today:
        raise PosError("The bill's date can't be in the future.", "date")
    today = on_date or today
    price_list = price_list_for(register, today)
    if price_list is None:
        raise PosError("This register has no valid price list.", "lines")
    if price_list.currency_id != company.currency_id:
        raise PosError(f"The price list must be in {company.currency_id}.", "lines")

    tax_rate = _settings(company).default_tax_rate
    if sample and not (
        user.is_superuser or company.pk in companies_with(user, "sales.discount.approve")
    ):
        raise PosError("Only a manager can give a sample invoice.", "sample")
    if shipping < 0:
        raise PosError("Shipping can't be negative.", "shipping")
    if sample:
        shipping = ZERO  # a sample invoice totals zero
    coupon_row = usable_coupon(company, coupon, today, lock=True) if coupon.strip() else None
    if coupon_row is not None:
        # Every line gets at least the coupon's discount.
        for line in lines:
            line["discount_percent"] = max(
                line.get("discount_percent") or ZERO, coupon_row.discount_percent
            )
    invoice = Invoice.objects.create(
        company=company,
        date=today,
        due_date=today,
        branch=register.branch,
        customer=customer,
        salesperson=user,
        currency_id=company.currency_id,
        exchange_rate=Decimal(1),
        warehouse=register.warehouse,
        reference=reference,
        notes=f"POS {register.code} · {shift.number}" + (" · Sample invoice" if sample else ""),
        created_by=user,
        updated_by=user,
    )
    decimals = currency_decimals(company.currency_id)
    invoice_lines = []
    line_sources: list[list[tuple[Warehouse, Decimal]]] = []
    for index, line in enumerate(lines):
        product: Product = line["product"]
        quantity = line["quantity"]
        discount = line.get("discount_percent") or ZERO
        if not product.is_active:
            raise PosError(f"{product.sku} is inactive.", "lines")
        if quantity <= 0:
            raise PosError(f"{product.sku}: quantity must be positive.", "lines")
        if not product.uom.allow_decimal and quantity != quantity.to_integral_value():
            raise PosError(f"{product.sku} is sold in whole {product.uom.code}.", "lines")
        # Shop staff agree the price with the customer, as they did in the previous system: a
        # price typed at the till wins over the price list's.
        price = line.get("unit_price")
        if price is None:
            price = get_unit_price(price_list, product, quantity, today)
        if price is None:
            raise PosError(f"{product.sku} has no price in {price_list.name}.", "lines")
        if price <= 0 and not sample:
            raise PosError(f"{product.sku}: type the price.", "lines")
        amount_off = ZERO if sample else line.get("discount_amount") or ZERO
        if sample:
            # Sample invoice: the unit price stays on the invoice, the whole line is given free.
            discount = Decimal(100)
        if amount_off:
            # A discount typed as money: turned into the percent that gives exactly that amount.
            gross = round_money(quantity * price, decimals)
            if amount_off < 0 or amount_off > gross:
                raise PosError(
                    f"{product.sku}: the discount must be between 0 and {gross}.", "lines"
                )
            discount = (amount_off * 100 / gross).quantize(PERCENT_STEP) if gross else ZERO
        if discount < 0 or discount > 100:
            raise PosError(f"{product.sku}: discount must be between 0 and 100%.", "lines")
        line_sources.append(_line_sources(company, register, product, quantity, line))
        invoice_lines.append(
            InvoiceLine(
                invoice=invoice,
                product=product,
                quantity=quantity,
                unit_price=price,
                discount_percent=discount,
                tax_rate=tax_rate,
                sequence=index,
            )
        )
    if shipping > 0:
        invoice_lines.append(
            InvoiceLine(
                invoice=invoice,
                product=shipping_product(user),
                description="Shipping",
                quantity=Decimal(1),
                unit_price=shipping,
                discount_percent=ZERO,
                tax_rate=tax_rate,
                sequence=len(invoice_lines),
            )
        )
        line_sources.append([])
    recompute(invoice, invoice_lines)
    InvoiceLine.objects.bulk_create(invoice_lines)
    invoice.save(update_fields=["subtotal", "tax_total", "total"])
    # Any sale may be left unpaid, or part paid, and settled later from the invoice list.
    cash_kept, change = _check_payments(payments, invoice.total, allow_due=True)

    try:
        invoice = post_invoice(invoice, user, allow_zero=sample)
        # One delivery note per store the goods come from; the till's own store first.
        by_warehouse: dict[int, tuple[Warehouse, list[tuple[InvoiceLine, Decimal]]]] = {}
        for ln, sources in zip(invoice.lines.select_related("product"), line_sources, strict=True):
            if ln.product.product_type != Product.ProductType.STOCK:
                continue
            for warehouse, quantity in sources:
                by_warehouse.setdefault(warehouse.pk, (warehouse, []))[1].append((ln, quantity))
        # The cashier chooses the store, whatever it holds: a store that has too little shows a
        # minus quantity until its stock is added or moved in.
        negative_ok = {
            ln.product_id
            for ln in invoice.lines.all()
            if ln.product.product_type == Product.ProductType.STOCK
        }
        delivery = None
        stock_sources = []
        ordered = sorted(
            by_warehouse.values(), key=lambda item: item[0].pk != register.warehouse_id
        )
        for warehouse, picked in ordered:
            note = DeliveryNote.objects.create(
                company=company,
                date=today,
                invoice=invoice,
                warehouse=warehouse,
                delivered_to=customer.name,
                notes="Taken at the counter"
                if warehouse.pk == register.warehouse_id
                else f"Taken at the counter, from {warehouse.name}",
                created_by=user,
                updated_by=user,
            )
            DeliveryLine.objects.bulk_create(
                [DeliveryLine(delivery=note, invoice_line=ln, quantity=qty) for ln, qty in picked]
            )
            note = post_delivery(note, user, negative_ok=negative_ok)
            delivery = delivery or note
            stock_sources += [
                {
                    "product": ln.product_id,
                    "sku": ln.product.sku,
                    "warehouse": warehouse.pk,
                    "warehouse_name": warehouse.name,
                    "quantity": _qty(qty),
                    "delivery": note.number,
                }
                for ln, qty in picked
            ]

        sale = Sale.objects.create(
            company=company,
            shift=shift,
            branch=register.branch,
            number=invoice.number,
            date=today,
            customer=customer,
            invoice=invoice,
            delivery=delivery,
            subtotal=invoice.subtotal,
            tax_total=invoice.tax_total,
            total=invoice.total,
            tendered=sum((p["amount"] for p in payments), ZERO),
            change_given=change,
            coupon_code=coupon_row.code if coupon_row else "",
            stock_sources=stock_sources,
            shipping=shipping,
            is_sample=sample,
            sale_note=sale_note.strip(),
            staff_note=staff_note.strip(),
            payment_note=payment_note.strip(),
            created_by=user,
            updated_by=user,
        )
        if coupon_row is not None:
            coupon_row.used_count += 1
            coupon_row.save(update_fields=["used_count"])

        # Cash is merged into one receipt and reduced by the change handed back.
        kept = []
        if cash_kept > 0:
            cash_refs = [p.get("reference", "") for p in payments if p["method"] == "cash"]
            kept.append((SalePayment.Method.CASH, cash_kept, ", ".join(filter(None, cash_refs))))
        kept += [
            (p["method"], p["amount"], p.get("reference", ""))
            for p in payments
            if p["method"] != SalePayment.Method.CASH
        ]
        for method, amount, payment_ref in kept:
            journal = (
                register.cash_journal
                if method == SalePayment.Method.CASH
                else register.card_journal
            )
            if method == SalePayment.Method.GIFT:
                card = usable_gift_card(company, payment_ref, today, lock=True)
                if amount > card.balance:
                    raise PosError(
                        f"Gift card {card.code} has only {card.balance} left.", "payments"
                    )
                card.balance -= amount
                card.save(update_fields=["balance", "updated_at"])
                journal, payment_ref = gift_card_journal(company), card.code
            receipt = Receipt.objects.create(
                company=company,
                date=today,
                branch=register.branch,
                customer=customer,
                method=method,
                journal=journal,
                reference=payment_ref,
                currency_id=company.currency_id,
                exchange_rate=Decimal(1),
                amount=amount,
                notes=" · ".join(
                    filter(None, [f"POS sale {invoice.number}", payment_note.strip()])
                ),
                created_by=user,
                updated_by=user,
            )
            ReceiptAllocation.objects.create(receipt=receipt, invoice=invoice, amount=amount)
            receipt = post_receipt(receipt, user)
            SalePayment.objects.create(
                sale=sale, method=method, amount=amount, reference=payment_ref, receipt=receipt
            )
    except SalesError as exc:
        raise _wrap(exc) from exc
    return sale


@transaction.atomic
def void_sale(sale: Sale, user, reason: str) -> Sale:
    """Undo a sale from the open shift: a full credit note (goods back to stock) and the money
    paid back the way it came in."""
    sale = (
        Sale.objects.select_for_update()
        .select_related(
            "company",
            "shift",
            "shift__register",
            "shift__register__warehouse",
            "branch",
            "customer",
        )
        .get(pk=sale.pk)
    )
    if sale.status != Sale.Status.COMPLETED:
        raise PosError("This sale is already voided.")
    if sale.shift.status != Shift.Status.OPEN:
        raise PosError(
            "The shift is closed. Use a credit note under Sales to return goods.", "shift"
        )
    if not reason.strip():
        raise PosError("Give a reason.", "reason")
    company = sale.company
    register = sale.shift.register
    today = timezone.localdate()
    invoice = Invoice.objects.select_for_update().get(pk=sale.invoice_id)

    note = CreditNote.objects.create(
        company=company,
        date=today,
        branch=sale.branch,
        customer=sale.customer,
        salesperson=user,
        currency_id=invoice.currency_id,
        exchange_rate=invoice.exchange_rate,
        invoice=invoice,
        warehouse=register.warehouse,
        reason=f"POS void: {reason.strip()}"[:255],
        created_by=user,
        updated_by=user,
    )
    note_lines = []
    for index, ln in enumerate(invoice.lines.select_related("product")):
        quantity = ln.quantity - ln.returned_quantity
        if quantity <= 0:
            continue
        is_stock = ln.product.product_type == Product.ProductType.STOCK
        note_lines.append(
            CreditNoteLine(
                credit_note=note,
                invoice_line=ln,
                product=ln.product,
                description=ln.description,
                quantity=quantity,
                unit_price=ln.unit_price,
                discount_percent=ln.discount_percent,
                tax_rate=ln.tax_rate,
                restock=is_stock and ln.delivered_quantity >= quantity,
                sequence=index,
            )
        )
    recompute(note, note_lines)
    CreditNoteLine.objects.bulk_create(note_lines)
    note.save(update_fields=["subtotal", "tax_total", "total"])
    try:
        note = post_credit_note(note, user)
        accounts = _accounts(company)
    except SalesError as exc:
        raise _wrap(exc) from exc

    refunded = ZERO
    payments = list(sale.payments.filter(amount__gt=0).select_related("receipt__journal"))
    for payment in payments:
        journal = payment.receipt.journal
        if journal.default_account is None:
            raise PosError(f"Journal {journal.code} has no cash or bank account.")
        description = f"Refund {sale.number} ({payment.get_method_display()})"
        try:
            entry = create_and_post(
                company,
                journal.code,
                today,
                [
                    LineSpec(
                        accounts.receivable,
                        debit=payment.amount,
                        customer=sale.customer,
                        branch=sale.branch,
                        description=description,
                    ),
                    LineSpec(
                        journal.default_account,
                        credit=payment.amount,
                        branch=sale.branch,
                        description=description,
                    ),
                ],
                description=description,
                reference=sale.number,
                source_type=sale._meta.label_lower,
                source_id=sale.pk,
                user=user,
            )
        except PostingError as exc:
            raise _wrap(exc) from exc
        SalePayment.objects.create(
            sale=sale,
            method=payment.method,
            amount=-payment.amount,
            reference=payment.reference,
            journal_entry=entry,
        )
        if payment.method == SalePayment.Method.GIFT:  # the money goes back onto the card
            GiftCard.objects.filter(company=company, code=payment.reference).update(
                balance=models_f("balance") + payment.amount
            )
        refunded += payment.amount

    invoice.refresh_from_db()
    invoice.amount_paid -= refunded
    _refresh_invoice_status(invoice)
    invoice.updated_by = user
    invoice.save()

    sale.credit_note = note
    sale.status = Sale.Status.VOIDED
    sale.voided_at = timezone.now()
    sale.voided_by = user
    sale.void_reason = reason.strip()[:255]
    sale.updated_by = user
    sale.save()
    return sale


def give_back(sale: Sale, amount: Decimal, user) -> Decimal:
    """Pay `amount` of a sale back to the customer the way it came in (latest payment first):
    used when a paid sale is changed to a lower total. Returns what was given back."""
    company = sale.company
    accounts = _accounts(company)
    today = timezone.localdate()
    back = ZERO
    payments = list(sale.payments.filter(amount__gt=0).select_related("receipt__journal"))
    for payment in reversed(payments):
        part = min(payment.amount, amount - back)
        if part <= 0:
            break
        journal = payment.receipt.journal
        if journal.default_account is None:
            raise SalesError(f"Journal {journal.code} has no cash or bank account.")
        description = f"Refund {sale.number} ({payment.get_method_display()}): invoice changed"
        try:
            entry = create_and_post(
                company,
                journal.code,
                today,
                [
                    LineSpec(
                        accounts.receivable,
                        debit=part,
                        customer=sale.customer,
                        branch=sale.branch,
                        description=description,
                    ),
                    LineSpec(
                        journal.default_account,
                        credit=part,
                        branch=sale.branch,
                        description=description,
                    ),
                ],
                description=description,
                reference=sale.number,
                source_type=sale._meta.label_lower,
                source_id=sale.pk,
                user=user,
            )
        except PostingError as exc:
            raise SalesError(exc.message) from exc
        SalePayment.objects.create(
            sale=sale,
            method=payment.method,
            amount=-part,
            reference=payment.reference,
            journal_entry=entry,
        )
        if payment.method == SalePayment.Method.GIFT:
            GiftCard.objects.filter(company=company, code=payment.reference).update(
                balance=models_f("balance") + part
            )
        back += part
    return back


# --- Coupons and gift cards -------------------------------------------------------------------


def models_f(name):
    from django.db.models import F

    return F(name)


def usable_coupon(company, code: str, on_date: date, lock: bool = False) -> Coupon:
    rows = Coupon.objects.select_for_update() if lock else Coupon.objects
    coupon = rows.filter(company=company, code__iexact=code.strip()).first()
    if coupon is None or not coupon.is_active:
        raise PosError("There is no coupon with that code.", "coupon")
    if coupon.valid_until and coupon.valid_until < on_date:
        raise PosError("That coupon has expired.", "coupon")
    if coupon.max_uses is not None and coupon.used_count >= coupon.max_uses:
        raise PosError("That coupon has been used up.", "coupon")
    return coupon


def usable_gift_card(company, code: str, on_date: date, lock: bool = False) -> GiftCard:
    rows = GiftCard.objects.select_for_update() if lock else GiftCard.objects
    card = rows.filter(company=company, code__iexact=(code or "").strip()).first()
    if card is None or not card.is_active:
        raise PosError("There is no gift card with that number.", "payments")
    if card.expires_on and card.expires_on < on_date:
        raise PosError(f"Gift card {card.code} has expired.", "payments")
    if card.balance <= ZERO:
        raise PosError(f"Gift card {card.code} is empty.", "payments")
    return card


def gift_card_journal(company):
    """The journal gift card payments go through. Its account is customer advances, so paying
    with a card uses up the advance booked when the card was sold."""
    from apps.accounting.models import Journal

    advances = _accounts(company).customer_advances
    if advances is None:
        raise PosError("Choose the customer advances account (Accounts → Default accounts).")
    journal, _ = Journal.objects.get_or_create(
        company=company,
        code="GC",
        defaults={"name": "Gift cards", "journal_type": "bank", "default_account": advances},
    )
    return journal


@transaction.atomic
def issue_gift_card(card: GiftCard, user=None) -> GiftCard:
    """Book the sale of a card: money in, customer advances up."""
    if card.amount <= ZERO:
        raise PosError("Enter an amount above zero.", "amount")
    paid_into = card.paid_into
    if paid_into.journal_type not in ("cash", "bank") or paid_into.default_account_id is None:
        raise PosError("Choose a cash or bank account.", "paid_into")
    advances = gift_card_journal(card.company).default_account
    if paid_into.default_account_id == advances.pk:
        raise PosError("Choose a cash or bank account.", "paid_into")
    description = f"Gift card {card.code} sold"
    try:
        card.journal_entry = create_and_post(
            card.company,
            paid_into.code,
            timezone.localdate(),
            [
                LineSpec(paid_into.default_account, debit=card.amount, description=description),
                LineSpec(
                    advances, credit=card.amount, customer=card.customer, description=description
                ),
            ],
            description=description,
            reference=card.code,
            source_type="pos.giftcard",
            source_id=card.pk,
            user=user,
        )
    except PostingError as exc:
        raise _wrap(exc) from exc
    card.balance = card.amount
    card.save()
    return card
