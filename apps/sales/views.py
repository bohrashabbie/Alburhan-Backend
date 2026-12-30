from decimal import Decimal

import django_filters
from django.db import transaction
from django.db.models import CharField, Prefetch, ProtectedError
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.dateparse import parse_date
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.access.services import is_company_admin
from apps.core.attachments import AttachmentsMixin
from apps.core.images import ImageUploadSerializer, check_pdf
from apps.core.permissions import ErpPermission
from apps.core.viewsets import (
    AuditedViewSetMixin,
    CompanyScopedModelViewSet,
    CompanyScopedViewSetMixin,
)
from apps.partners.models import Customer

from . import serializers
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
    QuotationPhoto,
    Receipt,
    ReceiptAllocation,
    SalesSettings,
)
from .services import (
    SalesError,
    cancel_invoice,
    close_after_change,
    convert_quotation,
    customer_balance,
    freeze_invoice,
    freeze_quotation,
    open_for_change,
    post_credit_note,
    post_delivery,
    post_invoice,
    post_receipt,
    refreeze_quotation,
    release_invoice_stock,
    release_quotation_stock,
    remove_invoice,
    send_quotation,
)

ZERO = Decimal(0)


def _raise(exc: SalesError):
    raise ValidationError({exc.field: exc.message} if exc.field else {"detail": exc.message})


class BranchDocumentViewSet(CompanyScopedModelViewSet):
    """Documents made at a branch (showroom): branch staff see their own branch's documents."""

    branch_lookup = "branch"
    branch_field = "branch"

    def perform_destroy(self, instance):
        if instance.status != "draft":
            raise ValidationError({"detail": "Only drafts can be deleted."})
        super().perform_destroy(instance)

    def _fresh(self, pk):
        return self.get_serializer(self.get_queryset().get(pk=pk)).data


class ReserveOnSaveMixin:
    """Quotations and invoices can reserve their stock in the same step as saving: send
    `reserve_at` (a warehouse id; empty lets the stock go; left out changes nothing). The
    document and its reservation are saved together or not at all."""

    reserve_permission: str
    reserve_stock = None
    release_stock = None

    def _reserve_at(self):
        """(asked, warehouse)"""
        if "reserve_at" not in self.request.data:
            return False, None
        value = self.request.data["reserve_at"]
        if value in (None, ""):
            return True, None
        data = serializers.FreezeSerializer(data={"warehouse": value})
        if not data.is_valid():
            raise ValidationError({"reserve_at": "Choose the store to reserve from."})
        return True, data.validated_data["warehouse"]

    def _apply_reservation(self, document):
        asked, warehouse = self._reserve_at()
        held = document.frozen_warehouse_id
        if not asked or (warehouse is None and held is None):
            return
        # Holding the changed quantities in the same store as before needs nothing extra.
        moved = held != (warehouse.pk if warehouse else None)
        if moved and not self.request.user.has_erp_permission(
            self.reserve_permission, document.company_id, document.branch_id
        ):
            raise PermissionDenied("You do not have permission to reserve stock.")
        try:
            if warehouse is None:
                type(self).release_stock(document, self.request.user)
            else:
                type(self).reserve_stock(document, warehouse, self.request.user)
        except SalesError as exc:
            raise ValidationError({"reserve_at": exc.message}) from exc
        document.refresh_from_db()

    @transaction.atomic
    def perform_create(self, serializer):
        super().perform_create(serializer)
        self._apply_reservation(serializer.instance)

    @transaction.atomic
    def perform_update(self, serializer):
        super().perform_update(serializer)
        self._apply_reservation(serializer.instance)


class DateRangeFilter(django_filters.FilterSet):
    date_from = django_filters.DateFilter(field_name="date", lookup_expr="gte")
    date_to = django_filters.DateFilter(field_name="date", lookup_expr="lte")


class QuotationFilter(DateRangeFilter):
    class Meta:
        model = Quotation
        fields = [
            "company",
            "branch",
            "customer",
            "status",
            "salesperson",
            "project",
            "is_proforma",
        ]


class QuotationViewSet(ReserveOnSaveMixin, BranchDocumentViewSet):
    queryset = Quotation.objects.select_related(
        "customer", "branch", "salesperson", "created_by", "invoice", "project", "frozen_warehouse"
    ).prefetch_related(
        "customer__contacts",
        Prefetch(
            "lines",
            queryset=QuotationLine.objects.select_related(
                "product", "product__uom", "product__category", "product__brand", "warehouse"
            ),
        ),
        "photos",
    )
    serializer_class = serializers.QuotationSerializer
    permission_resource = "sales.quotation"
    reserve_permission = "sales.quotation.freeze"
    reserve_stock = staticmethod(refreeze_quotation)
    release_stock = staticmethod(release_quotation_stock)
    action_permissions = {
        "send": "sales.quotation.update",
        "convert": ("sales.invoice.create", "sales.quotation.convert"),
        "cancel": "sales.quotation.update",
        "freeze": "sales.quotation.freeze",
        "history": "sales.quotation.view",
        "unfreeze": "sales.quotation.freeze",
        "xlsx": "sales.quotation.view",
        "outside_product": "sales.quotation.create",
        "add_photo": "sales.quotation.update",
        "remove_photo": "sales.quotation.update",
        "dummy": "sales.quotation.view",
    }
    filterset_class = QuotationFilter
    search_fields = [
        "number",
        "reference",
        "customer__name",
        "customer__code",
        "customer__mobile",
        "customer__phone",
    ]
    ordering_fields = ["date", "number", "total", "created_at"]

    def perform_destroy(self, instance):
        """The stock held for a draft is let go with it, and its photos leave the storage."""
        files = [photo.image for photo in instance.photos.all()]
        with transaction.atomic():
            release_quotation_stock(instance, self.request.user)
            super().perform_destroy(instance)
        for file in files:
            file.delete(save=False)

    @action(detail=False, methods=["get", "post"], url_path="outside-product")
    def outside_product(self, request):
        """GET ?list=categories|units: what the form offers. POST: a product being quoted that
        isn't in the catalogue yet (with a photo, if there is one). It joins the catalogue; no
        stock is booked, since nothing has been bought."""
        from apps.catalog.models import ProductCategory, UnitOfMeasure
        from apps.catalog.serializers import (
            ProductCategorySerializer,
            ProductSerializer,
            UnitOfMeasureSerializer,
        )
        from apps.inventory.serializers import OutsideProductSerializer
        from apps.inventory.services import StockError, register_manual_product

        if request.method == "GET":
            units = request.query_params.get("list") == "units"
            model, serializer = (
                (UnitOfMeasure, UnitOfMeasureSerializer)
                if units
                else (ProductCategory, ProductCategorySerializer)
            )
            rows = serializer(
                model.objects.filter(is_active=True), many=True, context={"request": request}
            ).data
            return Response({"count": len(rows), "next": None, "previous": None, "results": rows})
        data = OutsideProductSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                product, _ = register_manual_product(
                    request.user, data.validated_data, source="a quotation"
                )
        except StockError as exc:
            raise ValidationError({exc.field or "detail": exc.message}) from exc
        return Response(
            {"product": ProductSerializer(product, context={"request": request}).data},
            status=status.HTTP_201_CREATED,
        )

    MAX_PHOTOS = 10

    @extend_schema(request=ImageUploadSerializer)
    @action(detail=True, methods=["post"], url_path="photos")
    def add_photo(self, request, pk=None):
        """Keep a photo (multipart `image`) or a PDF (`file`) with the quotation, for reference
        only."""
        quotation = self.get_object()
        pdf = request.FILES.get("file")
        if pdf is not None:
            file, name = check_pdf(pdf), pdf.name[-200:]
        else:
            upload = ImageUploadSerializer(data=request.data)
            upload.is_valid(raise_exception=True)
            file, name = upload.validated_data["image"], ""
        if quotation.photos.count() >= self.MAX_PHOTOS:
            raise ValidationError(
                {"image": f"A quotation can have at most {self.MAX_PHOTOS} photos and PDFs."}
            )
        QuotationPhoto.objects.create(
            quotation=quotation, image=file, pdf_name=name, created_by=request.user
        )
        return Response(self._fresh(pk), status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["delete"], url_path=r"photos/(?P<photo_id>\d+)")
    def remove_photo(self, request, pk=None, photo_id=None):
        photo = self.get_object().photos.filter(pk=photo_id).first()
        if photo is None:
            raise NotFound("This file is no longer there.")
        file = photo.image
        photo.delete()
        file.delete(save=False)
        return Response(self._fresh(pk))

    @action(detail=False, methods=["get"], url_path="dummy")
    def dummy(self, request):
        """The Dummy Invoice list as the previous system showed it: dummy bills made here and
        the previous system's together, newest first. A dummy bill carries the number of the
        invoice it was made from (its reference), and shows that invoice's payment."""
        from datetime import date as date_type

        from apps.access.services import companies_with
        from apps.organization.models import Company, Warehouse
        from apps.reports.models import LegacyDocument

        params = request.query_params
        company = Company.objects.filter(pk=params.get("company") or 0).first()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        ours = self.filter_queryset(self.get_queryset()).filter(is_proforma=True)
        old = LegacyDocument.objects.filter(company=company, kind="dummy_sale")
        wide, branch_ids = request.user.permission_scope("sales.quotation.view")
        if not request.user.is_superuser and company.pk not in wide:
            if company.pk not in companies_with(request.user, "sales.quotation.view"):
                old = old.none()
            names = Warehouse.objects.filter(company=company, branch_id__in=branch_ids)
            old = old.filter(warehouse__in=names.values("name"))
        if params.get("branch"):
            names = Warehouse.objects.filter(company=company, branch_id=params["branch"])
            old = old.filter(warehouse__in=names.values("name"))
        term = (params.get("search") or "").strip()
        if term:
            from django.db.models import Q

            old = old.filter(
                Q(number__icontains=term)
                | Q(party__icontains=term)
                | Q(phone__icontains=term.replace(" ", ""))
            )
        if day := parse_date(params.get("date_from") or ""):
            old = old.filter(date__gte=day)
        if day := parse_date(params.get("date_to") or ""):
            old = old.filter(date__lte=day)
        wanted = (params.get("payment_status") or "").lower()
        if wanted:
            old = old.filter(payment_status__iexact=wanted)
        if params.get("status") or params.get("customer"):
            old = old.none()

        keys = [(row[0], 1, row[1]) for row in ours.order_by().values_list("date", "pk")]
        keys += [
            (row[0] or date_type(1900, 1, 1), 0, row[1])
            for row in old.order_by().values_list("date", "pk")
        ]
        try:
            page = max(int(params.get("page") or 1), 1)
            size = min(max(int(params.get("page_size") or 50), 1), 500)
        except ValueError:
            page, size = 1, 50
        picked = sorted(keys, reverse=True)[(page - 1) * size : page * size]
        new_rows = {
            row["id"]: row
            for row in self.get_serializer(
                self.queryset.filter(pk__in=[key for _, rank, key in picked if rank]), many=True
            ).data
        }
        sources = {
            row.number: row
            for row in Invoice.objects.filter(
                company=company,
                number__in=[row["reference"] for row in new_rows.values() if row["reference"]],
            )
        }
        old_rows = {
            doc.pk: doc
            for doc in LegacyDocument.objects.filter(
                pk__in=[key for _, rank, key in picked if not rank]
            )
        }
        results = []
        for _, rank, key in picked:
            if rank and key in new_rows:
                row = dict(new_rows[key])
                invoice = sources.get(row["reference"])
                paid = invoice.amount_paid if invoice else None
                results.append(
                    {
                        **row,
                        "source": "new",
                        "paid": str(paid) if invoice else None,
                        "payment_status": (
                            None
                            if invoice is None
                            else "Paid"
                            if invoice.amount_due <= 0
                            else "Partial"
                            if paid > 0
                            else "Due"
                        ),
                    }
                )
            elif not rank and key in old_rows:
                doc = old_rows[key]
                results.append(
                    {
                        "source": "old",
                        "id": -doc.pk,
                        "number": doc.number,
                        "reference": doc.number,
                        "date": doc.date.isoformat() if doc.date else None,
                        "status": "sent",
                        "customer_name": doc.party,
                        "customer_phone": doc.phone,
                        "branch_name": doc.warehouse,
                        "currency": company.currency_id,
                        "total": str(doc.total or 0),
                        "paid": str(doc.paid or 0),
                        "amount_paid": str(doc.paid or 0),
                        "amount_due": str(doc.due or 0),
                        "payment_status": doc.payment_status,
                        "sale_status": doc.status,
                        "details": doc.details,
                    }
                )
        if wanted:
            results = [row for row in results if (row["payment_status"] or "").lower() == wanted]
        return Response({"count": len(keys), "results": results})

    @action(detail=True, methods=["get"])
    def xlsx(self, request, pk=None):
        """The quotation as an Excel file, in Al-Burhan's own quotation layout."""
        from django.http import HttpResponse

        from .quotation_xlsx import build_quotation_xlsx

        quotation = self.get_object()
        name = (quotation.number or f"draft-quotation-{quotation.pk}").replace("/", "-")
        response = HttpResponse(
            build_quotation_xlsx(quotation),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="{name}.xlsx"'
        return response

    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        try:
            send_quotation(self.get_object(), request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(self._fresh(pk))

    @action(detail=True, methods=["post"])
    def convert(self, request, pk=None):
        try:
            invoice = convert_quotation(self.get_object(), request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(
            serializers.InvoiceSerializer(invoice, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        quotation = self.get_object()
        if quotation.status in (Quotation.Status.INVOICED, Quotation.Status.CANCELLED):
            raise ValidationError({"detail": "This quotation can't be cancelled."})
        quotation.status = Quotation.Status.CANCELLED
        quotation.updated_by = request.user
        quotation.save()
        release_quotation_stock(quotation, request.user)
        return Response(self._fresh(pk))

    @extend_schema(request=serializers.FreezeSerializer)
    @action(detail=True, methods=["post"])
    def freeze(self, request, pk=None):
        """Hold the quotation's stock in a warehouse until it is invoiced or released."""
        data = serializers.FreezeSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            freeze_quotation(self.get_object(), data.validated_data["warehouse"], request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(self._fresh(pk))

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        """Who changed this quotation and what, newest first (its revision history)."""
        from auditlog.models import LogEntry

        quotation = self.get_object()
        entries = (
            LogEntry.objects.get_for_object(quotation)
            .select_related("actor")
            .order_by("-timestamp")
        )[:50]
        labels = {0: "created", 1: "changed", 2: "deleted"}
        skip = {"updated_at", "updated_by", "created_at", "created_by"}
        return Response(
            [
                {
                    "id": entry.pk,
                    "at": entry.timestamp.isoformat(),
                    "by": (entry.actor.get_full_name() or entry.actor.username)
                    if entry.actor
                    else "",
                    "action": labels.get(entry.action, "changed"),
                    "changes": [
                        {"field": field, "from": str(values[0]), "to": str(values[1])}
                        for field, values in (entry.changes_dict or {}).items()
                        if field not in skip and isinstance(values, list) and len(values) == 2
                    ],
                }
                for entry in entries
            ]
        )

    @action(detail=True, methods=["post"])
    def unfreeze(self, request, pk=None):
        release_quotation_stock(self.get_object(), request.user)
        return Response(self._fresh(pk))


class InvoiceFilter(DateRangeFilter):
    open = django_filters.BooleanFilter(method="filter_open")
    # Posted and not cancelled, paid or not: what can still be delivered or returned.
    issued = django_filters.BooleanFilter(method="filter_issued")
    # How it was paid: cash, knet, link, card…
    paid_by = django_filters.CharFilter(method="filter_paid_by")

    class Meta:
        model = Invoice
        fields = ["company", "branch", "customer", "status", "salesperson", "project", "work_order"]

    def filter_paid_by(self, queryset, name, value):
        from .models import Receipt

        paid = Receipt.objects.filter(method=value, status=Receipt.Status.POSTED)
        return queryset.filter(allocations__receipt__in=paid).distinct()

    def filter_issued(self, queryset, name, value):
        issued = (Invoice.Status.POSTED, Invoice.Status.PARTIALLY_PAID, Invoice.Status.PAID)
        return queryset.filter(status__in=issued) if value else queryset.exclude(status__in=issued)

    def filter_open(self, queryset, name, value):
        open_statuses = (Invoice.Status.POSTED, Invoice.Status.PARTIALLY_PAID)
        return (
            queryset.filter(status__in=open_statuses)
            if value
            else queryset.exclude(status__in=open_statuses)
        )


class InvoiceViewSet(AttachmentsMixin, ReserveOnSaveMixin, BranchDocumentViewSet):
    queryset = Invoice.objects.select_related(
        "customer",
        "branch",
        "salesperson",
        "journal_entry",
        "warehouse",
        "frozen_warehouse",
        "project",
        "pos_sale",
    ).prefetch_related(
        Prefetch(
            "lines",
            queryset=InvoiceLine.objects.select_related(
                "product", "product__uom", "product__category", "warehouse"
            ).prefetch_related(
                Prefetch(
                    "deliveries",
                    queryset=DeliveryLine.objects.select_related(
                        "delivery", "delivery__warehouse"
                    ).order_by("delivery__date", "delivery_id"),
                )
            ),
        )
    )
    serializer_class = serializers.InvoiceSerializer
    permission_resource = "sales.invoice"
    reserve_permission = "sales.invoice.freeze"
    reserve_stock = staticmethod(freeze_invoice)
    release_stock = staticmethod(release_invoice_stock)
    action_permissions = {
        "post": "sales.invoice.post",
        "cancel": "sales.invoice.cancel",
        "freeze": "sales.invoice.freeze",
        "unfreeze": "sales.invoice.freeze",
        "everything": "sales.invoice.view",
        "amend": "sales.invoice.update",
        "arabic_names": "sales.invoice.view",
        "remove": "sales.invoice.delete",
        "old": "sales.invoice.view",
        "adopt": "sales.invoice.view",
    }
    filterset_class = InvoiceFilter
    search_fields = [
        "number",
        "reference",
        "customer__name",
        "customer__code",
        "customer__mobile",
        "customer__phone",
    ]
    ordering_fields = ["date", "number", "total", "due_date", "created_at"]

    @extend_schema(responses=None)
    @action(detail=False, methods=["get"], url_path="all")
    def everything(self, request):
        """One invoice list for the shop: this system's invoices and the previous system's
        together, newest first, under the same search and filters.

        A previous-system invoice that was still unpaid at the move has its debt carried here
        on an opening invoice. The list shows the old invoice once (its own number, date and
        products) with what is owed now, and `live_invoice` names the invoice that takes the
        payment."""
        from datetime import date as date_type

        from django.db.models import DateField, F, IntegerField, Q, Value
        from django.db.models.functions import Coalesce

        from apps.organization.models import Company, Warehouse
        from apps.reports.models import LegacyDocument
        from apps.reports.services import OPENING_SKU

        params = request.query_params
        company = Company.objects.filter(pk=params.get("company") or 0).first()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        user = request.user

        # Debts carried over: old invoice number -> the invoice here that holds what is owed.
        carried = {
            row["reference"]: row
            for row in Invoice.objects.filter(company=company, lines__product__sku=OPENING_SKU)
            .exclude(status=Invoice.Status.CANCELLED)
            .values("pk", "reference", "status", "total", "amount_paid", "amount_credited")
        }
        ours = (
            self.filter_queryset(self.get_queryset())
            .exclude(lines__product__sku=OPENING_SKU)
            .exclude(status=Invoice.Status.HISTORY)
        )
        new = Invoice.objects.filter(pk__in=ours.order_by().values("pk"))

        old = LegacyDocument.objects.filter(company=company, kind=LegacyDocument.Kind.SALE)

        def stores_of(branch_ids):
            names = Warehouse.objects.filter(company=company, branch__in=branch_ids).values_list(
                "name", flat=True
            )
            match = Q(pk__in=[])
            for name in names:
                match |= Q(warehouse__iexact=name)
            return match

        whole, branches = user.permission_scope("sales.invoice.view")
        if not user.is_superuser and company.pk not in whole:
            old = old.filter(stores_of(branches))
        if (params.get("branch") or "").isdigit():
            old = old.filter(stores_of([int(params["branch"])]))
        if any(params.get(name) for name in ("customer", "salesperson", "project", "work_order")):
            old = old.none()
        term = (params.get("search") or "").strip()
        if term:
            old = old.filter(
                Q(number__icontains=term)
                | Q(party__icontains=term)
                | Q(phone__icontains=term.replace(" ", ""))
            )
        if day := parse_date(params.get("date_from") or ""):
            old = old.filter(date__gte=day)
        if day := parse_date(params.get("date_to") or ""):
            old = old.filter(date__lte=day)
        if params.get("paid_by"):
            old = old.filter(details__payments__icontains=params["paid_by"])
        status_now = params.get("status")
        if status_now:
            unpaid = [ref for ref, row in carried.items() if row["status"] == "posted"]
            partly = [ref for ref, row in carried.items() if row["status"] == "partially_paid"]
            if status_now == "posted":
                old = old.filter(number__in=unpaid)
            elif status_now == "partially_paid":
                old = old.filter(number__in=partly)
            elif status_now == "paid":
                old = old.exclude(number__in=unpaid + partly)
            else:
                old = old.none()

        def keyed(queryset, rank, day):
            return (
                queryset.order_by()
                .annotate(
                    rank=Value(rank, output_field=IntegerField()),
                    key=F("pk"),
                    day=day,
                )
                .values("rank", "key", "day")
            )

        merged = keyed(new, 1, F("date")).union(
            keyed(old, 0, Coalesce("date", Value(date_type(1900, 1, 1)), output_field=DateField())),
            all=True,
        )
        total = merged.count()
        try:
            page = max(int(params.get("page") or 1), 1)
            size = min(max(int(params.get("page_size") or 50), 1), 500)
        except ValueError:
            page, size = 1, 50
        picked = list(merged.order_by("-day", "-rank", "-key")[(page - 1) * size : page * size])

        new_ids = [row["key"] for row in picked if row["rank"] == 1]
        old_ids = [row["key"] for row in picked if row["rank"] == 0]
        # What the previous system took back on each of its invoices, as its list showed it.
        # The invoice number a return names, as text (a JSON value won't compare with text in
        # Postgres).
        returns = LegacyDocument.objects.filter(
            company=company, kind=LegacyDocument.Kind.SALE_RETURN
        ).annotate(for_invoice=Cast(KT("details__invoice"), CharField()))
        picked_numbers = list(
            LegacyDocument.objects.filter(pk__in=old_ids).values_list("number", flat=True)
        )
        returned_old: dict[str, Decimal] = {}
        for number, amount in returns.filter(for_invoice__in=picked_numbers).values_list(
            "for_invoice", "total"
        ):
            returned_old[str(number)] = returned_old.get(str(number), ZERO) + (amount or ZERO)
        invoices = {
            row["id"]: {**row, "source": "new"}
            for row in self.get_serializer(self.queryset.filter(pk__in=new_ids), many=True).data
        }
        documents = {}
        for doc in LegacyDocument.objects.filter(pk__in=old_ids):
            live = carried.get(doc.number)
            paid, due, state = doc.paid or 0, doc.due or 0, "paid"
            if live:
                paid = (doc.paid or 0) + live["amount_paid"]
                due = live["total"] - live["amount_paid"] - live["amount_credited"]
                state = live["status"]
            documents[doc.pk] = {
                "source": "old",
                # Minus, so an old invoice never shares an id with one of this system's.
                "id": -doc.pk,
                "number": doc.number,
                "date": doc.date.isoformat() if doc.date else None,
                "status": state,
                "customer_name": doc.party,
                "customer_phone": doc.phone,
                "branch_name": doc.warehouse,
                "currency": company.currency_id,
                "total": str(doc.total or 0),
                "amount_paid": str(paid),
                "amount_due": str(due),
                "amount_credited": str(returned_old.get(doc.number, ZERO)),
                "delivery_status": "",
                "sale_status": doc.status,
                "details": doc.details,
                "live_invoice": live["pk"] if live else None,
            }
        results = [
            invoices.get(row["key"]) if row["rank"] == 1 else documents.get(row["key"])
            for row in picked
        ]
        return Response(
            {
                "count": total,
                "results": [row for row in results if row],
                "totals": self._all_totals(company, new, old, returns, carried),
            }
        )

    @staticmethod
    def _all_totals(company, new, old, returns, carried) -> dict:
        """Grand total, returned, paid and due of every invoice the filters find (all pages),
        in the company currency, the previous system's included as its list showed them."""
        from django.db.models import DecimalField, ExpressionWrapper, F, Sum

        from apps.core.fields import round_money
        from apps.organization.services import currency_decimals

        def base(field):
            return Sum(
                ExpressionWrapper(
                    F(field) * F("exchange_rate"),
                    output_field=DecimalField(max_digits=24, decimal_places=6),
                ),
                default=ZERO,
            )

        mine = new.order_by().aggregate(
            total=base("total"), paid=base("amount_paid"), returned=base("amount_credited")
        )
        theirs = old.order_by().aggregate(
            total=Sum("total", default=ZERO),
            paid=Sum("paid", default=ZERO),
            due=Sum("due", default=ZERO),
        )
        back = returns.filter(for_invoice__in=old.order_by().values("number")).aggregate(
            total=Sum("total", default=ZERO)
        )["total"]
        # A debt carried over: what has been paid on it here, and what is still owed now.
        extra_paid = due_now = ZERO
        for number, due in old.filter(number__in=list(carried)).values_list("number", "due"):
            live = carried[number]
            extra_paid += live["amount_paid"]
            due_now += (live["total"] - live["amount_paid"] - live["amount_credited"]) - (
                due or ZERO
            )
        decimals = currency_decimals(company.currency_id)
        total = mine["total"] + theirs["total"]
        paid = mine["paid"] + theirs["paid"] + extra_paid
        returned = mine["returned"] + back
        # Drafts and cancelled invoices are owed by nobody.
        owed = (
            new.order_by()
            .exclude(status__in=(Invoice.Status.DRAFT, Invoice.Status.CANCELLED))
            .aggregate(
                total=base("total"), paid=base("amount_paid"), returned=base("amount_credited")
            )
        )
        due = (owed["total"] - owed["paid"] - owed["returned"]) + theirs["due"] + due_now
        return {
            key: str(round_money(value, decimals))
            for key, value in (
                ("total", total),
                ("returned", returned),
                ("paid", paid),
                ("due", due),
            )
        }

    def perform_destroy(self, instance):
        # Shop staff may hold "delete invoices" through an old role; only an administrator of
        # the whole company may actually delete one.
        if not is_company_admin(self.request.user, instance.company_id):
            raise PermissionDenied("Only an administrator can delete invoices.")
        with transaction.atomic():
            release_invoice_stock(instance, self.request.user)
            super().perform_destroy(instance)

    def perform_update(self, serializer):
        # A changed draft keeps its reservation, for the quantities it now has.
        with transaction.atomic():
            super().perform_update(serializer)
            invoice = serializer.instance
            if invoice.frozen_warehouse_id and "reserve_at" not in self.request.data:
                self._hold(invoice, invoice.frozen_warehouse)
                invoice.refresh_from_db()

    def _hold(self, invoice, warehouse):
        try:
            freeze_invoice(invoice, warehouse, self.request.user)
        except SalesError as exc:
            _raise(exc)

    @extend_schema(request=serializers.FreezeSerializer)
    @action(detail=True, methods=["post"])
    def freeze(self, request, pk=None):
        """Reserve the invoice's undelivered goods in a store until they are delivered."""
        data = serializers.FreezeSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        self._hold(self.get_object(), data.validated_data["warehouse"])
        return Response(self._fresh(pk))

    @action(detail=True, methods=["post"])
    def unfreeze(self, request, pk=None):
        release_invoice_stock(self.get_object(), request.user)
        return Response(self._fresh(pk))

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        try:
            post_invoice(self.get_object(), request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(self._fresh(pk))

    @extend_schema(request=serializers.DateSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        data = serializers.DateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            cancel_invoice(self.get_object(), data.validated_data["date"], request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(self._fresh(pk))

    @action(detail=False, methods=["get"], url_path="arabic-names")
    def arabic_names(self, request):
        """For the Arabic print of an old invoice: the Arabic name and family of each product
        code (?codes=a,b,c), where the catalogue has them."""
        from apps.catalog.models import Product

        codes = [code.strip() for code in request.query_params.get("codes", "").split(",")]
        rows = Product.objects.filter(sku__in=[c for c in codes if c][:300]).select_related(
            "category"
        )
        return Response(
            {
                row.sku: {
                    "name_ar": row.name_ar,
                    "category_name_ar": row.category.name_ar if row.category_id else "",
                }
                for row in rows
            }
        )

    @action(detail=True, methods=["patch"])
    def amend(self, request, pk=None):
        """Change a posted invoice in place, as the previous system allowed: its goods come
        back, the changes are saved and it is booked and delivered again under its number."""
        invoice = self.get_object()
        try:
            with transaction.atomic():
                state = open_for_change(invoice, request.user)
                invoice.refresh_from_db()
                data = {
                    key: value
                    for key, value in request.data.items()
                    if key not in ("company", "branch", "currency", "exchange_rate")
                }
                serializer = self.get_serializer(invoice, data=data, partial=True)
                serializer.is_valid(raise_exception=True)
                serializer.save(updated_by=request.user)
                changed = close_after_change(invoice, state, request.user)
                self._apply_reservation(changed)
        except SalesError as exc:
            _raise(exc)
        except ProtectedError:
            raise ValidationError(
                {"detail": "A line of this invoice is used elsewhere and can't be replaced."}
            ) from None
        return Response(self._fresh(pk))

    @action(detail=True, methods=["post"])
    def remove(self, request, pk=None):
        """Delete an invoice, posted or not: goods delivered come back into stock."""
        invoice = self.get_object()
        if not is_company_admin(request.user, invoice.company_id):
            raise PermissionDenied("Only an administrator can delete invoices.")
        try:
            remove_invoice(invoice, timezone.localdate(), request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(status=204)

    @action(detail=False, methods=["post"], url_path=r"old/(?P<doc>\d+)/adopt")
    def adopt(self, request, doc=None):
        """An invoice of the previous system, brought here so its goods can be returned: gives
        the invoice to make the return against. Stock and accounts are not touched by this."""
        from apps.access.services import companies_with
        from apps.organization.models import Company
        from apps.reports.models import LegacyDocument

        from .services import adopt_old_invoice

        company = Company.objects.filter(pk=request.query_params.get("company") or 0).first()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        user = request.user
        if not user.is_superuser and company.pk not in companies_with(
            user, "sales.credit_note.create"
        ):
            raise PermissionDenied("You can't make returns.")
        document = LegacyDocument.objects.filter(company=company, kind="sale", pk=doc).first()
        if document is None:
            raise NotFound()
        try:
            invoice = adopt_old_invoice(document, user)
        except SalesError as exc:
            _raise(exc)
        return Response(self.get_serializer(self.get_queryset().get(pk=invoice.pk)).data)

    @action(detail=False, methods=["patch", "delete"], url_path=r"old/(?P<doc>\d+)")
    def old(self, request, doc=None):
        """Correct or delete an invoice of the previous system (administrators only). It is
        history: stock and accounts are not touched. One that still carries an unpaid balance
        here takes that balance with it when deleted, unless money was already taken on it."""
        from apps.organization.models import Company
        from apps.reports.models import LegacyDocument
        from apps.reports.services import OPENING_SKU

        company = Company.objects.filter(pk=request.query_params.get("company") or 0).first()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        if not is_company_admin(request.user, company.pk):
            raise PermissionDenied("Only an administrator can change old invoices.")
        document = LegacyDocument.objects.filter(company=company, kind="sale", pk=doc).first()
        if document is None:
            raise NotFound()
        if request.method == "DELETE":
            carried = (
                Invoice.objects.filter(
                    company=company,
                    reference=document.number,
                    lines__product__sku=OPENING_SKU,
                )
                .exclude(status=Invoice.Status.CANCELLED)
                .first()
            )
            try:
                with transaction.atomic():
                    if carried is not None:
                        if carried.amount_paid > 0:
                            raise SalesError(
                                "Money was already taken here on this old invoice; it can't be deleted."
                            )
                        cancel_invoice(carried, timezone.localdate(), request.user)
                    document.delete()
            except SalesError as exc:
                _raise(exc)
            return Response(status=204)
        for field, limit in (("party", 200), ("phone", 40)):
            if field in request.data:
                setattr(document, field, str(request.data[field] or "").strip()[:limit])
        if request.data.get("date"):
            day = parse_date(str(request.data["date"]))
            if day is None:
                raise ValidationError({"date": "Give a date."})
            document.date = day
        if "note" in request.data:
            document.details = {**document.details, "sale_note": str(request.data["note"] or "")}
        document.save()
        return Response({"id": -document.pk, "number": document.number})


class DeliveryFilter(django_filters.FilterSet):
    scheduled_from = django_filters.DateFilter(field_name="scheduled_date", lookup_expr="gte")
    scheduled_to = django_filters.DateFilter(field_name="scheduled_date", lookup_expr="lte")

    class Meta:
        model = DeliveryNote
        fields = ["company", "invoice", "warehouse", "status", "schedule_status"]


class DeliveryViewSet(AttachmentsMixin, CompanyScopedModelViewSet):
    queryset = DeliveryNote.objects.select_related(
        "invoice",
        "invoice__customer",
        "invoice__project",
        "warehouse",
        "journal_entry",
        "created_by",
    ).prefetch_related(
        Prefetch(
            "lines",
            queryset=DeliveryLine.objects.select_related(
                "invoice_line",
                "invoice_line__product",
                "invoice_line__product__uom",
                "invoice_line__product__category",
            ),
        )
    )
    serializer_class = serializers.DeliveryNoteSerializer
    permission_resource = "sales.delivery"
    action_permissions = {"post": "sales.delivery.post", "schedule": "sales.delivery.schedule"}
    branch_lookup = "invoice__branch"
    filterset_class = DeliveryFilter
    ordering_fields = ["date", "number", "scheduled_date", "created_at"]
    search_fields = [
        "number",
        "invoice__number",
        "invoice__customer__name",
        "invoice__customer__mobile",
        "delivered_to",
    ]

    def target_branch(self, data, instance=None):
        invoice = data.get("invoice", getattr(instance, "invoice", None))
        return invoice.branch if invoice else None

    def perform_destroy(self, instance):
        """A delivered note gives its goods back to the store before it goes."""
        from .services import remove_delivery

        try:
            remove_delivery(instance, self.request.user)
        except SalesError as exc:
            _raise(exc)

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        try:
            post_delivery(self.get_object(), request.user)
        except SalesError as exc:
            _raise(exc)
        # Goods handed over: the schedule follows.
        DeliveryNote.objects.filter(pk=pk).update(
            schedule_status=DeliveryNote.ScheduleStatus.DELIVERED
        )
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    @extend_schema(request=serializers.DeliveryScheduleSerializer)
    @action(detail=True, methods=["post"])
    def schedule(self, request, pk=None):
        note = self.get_object()
        data = serializers.DeliveryScheduleSerializer(note, data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        data.save(updated_by=request.user)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)


# In the one list of delivery notes, a note without an invoice gets its id above this, so it
# never shares one with a note of an invoice.
LOOSE_ID_BASE = 1_000_000_000


class LooseDeliveryViewSet(AttachmentsMixin, CompanyScopedModelViewSet):
    """Delivery notes written without an invoice (the previous system's "New delivery note (no
    invoice)"). A paper for the driver and the customer: nothing is booked."""

    queryset = LooseDeliveryNote.objects.select_related(
        "customer", "warehouse", "branch", "created_by"
    ).prefetch_related(
        "returns",
        Prefetch(
            "lines",
            queryset=LooseDeliveryLine.objects.select_related(
                "product", "product__uom", "product__category"
            ),
        ),
    )
    serializer_class = serializers.LooseDeliveryNoteSerializer
    permission_resource = "sales.delivery"
    action_permissions = {
        "all": "sales.delivery.view",
        "old": "sales.delivery.view",
        "give_back": "sales.delivery.create",
        "adopt": "sales.delivery.create",
    }
    branch_lookup = "branch"
    branch_field = "branch"
    filterset_fields = ["company", "warehouse", "branch", "customer"]
    ordering_fields = ["date", "number", "created_at"]
    search_fields = [
        "number",
        "reference",
        "customer__name",
        "customer__mobile",
        "customer__phone",
        "attention_to",
        "project",
    ]

    def perform_destroy(self, instance):
        """The goods go back into the store, then the note is deleted."""
        from .services import take_back_loose_delivery

        try:
            with transaction.atomic():
                take_back_loose_delivery(instance, self.request.user)
                instance.delete()
        except SalesError as exc:
            _raise(exc)

    @action(detail=True, methods=["post"], url_path="return")
    def give_back(self, request, pk=None):
        """Delivery note return: {date, quantities: {line id: quantity}, note}. The goods come
        back into the store the note took them from."""
        from .services import return_loose_delivery

        note = self.get_object()
        day = parse_date(str(request.data.get("date") or "")) or timezone.localdate()
        quantities = request.data.get("quantities")
        if not isinstance(quantities, dict):
            raise ValidationError({"lines": "Enter at least one quantity to return."})
        try:
            return_loose_delivery(
                note, quantities, day, request.user, str(request.data.get("note") or "")
            )
        except (ArithmeticError, ValueError) as exc:
            raise ValidationError({"lines": "Give each quantity as a number."}) from exc
        except SalesError as exc:
            _raise(exc)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    @action(detail=False, methods=["post"], url_path=r"old/(?P<doc>\d+)/adopt")
    def adopt(self, request, doc=None):
        """A delivery note of the previous system, made ready for a return. One written for an
        invoice gives {"invoice": id}: its goods come back as a return on that invoice. One
        without gives {"doc": note}: the note here to make the delivery note return on."""
        from apps.access.services import companies_with
        from apps.organization.models import Company
        from apps.reports.models import LegacyDocument

        from .services import adopt_old_delivery, adopt_old_invoice

        company = Company.objects.filter(pk=request.query_params.get("company") or 0).first()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        user = request.user
        if not user.is_superuser and company.pk not in companies_with(
            user, "sales.delivery.create"
        ):
            raise PermissionDenied("You can't make delivery note returns.")
        document = LegacyDocument.objects.filter(company=company, kind="delivery", pk=doc).first()
        if document is None:
            raise NotFound()
        sale_number = str((document.details or {}).get("invoice") or "").strip()
        sale = (
            LegacyDocument.objects.filter(
                company=company, kind="sale", number__iexact=sale_number
            ).first()
            if sale_number
            else None
        )
        try:
            if sale is not None:
                return Response({"invoice": adopt_old_invoice(sale, user).pk})
            note = adopt_old_delivery(document, user)
        except SalesError as exc:
            _raise(exc)
        return Response({"doc": self.get_serializer(self.get_queryset().get(pk=note.pk)).data})

    @action(detail=False, methods=["delete"], url_path=r"old/(?P<doc>\d+)")
    def old(self, request, doc=None):
        """Delete a delivery note of the previous system (administrators only). It is history:
        stock and accounts are not touched."""
        from apps.organization.models import Company
        from apps.reports.models import LegacyDocument

        company = Company.objects.filter(pk=request.query_params.get("company") or 0).first()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        if not is_company_admin(request.user, company.pk):
            raise PermissionDenied("Only an administrator can delete old delivery notes.")
        document = LegacyDocument.objects.filter(company=company, kind="delivery", pk=doc).first()
        if document is None:
            raise NotFound()
        document.delete()
        return Response(status=204)

    @action(detail=False, methods=["get"], url_path="all")
    def all(self, request):
        """Every delivery note in one list, as the previous system showed them: the notes of
        invoices, the notes written without an invoice and the previous system's own, newest
        first. Each row carries what the list, the viewer and the printed note need."""
        from datetime import date as date_type

        from django.db.models import Q

        from apps.organization.models import Company, Warehouse
        from apps.reports.models import LegacyDocument

        params = request.query_params
        company = Company.objects.filter(pk=params.get("company") or 0).first()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        loose = self.filter_queryset(self.get_queryset())
        other = DeliveryViewSet(request=request, action="list", format_kwarg=None, kwargs={})
        other.args = ()
        linked = other.filter_queryset(other.get_queryset())
        if (params.get("branch") or "").isdigit():
            linked = linked.filter(invoice__branch_id=int(params["branch"]))
        old = LegacyDocument.objects.filter(company=company, kind=LegacyDocument.Kind.DELIVERY)
        # One brought here for a return shows once, as the note it now is.
        old = old.exclude(
            number__in=LooseDeliveryNote.objects.filter(company=company, from_old=True).values(
                "number"
            )
        )

        def stores_of(branch_ids):
            names = Warehouse.objects.filter(company=company, branch__in=branch_ids)
            match = Q(pk__in=[])
            for name in names.values_list("name", flat=True):
                match |= Q(warehouse__iexact=name)
            return match

        whole, branches = request.user.permission_scope("sales.delivery.view")
        if not request.user.is_superuser and company.pk not in whole:
            old = old.filter(stores_of(branches))
        if (params.get("branch") or "").isdigit():
            old = old.filter(stores_of([int(params["branch"])]))
        if params.get("warehouse") or params.get("customer"):
            old = old.none()
        term = (params.get("search") or "").strip()
        if term:
            old = old.filter(
                Q(number__icontains=term)
                | Q(party__icontains=term)
                | Q(phone__icontains=term.replace(" ", ""))
                | Q(details__invoice__icontains=term)
                | Q(details__project__icontains=term)
            )
        if day := parse_date(params.get("date_from") or ""):
            loose, linked, old = (q.filter(date__gte=day) for q in (loose, linked, old))
        if day := parse_date(params.get("date_to") or ""):
            loose, linked, old = (q.filter(date__lte=day) for q in (loose, linked, old))

        keys = [(row[0], 2, row[1]) for row in loose.order_by().values_list("date", "pk")]
        keys += [(row[0], 1, row[1]) for row in linked.order_by().values_list("date", "pk")]
        keys += [
            (row[0] or date_type(1900, 1, 1), 0, row[1])
            for row in old.order_by().values_list("date", "pk")
        ]
        try:
            page = max(int(params.get("page") or 1), 1)
            size = min(max(int(params.get("page_size") or 50), 1), 500)
        except ValueError:
            page, size = 1, 50
        picked = sorted(keys, reverse=True)[(page - 1) * size : page * size]

        def ids(rank):
            return [key for _, kind, key in picked if kind == rank]

        rows = {}
        for doc in self.get_serializer(self.queryset.filter(pk__in=ids(2)), many=True).data:
            rows[(2, doc["id"])] = {
                "id": LOOSE_ID_BASE + doc["id"],
                "source": "loose",
                "status": "posted",
                "date": doc["date"],
                "number": doc["number"],
                "reference": doc["reference"],
                "invoice_number": "",
                "warehouse_name": doc["warehouse_name"],
                "customer_name": doc["customer_name"],
                "customer_phone": doc["customer_phone"],
                "products": len(doc["lines"]),
                "doc": doc,
            }
        notes = other.get_serializer(other.queryset.filter(pk__in=ids(1)), many=True).data
        for doc in notes:
            rows[(1, doc["id"])] = {
                "id": doc["id"],
                "source": "invoice",
                "status": doc["status"],
                "date": doc["date"],
                "number": doc["number"],
                "reference": "",
                "invoice_number": doc["invoice_number"],
                "warehouse_name": doc["warehouse_name"],
                "customer_name": doc["customer_name"],
                "customer_phone": doc["customer_phone"],
                "products": len(doc["lines"]),
                "doc": doc,
            }
        for doc in LegacyDocument.objects.filter(pk__in=ids(0)):
            details = doc.details or {}
            lines = []
            for line in details.get("lines") or []:
                code, _, name = str(line[0] or "").partition(" · ")
                lines.append(
                    {
                        "sku": code.strip(),
                        "product_name": name.strip(),
                        "description": "",
                        "quantity": str(line[1] if len(line) > 1 else ""),
                        "uom": str(line[2] if len(line) > 2 else ""),
                    }
                )
            rows[(0, doc.pk)] = {
                # Minus, so an old note never shares an id with one of this system's.
                "id": -doc.pk,
                "source": "old",
                "status": "posted",
                "date": doc.date.isoformat() if doc.date else None,
                "number": doc.number,
                "reference": "",
                "invoice_number": details.get("invoice") or "",
                "warehouse_name": doc.warehouse,
                "customer_name": doc.party,
                "customer_phone": doc.phone,
                "products": len(lines),
                "doc": {
                    "attention_to": details.get("attention_to") or "",
                    "project": details.get("project") or "",
                    "notes": details.get("sale_note") or "",
                    "staff_note": details.get("staff_note") or "",
                    "prepared_by_name": details.get("by") or "",
                    "lines": lines,
                },
            }
        results = [rows.get((kind, key)) for _, kind, key in picked]
        return Response({"count": len(keys), "results": [row for row in results if row]})


class ReceiptFilter(DateRangeFilter):
    invoice = django_filters.NumberFilter(field_name="allocations__invoice", distinct=True)

    class Meta:
        model = Receipt
        fields = ["company", "branch", "customer", "status", "method", "journal"]


class ReceiptViewSet(AttachmentsMixin, BranchDocumentViewSet):
    queryset = Receipt.objects.select_related(
        "customer", "branch", "journal", "journal_entry"
    ).prefetch_related(
        Prefetch("allocations", queryset=ReceiptAllocation.objects.select_related("invoice"))
    )
    serializer_class = serializers.ReceiptSerializer
    permission_resource = "sales.receipt"
    action_permissions = {"post": "sales.receipt.post"}
    filterset_class = ReceiptFilter
    search_fields = [
        "number",
        "reference",
        "customer__name",
        "customer__code",
        "customer__mobile",
        "customer__phone",
    ]
    ordering_fields = ["date", "number", "amount", "created_at"]

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        try:
            post_receipt(self.get_object(), request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(self._fresh(pk))


class CreditNoteFilter(DateRangeFilter):
    class Meta:
        model = CreditNote
        fields = ["company", "branch", "customer", "status", "invoice"]


class CreditNoteViewSet(AttachmentsMixin, BranchDocumentViewSet):
    queryset = CreditNote.objects.select_related(
        "customer", "branch", "invoice", "warehouse", "journal_entry"
    ).prefetch_related(
        Prefetch(
            "lines",
            queryset=CreditNoteLine.objects.select_related(
                "product", "product__uom", "product__category", "invoice_line"
            ),
        )
    )
    serializer_class = serializers.CreditNoteSerializer
    permission_resource = "sales.credit_note"
    action_permissions = {"post": "sales.credit_note.post"}
    filterset_class = CreditNoteFilter
    search_fields = ["number", "invoice__number", "customer__name", "customer__mobile"]

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        try:
            post_credit_note(self.get_object(), request.user)
        except SalesError as exc:
            _raise(exc)
        return Response(self._fresh(pk))


class SalesSettingsViewSet(
    CompanyScopedViewSetMixin,
    AuditedViewSetMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """GET/PATCH /sales/settings/<company id>/ (created on first read)."""

    queryset = SalesSettings.objects.select_related("company")
    serializer_class = serializers.SalesSettingsSerializer
    permission_resource = "sales.settings"
    lookup_field = "company"

    def get_object(self):
        from apps.organization.models import Company

        company_id = self.kwargs["company"]
        if not Company.objects.filter(pk=company_id).exists():
            raise NotFound("Company not found.")
        SalesSettings.objects.get_or_create(company_id=company_id)
        return super().get_object()


class CustomerBalanceView(APIView):
    """GET /sales/customers/<id>/balance/: open invoices, amount due, advances, credit limit."""

    permission_classes = [ErpPermission]
    action_permissions = {"api": "sales.invoice.view"}
    action = "api"  # a fixed key into action_permissions (also lets the API schema build)

    def get(self, request, pk):
        try:
            customer = Customer.objects.select_related("company").get(pk=pk)
        except Customer.DoesNotExist as exc:
            raise NotFound("Customer not found.") from exc
        user = request.user
        allowed = user.is_superuser or (
            user.has_erp_permission("sales.invoice.view")
            and customer.company_id in user.allowed_company_ids()
        )
        if not allowed:
            raise PermissionDenied("You do not have access to this customer.")
        return Response(customer_balance(customer))
