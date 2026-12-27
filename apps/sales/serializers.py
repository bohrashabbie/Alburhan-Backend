from decimal import Decimal

from django.db import transaction
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.catalog.models import Product
from apps.catalog.services import spec_text
from apps.core.fields import PercentSerializerField, round_money
from apps.core.images import image_url
from apps.organization.models import Warehouse
from apps.organization.services import currency_decimals

from .models import (
    CreditNote,
    CreditNoteLine,
    DeliveryLine,
    DeliveryNote,
    Invoice,
    InvoiceLine,
    LooseDeliveryLine,
    LooseDeliveryNote,
    Quotation,
    QuotationLine,
    Receipt,
    ReceiptAllocation,
    SalesSettings,
)
from .services import SalesError, delivery_status, document_rate, line_parts, recompute

AUDIT_FIELDS = ["created_at", "updated_at", "created_by", "updated_by"]
ZERO = Decimal("0")


def _same_company(value, company, field):
    if value is not None and company is not None and value.company_id != company.pk:
        raise serializers.ValidationError({field: "Choose one from the same company."})


class SalesSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = SalesSettings
        exclude = ["created_by", "updated_by"]
        read_only_fields = ["company", "created_at", "updated_at"]


# --- Lines -------------------------------------------------------------------------------------


class LineSerializerBase(serializers.ModelSerializer):
    discount_percent = PercentSerializerField(required=False, default=ZERO)
    sku = serializers.CharField(source="product.sku", read_only=True)
    product_name = serializers.CharField(source="product.name", read_only=True)
    uom = serializers.CharField(source="product.uom.code", read_only=True)
    product_type = serializers.CharField(source="product.product_type", read_only=True)
    category_name = serializers.CharField(
        source="product.category.name", read_only=True, default=None
    )
    # Receipts print the Arabic name; Arabic family name when the product has none.
    product_name_ar = serializers.CharField(source="product.name_ar", read_only=True, default="")
    category_name_ar = serializers.CharField(
        source="product.category.name_ar", read_only=True, default=""
    )
    # Shown on printed quotations next to each line.
    product_image = serializers.SerializerMethodField()

    def get_product_image(self, line) -> str | None:
        return image_url(line.product, "image") if line.product_id else None

    LINE_FIELDS = [
        "id",
        "product",
        "sku",
        "product_name",
        "product_name_ar",
        "uom",
        "product_type",
        "category_name",
        "category_name_ar",
        "product_image",
        "description",
        "quantity",
        "unit_price",
        "discount_percent",
        "tax_rate",
        "net_amount",
        "tax_amount",
        "total_amount",
        "boq_line",
    ]
    READ_ONLY = ["id", "net_amount", "tax_amount", "total_amount"]


LINE_STORE_FIELDS = ["warehouse", "warehouse_name", "more_stores", "from_stores"]


class LineStoresMixin(serializers.Serializer):
    """The stores chosen for one line. `more_stores` is what other stores add when `warehouse`
    hasn't enough; `from_stores` lists them all by name, for reading."""

    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True, default=None)
    from_stores = serializers.SerializerMethodField()

    @extend_schema_field({"type": "array", "items": {"type": "object"}})
    def get_from_stores(self, line) -> list:
        if not line.warehouse_id:
            return []
        return [
            {"warehouse": store.pk, "name": store.name, "quantity": str(quantity)}
            for store, quantity in line_parts(line)
        ]


def check_more_stores(line: dict, company, quantity: Decimal) -> list:
    """The other stores of a line as they are kept, or a ValidationError with the reason."""
    from apps.organization.models import Warehouse

    rows = line.get("more_stores") or []
    if not rows:
        return []
    if line.get("warehouse") is None:
        raise serializers.ValidationError("choose the first store.")
    used, kept, total = {line["warehouse"].pk}, [], ZERO
    for row in rows if isinstance(rows, list) else [None]:
        try:
            store, part = int(row["warehouse"]), Decimal(str(row["quantity"]))
        except (TypeError, KeyError, ValueError, ArithmeticError):
            raise serializers.ValidationError("choose each store and its quantity.") from None
        if store in used:
            raise serializers.ValidationError("each store can be chosen once.")
        if not part.is_finite() or part <= 0:
            raise serializers.ValidationError("the quantity from each store must be positive.")
        if not line["product"].uom.allow_decimal and part != part.to_integral_value():
            raise serializers.ValidationError("the quantity from each store must be whole.")
        used.add(store)
        total += part
        kept.append({"warehouse": store, "quantity": str(part)})
    if Warehouse.objects.filter(pk__in=used, company=company).count() != len(used):
        raise serializers.ValidationError("choose a store of the same company.")
    if total >= quantity:
        raise serializers.ValidationError("the other stores give more than the line needs.")
    return kept


class QuotationLineSerializer(LineStoresMixin, LineSerializerBase):
    # The full specification, printed under the code on Al-Burhan's quotation layout.
    product_spec = serializers.SerializerMethodField()

    def get_product_spec(self, line) -> str:
        return spec_text(line.product) if line.product_id else ""

    class Meta:
        model = QuotationLine
        fields = LineSerializerBase.LINE_FIELDS + ["product_spec", *LINE_STORE_FIELDS]
        read_only_fields = LineSerializerBase.READ_ONLY


class InvoiceLineSerializer(LineStoresMixin, LineSerializerBase):
    # Which store each part of the line was (or is to be) taken from: one entry per delivery
    # note. A till sale split over several stores has one delivery note per store.
    taken_from = serializers.SerializerMethodField()
    # What was typed on the line itself; `discount_percent` also carries the invoice discount.
    line_discount_percent = serializers.SerializerMethodField()

    def get_line_discount_percent(self, line) -> str:
        own = line.own_discount_percent
        return str(line.discount_percent if own is None else own)

    class Meta:
        model = InvoiceLine
        fields = LineSerializerBase.LINE_FIELDS + [
            *LINE_STORE_FIELDS,
            "line_discount_percent",
            "delivered_quantity",
            "returned_quantity",
            "taken_from",
        ]
        read_only_fields = LineSerializerBase.READ_ONLY + [
            "delivered_quantity",
            "returned_quantity",
            "taken_from",
        ]

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "warehouse": {"type": "integer"},
                    "warehouse_name": {"type": "string"},
                    "warehouse_name_ar": {"type": "string"},
                    "quantity": {"type": "string"},
                    "delivery": {"type": "integer"},
                    "delivery_number": {"type": "string"},
                    "delivery_date": {"type": "string"},
                    "status": {"type": "string"},
                },
            },
        }
    )
    def get_taken_from(self, line) -> list[dict]:
        if not line.pk:
            return []
        return [
            {
                "warehouse": dl.delivery.warehouse_id,
                "warehouse_name": dl.delivery.warehouse.name,
                "warehouse_name_ar": dl.delivery.warehouse.name_ar,
                "quantity": str(dl.quantity),
                "delivery": dl.delivery_id,
                "delivery_number": dl.delivery.number,
                "delivery_date": dl.delivery.date.isoformat(),
                "status": dl.delivery.status,
            }
            for dl in line.deliveries.all()
        ]


class CreditNoteLineSerializer(LineSerializerBase):
    class Meta:
        model = CreditNoteLine
        fields = LineSerializerBase.LINE_FIELDS + ["invoice_line", "restock"]
        read_only_fields = LineSerializerBase.READ_ONLY


# --- Documents with sold lines -------------------------------------------------------------------


class SalesDocumentSerializer(serializers.ModelSerializer):
    """Shared validation for quotations, invoices and credit notes: company consistency, line
    rules, discount ceiling, exchange rate, and computed totals."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    customer_phone = serializers.SerializerMethodField()
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    # Printed at the foot of receipts.
    branch_address = serializers.CharField(source="branch.address", read_only=True)
    branch_phone = serializers.CharField(source="branch.phone", read_only=True)
    project_name = serializers.CharField(source="project.name", read_only=True, default=None)
    salesperson_name = serializers.SerializerMethodField()

    def get_customer_phone(self, doc) -> str:
        customer = doc.customer
        return customer.mobile or customer.phone or ""

    line_model = None
    line_parent = ""

    def get_salesperson_name(self, doc) -> str | None:
        person = doc.salesperson
        return f"{person.first_name} {person.last_name}".strip() or person.email if person else None

    def _check_editable(self):
        if self.instance and self.instance.status != "draft":
            raise serializers.ValidationError("Only drafts can be changed.")

    def validate(self, attrs):
        self._check_editable()
        get = lambda name: attrs.get(name, getattr(self.instance, name, None))  # noqa: E731
        company = get("company")
        if self.instance and "company" in attrs and attrs["company"] != self.instance.company:
            raise serializers.ValidationError(
                {"company": "A document cannot move to another company."}
            )
        for field in ("branch", "customer", "warehouse", "price_list", "project", "work_order"):
            if field in attrs or hasattr(self.instance, field):
                _same_company(get(field), company, field)
        salesperson = get("salesperson")
        if salesperson and company.pk not in salesperson.allowed_company_ids():
            raise serializers.ValidationError(
                {"salesperson": "This person has no role in the company."}
            )

        currency = get("currency")
        on_date = get("date")
        if currency is not None and ("currency" in attrs or "date" in attrs or not self.instance):
            if not attrs.get("exchange_rate"):
                try:
                    attrs["exchange_rate"] = document_rate(company, currency.code, on_date)
                except SalesError as exc:
                    raise serializers.ValidationError({"exchange_rate": exc.message}) from exc
        if currency is not None and currency.code == company.currency_id:
            attrs["exchange_rate"] = Decimal(1)

        for number, line in enumerate(attrs.get("lines") or [], start=1):
            where = f"Line {number}"
            product: Product = line["product"]
            if not product.is_active:
                raise serializers.ValidationError({"lines": f"{where}: {product.sku} is inactive."})
            store = line.get("warehouse")
            if store is not None and store.company_id != company.pk:
                raise serializers.ValidationError(
                    {"lines": f"{where}: choose a store of the same company."}
                )
            quantity = line.get("quantity", Decimal(1))
            if quantity <= 0:
                raise serializers.ValidationError({"lines": f"{where}: quantity must be positive."})
            if "more_stores" in line:
                try:
                    line["more_stores"] = check_more_stores(line, company, quantity)
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError(
                        {"lines": f"{where}: {exc.detail[0]}"}
                    ) from None
            if not product.uom.allow_decimal and quantity != quantity.to_integral_value():
                if "restock" in line:
                    # A return: part of a piece can be given back as money (a price correction),
                    # but only whole pieces go back on the shelf.
                    if line["restock"]:
                        raise serializers.ValidationError(
                            {
                                "lines": f"{where}: {product.name} goes back to stock in whole "
                                f"{product.uom.code} (1, 2, 3…). To give back money only, untick "
                                "Return to stock."
                            }
                        )
                else:
                    raise serializers.ValidationError(
                        {"lines": f"{where}: {product.sku} is sold in whole {product.uom.code}."}
                    )
            if (line.get("unit_price") or ZERO) < 0:
                raise serializers.ValidationError(
                    {"lines": f"{where}: the price can't be negative."}
                )
            discount = line.get("discount_percent") or ZERO
            if discount < 0 or discount > 100:
                raise serializers.ValidationError(
                    {"lines": f"{where}: discount must be between 0 and 100%."}
                )
            tax = line.get("tax_rate") or ZERO
            if tax < 0 or tax > 100:
                raise serializers.ValidationError(
                    {"lines": f"{where}: VAT must be between 0 and 100%."}
                )
        return attrs

    def _save_lines(self, document, lines):
        document.lines.all().delete()
        objects = [
            self.line_model(**{self.line_parent: document}, sequence=index, **line)
            for index, line in enumerate(lines)
        ]
        recompute(document, objects)
        self.line_model.objects.bulk_create(objects)
        document.save(update_fields=["subtotal", "tax_total", "total", "updated_at"])

    def _save_with_terms(self, document, lines, kind, value, shipping):
        """Lines come in with their own discount. The invoice discount is spread over them (so
        every line, return and report carries its share) and the delivery charge is one more
        line. What was typed is remembered so the invoice can be edited again."""
        from apps.pos.services import SHIPPING_SKU, shipping_product

        model, parent = self.line_model, self.line_parent
        remembers = model is InvoiceLine
        goods = [ln for ln in lines if ln["product"].sku != SHIPPING_SKU]
        charges = [ln for ln in lines if ln["product"].sku == SHIPPING_SKU]
        decimals = currency_decimals(document.currency_id)
        hundred = Decimal(100)
        gross = [ln.get("quantity", Decimal(1)) * (ln.get("unit_price") or ZERO) for ln in goods]
        own = [ln.get("discount_percent") or ZERO for ln in goods]
        base = [
            round_money(g * (hundred - o) / hundred, decimals)
            for g, o in zip(gross, own, strict=True)
        ]
        whole = sum(base, ZERO)
        value = value or ZERO
        if kind == "percent":
            off = round_money(whole * value / hundred, decimals)
        else:
            off = round_money(value, decimals)
        if off > whole:
            raise serializers.ValidationError(
                {"order_discount_value": f"The discount can't be more than {whole}."}
            )
        shares = [round_money(off * b / whole, decimals) if whole else ZERO for b in base]
        if off and base:
            # Rounding leaves a few fils over: they go on the biggest line.
            biggest = max(range(len(base)), key=lambda i: base[i])
            shares[biggest] += off - sum(shares, ZERO)
        document.lines.all().delete()
        objects = []
        for index, line in enumerate(goods):
            row = model(**{parent: document}, sequence=index, **line)
            if off:
                if remembers:
                    row.own_discount_percent = own[index]
                if gross[index]:
                    left = base[index] - shares[index]
                    row.discount_percent = (hundred - left * hundred / gross[index]).quantize(
                        Decimal("0.000001")
                    )
            objects.append(row)
        if shipping is None:
            objects += [
                model(**{parent: document}, sequence=len(objects) + i, **ln)
                for i, ln in enumerate(charges)
            ]
        elif shipping > 0:
            user = getattr(self.context.get("request"), "user", None)
            objects.append(
                model(
                    **{parent: document},
                    product=shipping_product(user),
                    description="Shipping",
                    quantity=Decimal(1),
                    unit_price=shipping,
                    discount_percent=ZERO,
                    tax_rate=max((ln.get("tax_rate") or ZERO for ln in goods), default=ZERO),
                    sequence=len(objects),
                )
            )
        recompute(document, objects)
        model.objects.bulk_create(objects)
        document.save(update_fields=["subtotal", "tax_total", "total", "updated_at"])
        return off

    def get_delivery_status(self, invoice) -> str:
        return delivery_status(invoice)

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop("lines", [])
        document = super().create(validated_data)
        self._save_lines(document, lines)
        return document

    @transaction.atomic
    def update(self, instance, validated_data):
        lines = validated_data.pop("lines", None)
        document = super().update(instance, validated_data)
        if lines is not None:
            self._save_lines(document, lines)
        else:
            recompute(document, list(document.lines.all()))
            document.save(update_fields=["subtotal", "tax_total", "total", "updated_at"])
        return document


HEADER_FIELDS = [
    "id",
    "company",
    "number",
    "date",
    "branch",
    "branch_name",
    "branch_address",
    "branch_phone",
    "customer",
    "customer_name",
    "customer_phone",
    "salesperson",
    "salesperson_name",
    "currency",
    "exchange_rate",
    "reference",
    "project",
    "project_name",
    "notes",
    "subtotal",
    "tax_total",
    "total",
    "status",
]
HEADER_READ_ONLY = ["number", "subtotal", "tax_total", "total", "status", *AUDIT_FIELDS]


class QuotationSerializer(SalesDocumentSerializer):
    line_model = QuotationLine
    line_parent = "quotation"
    lines = QuotationLineSerializer(many=True)
    prepared_by_name = serializers.SerializerMethodField()
    attention = serializers.SerializerMethodField()
    photos = serializers.SerializerMethodField()

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "url": {"type": "string"},
                    "pdf_name": {"type": "string"},
                },
            },
        }
    )
    def get_photos(self, doc) -> list:
        """For the staff's reference only: never on the printed quotation or its Excel file."""
        return [
            {"id": photo.pk, "url": photo.image.url, "pdf_name": photo.pdf_name}
            for photo in doc.photos.all()
        ]

    def get_prepared_by_name(self, doc) -> str | None:
        person = doc.created_by
        return f"{person.first_name} {person.last_name}".strip() or person.email if person else None

    def get_attention(self, doc) -> str:
        """The customer's main contact person, printed as "Attention to"."""
        contacts = [c for c in doc.customer.contacts.all() if c.is_primary]
        return contacts[0].name if contacts else ""

    # A dummy bill made from an invoice's Edit screen carries its discount and delivery charge:
    # they are worked into the lines and not kept apart.
    order_discount_type = serializers.ChoiceField(
        choices=["flat", "percent"], required=False, write_only=True
    )
    order_discount_value = serializers.DecimalField(
        max_digits=18, decimal_places=6, required=False, min_value=ZERO, write_only=True
    )
    shipping = serializers.DecimalField(
        max_digits=18, decimal_places=3, required=False, min_value=ZERO, write_only=True
    )

    def _check_editable(self):
        """A quotation books nothing, so it is corrected until it is invoiced or cancelled."""
        doc = self.instance
        if doc and doc.status not in ("draft", "sent", "accepted"):
            raise serializers.ValidationError(
                "A quotation that is invoiced or cancelled can't be changed."
            )
        # Sent with `reserve_at`, the reservation is made again for the changed lines.
        if (
            doc
            and doc.frozen_warehouse_id
            and "lines" in self.initial_data
            and "reserve_at" not in self.initial_data
        ):
            raise serializers.ValidationError(
                "Stock is held for this quotation. Release the stock, then change it."
            )

    def _terms(self, validated_data):
        self._kind = validated_data.pop("order_discount_type", "flat")
        self._value = validated_data.pop("order_discount_value", ZERO)
        self._shipping = validated_data.pop("shipping", None)

    def create(self, validated_data):
        self._terms(validated_data)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        self._terms(validated_data)
        return super().update(instance, validated_data)

    def _save_lines(self, document, lines):
        if self._value or self._shipping is not None:
            self._save_with_terms(document, lines, self._kind, self._value, self._shipping)
        else:
            super()._save_lines(document, lines)

    invoice_number = serializers.CharField(source="invoice.number", read_only=True, default=None)
    frozen_warehouse_name = serializers.CharField(
        source="frozen_warehouse.name", read_only=True, default=None
    )

    class Meta:
        model = Quotation
        fields = HEADER_FIELDS + [
            "order_discount_type",
            "order_discount_value",
            "shipping",
            "valid_until",
            "is_proforma",
            "frozen_warehouse",
            "frozen_warehouse_name",
            "price_list",
            "sent_at",
            "invoice",
            "invoice_number",
            "prepared_by_name",
            "attention",
            "photos",
            "lines",
            *AUDIT_FIELDS,
        ]
        read_only_fields = HEADER_READ_ONLY + ["sent_at", "invoice", "frozen_warehouse"]
        extra_kwargs = {"exchange_rate": {"required": False}}


class InvoiceSerializer(SalesDocumentSerializer):
    line_model = InvoiceLine
    line_parent = "invoice"
    lines = InvoiceLineSerializer(many=True)
    amount_due = serializers.SerializerMethodField()
    delivery_status = serializers.SerializerMethodField()
    quotation_number = serializers.CharField(
        source="quotation.number", read_only=True, default=None
    )
    journal_number = serializers.CharField(
        source="journal_entry.number", read_only=True, default=None
    )
    frozen_warehouse_name = serializers.CharField(
        source="frozen_warehouse.name", read_only=True, default=None
    )
    # The delivery charge. It is kept as a line of the "Shipping" product, as the till does.
    shipping = serializers.DecimalField(
        max_digits=18, decimal_places=3, required=False, min_value=ZERO, write_only=True
    )

    class Meta:
        model = Invoice
        fields = HEADER_FIELDS + [
            "order_discount_type",
            "order_discount_value",
            "order_discount",
            "shipping",
            "staff_note",
            "due_date",
            "warehouse",
            "frozen_warehouse",
            "frozen_warehouse_name",
            "work_order",
            "amount_paid",
            "amount_credited",
            "amount_due",
            "delivery_status",
            "quotation_number",
            "journal_entry",
            "journal_number",
            "posted_at",
            "cancelled_at",
            "lines",
            *AUDIT_FIELDS,
        ]
        read_only_fields = HEADER_READ_ONLY + [
            "order_discount",
            "frozen_warehouse",
            "amount_paid",
            "amount_credited",
            "journal_entry",
            "posted_at",
            "cancelled_at",
        ]
        extra_kwargs = {"exchange_rate": {"required": False}}

    def get_amount_due(self, invoice) -> str:
        return str(invoice.amount_due)

    def to_representation(self, invoice):
        data = super().to_representation(invoice)
        from apps.pos.services import SHIPPING_SKU

        charge = sum(
            (ln.net_amount for ln in invoice.lines.all() if ln.product.sku == SHIPPING_SKU), ZERO
        )
        data["shipping"] = str(charge)
        if not data.get("staff_note"):
            sale = getattr(invoice, "pos_sale", None)
            data["staff_note"] = sale.staff_note if sale else ""
        return data

    def validate(self, attrs):
        attrs = super().validate(attrs)
        value = attrs.get("order_discount_value")
        kind = attrs.get(
            "order_discount_type", getattr(self.instance, "order_discount_type", "flat")
        )
        if value is not None and (value < 0 or (kind == "percent" and value > 100)):
            raise serializers.ValidationError(
                {"order_discount_value": "The discount can't be below zero or above the total."}
            )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        self._shipping = validated_data.pop("shipping", None)
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        self._shipping = validated_data.pop("shipping", None)
        terms = {"order_discount_type", "order_discount_value"} & set(validated_data)
        if "lines" not in validated_data and (terms or self._shipping is not None):
            # Only the discount or the delivery charge changed: the lines are worked out again.
            validated_data["lines"] = [
                {
                    "product": ln.product,
                    "description": ln.description,
                    "quantity": ln.quantity,
                    "unit_price": ln.unit_price,
                    "discount_percent": ln.discount_percent
                    if ln.own_discount_percent is None
                    else ln.own_discount_percent,
                    "tax_rate": ln.tax_rate,
                    "boq_line": ln.boq_line,
                }
                for ln in instance.lines.select_related("product")
            ]
        return super().update(instance, validated_data)

    def _save_lines(self, document, lines):
        document.order_discount = self._save_with_terms(
            document,
            lines,
            document.order_discount_type,
            document.order_discount_value,
            getattr(self, "_shipping", None),
        )
        document.save(update_fields=["order_discount"])


class CreditNoteSerializer(SalesDocumentSerializer):
    line_model = CreditNoteLine
    line_parent = "credit_note"
    lines = CreditNoteLineSerializer(many=True)
    invoice_number = serializers.CharField(source="invoice.number", read_only=True)
    journal_number = serializers.CharField(
        source="journal_entry.number", read_only=True, default=None
    )

    class Meta:
        model = CreditNote
        fields = HEADER_FIELDS + [
            "invoice",
            "invoice_number",
            "warehouse",
            "reason",
            "journal_entry",
            "journal_number",
            "posted_at",
            "lines",
            *AUDIT_FIELDS,
        ]
        read_only_fields = HEADER_READ_ONLY + ["journal_entry", "posted_at"]
        extra_kwargs = {"exchange_rate": {"required": False}}

    def validate(self, attrs):
        attrs = super().validate(attrs)
        invoice = attrs.get("invoice", getattr(self.instance, "invoice", None))
        if invoice is not None:
            if invoice.status in (Invoice.Status.DRAFT, Invoice.Status.CANCELLED):
                raise serializers.ValidationError({"invoice": "Choose a posted invoice."})
            for key in ("customer", "currency", "branch"):
                attrs.setdefault(key, getattr(invoice, key))
            if attrs.get("customer") != invoice.customer:
                raise serializers.ValidationError(
                    {"customer": "The customer must match the invoice."}
                )
            for number, line in enumerate(attrs.get("lines") or [], start=1):
                if line["invoice_line"].invoice_id != invoice.pk:
                    raise serializers.ValidationError(
                        {"lines": f"Line {number}: not a line of this invoice."}
                    )
                if line["product"] != line["invoice_line"].product:
                    raise serializers.ValidationError(
                        {"lines": f"Line {number}: product must match the invoice line."}
                    )
        return attrs


# --- Deliveries ---------------------------------------------------------------------------------


class DeliveryLineSerializer(serializers.ModelSerializer):
    product = serializers.IntegerField(source="invoice_line.product_id", read_only=True)
    sku = serializers.CharField(source="invoice_line.product.sku", read_only=True)
    product_name = serializers.CharField(source="invoice_line.product.name", read_only=True)
    uom = serializers.CharField(source="invoice_line.product.uom.code", read_only=True)
    category_name = serializers.CharField(
        source="invoice_line.product.category.name", read_only=True, default=None
    )
    ordered_quantity = serializers.DecimalField(
        source="invoice_line.quantity", max_digits=18, decimal_places=4, read_only=True
    )
    delivered_before = serializers.DecimalField(
        source="invoice_line.delivered_quantity", max_digits=18, decimal_places=4, read_only=True
    )

    class Meta:
        model = DeliveryLine
        fields = [
            "product",
            "id",
            "invoice_line",
            "sku",
            "product_name",
            "uom",
            "category_name",
            "ordered_quantity",
            "delivered_before",
            "quantity",
        ]
        read_only_fields = ["id"]


class DeliveryNoteSerializer(serializers.ModelSerializer):
    lines = DeliveryLineSerializer(many=True)
    invoice_number = serializers.CharField(source="invoice.number", read_only=True)
    customer_name = serializers.CharField(source="invoice.customer.name", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    journal_number = serializers.CharField(
        source="journal_entry.number", read_only=True, default=None
    )

    # For the printed delivery note.
    invoice_date = serializers.DateField(source="invoice.date", read_only=True)
    customer_phone = serializers.SerializerMethodField()
    project_name = serializers.CharField(
        source="invoice.project.name", read_only=True, default=None
    )
    prepared_by_name = serializers.SerializerMethodField()

    def get_customer_phone(self, note) -> str:
        customer = note.invoice.customer
        return customer.mobile or customer.phone or ""

    def get_prepared_by_name(self, note) -> str | None:
        user = note.created_by
        return (user.get_full_name() or user.username) if user else None

    class Meta:
        model = DeliveryNote
        fields = [
            "id",
            "company",
            "number",
            "date",
            "invoice",
            "invoice_number",
            "invoice_date",
            "customer_name",
            "customer_phone",
            "project_name",
            "prepared_by_name",
            "warehouse",
            "warehouse_name",
            "delivered_to",
            "address",
            "driver",
            "notes",
            "status",
            "scheduled_date",
            "scheduled_time",
            "schedule_status",
            "schedule_note",
            "journal_entry",
            "journal_number",
            "posted_at",
            "lines",
            *AUDIT_FIELDS,
        ]
        read_only_fields = [
            "number",
            "status",
            "scheduled_date",
            "scheduled_time",
            "schedule_status",
            "schedule_note",
            "journal_entry",
            "posted_at",
            *AUDIT_FIELDS,
        ]

    def validate(self, attrs):
        if self.instance and self.instance.status != DeliveryNote.Status.DRAFT:
            raise serializers.ValidationError("Posted delivery notes can't be changed.")
        get = lambda name: attrs.get(name, getattr(self.instance, name, None))  # noqa: E731
        company, invoice, warehouse = get("company"), get("invoice"), get("warehouse")
        _same_company(invoice, company, "invoice")
        _same_company(warehouse, company, "warehouse")
        if invoice is not None and invoice.status in (
            Invoice.Status.DRAFT,
            Invoice.Status.CANCELLED,
        ):
            raise serializers.ValidationError({"invoice": "Post the invoice first."})
        seen = set()
        for number, line in enumerate(attrs.get("lines") or [], start=1):
            if invoice is not None and line["invoice_line"].invoice_id != invoice.pk:
                raise serializers.ValidationError(
                    {"lines": f"Line {number}: not a line of this invoice."}
                )
            if line["quantity"] <= 0:
                raise serializers.ValidationError(
                    {"lines": f"Line {number}: quantity must be positive."}
                )
            if line["invoice_line"].pk in seen:
                raise serializers.ValidationError({"lines": f"Line {number}: listed twice."})
            seen.add(line["invoice_line"].pk)
        return attrs

    def _save_lines(self, delivery, lines):
        delivery.lines.all().delete()
        DeliveryLine.objects.bulk_create(
            [DeliveryLine(delivery=delivery, **line) for line in lines]
        )

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop("lines", [])
        delivery = super().create(validated_data)
        self._save_lines(delivery, lines)
        return delivery

    @transaction.atomic
    def update(self, instance, validated_data):
        lines = validated_data.pop("lines", None)
        delivery = super().update(instance, validated_data)
        if lines is not None:
            self._save_lines(delivery, lines)
        return delivery


# --- Receipts -----------------------------------------------------------------------------------


class AllocationSerializer(serializers.ModelSerializer):
    invoice_number = serializers.CharField(source="invoice.number", read_only=True)
    invoice_total = serializers.DecimalField(
        source="invoice.total", max_digits=18, decimal_places=3, read_only=True
    )
    invoice_due = serializers.SerializerMethodField()

    class Meta:
        model = ReceiptAllocation
        fields = ["id", "invoice", "invoice_number", "invoice_total", "invoice_due", "amount"]
        read_only_fields = ["id"]

    def get_invoice_due(self, allocation) -> str:
        return str(allocation.invoice.amount_due)


class ReceiptSerializer(serializers.ModelSerializer):
    allocations = AllocationSerializer(many=True, required=False)
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    journal_code = serializers.CharField(source="journal.code", read_only=True)
    journal_number = serializers.CharField(
        source="journal_entry.number", read_only=True, default=None
    )
    unallocated_amount = serializers.SerializerMethodField()

    class Meta:
        model = Receipt
        fields = [
            "id",
            "company",
            "number",
            "date",
            "branch",
            "branch_name",
            "customer",
            "customer_name",
            "method",
            "journal",
            "journal_code",
            "reference",
            "currency",
            "exchange_rate",
            "amount",
            "allocated_amount",
            "unallocated_amount",
            "notes",
            "status",
            "journal_entry",
            "journal_number",
            "posted_at",
            "allocations",
            *AUDIT_FIELDS,
        ]
        read_only_fields = [
            "number",
            "allocated_amount",
            "status",
            "journal_entry",
            "posted_at",
            *AUDIT_FIELDS,
        ]
        extra_kwargs = {"exchange_rate": {"required": False}}

    def get_unallocated_amount(self, receipt) -> str:
        return str(receipt.unallocated_amount)

    def validate(self, attrs):
        if self.instance and self.instance.status != Receipt.Status.DRAFT:
            raise serializers.ValidationError("Posted receipts can't be changed.")
        get = lambda name: attrs.get(name, getattr(self.instance, name, None))  # noqa: E731
        company = get("company")
        for field in ("branch", "customer", "journal"):
            _same_company(get(field), company, field)
        journal = get("journal")
        if journal is not None and journal.journal_type not in ("cash", "bank"):
            raise serializers.ValidationError({"journal": "Choose a cash or bank journal."})
        if (get("amount") or ZERO) <= 0:
            raise serializers.ValidationError({"amount": "Enter the amount received."})
        currency = get("currency")
        if (
            currency is not None
            and ("currency" in attrs or "date" in attrs or not self.instance)
            and not attrs.get("exchange_rate")
        ):
            try:
                attrs["exchange_rate"] = document_rate(company, currency.code, get("date"))
            except SalesError as exc:
                raise serializers.ValidationError({"exchange_rate": exc.message}) from exc
        if currency is not None and currency.code == company.currency_id:
            attrs["exchange_rate"] = Decimal(1)
        total = ZERO
        seen = set()
        for number, allocation in enumerate(attrs.get("allocations") or [], start=1):
            invoice = allocation["invoice"]
            if invoice.customer_id != get("customer").pk:
                raise serializers.ValidationError(
                    {
                        "allocations": f"Line {number}: invoice {invoice.number} belongs to another customer."
                    }
                )
            if invoice.pk in seen:
                raise serializers.ValidationError(
                    {"allocations": f"Line {number}: invoice listed twice."}
                )
            seen.add(invoice.pk)
            if allocation["amount"] <= 0:
                raise serializers.ValidationError(
                    {"allocations": f"Line {number}: amount must be positive."}
                )
            total += allocation["amount"]
        if total > (get("amount") or ZERO):
            raise serializers.ValidationError(
                {"allocations": "Allocations exceed the amount received."}
            )
        return attrs

    def _save_allocations(self, receipt, allocations):
        receipt.allocations.all().delete()
        ReceiptAllocation.objects.bulk_create(
            [ReceiptAllocation(receipt=receipt, **item) for item in allocations]
        )

    @transaction.atomic
    def create(self, validated_data):
        allocations = validated_data.pop("allocations", [])
        receipt = super().create(validated_data)
        self._save_allocations(receipt, allocations)
        return receipt

    @transaction.atomic
    def update(self, instance, validated_data):
        allocations = validated_data.pop("allocations", None)
        receipt = super().update(instance, validated_data)
        if allocations is not None:
            self._save_allocations(receipt, allocations)
        return receipt


class DateSerializer(serializers.Serializer):
    date = serializers.DateField()


class DeliveryScheduleSerializer(serializers.ModelSerializer):
    """Plans when a delivery goes out. The warehouse's daily limit caps how many share a day."""

    class Meta:
        model = DeliveryNote
        fields = ["scheduled_date", "scheduled_time", "schedule_status", "schedule_note"]

    def validate(self, attrs):
        note = self.instance
        day = attrs.get("scheduled_date", note.scheduled_date)
        status = attrs.get("schedule_status", note.schedule_status)
        active = (DeliveryNote.ScheduleStatus.SCHEDULED, DeliveryNote.ScheduleStatus.OUT)
        if status in active and day is None:
            raise serializers.ValidationError({"scheduled_date": "Choose the delivery date."})
        limit = note.warehouse.daily_delivery_limit
        if status in active and limit is not None:
            taken = (
                DeliveryNote.objects.filter(
                    warehouse=note.warehouse, scheduled_date=day, schedule_status__in=active
                )
                .exclude(pk=note.pk)
                .count()
            )
            if taken >= limit:
                raise serializers.ValidationError(
                    {
                        "scheduled_date": f"{note.warehouse.name} already has {taken} deliveries "
                        f"on that day (limit {limit}). Choose another day."
                    }
                )
        return attrs


class FreezeSerializer(serializers.Serializer):
    warehouse = serializers.PrimaryKeyRelatedField(queryset=Warehouse.objects.all())


# --- Delivery notes without an invoice ----------------------------------------------------------


class LooseDeliveryLineSerializer(serializers.ModelSerializer):
    sku = serializers.CharField(source="product.sku", read_only=True)
    product_name = serializers.CharField(source="product.name", read_only=True)
    uom = serializers.CharField(source="product.uom.code", read_only=True)
    category_name = serializers.CharField(
        source="product.category.name", read_only=True, default=None
    )

    class Meta:
        model = LooseDeliveryLine
        fields = [
            "id",
            "product",
            "sku",
            "product_name",
            "uom",
            "category_name",
            "description",
            "quantity",
            "returned_quantity",
        ]
        read_only_fields = ["id", "returned_quantity"]


class LooseDeliveryNoteSerializer(serializers.ModelSerializer):
    lines = LooseDeliveryLineSerializer(many=True)
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    customer_phone = serializers.SerializerMethodField()
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    prepared_by_name = serializers.SerializerMethodField()
    returns = serializers.SerializerMethodField()

    def get_customer_phone(self, note) -> str:
        return note.customer.mobile or note.customer.phone or ""

    def get_prepared_by_name(self, note) -> str | None:
        user = note.created_by
        return (user.get_full_name() or user.username) if user else None

    def get_returns(self, note) -> list[dict]:
        return [
            {"id": back.pk, "number": back.number, "date": back.date.isoformat(), "note": back.note}
            for back in note.returns.all()
        ]

    class Meta:
        model = LooseDeliveryNote
        fields = [
            "id",
            "company",
            "number",
            "date",
            "reference",
            "branch",
            "branch_name",
            "warehouse",
            "warehouse_name",
            "customer",
            "customer_name",
            "customer_phone",
            "attention_to",
            "project",
            "address",
            "notes",
            "prepared_by_name",
            "returns",
            "from_old",
            "lines",
            *AUDIT_FIELDS,
        ]
        read_only_fields = ["number", "from_old", *AUDIT_FIELDS]

    def validate(self, attrs):
        get = lambda name: attrs.get(name, getattr(self.instance, name, None))  # noqa: E731
        if self.instance and "lines" in attrs and self.instance.returns.exists():
            raise serializers.ValidationError(
                {"lines": "Goods of this note were returned; its products can't be changed."}
            )
        company = get("company")
        for field in ("branch", "warehouse", "customer"):
            _same_company(get(field), company, field)
        lines = attrs.get("lines")
        if lines is not None and not lines:
            raise serializers.ValidationError({"lines": "Add at least one product."})
        for number, line in enumerate(lines or [], start=1):
            if line["quantity"] <= 0:
                raise serializers.ValidationError(
                    {"lines": f"Line {number}: quantity must be positive."}
                )
        return attrs

    def _save_lines(self, note, lines):
        note.lines.all().delete()
        LooseDeliveryLine.objects.bulk_create(
            [
                LooseDeliveryLine(delivery=note, sequence=index, **line)
                for index, line in enumerate(lines)
            ]
        )

    def _user(self):
        request = self.context.get("request")
        return getattr(request, "user", None)

    @transaction.atomic
    def create(self, validated_data):
        from apps.organization.services import next_document_number

        from .services import SalesError, issue_loose_delivery

        lines = validated_data.pop("lines", [])
        validated_data["number"] = next_document_number(
            validated_data["company"], "DNN", validated_data["date"]
        )
        note = super().create(validated_data)
        self._save_lines(note, lines)
        try:
            issue_loose_delivery(note, self._user())
        except SalesError as exc:
            raise serializers.ValidationError({exc.field or "detail": exc.message}) from exc
        return note

    @transaction.atomic
    def update(self, instance, validated_data):
        from .services import SalesError, issue_loose_delivery, take_back_loose_delivery

        lines = validated_data.pop("lines", None)
        validated_data.pop("company", None)
        if instance.returns.exists():  # the goods stay as they are; only the wording changes
            validated_data.pop("warehouse", None)
            validated_data.pop("date", None)
        # The goods come back as the note stood, then leave again as it now stands.
        moved = lines is not None or any(
            name in validated_data and validated_data[name] != getattr(instance, name)
            for name in ("warehouse", "date")
        )
        try:
            if moved:
                take_back_loose_delivery(
                    instance, self._user(), f"Delivery note {instance.number} changed"
                )
            note = super().update(instance, validated_data)
            if lines is not None:
                self._save_lines(note, lines)
            if moved and not note.from_old:
                issue_loose_delivery(note, self._user())
        except SalesError as exc:
            raise serializers.ValidationError({exc.field or "detail": exc.message}) from exc
        return note
