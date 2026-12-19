import django_filters
from django.db.models import Prefetch
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.access.services import is_company_admin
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
    Quotation,
    QuotationLine,
    Receipt,
    ReceiptAllocation,
    SalesSettings,
)
from .services import (
    SalesError,
    cancel_invoice,
    convert_quotation,
    customer_balance,
    freeze_quotation,
    post_credit_note,
    post_delivery,
    post_invoice,
    post_receipt,
    release_quotation_stock,
    send_quotation,
)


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


class QuotationViewSet(BranchDocumentViewSet):
    queryset = Quotation.objects.select_related(
        "customer", "branch", "salesperson", "created_by", "invoice", "project", "frozen_warehouse"
    ).prefetch_related(
        "customer__contacts",
        Prefetch(
            "lines",
            queryset=QuotationLine.objects.select_related(
                "product", "product__uom", "product__category", "product__brand"
            ),
        ),
    )
    serializer_class = serializers.QuotationSerializer
    permission_resource = "sales.quotation"
    action_permissions = {
        "send": "sales.quotation.update",
        "convert": "sales.invoice.create",
        "cancel": "sales.quotation.update",
        "freeze": "sales.quotation.freeze",
        "history": "sales.quotation.view",
        "unfreeze": "sales.quotation.freeze",
        "xlsx": "sales.quotation.view",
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


class InvoiceViewSet(BranchDocumentViewSet):
    queryset = Invoice.objects.select_related(
        "customer", "branch", "salesperson", "journal_entry", "warehouse", "project"
    ).prefetch_related(
        Prefetch(
            "lines",
            queryset=InvoiceLine.objects.select_related(
                "product", "product__uom", "product__category"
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
    action_permissions = {"post": "sales.invoice.post", "cancel": "sales.invoice.cancel"}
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

    def perform_destroy(self, instance):
        # Shop staff may hold "delete invoices" through an old role; only an administrator of
        # the whole company may actually delete one.
        if not is_company_admin(self.request.user, instance.company_id):
            raise PermissionDenied("Only an administrator can delete invoices.")
        super().perform_destroy(instance)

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


class DeliveryFilter(django_filters.FilterSet):
    scheduled_from = django_filters.DateFilter(field_name="scheduled_date", lookup_expr="gte")
    scheduled_to = django_filters.DateFilter(field_name="scheduled_date", lookup_expr="lte")

    class Meta:
        model = DeliveryNote
        fields = ["company", "invoice", "warehouse", "status", "schedule_status"]


class DeliveryViewSet(CompanyScopedModelViewSet):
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
        if instance.status != DeliveryNote.Status.DRAFT:
            raise ValidationError({"detail": "Posted delivery notes can't be deleted."})
        super().perform_destroy(instance)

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


class ReceiptFilter(DateRangeFilter):
    invoice = django_filters.NumberFilter(field_name="allocations__invoice", distinct=True)

    class Meta:
        model = Receipt
        fields = ["company", "branch", "customer", "status", "method", "journal"]


class ReceiptViewSet(BranchDocumentViewSet):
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


class CreditNoteViewSet(BranchDocumentViewSet):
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
