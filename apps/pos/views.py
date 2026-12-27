from decimal import Decimal

import django_filters
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.access.outdoor import hidden_warehouses
from apps.catalog.models import Product
from apps.core.viewsets import CompanyScopedModelViewSet, CompanyScopedViewSetMixin

from . import serializers
from .models import Coupon, GiftCard, Register, Sale, SalePayment, Shift
from .services import (
    PosError,
    close_shift,
    issue_gift_card,
    make_sale,
    open_shift,
    register_catalog,
    stock_by_store,
    stock_by_store_many,
    till_shift,
    today_summary,
    usable_coupon,
    usable_gift_card,
    void_sale,
)


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _raise(exc: PosError):
    raise ValidationError({exc.field: exc.message} if exc.field else {"detail": exc.message})


class RegisterViewSet(CompanyScopedModelViewSet):
    queryset = Register.objects.select_related(
        "branch", "warehouse", "price_list", "cash_journal", "card_journal", "walk_in_customer"
    ).prefetch_related(
        Prefetch(
            "shifts",
            queryset=Shift.objects.filter(status=Shift.Status.OPEN).select_related("opened_by"),
            to_attr="open_shifts",
        )
    )
    serializer_class = serializers.RegisterSerializer
    permission_resource = "pos.register"
    action_permissions = {
        "catalog": "pos.sale.create",
        "stock": "pos.sale.create",
        "stores": "pos.sale.create",
        "today": "pos.sale.create",
        "manual_product": "pos.sale.create",
    }
    branch_lookup = "branch"
    branch_field = "branch"
    filterset_fields = ["company", "branch", "is_active"]
    search_fields = ["code", "name", "name_ar"]
    ordering_fields = ["code", "name"]

    @action(detail=True, methods=["get"])
    def catalog(self, request, pk=None):
        """Products this register can sell, with price, photo and free stock."""
        # Not get_object(): the list search filter must not apply to the register itself.
        register = get_object_or_404(self.get_queryset(), pk=pk)
        category = request.query_params.get("category") or None
        try:
            category_id = int(category) if category else None
        except ValueError:
            category_id = None
        return Response(
            register_catalog(
                register,
                search=request.query_params.get("search", ""),
                category_id=category_id,
                limit=min(int(request.query_params.get("limit", 60) or 60), 200),
                brand_id=_int_or_none(request.query_params.get("brand")),
                featured=request.query_params.get("featured") in ("1", "true"),
            )
        )

    @action(detail=True, methods=["get", "post"], url_path="manual-product")
    def manual_product(self, request, pk=None):
        """GET ?list=categories|units: what the new-product form offers, for a cashier who
        can't open the catalogue itself.

        POST: a product the customer is buying that isn't in the catalogue yet: it is added to the
        catalogue, the pieces in hand are booked into the till's store (so the sale doesn't run
        the store below zero) and, with a price, it goes on the till's price list. Answers with
        the product as the till lists it."""
        from django.db import transaction

        from apps.catalog.models import PriceListItem
        from apps.inventory.serializers import ManualProductSerializer
        from apps.inventory.services import StockError, register_manual_product

        from .services import price_list_for

        register = get_object_or_404(self.get_queryset(), pk=pk)
        if request.method == "GET":
            from apps.catalog.models import ProductCategory, UnitOfMeasure
            from apps.catalog.serializers import ProductCategorySerializer, UnitOfMeasureSerializer

            if request.query_params.get("list") == "units":
                rows = UnitOfMeasureSerializer(
                    UnitOfMeasure.objects.filter(is_active=True), many=True
                ).data
            else:
                rows = ProductCategorySerializer(
                    ProductCategory.objects.filter(is_active=True),
                    many=True,
                    context={"request": request},
                ).data
            return Response({"count": len(rows), "next": None, "previous": None, "results": rows})
        data = ManualProductSerializer(
            data={
                **{key: request.data[key] for key in request.data},
                "warehouse": register.warehouse_id,
            }
        )
        data.is_valid(raise_exception=True)
        try:
            price = Decimal(str(request.data.get("price") or 0))
        except ArithmeticError as exc:
            raise ValidationError({"price": "Give the price as a number."}) from exc
        if price < 0:
            raise ValidationError({"price": "The price can't be negative."})
        try:
            with transaction.atomic():
                product, _ = register_manual_product(
                    request.user, data.validated_data, source="the till"
                )
                price_list = price_list_for(register, timezone.localdate())
                if price > 0 and price_list is not None:
                    PriceListItem.objects.create(
                        price_list=price_list, product=product, unit_price=price
                    )
        except StockError as exc:
            raise ValidationError({exc.field or "detail": exc.message}) from exc
        listed = register_catalog(register, search=product.sku, limit=20)["products"]
        found = next((row for row in listed if row["id"] == product.pk), None)
        return Response({"product": found}, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"])
    def stock(self, request, pk=None):
        """Free stock of ?product= in every store of the company, to take an order from several."""
        register = get_object_or_404(self.get_queryset(), pk=pk)
        product = get_object_or_404(
            Product.objects.all(), pk=request.query_params.get("product") or 0
        )
        return Response(stock_by_store(register, product, hidden_warehouses(request.user)))

    @action(detail=True, methods=["get"], url_path="stores")
    def stores(self, request, pk=None):
        """Free stock of each of ?products=1,2,3 in every store: the cashier says where each
        product of the sale is taken from."""
        register = get_object_or_404(self.get_queryset(), pk=pk)
        ids = [
            int(part)
            for part in (request.query_params.get("products") or "").split(",")
            if part.strip().isdigit()
        ][:200]
        rows = stock_by_store_many(register, ids, hidden_warehouses(request.user))
        return Response({str(product): stores for product, stores in rows.items()})

    @action(detail=True, methods=["get"])
    def today(self, request, pk=None):
        """Today's sales count, total and profit on this register."""
        register = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(today_summary(register))


class ShiftFilter(django_filters.FilterSet):
    date_from = django_filters.DateFilter(field_name="opened_at", lookup_expr="date__gte")
    date_to = django_filters.DateFilter(field_name="opened_at", lookup_expr="date__lte")

    class Meta:
        model = Shift
        fields = ["company", "register", "status", "opened_by"]


class ShiftViewSet(
    CompanyScopedViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Shifts are opened and closed through actions, never edited."""

    queryset = Shift.objects.select_related(
        "register", "register__branch", "opened_by", "closed_by"
    )
    serializer_class = serializers.ShiftSerializer
    permission_resource = "pos.shift"
    action_permissions = {"open": "pos.shift.open", "close": "pos.shift.close"}
    branch_lookup = "register__branch"
    filterset_class = ShiftFilter
    search_fields = ["number", "register__code", "register__name"]
    ordering_fields = ["opened_at", "closed_at", "number"]

    def _fresh(self, pk):
        return self.get_serializer(self.get_queryset().get(pk=pk)).data

    @extend_schema(request=serializers.OpenShiftSerializer)
    @action(detail=False, methods=["post"])
    def open(self, request):
        data = serializers.OpenShiftSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        register = data.validated_data["register"]
        user = request.user
        if not user.is_superuser and not user.has_erp_permission(
            "pos.shift.open", company_id=register.company_id, branch_id=register.branch_id
        ):
            raise PermissionDenied("You can't open a shift on this register.")
        try:
            shift = open_shift(register, user, data.validated_data["opening_cash"])
        except PosError as exc:
            _raise(exc)
        return Response(self._fresh(shift.pk), status=status.HTTP_201_CREATED)

    @extend_schema(request=serializers.CloseShiftSerializer)
    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        shift = self.get_object()
        data = serializers.CloseShiftSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            close_shift(
                shift,
                request.user,
                data.validated_data["closing_cash"],
                data.validated_data.get("notes", ""),
            )
        except PosError as exc:
            _raise(exc)
        return Response(self._fresh(pk))


class SaleFilter(django_filters.FilterSet):
    date_from = django_filters.DateFilter(field_name="date", lookup_expr="gte")
    date_to = django_filters.DateFilter(field_name="date", lookup_expr="lte")
    register = django_filters.NumberFilter(field_name="shift__register_id")

    class Meta:
        model = Sale
        fields = ["company", "branch", "shift", "customer", "status"]


class SaleViewSet(
    CompanyScopedViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    queryset = Sale.objects.select_related(
        "customer",
        "branch",
        "shift",
        "shift__register",
        "invoice",
        "credit_note",
        "created_by",
    ).prefetch_related(
        "invoice__lines__product__uom",
        "invoice__lines__product__category",
        Prefetch("payments", queryset=SalePayment.objects.select_related("receipt")),
    )
    serializer_class = serializers.SaleSerializer
    permission_resource = "pos.sale"
    action_permissions = {"checkout": "pos.sale.create", "void": "pos.sale.void"}
    branch_lookup = "branch"
    filterset_class = SaleFilter
    search_fields = ["number", "customer__name", "customer__mobile", "customer__phone"]
    ordering_fields = ["date", "number", "total", "created_at"]

    def _fresh(self, pk):
        return self.get_serializer(self.get_queryset().get(pk=pk)).data

    @extend_schema(request=serializers.CartSerializer)
    @action(detail=False, methods=["post"])
    def checkout(self, request):
        data = serializers.CartSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        cart = data.validated_data
        shift: Shift | None = cart.get("shift")
        register: Register = cart.get("register") or shift.register
        user = request.user
        if not user.is_superuser and not user.has_erp_permission(
            "pos.sale.create", company_id=register.company_id, branch_id=register.branch_id
        ):
            raise PermissionDenied("You can't sell on this till.")
        try:
            # Staff don't open or close sessions: the till's open one is used, or one is opened.
            if (
                shift is None
                or shift.status != Shift.Status.OPEN
                or shift.register_id != register.pk
            ):
                shift = till_shift(register, user)
            sale = make_sale(
                shift,
                user,
                [dict(line) for line in cart["lines"]],
                [dict(payment) for payment in cart["payments"]],
                customer=cart.get("customer"),
                reference=cart.get("reference", ""),
                coupon=cart.get("coupon", ""),
                shipping=cart.get("shipping") or Decimal(0),
                sample=cart.get("sample", False),
                sale_note=cart.get("sale_note", ""),
                staff_note=cart.get("staff_note", ""),
                payment_note=cart.get("payment_note", ""),
                on_date=cart.get("date"),
            )
        except PosError as exc:
            _raise(exc)
        return Response(self._fresh(sale.pk), status=status.HTTP_201_CREATED)

    @extend_schema(request=serializers.VoidSerializer)
    @action(detail=True, methods=["post"])
    def void(self, request, pk=None):
        sale = self.get_object()
        data = serializers.VoidSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            void_sale(sale, request.user, data.validated_data["reason"])
        except PosError as exc:
            _raise(exc)
        return Response(self._fresh(pk))


def _company_of(request, code: str):
    """The company named in ?company=, if the user holds `code` there."""
    from apps.organization.models import Company

    company = Company.objects.filter(pk=request.query_params.get("company") or 0).first()
    if company is None or not request.user.has_erp_permission(code, company_id=company.pk):
        raise PermissionDenied("You can't use the till in that company.")
    return company


class CouponViewSet(CompanyScopedModelViewSet):
    queryset = Coupon.objects.select_related("company")
    serializer_class = serializers.CouponSerializer
    permission_resource = "pos.coupon"
    action_permissions = {"check": "pos.sale.create"}
    filterset_fields = ["company", "is_active"]
    search_fields = ["code"]

    @action(detail=False, methods=["get"])
    def check(self, request):
        """What a code is worth, for the cashier who typed it."""
        from django.utils import timezone

        company = _company_of(request, "pos.sale.create")
        try:
            coupon = usable_coupon(
                company, request.query_params.get("code", ""), timezone.localdate()
            )
        except PosError as exc:
            _raise(exc)
        return Response({"code": coupon.code, "discount_percent": str(coupon.discount_percent)})


class GiftCardViewSet(CompanyScopedModelViewSet):
    """Cards are sold (created) and switched off, never edited: the balance only moves at the till."""

    queryset = GiftCard.objects.select_related("company", "customer", "paid_into")
    serializer_class = serializers.GiftCardSerializer
    permission_resource = "pos.gift_card"
    action_permissions = {"check": "pos.sale.create", "deactivate": "pos.gift_card.create"}
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = ["company", "is_active", "customer"]
    search_fields = ["code", "customer__name"]

    def perform_create(self, serializer):
        from django.db import transaction

        with transaction.atomic():
            card = serializer.save(created_by=self.request.user, updated_by=self.request.user)
            try:
                issue_gift_card(card, self.request.user)
            except PosError as exc:
                _raise(exc)

    @action(detail=False, methods=["get"])
    def check(self, request):
        from django.utils import timezone

        company = _company_of(request, "pos.sale.create")
        try:
            card = usable_gift_card(
                company, request.query_params.get("code", ""), timezone.localdate()
            )
        except PosError as exc:
            _raise(exc)
        return Response({"code": card.code, "balance": str(card.balance)})

    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        card = self.get_object()
        card.is_active = False
        card.updated_by = request.user
        card.save(update_fields=["is_active", "updated_by", "updated_at"])
        return Response(self.get_serializer(card).data)
