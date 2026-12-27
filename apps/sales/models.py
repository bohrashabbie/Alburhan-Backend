"""Showroom sales: Quotation → Invoice → Receipt (payment) → Delivery note, plus credit notes
for returns. Posting an invoice books the receivable and income; delivering books cost of
sales and takes stock out; a receipt settles invoices; a credit note reverses part of a sale.

Amounts are kept in the document currency with the company-currency rate frozen at posting.
"""

from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.core.fields import MoneyField, QuantityField, RateField
from apps.core.models import AuditedModel, CompanyScopedModel

ZERO = Decimal("0")


def quotation_photo_path(instance, filename):
    """A fresh name per upload, in the quotation's own folder."""
    return f"quotation-photos/{instance.quotation_id}/{uuid4().hex[:10]}{Path(filename).suffix.lower()}"


def line_store():
    """The store one line's goods are to come from, when it isn't the document's own."""
    return models.ForeignKey(
        "organization.Warehouse", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )


def more_line_stores():
    """When one store hasn't enough: the other stores and what each gives,
    [{"warehouse": id, "quantity": "66"}]. The line's own store gives the rest."""
    return models.JSONField(
        default=list, blank=True, db_default=models.Value([], models.JSONField())
    )


class SalesSettings(AuditedModel):
    """Per-company defaults for selling."""

    company = models.OneToOneField(
        "organization.Company", on_delete=models.CASCADE, related_name="sales_settings"
    )
    default_tax_rate = models.DecimalField(
        _("default VAT %"),
        max_digits=5,
        decimal_places=2,
        default=ZERO,
        help_text=_("0 in Kuwait, 5 in the UAE, 14 in Egypt."),
    )
    quotation_valid_days = models.PositiveSmallIntegerField(default=30)
    default_payment_terms_days = models.PositiveSmallIntegerField(default=0)
    max_line_discount_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("100"),
        help_text=_("Discounts above this need the 'approve discounts' permission."),
    )
    invoice_notes = models.TextField(
        blank=True, help_text=_("Printed at the foot of every invoice.")
    )

    class Meta:
        verbose_name_plural = "sales settings"

    def __str__(self):
        return f"Sales settings · {self.company.code}"


class SalesLineMixin(models.Model):
    """A sold line: product, quantity, unit price, discount %, VAT %. Totals are computed and
    stored at save time so lists and reports never recalculate."""

    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    description = models.CharField(max_length=255, blank=True)
    quantity = QuantityField(default=Decimal("1"))
    unit_price = MoneyField()
    # Six decimals so a discount given as an amount at the till (e.g. 1.000 KD off 4.650)
    # comes out to the exact fils.
    discount_percent = models.DecimalField(max_digits=9, decimal_places=6, default=ZERO)
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    net_amount = MoneyField(help_text=_("After discount, before VAT."))
    tax_amount = MoneyField()
    total_amount = MoneyField()
    sequence = models.PositiveSmallIntegerField(default=0)
    boq_line = models.ForeignKey(
        "projects.BOQLine",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="%(class)ss",
        help_text=_("The project BOQ item this line bills."),
    )

    class Meta:
        abstract = True
        ordering = ["sequence", "id"]

    def compute(self, decimals: int) -> None:
        from apps.core.fields import round_money

        gross = self.quantity * self.unit_price
        net = gross * (Decimal(100) - self.discount_percent) / Decimal(100)
        self.net_amount = round_money(net, decimals)
        self.tax_amount = round_money(self.net_amount * self.tax_rate / Decimal(100), decimals)
        self.total_amount = self.net_amount + self.tax_amount


class SalesDocumentMixin(models.Model):
    """Header fields shared by quotations, invoices and credit notes."""

    number = models.CharField(max_length=40, blank=True, db_index=True)
    date = models.DateField(db_index=True)
    branch = models.ForeignKey(
        "organization.Branch",
        on_delete=models.PROTECT,
        related_name="+",
        help_text=_("The showroom or office that made the sale."),
    )
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="+")
    salesperson = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    currency = models.ForeignKey(
        "organization.Currency", on_delete=models.PROTECT, related_name="+"
    )
    exchange_rate = RateField(default=1)
    reference = models.CharField(max_length=100, blank=True, help_text=_("Customer PO, LPO…"))
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="%(class)ss",
        help_text=_("Set for project work; drives project income and profitability."),
    )
    notes = models.TextField(blank=True)
    subtotal = MoneyField()
    tax_total = MoneyField()
    total = MoneyField()

    class Meta:
        abstract = True

    def recompute_totals(self, lines) -> None:
        self.subtotal = sum((line.net_amount for line in lines), ZERO)
        self.tax_total = sum((line.tax_amount for line in lines), ZERO)
        self.total = self.subtotal + self.tax_total


class Quotation(SalesDocumentMixin, CompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        SENT = "sent", _("Sent")
        ACCEPTED = "accepted", _("Accepted")
        INVOICED = "invoiced", _("Invoiced")
        EXPIRED = "expired", _("Expired")
        CANCELLED = "cancelled", _("Cancelled")

    valid_until = models.DateField(null=True, blank=True)
    is_proforma = models.BooleanField(
        default=False,
        help_text=_("Printed as a pro-forma invoice: looks like an invoice, books nothing."),
    )
    frozen_warehouse = models.ForeignKey(
        "organization.Warehouse",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        editable=False,
        help_text=_("Where this quotation's stock is being held for the customer."),
    )
    price_list = models.ForeignKey(
        "catalog.PriceList", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    sent_at = models.DateTimeField(null=True, blank=True, editable=False)
    invoice = models.OneToOneField(
        "Invoice",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quotation",
        editable=False,
    )

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [models.Index(fields=["company", "status", "date"])]

    def __str__(self):
        return self.number or f"Draft quotation #{self.pk}"


class QuotationLine(SalesLineMixin):
    quotation = models.ForeignKey(Quotation, on_delete=models.CASCADE, related_name="lines")
    warehouse = line_store()
    more_stores = more_line_stores()

    def __str__(self):
        return f"{self.product_id} × {self.quantity}"


class QuotationPhoto(models.Model):
    """A picture or a PDF kept with a quotation for the staff's own reference (the site, a
    sample, the customer's list). It is never printed or sent and changes nothing on the quotation."""

    quotation = models.ForeignKey(Quotation, on_delete=models.CASCADE, related_name="photos")
    image = models.FileField(upload_to=quotation_photo_path)
    # A PDF's own file name, to tell them apart; empty for a picture.
    pdf_name = models.CharField(max_length=200, blank=True, default="", db_default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"Photo {self.pk} of quotation {self.quotation_id}"


class Invoice(SalesDocumentMixin, CompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        POSTED = "posted", _("Posted")  # unpaid
        PARTIALLY_PAID = "partially_paid", _("Partly paid")
        PAID = "paid", _("Paid")
        CANCELLED = "cancelled", _("Cancelled")
        # An invoice of the previous system brought here only so its goods can be returned.
        # It books nothing and is in no sales figure: those live in the old system's records.
        HISTORY = "history", _("Previous system")

    due_date = models.DateField(null=True, blank=True)
    warehouse = models.ForeignKey(
        "organization.Warehouse",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("Where deliveries are taken from by default."),
    )
    frozen_warehouse = models.ForeignKey(
        "organization.Warehouse",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        editable=False,
        help_text=_("Where this invoice's undelivered goods are being held for the customer."),
    )
    work_order = models.ForeignKey(
        "installation.WorkOrder",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoices",
        help_text=_("The installation job this invoice bills."),
    )
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    # A discount on the whole invoice, as typed (an amount or a percent). It is spread over the
    # lines, so each line's own figures, returns and reports already carry it.
    order_discount_type = models.CharField(
        max_length=7,
        choices=[("flat", _("Flat")), ("percent", _("Percentage"))],
        default="flat",
        db_default="flat",
    )
    order_discount_value = models.DecimalField(
        max_digits=18, decimal_places=6, default=ZERO, db_default=ZERO
    )
    order_discount = MoneyField(
        db_default=ZERO, help_text=_("What the invoice discount comes to in money.")
    )
    staff_note = models.TextField(blank=True, db_default="", help_text=_("For the staff."))
    amount_paid = MoneyField()
    amount_credited = MoneyField(help_text=_("Total of posted credit notes."))
    journal_entry = models.ForeignKey(
        "accounting.JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        editable=False,
    )
    posted_at = models.DateTimeField(null=True, blank=True, editable=False)
    cancelled_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["company", "status", "date"]),
            models.Index(fields=["customer", "status"]),
        ]

    def __str__(self):
        return self.number or f"Draft invoice #{self.pk}"

    @property
    def amount_due(self) -> Decimal:
        return self.total - self.amount_paid - self.amount_credited


class InvoiceLine(SalesLineMixin):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    warehouse = line_store()
    more_stores = more_line_stores()
    # The line's own discount when the invoice also has a discount on the whole of it
    # (`discount_percent` then holds both together).
    own_discount_percent = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True, editable=False
    )
    delivered_quantity = QuantityField()
    returned_quantity = QuantityField()

    def __str__(self):
        return f"{self.product_id} × {self.quantity}"


class DeliveryNote(CompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        POSTED = "posted", _("Delivered")

    class ScheduleStatus(models.TextChoices):
        PENDING = "pending", _("Pending")
        SCHEDULED = "scheduled", _("Scheduled")
        OUT = "out", _("Out for delivery")
        DELIVERED = "delivered", _("Delivered")
        CANCELLED = "cancelled", _("Cancelled")

    number = models.CharField(max_length=40, blank=True, db_index=True)
    date = models.DateField()
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="deliveries")
    warehouse = models.ForeignKey(
        "organization.Warehouse", on_delete=models.PROTECT, related_name="+"
    )
    delivered_to = models.CharField(
        max_length=150, blank=True, help_text=_("Name of the person who received the goods.")
    )
    address = models.TextField(blank=True)
    driver = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    # When the van goes out: planned by the dispatcher, separate from the stock posting above.
    scheduled_date = models.DateField(null=True, blank=True, db_index=True)
    scheduled_time = models.TimeField(null=True, blank=True)
    schedule_status = models.CharField(
        max_length=12, choices=ScheduleStatus.choices, default=ScheduleStatus.PENDING
    )
    schedule_note = models.CharField(max_length=255, blank=True)
    journal_entry = models.ForeignKey(
        "accounting.JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        editable=False,
    )
    posted_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return self.number or f"Draft delivery #{self.pk}"


class DeliveryLine(models.Model):
    delivery = models.ForeignKey(DeliveryNote, on_delete=models.CASCADE, related_name="lines")
    invoice_line = models.ForeignKey(
        InvoiceLine, on_delete=models.PROTECT, related_name="deliveries"
    )
    quantity = QuantityField()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["delivery", "invoice_line"], name="uniq_delivery_line")
        ]

    def __str__(self):
        return f"{self.invoice_line_id} × {self.quantity}"


class LooseDeliveryNote(CompanyScopedModel):
    """A delivery note written without an invoice, as the previous system's "New delivery note
    (no invoice)": the customer, the store and the products are typed in and it is printed for
    the driver and the customer to sign. The goods leave the store's stock (and come back when
    the note is deleted); it is not an invoice and counts in no sales figure."""

    number = models.CharField(max_length=40, blank=True, db_index=True)
    date = models.DateField(db_index=True)
    reference = models.CharField(max_length=100, blank=True)
    branch = models.ForeignKey("organization.Branch", on_delete=models.PROTECT, related_name="+")
    warehouse = models.ForeignKey(
        "organization.Warehouse", on_delete=models.PROTECT, related_name="+"
    )
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="+")
    attention_to = models.CharField(max_length=150, blank=True)
    project = models.CharField(max_length=150, blank=True)
    address = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    # A note of the previous system brought here so its goods can be returned: its goods left
    # the store before the move, so it takes nothing out of stock itself.
    from_old = models.BooleanField(default=False, db_default=False, editable=False)
    journal_entry = models.ForeignKey(
        "accounting.JournalEntry",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return self.number


class LooseDeliveryLine(models.Model):
    delivery = models.ForeignKey(LooseDeliveryNote, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    description = models.CharField(max_length=255, blank=True)
    quantity = QuantityField()
    returned_quantity = QuantityField(default=0)
    sequence = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sequence", "id"]

    def __str__(self):
        return f"{self.product_id} × {self.quantity}"


class LooseDeliveryReturn(CompanyScopedModel):
    """Goods of a delivery note (one without an invoice) that came back: they return to the
    store they left, like a sale return but with no invoice and no money."""

    number = models.CharField(max_length=40, blank=True, db_index=True)
    date = models.DateField(db_index=True)
    delivery = models.ForeignKey(
        LooseDeliveryNote, on_delete=models.CASCADE, related_name="returns"
    )
    note = models.TextField(blank=True)
    journal_entry = models.ForeignKey(
        "accounting.JournalEntry",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ["date", "id"]

    def __str__(self):
        return self.number


class LooseDeliveryReturnLine(models.Model):
    delivery_return = models.ForeignKey(
        LooseDeliveryReturn, on_delete=models.CASCADE, related_name="lines"
    )
    line = models.ForeignKey(LooseDeliveryLine, on_delete=models.CASCADE, related_name="returns")
    quantity = QuantityField()

    def __str__(self):
        return f"{self.line_id} × {self.quantity}"


class Receipt(CompanyScopedModel):
    """Money received from a customer, allocated to invoices. Anything unallocated is held as a
    customer advance (down payment) and can be allocated to invoices later."""

    class Method(models.TextChoices):
        CASH = "cash", _("Cash")
        KNET = "knet", _("KNET")
        CARD = "card", _("Card")
        BANK = "bank_transfer", _("Bank transfer")
        CHEQUE = "cheque", _("Cheque")
        LINK = "link", _("Payment link")
        GIFT = "gift_card", _("Gift card")

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        POSTED = "posted", _("Posted")

    number = models.CharField(max_length=40, blank=True, db_index=True)
    date = models.DateField(db_index=True)
    branch = models.ForeignKey("organization.Branch", on_delete=models.PROTECT, related_name="+")
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="+")
    method = models.CharField(max_length=15, choices=Method.choices, default=Method.CASH)
    journal = models.ForeignKey(
        "accounting.Journal",
        on_delete=models.PROTECT,
        related_name="+",
        help_text=_("Cash or bank journal the money goes into."),
    )
    reference = models.CharField(
        max_length=100, blank=True, help_text=_("Cheque or transaction number.")
    )
    currency = models.ForeignKey(
        "organization.Currency", on_delete=models.PROTECT, related_name="+"
    )
    exchange_rate = RateField(default=1)
    amount = MoneyField()
    allocated_amount = MoneyField()
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    journal_entry = models.ForeignKey(
        "accounting.JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        editable=False,
    )
    posted_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [models.Index(fields=["company", "status", "date"])]

    def __str__(self):
        return self.number or f"Draft receipt #{self.pk}"

    @property
    def unallocated_amount(self) -> Decimal:
        return self.amount - self.allocated_amount


class ReceiptAllocation(models.Model):
    receipt = models.ForeignKey(Receipt, on_delete=models.CASCADE, related_name="allocations")
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="allocations")
    amount = MoneyField()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["receipt", "invoice"], name="uniq_receipt_invoice")
        ]

    def __str__(self):
        return f"{self.receipt_id} → {self.invoice_id}: {self.amount}"


class CreditNote(SalesDocumentMixin, CompanyScopedModel):
    """A return or a price correction against a posted invoice."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        POSTED = "posted", _("Posted")

    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="credit_notes")
    warehouse = models.ForeignKey(
        "organization.Warehouse",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("Where returned goods go back into stock."),
    )
    reason = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    journal_entry = models.ForeignKey(
        "accounting.JournalEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        editable=False,
    )
    posted_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return self.number or f"Draft return #{self.pk}"


class CreditNoteLine(SalesLineMixin):
    credit_note = models.ForeignKey(CreditNote, on_delete=models.CASCADE, related_name="lines")
    invoice_line = models.ForeignKey(InvoiceLine, on_delete=models.PROTECT, related_name="credits")
    restock = models.BooleanField(
        default=True, help_text=_("Goods came back: put them into Returned stock.")
    )

    def __str__(self):
        return f"{self.product_id} × {self.quantity}"
