"""Posting rules for showroom sales. Every write runs inside a transaction and either fully
succeeds (stock, books, statuses) or leaves nothing behind."""

import contextlib
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.accounting.models import AccountingSettings
from apps.accounting.services import LineSpec, PostingError, create_and_post, default_rate
from apps.catalog.models import Product
from apps.core.fields import round_money
from apps.inventory.models import StockMove, StockStatus
from apps.inventory.services import StockError, available_quantity, move, reserved_quantity
from apps.organization.services import currency_decimals, next_document_number

from .models import (
    CreditNote,
    DeliveryLine,
    DeliveryNote,
    Invoice,
    InvoiceLine,
    Quotation,
    Receipt,
    SalesSettings,
)

ZERO = Decimal("0")


class SalesError(Exception):
    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.message = message
        self.field = field


def _settings(company) -> SalesSettings:
    settings, _ = SalesSettings.objects.get_or_create(company=company)
    return settings


def _accounts(company) -> AccountingSettings:
    accounts = (
        AccountingSettings.objects.filter(company=company)
        .select_related(
            "receivable",
            "sales",
            "sales_returns",
            "vat_output",
            "inventory",
            "cost_of_sales",
            "customer_advances",
        )
        .first()
    )
    if accounts is None or accounts.receivable is None or accounts.sales is None:
        raise SalesError("Set up accounting for this company first (Accounts → Chart of accounts).")
    return accounts


def _post(
    company, journal_code, on_date, lines, description, reference, source, currency, rate, user
):
    try:
        return create_and_post(
            company,
            journal_code,
            on_date,
            lines,
            description=description,
            reference=reference,
            currency_code=currency,
            exchange_rate=rate,
            source_type=source._meta.label_lower,
            source_id=source.pk,
            user=user,
        )
    except PostingError as exc:
        raise SalesError(exc.message, "date" if exc.field == "date" else None) from exc


def _qty(value: Decimal) -> str:
    return f"{value.normalize():f}"


def recompute(document, lines) -> None:
    """Recalculate every line and the header totals in the document currency."""
    decimals = currency_decimals(document.currency_id)
    for line in lines:
        line.compute(decimals)
    document.recompute_totals(lines)


# --- Quotations ---------------------------------------------------------------------------------


@transaction.atomic
def send_quotation(quotation: Quotation, user=None) -> Quotation:
    quotation = Quotation.objects.select_for_update().get(pk=quotation.pk)
    if quotation.status != Quotation.Status.DRAFT:
        raise SalesError("Only draft quotations can be sent.")
    if not quotation.lines.exists():
        raise SalesError("Add at least one line.", "lines")
    if not quotation.number:
        quotation.number = next_document_number(quotation.company, "QT", quotation.date)
    if quotation.valid_until is None:
        quotation.valid_until = quotation.date + timedelta(
            days=_settings(quotation.company).quotation_valid_days
        )
    quotation.status = Quotation.Status.SENT
    quotation.sent_at = timezone.now()
    quotation.updated_by = user
    quotation.save()
    return quotation


@transaction.atomic
def convert_quotation(quotation: Quotation, user=None) -> Invoice:
    """Make a draft invoice with the same lines. The quotation is marked Invoiced once posted."""
    quotation = (
        Quotation.objects.select_for_update()
        .select_related("company", "customer")
        .get(pk=quotation.pk)
    )
    if quotation.status not in (
        Quotation.Status.DRAFT,
        Quotation.Status.SENT,
        Quotation.Status.ACCEPTED,
    ):
        raise SalesError("This quotation has already been invoiced or closed.")
    if quotation.invoice_id:
        raise SalesError("An invoice already exists for this quotation.")
    if quotation.is_proforma:
        quotation.is_proforma = False  # it becomes a real sale from here on
    held_at = quotation.frozen_warehouse
    release_quotation_stock(quotation, user)
    lines = list(quotation.lines.select_related("warehouse"))
    if not lines:
        raise SalesError("Add at least one line before invoicing.", "lines")
    if not quotation.number:
        quotation.number = next_document_number(quotation.company, "QT", quotation.date)
    terms = (
        quotation.customer.payment_terms_days
        or _settings(quotation.company).default_payment_terms_days
    )
    today = timezone.localdate()
    invoice = Invoice.objects.create(
        company=quotation.company,
        date=today,
        due_date=today + timedelta(days=terms),
        branch=quotation.branch,
        customer=quotation.customer,
        salesperson=quotation.salesperson,
        currency=quotation.currency,
        exchange_rate=quotation.exchange_rate,
        reference=quotation.reference,
        project=quotation.project,
        notes=quotation.notes,
        subtotal=quotation.subtotal,
        tax_total=quotation.tax_total,
        total=quotation.total,
        created_by=user,
        updated_by=user,
    )
    InvoiceLine.objects.bulk_create(
        [
            InvoiceLine(
                invoice=invoice,
                product=line.product,
                description=line.description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                discount_percent=line.discount_percent,
                tax_rate=line.tax_rate,
                net_amount=line.net_amount,
                tax_amount=line.tax_amount,
                total_amount=line.total_amount,
                sequence=line.sequence,
                boq_line=line.boq_line,
                warehouse=line.warehouse,
                more_stores=line.more_stores,
            )
            for line in lines
        ]
    )
    quotation.invoice = invoice
    quotation.status = Quotation.Status.ACCEPTED
    quotation.updated_by = user
    quotation.save()
    if held_at is not None:
        # What was reserved for the customer stays reserved, now for the invoice. If the store no
        # longer has it, the invoice is still made, without a reservation.
        with contextlib.suppress(SalesError):
            invoice = freeze_invoice(invoice, held_at, user)
    return invoice


# --- Invoices -----------------------------------------------------------------------------------


def _refresh_invoice_status(invoice: Invoice) -> None:
    if invoice.status in (
        Invoice.Status.DRAFT,
        Invoice.Status.CANCELLED,
        Invoice.Status.HISTORY,
    ):
        return
    due = invoice.amount_due
    if due <= 0:
        invoice.status = Invoice.Status.PAID
    elif invoice.amount_paid > 0 or invoice.amount_credited > 0:
        invoice.status = Invoice.Status.PARTIALLY_PAID
    else:
        invoice.status = Invoice.Status.POSTED


@transaction.atomic
def post_invoice(invoice: Invoice, user=None, allow_zero: bool = False) -> Invoice:
    """Number and book an invoice. `allow_zero`: a sample invoice (everything given free) is
    posted with a zero total: no receivable and no income, the goods' cost still leaves stock."""
    invoice = (
        Invoice.objects.select_for_update()
        .select_related("company", "customer", "currency")
        .get(pk=invoice.pk)
    )
    if invoice.status != Invoice.Status.DRAFT:
        raise SalesError("Only draft invoices can be posted.")
    lines = list(invoice.lines.select_related("product", "product__income_account"))
    if not lines:
        raise SalesError("Add at least one line.", "lines")
    if not invoice.customer.is_active:
        raise SalesError("This customer is inactive.", "customer")
    if invoice.customer.credit_limit > 0:
        outstanding = Invoice.objects.filter(
            customer=invoice.customer,
            status__in=(Invoice.Status.POSTED, Invoice.Status.PARTIALLY_PAID),
        ).aggregate(
            total=Sum("total", default=ZERO),
            paid=Sum("amount_paid", default=ZERO),
            credited=Sum("amount_credited", default=ZERO),
        )
        owed = outstanding["total"] - outstanding["paid"] - outstanding["credited"]
        if owed + invoice.total > invoice.customer.credit_limit:
            raise SalesError(
                f"Credit limit exceeded: {invoice.customer.name} owes {owed} and the limit is "
                f"{invoice.customer.credit_limit}. Take a payment first or raise the limit.",
                "customer",
            )
    recompute(invoice, lines)
    for line in lines:
        line.save(update_fields=["net_amount", "tax_amount", "total_amount"])
    if invoice.total < 0 or (invoice.total == 0 and not allow_zero):
        raise SalesError("The invoice total must be greater than zero.", "lines")

    accounts = _accounts(invoice.company)
    if not invoice.number:  # an edited invoice keeps its number
        invoice.number = next_document_number(invoice.company, "INV", invoice.date)
    if invoice.due_date is None:
        terms = (
            invoice.customer.payment_terms_days
            or _settings(invoice.company).default_payment_terms_days
        )
        invoice.due_date = invoice.date + timedelta(days=terms)
    _invoice_holds(invoice).update(reference=invoice.number)
    if invoice.total == 0:
        # Nothing owed and nothing earned: no journal entry, and nothing left to pay.
        invoice.status = Invoice.Status.PAID
        invoice.posted_at = timezone.now()
        invoice.updated_by = user
        invoice.save()
        return invoice
    journal_lines = [
        LineSpec(
            accounts.receivable,
            debit=invoice.total,
            customer=invoice.customer,
            branch=invoice.branch,
            description=invoice.number,
        ),
    ]
    # Income per account: the product's own account (only in its company), else services to
    # installation income, project invoices to project sales, everything else to sales.
    income: dict[int, tuple] = {}
    for line in lines:
        account = line.product.income_account
        if account is None or account.company_id != invoice.company_id:
            if line.product.product_type == "service" and accounts.installation_income:
                account = accounts.installation_income
            elif invoice.project_id and accounts.project_sales:
                account = accounts.project_sales
            else:
                account = accounts.sales
        total = income.get(account.pk, (account, ZERO))[1] + line.net_amount
        income[account.pk] = (account, total)
    for account, amount in income.values():
        journal_lines.append(
            LineSpec(account, credit=amount, branch=invoice.branch, description=invoice.number)
        )
    if invoice.tax_total > 0:
        if accounts.vat_output is None:
            raise SalesError("Choose the VAT on sales account under Accounts → Default accounts.")
        journal_lines.append(
            LineSpec(accounts.vat_output, credit=invoice.tax_total, description=invoice.number)
        )
    invoice.journal_entry = _post(
        invoice.company,
        "SI",
        invoice.date,
        journal_lines,
        f"Invoice {invoice.number} · {invoice.customer.name}",
        invoice.number,
        invoice,
        invoice.currency_id,
        invoice.exchange_rate,
        user,
    )
    invoice.status = Invoice.Status.POSTED
    invoice.posted_at = timezone.now()
    invoice.updated_by = user
    invoice.save()
    Quotation.objects.filter(invoice=invoice).update(status=Quotation.Status.INVOICED)
    return invoice


@transaction.atomic
def cancel_invoice(invoice: Invoice, on_date: date, user=None) -> Invoice:
    """Cancel an unpaid, undelivered posted invoice by reversing its journal entry."""
    from apps.accounting.services import reverse_entry

    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status != Invoice.Status.POSTED:
        raise SalesError(
            "Only posted, unpaid invoices can be cancelled. Use a credit note otherwise."
        )
    if invoice.deliveries.filter(status=DeliveryNote.Status.POSTED).exists():
        raise SalesError("Goods have been delivered on this invoice; make a return instead.")
    if invoice.allocations.filter(receipt__status=Receipt.Status.POSTED).exists():
        raise SalesError("Payments are allocated to this invoice; make a return instead.")
    try:
        reverse_entry(invoice.journal_entry, on_date, user, f"Cancel invoice {invoice.number}")
    except PostingError as exc:
        raise SalesError(exc.message, "date" if exc.field == "date" else None) from exc
    invoice.status = Invoice.Status.CANCELLED
    invoice.cancelled_at = timezone.now()
    invoice.updated_by = user
    invoice.save()
    release_invoice_stock(invoice, user)
    Quotation.objects.filter(invoice=invoice).update(status=Quotation.Status.ACCEPTED, invoice=None)
    return invoice


# --- Deliveries ---------------------------------------------------------------------------------


@transaction.atomic
def post_delivery(delivery: DeliveryNote, user=None, negative_ok=frozenset()) -> DeliveryNote:
    """Post a delivery note: stock leaves the warehouse at average cost. Products in `negative_ok`
    may take the warehouse below zero (a till sale of goods no store has)."""
    delivery = (
        DeliveryNote.objects.select_for_update()
        .select_related("company", "invoice", "warehouse")
        .get(pk=delivery.pk)
    )
    if delivery.status != DeliveryNote.Status.DRAFT:
        raise SalesError("This delivery note has already been posted.")
    invoice = Invoice.objects.select_for_update().get(pk=delivery.invoice_id)
    if invoice.status in (Invoice.Status.DRAFT, Invoice.Status.CANCELLED):
        raise SalesError("Post the invoice before delivering.", "invoice")
    lines = list(
        delivery.lines.select_related(
            "invoice_line", "invoice_line__product", "invoice_line__product__uom"
        )
    )
    if not lines:
        raise SalesError("Add at least one line.", "lines")
    accounts = _accounts(delivery.company)
    if not delivery.number:  # re-issued after its invoice was edited: same number
        delivery.number = next_document_number(delivery.company, "DN", delivery.date)
    cost_total = ZERO
    for line in lines:
        invoice_line = InvoiceLine.objects.select_for_update().get(pk=line.invoice_line_id)
        remaining = invoice_line.quantity - invoice_line.delivered_quantity
        if line.quantity <= 0 or line.quantity > remaining:
            raise SalesError(
                f"{invoice_line.product.sku}: deliver between 0 and {_qty(remaining)}.", "lines"
            )
        product = invoice_line.product
        if product.product_type == Product.ProductType.STOCK:
            # Stock reserved for this invoice is its own to take; other reservations are not.
            own_hold = (
                _invoice_holds(invoice)
                .filter(warehouse=delivery.warehouse, product=product)
                .aggregate(total=Sum("quantity", default=ZERO))["total"]
            )
            free = (
                available_quantity(delivery.warehouse, product)
                - reserved_quantity(delivery.warehouse, product)
                + own_hold
            )
            if line.quantity > free and product.pk not in negative_ok:
                raise SalesError(
                    f"Only {_qty(max(free, ZERO))} {product.sku} free in {delivery.warehouse.name}."
                    + _held_elsewhere(invoice, delivery.warehouse, product, user),
                    "lines",
                )
            try:
                stock_move = move(
                    delivery.company,
                    delivery.warehouse,
                    product,
                    StockStatus.AVAILABLE,
                    -line.quantity,
                    on_date=delivery.date,
                    move_type=StockMove.MoveType.ISSUE,
                    affects_cost=True,
                    reference=delivery.number,
                    source=delivery,
                    user=user,
                    allow_negative=product.pk in negative_ok,
                )
            except StockError as exc:
                raise SalesError(exc.message, exc.field) from exc
            cost_total += -stock_move.value
        invoice_line.delivered_quantity += line.quantity
        invoice_line.save(update_fields=["delivered_quantity"])
    _settle_invoice_holds(invoice, user, delivery)

    if cost_total > 0:
        if accounts.cost_of_sales is None or accounts.inventory is None:
            raise SalesError(
                "Choose the inventory and cost of goods sold accounts under Accounts → Default accounts."
            )
        delivery.journal_entry = _post(
            delivery.company,
            "JV",
            delivery.date,
            [
                LineSpec(
                    accounts.cost_of_sales,
                    debit=cost_total,
                    branch=invoice.branch,
                    description=delivery.number,
                ),
                LineSpec(accounts.inventory, credit=cost_total, description=delivery.number),
            ],
            f"Delivery {delivery.number} · invoice {invoice.number}",
            delivery.number,
            delivery,
            None,
            None,
            user,
        )
    delivery.status = DeliveryNote.Status.POSTED
    delivery.posted_at = timezone.now()
    delivery.updated_by = user
    delivery.save()
    return delivery


def delivery_status(invoice: Invoice) -> str:
    lines = list(invoice.lines.all())
    stock_lines = [ln for ln in lines if ln.product.product_type == Product.ProductType.STOCK]
    if not stock_lines:
        return "not_required"
    delivered = sum(ln.delivered_quantity for ln in stock_lines)
    ordered = sum(ln.quantity for ln in stock_lines)
    if delivered <= 0:
        return "pending"
    return "delivered" if delivered >= ordered else "partial"


# --- Changing or deleting a posted invoice -------------------------------------------------------


def _return_moves(company, note, user, why: str) -> None:
    """Put back what is still out on a delivery note, into the store it left and at the cost it
    left at: its issues less anything already taken back (a note can be issued more than once)."""
    out: dict[tuple, list] = {}
    for row in StockMove.objects.filter(
        source_type=note._meta.label_lower, source_id=note.pk
    ).select_related("warehouse", "product", "product__uom"):
        entry = out.setdefault((row.warehouse_id, row.product_id, row.status), [row, ZERO, ZERO])
        entry[1] += row.quantity
        entry[2] += row.value
    for first, quantity, value in out.values():
        if quantity == 0:
            continue
        try:
            if quantity > 0:
                # A note of the previous system only ever had returns: they are taken out again.
                move(
                    company,
                    first.warehouse,
                    first.product,
                    first.status,
                    -quantity,
                    on_date=note.date,
                    move_type=StockMove.MoveType.ISSUE,
                    affects_cost=True,
                    reference=note.number,
                    source=note,
                    note=why,
                    user=user,
                    allow_negative=True,
                )
                continue
            move(
                company,
                first.warehouse,
                first.product,
                first.status,
                -quantity,
                on_date=note.date,
                move_type=StockMove.MoveType.RECEIPT,
                affects_cost=True,
                unit_cost=value / quantity,
                reference=note.number,
                source=note,
                note=why,
                user=user,
            )
        except StockError as exc:
            raise SalesError(exc.message, exc.field) from exc


@transaction.atomic
def remove_delivery(note: DeliveryNote, user=None) -> None:
    """Delete an invoice's delivery note. One that was delivered gives its goods back to the
    store first, its cost entry is reversed and the invoice shows them as not delivered."""
    from apps.accounting.services import reverse_entry

    note = DeliveryNote.objects.select_for_update().select_related("company").get(pk=note.pk)
    if note.status == DeliveryNote.Status.POSTED:
        why = f"Delivery note {note.number} deleted"
        for line in note.lines.select_related("invoice_line", "invoice_line__product"):
            invoice_line = InvoiceLine.objects.select_for_update().get(pk=line.invoice_line_id)
            left = invoice_line.delivered_quantity - line.quantity
            if left < invoice_line.returned_quantity:
                raise SalesError(
                    f"{invoice_line.product.sku} from this delivery was returned by the customer;"
                    " the note can't be deleted."
                )
            invoice_line.delivered_quantity = max(left, ZERO)
            invoice_line.save(update_fields=["delivered_quantity"])
        _return_moves(note.company, note, user, why)
        if note.journal_entry_id:
            try:
                reverse_entry(note.journal_entry, note.date, user, why)
            except PostingError as exc:
                raise SalesError(exc.message) from exc
    note.delete()


@transaction.atomic
def issue_loose_delivery(note, user=None) -> None:
    """A delivery note without an invoice takes its goods out of the store, at average cost. No
    invoice is made and no sale is counted; the store may go below zero, as at the till."""
    cost_total = ZERO
    for line in note.lines.select_related("product", "product__uom"):
        if line.product.product_type != Product.ProductType.STOCK:
            continue
        try:
            stock_move = move(
                note.company,
                note.warehouse,
                line.product,
                StockStatus.AVAILABLE,
                -line.quantity,
                on_date=note.date,
                move_type=StockMove.MoveType.ISSUE,
                affects_cost=True,
                reference=note.number,
                source=note,
                user=user,
                allow_negative=True,
            )
        except StockError as exc:
            raise SalesError(exc.message, exc.field) from exc
        cost_total += -stock_move.value
    if cost_total > 0:
        accounts = _accounts(note.company)
        if accounts.cost_of_sales is None or accounts.inventory is None:
            raise SalesError(
                "Choose the inventory and cost of goods sold accounts under Accounts → Default accounts."
            )
        note.journal_entry = _post(
            note.company,
            "JV",
            note.date,
            [
                LineSpec(
                    accounts.cost_of_sales,
                    debit=cost_total,
                    branch=note.branch,
                    description=note.number,
                ),
                LineSpec(accounts.inventory, credit=cost_total, description=note.number),
            ],
            f"Delivery {note.number} · no invoice",
            note.number,
            note,
            None,
            None,
            user,
        )
        note.save(update_fields=["journal_entry"])


@transaction.atomic
def take_back_loose_delivery(note, user=None, why: str = "") -> None:
    """Undo `issue_loose_delivery`: the goods are back in the store and the cost entry reversed."""
    from apps.accounting.services import reverse_entry

    why = why or f"Delivery note {note.number} deleted"
    _return_moves(note.company, note, user, why)
    # Returns already booked on the note are undone with it (their goods are part of the net).
    for back in note.returns.exclude(journal_entry=None).select_related("journal_entry"):
        try:
            reverse_entry(back.journal_entry, back.date, user, why)
        except PostingError as exc:
            raise SalesError(exc.message) from exc
    note.returns.all().delete()
    note.lines.update(returned_quantity=ZERO)
    if note.journal_entry_id:
        try:
            reverse_entry(note.journal_entry, note.date, user, why)
        except PostingError as exc:
            raise SalesError(exc.message) from exc
        note.journal_entry = None
        note.save(update_fields=["journal_entry"])


def _old_customer(company, party: str, phone: str, user=None):
    """The customer of a previous-system document: found by phone, then by name, else made."""
    from apps.partners.models import Customer

    phone = (phone or "").strip()
    party = (party or "").strip() or phone or "Walk-in customer"
    customers = Customer.objects.filter(company=company)
    customer = (customers.filter(mobile=phone).first() if phone else None) or customers.filter(
        name__iexact=party
    ).first()
    if customer is None:
        customer = Customer.objects.create(
            company=company,
            code=next_document_number(company, "CUS", yearly=False),
            name=party,
            mobile=phone,
            created_by=user,
            updated_by=user,
        )
    return customer


@transaction.atomic
def adopt_old_delivery(document, user=None):
    """Bring a delivery note of the previous system here (one written without an invoice) so
    that its goods can be returned. Made once, with the same number; no stock is taken out,
    because the goods left before the move."""
    from apps.organization.models import Branch, Warehouse

    from .models import LooseDeliveryLine, LooseDeliveryNote

    company = document.company
    existing = LooseDeliveryNote.objects.filter(
        company=company, from_old=True, number=document.number
    ).first()
    if existing is not None:
        return existing
    details = document.details or {}
    warehouse = Warehouse.objects.filter(company=company, name__iexact=document.warehouse).first()
    if warehouse is None:
        raise SalesError(f"The store of {document.number} ({document.warehouse}) is not here.")
    found = []
    for row in details.get("lines") or []:
        code = str(row[0] or "").partition(" · ")[0].strip()
        quantity = Decimal(str((row[1] if len(row) > 1 else 0) or 0))
        if quantity <= 0:
            continue
        product = Product.objects.filter(sku__iexact=code).first()
        if product is None:
            raise SalesError(
                f"{code} of {document.number} is not in the product list. Add it first."
            )
        found.append((product, quantity))
    if not found:
        raise SalesError(f"{document.number} has no products to return.")
    note = LooseDeliveryNote.objects.create(
        company=company,
        number=document.number,
        date=document.date or timezone.localdate(),
        branch=warehouse.branch or Branch.objects.filter(company=company, is_active=True).first(),
        warehouse=warehouse,
        customer=_old_customer(company, document.party, document.phone, user),
        attention_to=str(details.get("attention_to") or "")[:150],
        project=str(details.get("project") or "")[:150],
        notes=str(details.get("sale_note") or ""),
        from_old=True,
        created_by=user,
        updated_by=user,
    )
    LooseDeliveryLine.objects.bulk_create(
        LooseDeliveryLine(delivery=note, product=product, quantity=quantity, sequence=index)
        for index, (product, quantity) in enumerate(found)
    )
    return note


@transaction.atomic
def adopt_old_invoice(document, user=None) -> Invoice:
    """Bring an invoice of the previous system here so that its goods can be returned in the
    usual way. It is made once, as history: same number, date, customer, products and prices,
    counted as paid and delivered, with no stock or accounts booked. `document` is the
    LegacyDocument of the sale."""
    from apps.organization.models import Branch, Warehouse

    company = document.company
    existing = Invoice.objects.filter(
        company=company, status=Invoice.Status.HISTORY, reference=document.number
    ).first()
    if existing is not None:
        return existing
    owed = (
        Invoice.objects.filter(
            company=company, reference=document.number, lines__product__sku="OPENING-BALANCE"
        )
        .exclude(status=Invoice.Status.CANCELLED)
        .first()
    )
    if owed is not None and owed.amount_due > 0:
        raise SalesError(
            f"{document.number} is not fully paid yet. Take the payment or ask the administrator"
            " before returning its goods."
        )
    details = document.details or {}
    rows = [row for row in details.get("lines") or [] if len(row) >= 5]
    if not rows:
        raise SalesError(f"The products of {document.number} were not brought over.")
    warehouse = Warehouse.objects.filter(company=company, name__iexact=document.warehouse).first()
    branch = (warehouse.branch if warehouse else None) or Branch.objects.filter(
        company=company, is_active=True
    ).first()
    if branch is None:
        raise SalesError("This company has no branch.")
    customer = _old_customer(company, document.party, document.phone, user)
    decimals = currency_decimals(company.currency_id)
    goods = sum((Decimal(str(row[4] or 0)) for row in rows), ZERO)
    shipping = Decimal(str(details.get("shipping") or 0))
    # A discount on the whole old invoice is spread over its lines, so each returns at what
    # the customer really paid for it. Shipping is not goods and is left out.
    paid_for_goods = (document.total or goods) - shipping
    factor = paid_for_goods / goods if goods > 0 and 0 < paid_for_goods < goods else Decimal(1)
    invoice = Invoice.objects.create(
        company=company,
        number=document.number,
        reference=document.number,
        date=document.date or timezone.localdate(),
        due_date=document.date,
        branch=branch,
        warehouse=warehouse,
        customer=customer,
        currency_id=company.currency_id,
        status=Invoice.Status.HISTORY,
        notes="Brought from the previous system to return its goods.",
        created_by=user,
        updated_by=user,
    )
    lines = []
    for index, row in enumerate(rows):
        code, _, name = str(row[0] or "").partition(" · ")
        product = Product.objects.filter(sku__iexact=code.strip()).first()
        if product is None:
            raise SalesError(
                f"{code.strip()} of {document.number} is not in the product list. Add it first."
            )
        quantity = Decimal(str(row[1] or 0))
        if quantity <= 0:
            continue
        subtotal = Decimal(str(row[4] or 0))
        paid = round_money(subtotal * factor, decimals)
        unit = round_money(subtotal / quantity, decimals)
        # The invoice discount stays a percent on the line, so a full return gives back exactly
        # what was paid and a part return its share.
        gross = quantity * unit
        off = (Decimal(100) - paid * Decimal(100) / gross) if gross > 0 else ZERO
        line = InvoiceLine(
            invoice=invoice,
            product=product,
            description=name.strip()[:255],
            quantity=quantity,
            unit_price=unit,
            discount_percent=max(off, ZERO).quantize(Decimal("0.000001")),
            delivered_quantity=quantity,
            sequence=index,
        )
        line.compute(decimals)
        line.net_amount = paid
        line.total_amount = paid
        lines.append(line)
    if not lines:
        raise SalesError(f"{document.number} has no products to return.")
    InvoiceLine.objects.bulk_create(lines)
    invoice.recompute_totals(lines)
    invoice.amount_paid = invoice.total
    invoice.save()
    return invoice


@transaction.atomic
def return_loose_delivery(note, quantities: dict, on_date: date, user=None, text: str = ""):
    """Delivery note return: goods of a note without an invoice come back into the store they
    left, at the cost they left at. `quantities`: {line id: quantity coming back}."""
    from .models import LooseDeliveryLine, LooseDeliveryReturn, LooseDeliveryReturnLine

    lines = {
        line.pk: line
        for line in LooseDeliveryLine.objects.select_for_update()
        .filter(delivery=note)
        .select_related("product", "product__uom")
    }
    wanted = []
    for line_id, quantity in quantities.items():
        line = lines.get(int(line_id))
        if line is None:
            raise SalesError("Unknown line.", "lines")
        quantity = Decimal(quantity)
        if quantity == 0:
            continue
        left = line.quantity - line.returned_quantity
        if quantity < 0 or quantity > left:
            raise SalesError(f"{line.product.sku}: return between 0 and {_qty(left)}.", "lines")
        wanted.append((line, quantity))
    if not wanted:
        raise SalesError("Enter at least one quantity to return.", "lines")
    back = LooseDeliveryReturn.objects.create(
        company=note.company,
        number=next_document_number(note.company, "DNR", on_date),
        date=on_date,
        delivery=note,
        note=text,
        created_by=user,
        updated_by=user,
    )
    cost_total = ZERO
    for line, quantity in wanted:
        LooseDeliveryReturnLine.objects.create(delivery_return=back, line=line, quantity=quantity)
        line.returned_quantity += quantity
        line.save(update_fields=["returned_quantity"])
        if line.product.product_type != Product.ProductType.STOCK:
            continue
        # The cost these goods left at: this note's issues of the product.
        issued = StockMove.objects.filter(
            source_type=note._meta.label_lower,
            source_id=note.pk,
            product=line.product,
            quantity__lt=0,
        ).aggregate(quantity=Sum("quantity"), value=Sum("value"))
        unit = issued["value"] / issued["quantity"] if issued["quantity"] else None
        try:
            # Booked against the note itself, so deleting the note later puts back only what
            # is still out.
            stock_move = move(
                note.company,
                note.warehouse,
                line.product,
                StockStatus.AVAILABLE,
                quantity,
                on_date=on_date,
                move_type=StockMove.MoveType.RECEIPT,
                affects_cost=True,
                unit_cost=unit,
                reference=back.number,
                source=note,
                note=f"Return of delivery note {note.number}",
                user=user,
            )
        except StockError as exc:
            raise SalesError(exc.message, exc.field) from exc
        cost_total += stock_move.value
    if cost_total > 0:
        accounts = _accounts(note.company)
        if accounts.cost_of_sales is not None and accounts.inventory is not None:
            back.journal_entry = _post(
                note.company,
                "JV",
                on_date,
                [
                    LineSpec(accounts.inventory, debit=cost_total, description=back.number),
                    LineSpec(
                        accounts.cost_of_sales,
                        credit=cost_total,
                        branch=note.branch,
                        description=back.number,
                    ),
                ],
                f"Return {back.number} · delivery note {note.number}",
                back.number,
                back,
                None,
                None,
                user,
            )
            back.save(update_fields=["journal_entry"])
    return back


def _take_back_deliveries(invoice: Invoice, user, why: str) -> list[tuple[DeliveryNote, dict]]:
    """Undo the posted deliveries of an invoice: the goods go back into the store they left, at
    the cost they left at, and each delivery's cost entry is reversed. The delivery notes are
    left empty and unposted, to be issued again or removed. [(note, {product id: quantity})]"""
    from apps.accounting.services import reverse_entry

    taken = []
    notes = invoice.deliveries.filter(status=DeliveryNote.Status.POSTED).order_by("date", "id")
    for note in notes.select_related("warehouse"):
        quantities: dict[int, Decimal] = {}
        for line in note.lines.select_related("invoice_line"):
            product_id = line.invoice_line.product_id
            quantities[product_id] = quantities.get(product_id, ZERO) + line.quantity
        _return_moves(invoice.company, note, user, why)
        if note.journal_entry_id:
            try:
                reverse_entry(note.journal_entry, note.date, user, f"{why}: {note.number}")
            except PostingError as exc:
                raise SalesError(exc.message) from exc
        note.lines.all().delete()
        note.journal_entry = None
        note.status = DeliveryNote.Status.DRAFT
        note.updated_by = user
        note.save()
        taken.append((note, quantities))
    return taken


def _amendable(invoice: Invoice) -> None:
    if invoice.status not in (
        Invoice.Status.POSTED,
        Invoice.Status.PARTIALLY_PAID,
        Invoice.Status.PAID,
    ):
        raise SalesError("Only a posted invoice can be changed this way.")
    if invoice.credit_notes.exists():
        raise SalesError("This invoice has a return; it can no longer be changed.")
    if invoice.lines.filter(product__sku="OPENING-BALANCE").exists():
        raise SalesError("A balance brought over from the previous system can't be changed.")


@transaction.atomic
def open_for_change(invoice: Invoice, user=None) -> dict:
    """First half of editing a posted invoice: its goods come back into stock, its entry is
    reversed and it is a draft again (same number). Returns what `close_after_change` needs.
    Both halves run in one transaction with the change itself in between."""
    from apps.accounting.services import reverse_entry

    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    _amendable(invoice)
    stock_lines = [
        ln
        for ln in invoice.lines.select_related("product")
        if ln.product.product_type == Product.ProductType.STOCK
    ]
    delivered_all = bool(stock_lines) and all(
        ln.delivered_quantity >= ln.quantity for ln in stock_lines
    )
    taken = _take_back_deliveries(invoice, user, f"Invoice {invoice.number} changed")
    invoice.lines.update(delivered_quantity=ZERO)  # counted again as the goods leave again
    if invoice.journal_entry_id:
        try:
            reverse_entry(
                invoice.journal_entry, invoice.date, user, f"Invoice {invoice.number} changed"
            )
        except PostingError as exc:
            raise SalesError(exc.message) from exc
    state = {
        "taken": taken,
        "delivered_all": delivered_all,
        "posted_at": invoice.posted_at,
        "customer": invoice.customer_id,
        "held_at": invoice.frozen_warehouse,
    }
    release_invoice_stock(invoice, user)
    invoice.journal_entry = None
    invoice.status = Invoice.Status.DRAFT
    invoice.save(update_fields=["journal_entry", "status"])
    return state


@transaction.atomic
def close_after_change(invoice: Invoice, state: dict, user=None) -> Invoice:
    """Second half: the changed invoice is booked again under its own number, the goods leave
    the stores they left before (anything added leaves the first of them), and what was paid
    stays on it."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.amount_paid > 0 and invoice.customer_id != state["customer"]:
        raise SalesError("This invoice has payments: the customer can't be changed.", "customer")
    invoice = post_invoice(invoice, user)
    if state["posted_at"]:
        invoice.posted_at = state["posted_at"]
    sale = getattr(invoice, "pos_sale", None)
    if invoice.total < invoice.amount_paid:
        if sale is None:
            raise SalesError(
                f"{invoice.amount_paid} is already paid on this invoice: the total can't go "
                "below that. For goods coming back, make a return.",
                "lines",
            )
        # A till sale: the difference goes back to the customer the way it was paid.
        from apps.pos.services import give_back

        invoice.amount_paid -= give_back(sale, invoice.amount_paid - invoice.total, user)
    _refresh_invoice_status(invoice)
    invoice.save()

    taken = state["taken"]
    left = {note.pk: dict(quantities) for note, quantities in taken}
    picked: dict[int, list[DeliveryLine]] = {note.pk: [] for note, _ in taken}
    for line in invoice.lines.select_related("product"):
        if line.product.product_type != Product.ProductType.STOCK:
            continue
        remaining = line.quantity
        for note, _ in taken:
            take = min(remaining, left[note.pk].get(line.product_id, ZERO))
            if take > 0:
                picked[note.pk].append(
                    DeliveryLine(delivery=note, invoice_line=line, quantity=take)
                )
                left[note.pk][line.product_id] -= take
                remaining -= take
        if remaining > 0 and state["delivered_all"] and taken:
            first = taken[0][0]
            mine = next((row for row in picked[first.pk] if row.invoice_line_id == line.pk), None)
            if mine:
                mine.quantity += remaining
            else:
                picked[first.pk].append(
                    DeliveryLine(delivery=first, invoice_line=line, quantity=remaining)
                )
    everything = frozenset(invoice.lines.values_list("product_id", flat=True))
    for note, _ in taken:
        if not picked[note.pk]:
            # Nothing of the changed invoice leaves this store any more.
            from apps.pos.models import Sale

            others = [other for other, _ in taken if other.pk != note.pk and picked[other.pk]]
            Sale.objects.filter(delivery=note).update(delivery=others[0] if others else None)
            note.delete()
            continue
        DeliveryLine.objects.bulk_create(picked[note.pk])
        post_delivery(note, user, negative_ok=everything)
    if sale is not None:
        sale.customer_id = invoice.customer_id
        sale.subtotal, sale.tax_total, sale.total = (
            invoice.subtotal,
            invoice.tax_total,
            invoice.total,
        )
        sale.stock_sources = [
            {
                "product": row.invoice_line.product_id,
                "sku": row.invoice_line.product.sku,
                "warehouse": row.delivery.warehouse_id,
                "warehouse_name": row.delivery.warehouse.name,
                "quantity": _qty(row.quantity),
                "delivery": row.delivery.number,
            }
            for row in DeliveryLine.objects.filter(
                delivery__invoice=invoice, delivery__status=DeliveryNote.Status.POSTED
            ).select_related("invoice_line__product", "delivery__warehouse")
        ]
        from apps.pos.services import SHIPPING_SKU

        sale.shipping = sum(
            (
                ln.net_amount
                for ln in invoice.lines.select_related("product")
                if ln.product.sku == SHIPPING_SKU
            ),
            ZERO,
        )
        if invoice.staff_note:
            sale.staff_note = invoice.staff_note
        sale.updated_by = user
        sale.save()
    if state["held_at"] is not None and _undelivered(invoice):
        invoice = freeze_invoice(invoice, state["held_at"], user)
    return invoice


@transaction.atomic
def remove_invoice(invoice: Invoice, on_date: date, user=None) -> Invoice:
    """Delete a posted invoice the way the previous system did: delivered goods come back into
    their stores and the invoice is cancelled with its entry reversed. An invoice with payments
    is not removed this way (a till sale is voided, which also gives the money back)."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status == Invoice.Status.DRAFT:
        release_invoice_stock(invoice, user)
        invoice.delete()
        return invoice
    _amendable(invoice)
    if (
        invoice.amount_paid > 0
        or invoice.allocations.filter(receipt__status=Receipt.Status.POSTED).exists()
    ):
        raise SalesError(
            "This invoice has payments. Make a return for it instead, so the money is accounted for."
        )
    from apps.pos.models import Sale

    for note, _ in _take_back_deliveries(invoice, user, f"Invoice {invoice.number} deleted"):
        Sale.objects.filter(delivery=note).update(delivery=None)
        note.delete()
    invoice.lines.update(delivered_quantity=ZERO)
    invoice.status = Invoice.Status.POSTED
    invoice.save(update_fields=["status"])
    return cancel_invoice(invoice, on_date, user)


# --- Receipts -----------------------------------------------------------------------------------


@transaction.atomic
def post_receipt(receipt: Receipt, user=None) -> Receipt:
    receipt = (
        Receipt.objects.select_for_update(of=("self",))
        .select_related("company", "customer", "journal", "journal__default_account")
        .get(pk=receipt.pk)
    )
    if receipt.status != Receipt.Status.DRAFT:
        raise SalesError("Only draft receipts can be posted.")
    if receipt.amount <= 0:
        raise SalesError("The amount must be greater than zero.", "amount")
    if receipt.journal.default_account is None:
        raise SalesError("The chosen journal has no cash or bank account.", "journal")
    accounts = _accounts(receipt.company)
    allocations = list(receipt.allocations.select_related("invoice"))
    allocated = sum((a.amount for a in allocations), ZERO)
    if allocated > receipt.amount:
        raise SalesError("Allocations exceed the amount received.", "allocations")
    unallocated = receipt.amount - allocated
    if unallocated > 0 and accounts.customer_advances is None:
        raise SalesError(
            "Choose the customer advances account to hold unallocated money.", "allocations"
        )

    receipt.number = next_document_number(receipt.company, "RCT", receipt.date)
    journal_lines = [
        LineSpec(
            receipt.journal.default_account,
            debit=receipt.amount,
            branch=receipt.branch,
            description=receipt.number,
        )
    ]
    for allocation in allocations:
        invoice = Invoice.objects.select_for_update().get(pk=allocation.invoice_id)
        if invoice.customer_id != receipt.customer_id:
            raise SalesError(
                f"Invoice {invoice.number} belongs to another customer.", "allocations"
            )
        if invoice.status not in (Invoice.Status.POSTED, Invoice.Status.PARTIALLY_PAID):
            raise SalesError(f"Invoice {invoice.number} is not open for payment.", "allocations")
        if invoice.currency_id != receipt.currency_id:
            raise SalesError(
                f"Invoice {invoice.number} is in {invoice.currency_id}; receive in the same currency.",
                "allocations",
            )
        if allocation.amount <= 0 or allocation.amount > invoice.amount_due:
            raise SalesError(
                f"Invoice {invoice.number}: allocate between 0 and {invoice.amount_due}.",
                "allocations",
            )
        invoice.amount_paid += allocation.amount
        _refresh_invoice_status(invoice)
        invoice.updated_by = user
        invoice.save()
        journal_lines.append(
            LineSpec(
                accounts.receivable,
                credit=allocation.amount,
                customer=receipt.customer,
                branch=receipt.branch,
                description=f"{receipt.number} → {invoice.number}",
            )
        )
    if unallocated > 0:
        journal_lines.append(
            LineSpec(
                accounts.customer_advances,
                credit=unallocated,
                customer=receipt.customer,
                description=f"{receipt.number} advance",
            )
        )
    receipt.allocated_amount = allocated
    receipt.journal_entry = _post(
        receipt.company,
        receipt.journal.code,
        receipt.date,
        journal_lines,
        f"Receipt {receipt.number} · {receipt.customer.name}",
        receipt.reference or receipt.number,
        receipt,
        receipt.currency_id,
        receipt.exchange_rate,
        user,
    )
    receipt.status = Receipt.Status.POSTED
    receipt.posted_at = timezone.now()
    receipt.updated_by = user
    receipt.save()
    return receipt


# --- Credit notes -------------------------------------------------------------------------------


@transaction.atomic
def post_credit_note(note: CreditNote, user=None) -> CreditNote:
    note = (
        CreditNote.objects.select_for_update(of=("self",))
        .select_related("company", "customer", "warehouse", "currency")
        .get(pk=note.pk)
    )
    if note.status != CreditNote.Status.DRAFT:
        raise SalesError("This return has already been posted.")
    invoice = Invoice.objects.select_for_update().get(pk=note.invoice_id)
    if invoice.status in (Invoice.Status.DRAFT, Invoice.Status.CANCELLED):
        raise SalesError("Returns need a posted invoice.", "invoice")
    lines = list(note.lines.select_related("invoice_line", "product", "product__uom"))
    if not lines:
        raise SalesError("Add at least one line.", "lines")
    accounts = _accounts(note.company)
    recompute(note, lines)
    note.number = next_document_number(note.company, "CN", note.date)
    stock_value = ZERO
    for line in lines:
        invoice_line = InvoiceLine.objects.select_for_update().get(pk=line.invoice_line_id)
        if invoice_line.invoice_id != invoice.pk:
            raise SalesError("A line belongs to another invoice.", "lines")
        creditable = invoice_line.quantity - invoice_line.returned_quantity
        if line.quantity <= 0 or line.quantity > creditable:
            raise SalesError(
                f"{invoice_line.product.sku}: credit between 0 and {_qty(creditable)}.", "lines"
            )
        if line.restock and invoice_line.product.product_type == Product.ProductType.STOCK:
            if line.quantity > invoice_line.delivered_quantity - invoice_line.returned_quantity:
                raise SalesError(
                    f"{invoice_line.product.sku}: only delivered goods can be returned to stock.",
                    "lines",
                )
            if note.warehouse is None:
                raise SalesError("Choose the warehouse the goods come back to.", "warehouse")
            try:
                stock_move = move(
                    note.company,
                    note.warehouse,
                    invoice_line.product,
                    StockStatus.RETURNED,
                    line.quantity,
                    on_date=note.date,
                    move_type=StockMove.MoveType.RECEIPT,
                    affects_cost=True,
                    reference=note.number,
                    source=note,
                    user=user,
                )
            except StockError as exc:
                raise SalesError(exc.message, exc.field) from exc
            stock_value += stock_move.value
        invoice_line.returned_quantity += line.quantity
        invoice_line.save(update_fields=["returned_quantity"])
        line.save(update_fields=["net_amount", "tax_amount", "total_amount"])
    if note.total > invoice.amount_due + invoice.amount_paid:
        raise SalesError("The return is larger than the invoice.", "lines")

    returns_account = accounts.sales_returns or accounts.sales
    journal_lines = [
        LineSpec(returns_account, debit=note.subtotal, branch=note.branch, description=note.number),
        LineSpec(
            accounts.receivable,
            credit=note.total,
            customer=note.customer,
            branch=note.branch,
            description=note.number,
        ),
    ]
    if note.tax_total > 0:
        journal_lines.insert(
            1, LineSpec(accounts.vat_output, debit=note.tax_total, description=note.number)
        )
    if stock_value > 0:
        journal_lines += [
            LineSpec(
                accounts.inventory, debit=stock_value, description=f"{note.number} returned goods"
            ),
            LineSpec(
                accounts.cost_of_sales,
                credit=stock_value,
                branch=note.branch,
                description=f"{note.number} returned goods",
            ),
        ]
    note.journal_entry = _post(
        note.company,
        "SI",
        note.date,
        journal_lines,
        f"Return {note.number} · invoice {invoice.number}",
        note.number,
        note,
        note.currency_id,
        note.exchange_rate,
        user,
    )
    invoice.amount_credited += note.total
    _refresh_invoice_status(invoice)
    invoice.updated_by = user
    invoice.save()
    note.status = CreditNote.Status.POSTED
    note.posted_at = timezone.now()
    note.updated_by = user
    note.save()
    return note


# --- Helpers for the API -------------------------------------------------------------------------


def document_rate(company, currency_code: str, on_date: date) -> Decimal:
    try:
        return default_rate(company, currency_code, on_date)
    except PostingError as exc:
        raise SalesError(exc.message, "exchange_rate") from exc


def customer_balance(customer) -> dict:
    """Open invoices and unallocated advances for a customer, in the company currency's terms."""
    open_invoices = Invoice.objects.filter(
        customer=customer, status__in=(Invoice.Status.POSTED, Invoice.Status.PARTIALLY_PAID)
    )
    due = sum((inv.amount_due for inv in open_invoices), ZERO)
    advances = Receipt.objects.filter(customer=customer, status=Receipt.Status.POSTED).aggregate(
        amount=Sum("amount", default=ZERO), allocated=Sum("allocated_amount", default=ZERO)
    )
    decimals = currency_decimals(customer.company.currency_id)
    return {
        "open_invoices": open_invoices.count(),
        "amount_due": str(round_money(due, decimals)),
        "advances": str(round_money(advances["amount"] - advances["allocated"], decimals)),
        "credit_limit": str(customer.credit_limit),
    }


# --- Frozen stock: holding a quotation's goods for the customer ---------------------------------


def line_parts(line, default=None) -> list[tuple]:
    """[(store, quantity)] a line's goods come from: its own store (or `default`), then the other
    stores that make up what it hasn't."""
    extra = line.more_stores or []
    if not extra:
        return [(line.warehouse or default, line.quantity)]
    from apps.organization.models import Warehouse

    stores = Warehouse.objects.in_bulk([row["warehouse"] for row in extra])
    others = [(stores[row["warehouse"]], Decimal(row["quantity"])) for row in extra]
    return [(line.warehouse or default, line.quantity - sum(q for _, q in others)), *others]


def _main_store(needed: dict, warehouse):
    """The store shown as the one holding the goods: the chosen one, unless every line named
    another."""
    stores = [store for store, _ in needed]
    return warehouse if warehouse in stores else stores[0]


@transaction.atomic
def freeze_quotation(quotation: Quotation, warehouse, user=None) -> Quotation:
    """Reserve every stock line of the quotation, or nothing at all: each in the store chosen on
    the line, the others in `warehouse`."""
    from apps.inventory.services import reserve

    quotation = Quotation.objects.select_for_update().get(pk=quotation.pk)
    if quotation.status not in (
        Quotation.Status.DRAFT,
        Quotation.Status.SENT,
        Quotation.Status.ACCEPTED,
    ):
        raise SalesError("Only an open quotation can hold stock.")
    if quotation.frozen_warehouse_id:
        raise SalesError("Stock is already held for this quotation. Release it first.")
    if warehouse.company_id != quotation.company_id:
        raise SalesError("Choose a warehouse of the same company.", "warehouse")
    needed: dict = {}
    for line in quotation.lines.select_related("product", "warehouse"):
        if line.product.product_type == "stock":
            for store, quantity in line_parts(line, warehouse):
                key = (store, line.product)
                needed[key] = needed.get(key, Decimal("0")) + quantity
    if not needed:
        raise SalesError("This quotation has no stock items to hold.")
    if not quotation.number:
        quotation.number = next_document_number(quotation.company, "QT", quotation.date)
    try:
        for (store, product), quantity in needed.items():
            reserve(
                quotation.company,
                store,
                product,
                quantity,
                reference=quotation.number,
                source=quotation,
                user=user,
            )
    except StockError as exc:
        raise SalesError(exc.message, "warehouse") from exc
    quotation.frozen_warehouse = _main_store(needed, warehouse)
    quotation.updated_by = user
    quotation.save()
    return quotation


@transaction.atomic
def refreeze_quotation(quotation: Quotation, warehouse, user=None) -> Quotation:
    """Reserve the quotation's stock as it is now, in place of what was reserved before."""
    release_quotation_stock(quotation, user)
    return freeze_quotation(quotation, warehouse, user)


@transaction.atomic
def release_quotation_stock(quotation: Quotation, user=None) -> int:
    """Let go of the stock held for a quotation. Returns how many reservations were released."""
    from apps.inventory.models import Reservation

    released = Reservation.objects.filter(
        source_type="sales.quotation", source_id=quotation.pk, status=Reservation.Status.ACTIVE
    ).update(status=Reservation.Status.RELEASED, updated_by=user)
    if quotation.frozen_warehouse_id:
        quotation.frozen_warehouse = None
        quotation.save(update_fields=["frozen_warehouse", "updated_at"])
    return released


# --- Stock reserved for an invoice ----------------------------------------------------------------


def _invoice_holds(invoice: Invoice):
    """The live reservations of an invoice."""
    from apps.inventory.models import Reservation

    return Reservation.objects.filter(
        source_type="sales.invoice", source_id=invoice.pk, status=Reservation.Status.ACTIVE
    )


def _held_elsewhere(invoice: Invoice, warehouse, product, user) -> str:
    """Where this invoice's goods do wait, when the note was made for another store."""
    from apps.access.outdoor import hidden_warehouses

    holds = _invoice_holds(invoice).filter(product=product).exclude(warehouse=warehouse)
    if user is not None:
        holds = holds.exclude(warehouse__in=hidden_warehouses(user))
    names = sorted(set(holds.values_list("warehouse__name", flat=True)))
    if not names:
        return ""
    return f" It is reserved for this invoice in {' and '.join(names)}: choose that warehouse."


def _undelivered(invoice: Invoice, warehouse=None, delivering=None) -> dict:
    """{(store, product): quantity} of the invoice's goods that have not left a store yet. The
    stores are those chosen on the line, or else `warehouse`. `delivering` is a delivery note
    being posted, which counts as posted."""
    needed: dict = {}
    for line in invoice.lines.select_related("product", "product__uom", "warehouse"):
        left = line.quantity - line.delivered_quantity - line.returned_quantity
        if line.product.product_type == Product.ProductType.STOCK and left > 0:
            parts = line_parts(line, warehouse)
            if len(parts) > 1:
                gone = dict(
                    line.deliveries.filter(
                        Q(delivery__status=DeliveryNote.Status.POSTED) | Q(delivery=delivering)
                    )
                    .values_list("delivery__warehouse")
                    .annotate(total=Sum("quantity"))
                    .order_by()
                )
                parts = [(store, max(q - gone.get(store.pk, ZERO), ZERO)) for store, q in parts]
            for store, part in parts:
                take = min(part, left)  # never more than is still to be delivered in all
                left -= take
                if take > 0:
                    key = (store, line.product)
                    needed[key] = needed.get(key, ZERO) + take
    return needed


@transaction.atomic
def freeze_invoice(invoice: Invoice, warehouse, user=None) -> Invoice:
    """Reserve the invoice's undelivered goods, or nothing at all: each line in the store chosen
    on it, the others in `warehouse`. What was reserved for it before is let go first, so this
    also moves or refreshes a reservation."""
    from apps.inventory.services import reserve

    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status not in (
        Invoice.Status.DRAFT,
        Invoice.Status.POSTED,
        Invoice.Status.PARTIALLY_PAID,
        Invoice.Status.PAID,
    ):
        raise SalesError("Stock can't be reserved for this invoice.")
    if warehouse.company_id != invoice.company_id:
        raise SalesError("Choose a warehouse of the same company.", "reserve_at")
    needed = _undelivered(invoice, warehouse)
    if not needed:
        raise SalesError("This invoice has no goods left to reserve.", "reserve_at")
    release_invoice_stock(invoice, user)
    try:
        for (store, product), quantity in needed.items():
            reserve(
                invoice.company,
                store,
                product,
                quantity,
                reference=invoice.number or f"Draft invoice #{invoice.pk}",
                source=invoice,
                user=user,
            )
    except StockError as exc:
        raise SalesError(exc.message, "reserve_at") from exc
    invoice.frozen_warehouse = _main_store(needed, warehouse)
    invoice.updated_by = user
    invoice.save(update_fields=["frozen_warehouse", "updated_by", "updated_at"])
    return invoice


@transaction.atomic
def release_invoice_stock(invoice: Invoice, user=None) -> int:
    """Let go of the stock reserved for an invoice. Returns how many reservations were released."""
    from apps.inventory.models import Reservation

    released = _invoice_holds(invoice).update(status=Reservation.Status.RELEASED, updated_by=user)
    if invoice.frozen_warehouse_id:
        invoice.frozen_warehouse = None
        invoice.save(update_fields=["frozen_warehouse", "updated_at"])
    return released


def _settle_invoice_holds(invoice: Invoice, user=None, delivering=None) -> None:
    """After a delivery: keep reserved only what is still to be delivered, whichever store the
    goods left from."""
    from apps.inventory.models import Reservation

    left = {
        (store.pk if store else None, product.pk): quantity
        for (store, product), quantity in _undelivered(
            invoice, invoice.frozen_warehouse, delivering
        ).items()
    }
    for hold in _invoice_holds(invoice).select_for_update():
        keep = min(hold.quantity, left.get((hold.warehouse_id, hold.product_id), ZERO))
        if keep <= 0:
            hold.status = Reservation.Status.FULFILLED
        elif keep == hold.quantity:
            continue
        else:
            hold.quantity = keep
        hold.updated_by = user
        hold.save()
    if invoice.frozen_warehouse_id and not _invoice_holds(invoice).exists():
        invoice.frozen_warehouse = None
        invoice.save(update_fields=["frozen_warehouse", "updated_at"])
