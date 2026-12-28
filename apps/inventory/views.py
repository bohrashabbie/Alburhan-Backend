from decimal import Decimal

import django_filters
from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.access.models import UserRole
from apps.access.outdoor import hidden_branches, hidden_warehouses
from apps.access.services import companies_with
from apps.core.attachments import AttachmentsMixin
from apps.core.permissions import ErpPermission
from apps.core.viewsets import CompanyScopedModelViewSet, CompanyScopedViewSetMixin
from apps.organization.models import Company, Warehouse

from . import serializers
from .models import (
    DocumentStatus,
    ReorderRule,
    Reservation,
    StockAdjustment,
    StockAdjustmentLine,
    StockCount,
    StockCountLine,
    StockMove,
    StockTransfer,
    StockTransferLine,
)
from .services import (
    StockError,
    dispatch_transfer,
    fill_count,
    free_stock,
    post_adjustment,
    post_count,
    receive_transfer,
    reorder_suggestions,
    reserve,
    slow_moving,
    stock_levels,
)


def _raise(exc: StockError):
    raise ValidationError({exc.field: exc.message} if exc.field else {"detail": exc.message})


def _company_for(request, company_id, code: str) -> Company:
    try:
        company = Company.objects.get(pk=company_id)
    except (Company.DoesNotExist, ValueError, TypeError) as exc:
        raise NotFound("Company not found.") from exc
    # Held anywhere in the company: branch staff then see their own warehouses only.
    if not request.user.is_superuser and company.pk not in companies_with(request.user, code):
        raise PermissionDenied("You do not have this permission for that company.")
    return company


def _warehouse_ids(request, company, code) -> list[int] | None:
    """Warehouses the user may see: all of the company for a company-wide role, else the
    branches' warehouses. A `warehouse` query param narrows further."""
    user = request.user
    queryset = Warehouse.objects.filter(company=company)
    if not user.is_superuser:
        company_ids, branch_ids = user.permission_scope(code)
        if company.pk not in company_ids:
            queryset = queryset.filter(branch_id__in=branch_ids)
    chosen = request.query_params.get("warehouse")
    if chosen:
        queryset = queryset.filter(pk=chosen)
    return list(queryset.values_list("pk", flat=True))


class WarehouseDocumentViewSet(CompanyScopedModelViewSet):
    """Documents that belong to one warehouse: branch staff see their branch's warehouses."""

    branch_lookup = "warehouse__branch"

    def target_branch(self, data, instance=None):
        warehouse = data.get("warehouse", getattr(instance, "warehouse", None))
        return warehouse.branch if warehouse else None

    def perform_destroy(self, instance):
        if instance.status != DocumentStatus.DRAFT:
            raise ValidationError({"detail": "Posted documents can't be deleted."})
        super().perform_destroy(instance)


class AdjustmentViewSet(AttachmentsMixin, WarehouseDocumentViewSet):
    queryset = StockAdjustment.objects.select_related(
        "warehouse", "journal_entry"
    ).prefetch_related(
        Prefetch(
            "lines", queryset=StockAdjustmentLine.objects.select_related("product", "product__uom")
        )
    )
    serializer_class = serializers.AdjustmentSerializer
    permission_resource = "inventory.adjustment"
    action_permissions = {
        "post": "inventory.adjustment.post",
        "manual_product": "inventory.adjustment.create",
    }
    filterset_fields = ["company", "warehouse", "status", "reason"]
    search_fields = ["number", "note", "lines__product__sku"]
    distinct_scope = True

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        try:
            post_adjustment(self.get_object(), request.user)
        except StockError as exc:
            _raise(exc)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    @extend_schema(request=serializers.ManualProductSerializer)
    @action(detail=False, methods=["post"], url_path="manual-product")
    def manual_product(self, request):
        """A product that isn't in the catalogue: it is registered under its category so it can
        go on the adjustment. The adjustment's own line books the quantity, so none is booked
        here."""
        from .services import register_manual_product

        data = serializers.ManualProductSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        warehouse = data.validated_data["warehouse"]
        if not request.user.has_erp_permission(
            "inventory.adjustment.create", warehouse.company_id, warehouse.branch_id
        ):
            raise PermissionDenied("You can't adjust stock in that warehouse.")
        try:
            product, _ = register_manual_product(
                request.user,
                {**data.validated_data, "quantity": 0},
                source="a stock adjustment",
            )
        except StockError as exc:
            _raise(exc)
        return Response(
            {
                "product": {
                    "id": product.pk,
                    "sku": product.sku,
                    "name": product.name,
                    "name_ar": product.name_ar,
                    "uom": product.uom.code,
                }
            },
            status=201,
        )


class TransferViewSet(AttachmentsMixin, CompanyScopedModelViewSet):
    queryset = StockTransfer.objects.select_related(
        "from_warehouse", "to_warehouse", "rest_of"
    ).prefetch_related(
        Prefetch(
            "lines", queryset=StockTransferLine.objects.select_related("product", "product__uom")
        ),
        "rests",
    )
    serializer_class = serializers.TransferSerializer
    permission_resource = "inventory.transfer"
    action_permissions = {
        "send": "inventory.transfer.dispatch",
        "receive": "inventory.transfer.receive",
        "import_csv": "inventory.transfer.create",
        "manual_product": "inventory.transfer.create",
        "amend": "inventory.transfer.update",
    }
    branch_lookup = ("from_warehouse__branch", "to_warehouse__branch")
    # As on the previous system, a showroom moves stock between any two stores of the company:
    # holding the transfer permission for one branch is enough.
    branch_roles_cover_company = True
    filterset_fields = ["company", "from_warehouse", "to_warehouse", "status"]
    search_fields = ["number", "note", "lines__product__sku"]
    distinct_scope = True

    def get_queryset(self):
        queryset = super().get_queryset()
        if hidden := hidden_warehouses(self.request.user):
            queryset = queryset.exclude(Q(from_warehouse__in=hidden) | Q(to_warehouse__in=hidden))
        return queryset

    def target_branch(self, data, instance=None):
        warehouse = data.get("from_warehouse", getattr(instance, "from_warehouse", None))
        return warehouse.branch if warehouse else None

    def perform_destroy(self, instance):
        """A sent or received transfer gives every quantity back first, then it is deleted."""
        from .services import undo_transfer

        try:
            with transaction.atomic():
                undo_transfer(instance, self.request.user, f"Transfer {instance.number} deleted")
                instance.delete()
        except StockError as exc:
            _raise(exc)

    @action(detail=True, methods=["patch"])
    def amend(self, request, pk=None):
        """Change a transfer that was already sent or received: its quantities go back, the
        change is saved, and it is sent again under its own number. One that had been received
        in full is received in full again; otherwise it waits in transit."""
        from .services import undo_transfer

        transfer = self.get_object()
        was = transfer.status
        try:
            with transaction.atomic():
                transfer = undo_transfer(transfer, request.user)
                serializer = self.get_serializer(transfer, data=request.data, partial=True)
                serializer.is_valid(raise_exception=True)
                transfer = serializer.save(updated_by=request.user)
                if was != StockTransfer.Status.DRAFT:
                    transfer = dispatch_transfer(transfer, request.user)
                if was == StockTransfer.Status.RECEIVED:
                    transfer = receive_transfer(
                        transfer,
                        {line.pk: line.quantity for line in transfer.lines.all()},
                        transfer.date,
                        request.user,
                    )
        except StockError as exc:
            _raise(exc)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    def _may(self, code, company_id) -> bool:
        from apps.access.services import companies_with

        user = self.request.user
        return user.is_superuser or company_id in companies_with(user, code)

    # Named `send` because `dispatch` is Django's request entry point.
    @action(detail=True, methods=["post"], url_path="dispatch")
    def send(self, request, pk=None):
        transfer = self.get_object()
        source = transfer.from_warehouse
        # The keeper of the sending warehouse releases the goods: a showroom sends from its own
        # showroom, but from a store it only asks (saves the transfer) and the store sends it.
        if not request.user.has_erp_permission(
            "inventory.transfer.dispatch", transfer.company_id, source.branch_id
        ):
            raise PermissionDenied(
                f"{source.name} sends this itself: the transfer is saved as a request for it."
            )
        # Fewer than requested goes out only with the store's reason.
        remark = str(request.data.get("remark") or "").strip()
        short = [
            line
            for line in transfer.lines.select_related("product")
            if line.requested_quantity is not None and line.quantity < line.requested_quantity
        ]
        if short and not remark:
            first = short[0]
            raise ValidationError(
                {
                    "remark": f"Fewer than requested are sent ({first.product.sku}: "
                    f"{first.quantity.normalize():f} of {first.requested_quantity.normalize():f}). "
                    "Write the reason in the remark."
                }
            )
        keep_rest = str(request.data.get("keep_rest", True)).lower() not in ("false", "0", "")
        try:
            with transaction.atomic():
                if remark:
                    transfer.dispatch_note = remark
                    transfer.save(update_fields=["dispatch_note"])
                # Sending gives the transfer its number, which the rest's note names.
                transfer = dispatch_transfer(transfer, request.user)
                if short and keep_rest:
                    self._request_the_rest(transfer, short, request.user)
        except StockError as exc:
            _raise(exc)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    @staticmethod
    def _request_the_rest(transfer, short, user):
        """What the store could not send stays asked for: a new request from the same store to
        the same place, for the rest, that the store sends when it has the stock."""
        rest = StockTransfer.objects.create(
            company=transfer.company,
            date=timezone.localdate(),
            from_warehouse=transfer.from_warehouse,
            to_warehouse=transfer.to_warehouse,
            note=f"Rest of {transfer.number}",
            rest_of=transfer,
            created_by=transfer.created_by or user,
            updated_by=user,
        )
        StockTransferLine.objects.bulk_create(
            StockTransferLine(
                transfer=rest,
                product=line.product,
                quantity=line.requested_quantity - line.quantity,
                requested_quantity=line.requested_quantity - line.quantity,
            )
            for line in short
        )
        return rest

    @extend_schema(request=serializers.ReceiveSerializer)
    @action(detail=True, methods=["post"])
    def receive(self, request, pk=None):
        transfer = self.get_object()
        if not self._may("inventory.transfer.receive", transfer.company_id):
            raise PermissionDenied("You can't receive stock into that warehouse.")
        data = serializers.ReceiveSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            receive_transfer(
                transfer,
                data.validated_data["quantities"],
                data.validated_data["date"],
                request.user,
                ignore_minus=data.validated_data.get("ignore_minus", False),
            )
        except StockError as exc:
            _raise(exc)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    @extend_schema(request=None, responses=None)
    @action(detail=False, methods=["post"], url_path="import")
    def import_csv(self, request):
        """A draft transfer from a CSV file with the columns sku and quantity. The form also
        sends company, date, from_warehouse and to_warehouse. Nothing is saved if a line is wrong."""
        from apps.catalog.models import Product
        from apps.core.csv_import import read_rows

        rows = read_rows(request, ["sku", "quantity"])
        products = {
            product.sku.lower(): product
            for product in Product.objects.filter(sku__in=[row["sku"] for row in rows])
        }
        lines, problems = [], []
        for number, row in enumerate(rows, start=2):
            product = products.get(row["sku"].lower())
            if product is None:
                problems.append(f"Line {number}: no product with code {row['sku']}.")
                continue
            lines.append({"product": product.pk, "quantity": row["quantity"]})
        if problems:
            raise ValidationError({"file": " ".join(problems[:20])})
        payload = {
            key: request.data.get(key)
            for key in ("company", "date", "from_warehouse", "to_warehouse", "note")
            if request.data.get(key) not in (None, "")
        }
        serializer = self.get_serializer(data={**payload, "lines": lines})
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(serializer.data, status=201)

    @extend_schema(request=serializers.ManualProductSerializer)
    @action(detail=False, methods=["post"], url_path="manual-product")
    def manual_product(self, request):
        """A product that isn't in the catalogue: it is added to the catalogue, and the quantity
        in hand is booked into the sending store so the transfer can be sent."""
        from .services import register_manual_product

        data = serializers.ManualProductSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        warehouse = data.validated_data["warehouse"]
        if not self._may("inventory.transfer.create", warehouse.company_id):
            raise PermissionDenied("You can't send stock from that warehouse.")
        try:
            product, adjustment = register_manual_product(request.user, data.validated_data)
        except StockError as exc:
            _raise(exc)
        return Response(
            {
                "product": {
                    "id": product.pk,
                    "sku": product.sku,
                    "name": product.name,
                    "name_ar": product.name_ar,
                    "uom": product.uom.code,
                },
                "adjustment": adjustment.number if adjustment else None,
            },
            status=201,
        )


class CountViewSet(AttachmentsMixin, WarehouseDocumentViewSet):
    queryset = StockCount.objects.select_related("warehouse", "journal_entry").prefetch_related(
        Prefetch("lines", queryset=StockCountLine.objects.select_related("product", "product__uom"))
    )
    serializer_class = serializers.CountSerializer
    permission_resource = "inventory.count"
    action_permissions = {"post": "inventory.count.post", "fill": "inventory.count.update"}
    filterset_fields = ["company", "warehouse", "status"]
    search_fields = ["number", "note"]
    distinct_scope = True

    @action(detail=True, methods=["post"])
    def fill(self, request, pk=None):
        count = self.get_object()
        if count.status != DocumentStatus.DRAFT:
            raise ValidationError({"detail": "Only draft counts can be filled."})
        try:
            category = int(request.data.get("category") or 0) or None
            brand = int(request.data.get("brand") or 0) or None
        except (TypeError, ValueError) as exc:
            raise ValidationError({"detail": "Choose a category or brand from the list."}) from exc
        added = fill_count(count, category, brand)
        return Response(
            {"added": added, **self.get_serializer(self.get_queryset().get(pk=pk)).data}
        )

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        try:
            post_count(self.get_object(), request.user)
        except StockError as exc:
            _raise(exc)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)


class ReservationViewSet(
    CompanyScopedViewSetMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    queryset = Reservation.objects.select_related(
        "warehouse", "product", "product__uom", "created_by"
    )
    serializer_class = serializers.ReservationSerializer
    permission_resource = "inventory.reservation"
    action_permissions = {"release": "inventory.reservation.delete"}
    branch_lookup = "warehouse__branch"
    filterset_fields = ["company", "warehouse", "product", "status", "source_type"]
    search_fields = ["reference", "product__sku", "product__name"]

    def target_branch(self, data, instance=None):
        warehouse = data.get("warehouse", getattr(instance, "warehouse", None))
        return warehouse.branch if warehouse else None

    def perform_create(self, serializer):
        self._assert_allowed(serializer)
        data = serializer.validated_data
        try:
            reservation = reserve(
                data["company"],
                data["warehouse"],
                data["product"],
                data["quantity"],
                reference=data.get("reference", ""),
                user=self.request.user,
            )
        except StockError as exc:
            _raise(exc)
        serializer.instance = reservation

    def get_queryset(self):
        # Goods are reserved in the company's stores, not in the store of the person reserving:
        # whoever may see reservations sees them wherever the goods are.
        if self.action not in ("list", "retrieve") or self.request.user.is_superuser:
            return super().get_queryset()
        rows = self.queryset.filter(
            company__in=companies_with(self.request.user, "inventory.reservation.view")
        )
        # Another engineer's store, and what another engineer reserved for their customers.
        if others := hidden_branches(self.request.user):
            rows = rows.exclude(warehouse__branch__in=others).exclude(
                created_by__in=UserRole.objects.filter(branch__in=others).values("user")
            )
        return rows

    def list(self, request, *args, **kwargs):
        """Each reservation also says which customer it is for."""
        from apps.sales.models import Invoice, Quotation

        response = super().list(request, *args, **kwargs)
        rows = response.data["results"] if isinstance(response.data, dict) else response.data
        for kind, model in (("sales.quotation", Quotation), ("sales.invoice", Invoice)):
            ids = {row["source_id"] for row in rows if row["source_type"] == kind}
            names = dict(model.objects.filter(pk__in=ids).values_list("pk", "customer__name"))
            for row in rows:
                if row["source_type"] == kind:
                    row["customer_name"] = names.get(row["source_id"], "")
        return response

    def _unmark_source(self, reservation):
        """The quotation or invoice no longer shows "stock held" once nothing is held for it."""
        from apps.sales.models import Invoice, Quotation

        model = {"sales.quotation": Quotation, "sales.invoice": Invoice}.get(
            reservation.source_type
        )
        if (
            model
            and not Reservation.objects.filter(
                source_type=reservation.source_type,
                source_id=reservation.source_id,
                status=Reservation.Status.ACTIVE,
            ).exists()
        ):
            model.objects.filter(pk=reservation.source_id).update(frozen_warehouse=None)

    @action(detail=True, methods=["post"])
    def release(self, request, pk=None):
        reservation = self.get_object()
        if reservation.status != Reservation.Status.ACTIVE:
            raise ValidationError({"detail": "This reservation is no longer active."})
        reservation.status = Reservation.Status.RELEASED
        reservation.updated_by = request.user
        reservation.save()
        self._unmark_source(reservation)
        return Response(self.get_serializer(reservation).data)


class ReorderRuleViewSet(CompanyScopedModelViewSet):
    queryset = ReorderRule.objects.select_related("warehouse", "product", "product__uom")
    serializer_class = serializers.ReorderRuleSerializer
    permission_resource = "inventory.reorder_rule"
    branch_lookup = "warehouse__branch"
    filterset_fields = ["company", "warehouse", "product", "is_active"]
    search_fields = ["product__sku", "product__name"]

    def target_branch(self, data, instance=None):
        warehouse = data.get("warehouse", getattr(instance, "warehouse", None))
        return warehouse.branch if warehouse else None


class MoveFilter(django_filters.FilterSet):
    date_from = django_filters.DateFilter(field_name="date", lookup_expr="gte")
    date_to = django_filters.DateFilter(field_name="date", lookup_expr="lte")

    class Meta:
        model = StockMove
        fields = ["company", "warehouse", "product", "status", "move_type"]


class MoveViewSet(CompanyScopedViewSetMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """Stock history: every movement, newest first."""

    queryset = StockMove.objects.select_related("warehouse", "product", "product__uom")
    serializer_class = serializers.MoveSerializer
    action_permissions = {"list": "inventory.stock.view"}
    branch_lookup = "warehouse__branch"
    filterset_class = MoveFilter
    search_fields = ["product__sku", "product__name", "reference"]


def _sees_reserved(user, company) -> bool:
    """Reserved stock is shown to the Outdoor store and the office only; everybody else sees
    what is free to give."""
    return user.is_superuser or company.pk in companies_with(user, "inventory.reservation.view")


class AvailableView(APIView):
    """GET /inventory/available/?company=&products=1,2,3: how much of each product can be given,
    in all stores and store by store, for every screen where a product is chosen."""

    permission_classes = [ErpPermission]
    action_permissions = {"api": "catalog.product.view"}
    action = "api"

    @extend_schema(
        parameters=[
            OpenApiParameter("company", int, required=True),
            OpenApiParameter("products", str, required=True, description="ids, comma separated"),
        ],
        responses=None,
    )
    def get(self, request):
        from apps.catalog.models import Product

        raw = request.query_params.get("company") or ""
        if not raw.isdigit() or int(raw) not in request.user.allowed_company_ids():
            raise PermissionDenied("You do not work in that company.")
        company = Company.objects.get(pk=raw)
        asked = (request.query_params.get("products") or "").split(",")
        ids = [int(part) for part in asked if part.strip().isdigit()][:200]
        goods = Product.objects.filter(pk__in=ids, product_type="stock").values_list(
            "pk", "uom__code"
        )
        found = free_stock(company, ids, hidden_warehouses(request.user))
        sees_reserved = _sees_reserved(request.user, company)
        return Response(
            {
                str(pk): {
                    "uom": uom,
                    "free": str(sum((row["free"] for row in found.get(pk, [])), Decimal(0))),
                    "stores": [
                        {
                            **row,
                            "free": str(row["free"]),
                            "reserved": str(row["reserved"]) if sees_reserved else None,
                        }
                        for row in found.get(pk, [])
                        if row["free"] or sees_reserved
                    ],
                }
                for pk, uom in goods
            }
        )


class StockLevelsView(APIView):
    permission_classes = [ErpPermission]
    action_permissions = {"api": "inventory.stock.view"}
    action = "api"  # a fixed key into action_permissions (also lets the API schema build)

    @extend_schema(
        parameters=[
            OpenApiParameter("company", int, required=True),
            OpenApiParameter("warehouse", int),
            OpenApiParameter("search", str),
            OpenApiParameter(
                "only", str, description="low = below reorder level; negative_free = over-reserved"
            ),
        ]
    )
    def get(self, request):
        company = _company_for(request, request.query_params.get("company"), "inventory.stock.view")
        warehouses = _warehouse_ids(request, company, "inventory.stock.view")
        term = (request.query_params.get("search") or "").strip()
        product_filter = (
            Q(product__sku__icontains=term)
            | Q(product__name__icontains=term)
            | Q(product__name_ar__icontains=term)
            if term
            else None
        )
        rows = stock_levels(company, warehouses, product_filter)
        if not _sees_reserved(request.user, company):
            for row in rows:
                row["reserved"] = None
        return Response(
            {"currency": company.currency_id, "as_of": timezone.localdate(), "rows": rows}
        )


class ReorderReportView(APIView):
    permission_classes = [ErpPermission]
    action_permissions = {"api": "inventory.report.view"}
    action = "api"  # a fixed key into action_permissions (also lets the API schema build)

    @extend_schema(
        parameters=[
            OpenApiParameter("company", int, required=True),
            OpenApiParameter("warehouse", int),
        ]
    )
    def get(self, request):
        company = _company_for(
            request, request.query_params.get("company"), "inventory.report.view"
        )
        warehouses = _warehouse_ids(request, company, "inventory.report.view")
        return Response({"rows": reorder_suggestions(company, warehouses)})


class SlowMovingReportView(APIView):
    permission_classes = [ErpPermission]
    action_permissions = {"api": "inventory.report.view"}
    action = "api"  # a fixed key into action_permissions (also lets the API schema build)

    @extend_schema(
        parameters=[OpenApiParameter("company", int, required=True), OpenApiParameter("days", int)]
    )
    def get(self, request):
        company = _company_for(
            request, request.query_params.get("company"), "inventory.report.view"
        )
        try:
            days = max(1, int(request.query_params.get("days") or 90))
        except ValueError as exc:
            raise ValidationError({"days": "Give a number of days."}) from exc
        return Response(
            {"currency": company.currency_id, "days": days, "rows": slow_moving(company, days)}
        )


class ItemOverviewView(APIView):
    """GET /inventory/items/<product id>/?company=: the item card (stock per warehouse,
    reserved, coming in, latest movements)."""

    permission_classes = [ErpPermission]
    action_permissions = {"api": "inventory.stock.view"}
    action = "api"  # a fixed key into action_permissions (also lets the API schema build)

    @extend_schema(parameters=[OpenApiParameter("company", int, required=True)])
    def get(self, request, product_id):
        from apps.catalog.models import Product

        from .item import item_overview

        company = _company_for(request, request.query_params.get("company"), "inventory.stock.view")
        product = Product.objects.select_related("uom", "category").filter(pk=product_id).first()
        if product is None:
            raise NotFound("Product not found.")
        warehouses = _warehouse_ids(request, company, "inventory.stock.view")
        card = item_overview(company, product, warehouses, hidden_warehouses(request.user))
        if not _sees_reserved(request.user, company):
            for row in [card["totals"], *card["warehouses"]]:
                row["reserved"] = None
        return Response(card)


class StockEntryView(APIView):
    """GET  /inventory/stock-entry/?products=1,2,3: every country and store the user may stock,
    with what each product has now and its average cost.
    POST /inventory/stock-entry/ {date, reason, note, entries: [{warehouse, product, quantity,
    unit_cost}]}: one posted stock adjustment per store."""

    def _check(self, request):
        from .stock_entry import CREATE

        if not request.user.is_superuser and not request.user.has_erp_permission(CREATE):
            raise PermissionDenied()

    def get(self, request):
        from .stock_entry import grid

        self._check(request)
        raw = request.query_params.get("products") or ""
        ids = [int(part) for part in raw.split(",") if part.strip().isdigit()][:30]
        return Response(grid(request.user, ids))

    @extend_schema(request=serializers.StockEntrySerializer)
    def post(self, request):
        from .stock_entry import add_stock

        self._check(request)
        data = serializers.StockEntrySerializer(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        try:
            posted = add_stock(
                request.user,
                values["date"],
                values["reason"],
                values.get("note", ""),
                values["entries"],
                ignore_minus=values.get("ignore_minus", False),
            )
        except StockError as exc:
            _raise(exc)
        return Response(
            {
                "adjustments": [
                    {"id": row.pk, "number": row.number, "warehouse": row.warehouse.name}
                    for row in posted
                ]
            }
        )
