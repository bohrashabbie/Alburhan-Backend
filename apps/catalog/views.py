import csv
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Count, DecimalField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.text import slugify
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.core.csv_import import read_rows, run_import
from apps.core.images import check_pdf, image_action
from apps.core.viewsets import AuditedModelViewSet, CompanyScopedModelViewSet

from . import serializers
from .models import Brand, PriceList, PriceListItem, Product, ProductCategory, UnitOfMeasure
from .services import get_unit_price


class BrandViewSet(AuditedModelViewSet):
    queryset = Brand.objects.all()
    serializer_class = serializers.BrandSerializer
    permission_resource = "catalog.brand"
    filterset_fields = ["is_active", "is_own_brand"]
    search_fields = ["code", "name", "name_ar"]


class ProductCategoryViewSet(AuditedModelViewSet):
    queryset = ProductCategory.objects.annotate(product_count=Count("products"))
    serializer_class = serializers.ProductCategorySerializer
    permission_resource = "catalog.category"
    action_permissions = {"image": "catalog.category.update"}
    filterset_fields = ["is_active", "group", "parent"]
    search_fields = ["code", "name", "name_ar"]

    image = image_action("image", "catalog.category.update")


class UnitOfMeasureViewSet(AuditedModelViewSet):
    queryset = UnitOfMeasure.objects.all()
    serializer_class = serializers.UnitOfMeasureSerializer
    permission_resource = "catalog.unit"
    filterset_fields = ["is_active"]
    search_fields = ["code", "name", "name_ar"]


class ProductViewSet(AuditedModelViewSet):
    queryset = Product.objects.select_related("category", "brand", "uom")
    serializer_class = serializers.ProductSerializer
    permission_resource = "catalog.product"
    filterset_fields = [
        "is_active",
        "product_type",
        "category",
        "brand",
        "application",
        "dimming",
        "ip_rating",
        "model_code",
    ]
    action_permissions = {
        "image": "catalog.product.update",
        "datasheet": "catalog.product.update",
        "import_csv": "catalog.product.create",
        "export": "catalog.product.view",
    }
    search_fields = ["sku", "model_code", "barcode", "name", "name_ar"]
    ordering_fields = ["sku", "name", "wattage", "created_at", "stock_quantity", "list_price"]

    image = image_action("image", "catalog.product.update")

    @extend_schema(request=None)
    @action(detail=True, methods=["post", "delete"])
    def datasheet(self, request, pk=None):
        """Set (multipart `file`, a PDF up to 5 MB) or remove the product's datasheet."""
        product = self.get_object()
        file = check_pdf(request.FILES.get("file")) if request.method == "POST" else None
        if product.datasheet:
            product.datasheet.delete(save=False)
        product.datasheet = file
        product.updated_by = request.user
        product.save()
        return Response(self.get_serializer(product).data)

    def _stock_company(self):
        """The company whose quantities, price and cost the list shows (?company=), when the
        user works there."""
        from apps.organization.models import Company

        raw = self.request.query_params.get("company") or ""
        if not raw.isdigit() or int(raw) not in self.request.user.allowed_company_ids():
            return None
        return Company.objects.filter(pk=raw).first()

    def _sees_cost(self, company) -> bool:
        from apps.access.services import is_company_admin

        user = self.request.user
        return is_company_admin(user, company.pk) or user.has_erp_permission(
            "accounting.report.view", company_id=company.pk
        )

    def _balances(self, company):
        """Sellable stock in the company's stores (one store with ?warehouse=)."""
        from apps.access.outdoor import hidden_warehouses
        from apps.inventory.models import StockBalance

        balances = StockBalance.objects.filter(company=company, status="available").exclude(
            warehouse__warehouse_type="transit"
        )
        if hidden := hidden_warehouses(self.request.user):
            balances = balances.exclude(warehouse__in=hidden)
        store = self.request.query_params.get("warehouse") or ""
        return balances.filter(warehouse_id=store) if store.isdigit() else balances

    def perform_create(self, serializer):
        self._save_with_price(serializer, super().perform_create)

    def perform_update(self, serializer):
        self._save_with_price(serializer, super().perform_update)

    def _save_with_price(self, serializer, save):
        """Saves the product and, when `selling_price` is given, its price in the default price
        list of ?company=. That needs the permission to change price lists."""
        given = "selling_price" in serializer.validated_data
        price = serializer.validated_data.pop("selling_price", None)
        if not given:
            return save(serializer)
        company = self._stock_company()
        if company is None:
            raise ValidationError({"selling_price": "Choose the company the price is for."})
        user = self.request.user
        if not user.has_erp_permission("catalog.price_list.update", company_id=company.pk):
            raise PermissionDenied("You can't change selling prices.")
        prices = PriceListItem.objects.filter(
            price_list__company=company, price_list__is_default=True
        )
        with transaction.atomic():
            save(serializer)
            product = serializer.instance
            item = prices.filter(product=product).order_by("min_quantity").first()
            if price is None:
                if item:
                    raise ValidationError({"selling_price": "Type the price, or 0."})
                return
            price_list = PriceList.objects.filter(company=company, is_default=True).first()
            if price_list is None:
                raise ValidationError({"selling_price": "This company has no default price list."})
            decimals = price_list.currency.decimal_places
            if price != price.quantize(Decimal(1).scaleb(-decimals)):
                raise ValidationError(
                    {"selling_price": f"{price_list.currency_id} allows {decimals} decimal places."}
                )
            if item is None:
                PriceListItem.objects.create(
                    price_list=price_list,
                    product=product,
                    unit_price=price,
                    created_by=user,
                    updated_by=user,
                )
            elif item.unit_price != price:
                item.unit_price = price
                item.updated_by = user
                item.save()
            product.list_price = price

    def _list_price(self, company):
        return Subquery(
            PriceListItem.objects.filter(
                price_list__company=company, price_list__is_default=True, product=OuterRef("pk")
            )
            .order_by("min_quantity")
            .values("unit_price")[:1]
        )

    def get_queryset(self):
        from apps.inventory.models import ProductCost

        queryset = super().get_queryset()
        if self.action not in ("list", "export", "retrieve"):
            return queryset
        quantity_field = DecimalField(max_digits=18, decimal_places=4)
        company = self._stock_company()
        if self.action == "retrieve":
            return queryset.annotate(list_price=self._list_price(company)) if company else queryset
        if company is None:
            nothing = Value(None, output_field=quantity_field)
            return queryset.annotate(
                stock_quantity=nothing, list_price=nothing, average_cost=nothing
            )
        quantity = (
            self._balances(company)
            .filter(product=OuterRef("pk"))
            .values("product")
            .annotate(total=Sum("quantity"))
            .values("total")
        )
        cost = ProductCost.objects.filter(company=company, product=OuterRef("pk")).values(
            "average_cost"
        )[:1]
        return queryset.annotate(
            stock_quantity=Coalesce(Subquery(quantity), Value(0), output_field=quantity_field),
            list_price=self._list_price(company),
            average_cost=Subquery(cost),
        )

    def _by_store(self, company, product_ids) -> dict[int, list[tuple[str, Decimal]]]:
        found: dict[int, list[tuple[str, Decimal]]] = {}
        rows = (
            self._balances(company)
            .filter(product_id__in=product_ids)
            .exclude(quantity=0)
            .values("product_id", "warehouse__name")
            .annotate(total=Sum("quantity"))
            .order_by("warehouse__name")
        )
        for row in rows:
            found.setdefault(row["product_id"], []).append((row["warehouse__name"], row["total"]))
        return found

    def list(self, request, *args, **kwargs):
        """With ?company= each product also carries its quantity (in all stores, and store by
        store), its price in the default price list and, for those who may see it, its cost."""
        response = super().list(request, *args, **kwargs)
        company = self._stock_company()
        rows = response.data["results"] if isinstance(response.data, dict) else response.data
        if company is None:
            return response
        by_store = self._by_store(company, [row["id"] for row in rows])
        sees_cost = self._sees_cost(company)
        for row in rows:
            row["stock_stores"] = [
                {"name": name, "quantity": str(quantity)}
                for name, quantity in by_store.get(row["id"], [])
            ]
            if not sees_cost:
                row["average_cost"] = None
        return response

    @extend_schema(responses=None)
    @action(detail=False, methods=["get"])
    def export(self, request):
        """The product list as a sheet for Excel: every product that matches the filters, with
        its price and the quantity in each store. Needs ?company=."""
        from apps.access.outdoor import hidden_warehouses
        from apps.organization.models import Warehouse

        company = self._stock_company()
        if company is None:
            raise ValidationError({"company": "Choose the company."})
        products = list(self.filter_queryset(self.get_queryset()))
        by_store = self._by_store(company, [product.pk for product in products])
        stores = list(
            Warehouse.objects.filter(company=company, is_active=True)
            .exclude(warehouse_type="transit")
            .exclude(pk__in=hidden_warehouses(request.user))
            .order_by("name")
            .values_list("name", flat=True)
        )
        sees_cost = self._sees_cost(company)

        def plain(value):
            return "" if value is None else format(Decimal(value).normalize(), "f")

        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="products.csv"'
        response.write("\ufeff")  # so Excel reads Arabic names
        sheet = csv.writer(response)
        sheet.writerow(
            ["Code", "Name", "Brand", "Category", "Unit", "Price"]
            + (["Cost"] if sees_cost else [])
            + ["Quantity", *stores]
        )
        for product in products:
            here = dict(by_store.get(product.pk, []))
            sheet.writerow(
                [
                    product.sku,
                    product.name,
                    product.brand.name if product.brand else "",
                    product.category.name,
                    product.uom.code,
                    plain(product.list_price),
                ]
                + ([plain(product.average_cost)] if sees_cost else [])
                + [plain(product.stock_quantity), *[plain(here.get(store)) for store in stores]]
            )
        return response

    @extend_schema(request=None, responses=None)
    @action(detail=False, methods=["post"], url_path="import")
    def import_csv(self, request):
        """Add or update products from a CSV file, matched by SKU.

        Columns: sku*, name*, category*, name_ar, brand, unit, barcode, model_code, rack_no.
        A category or brand that doesn't exist yet is created. `price` fills the default price
        list of the company given as ?company=."""
        rows = read_rows(request, ["sku", "name", "category"])
        units = {unit.code.lower(): unit for unit in UnitOfMeasure.objects.all()}
        price_list = None
        if request.query_params.get("company"):
            price_list = PriceList.objects.filter(
                company_id=request.query_params["company"], is_default=True
            ).first()
        user = request.user

        def lookup(model, label, max_length):
            if not label:
                return None
            found = (
                model.objects.filter(name__iexact=label).first()
                or model.objects.filter(code__iexact=label).first()
            )
            if found:
                return found
            code = slugify(label)[:max_length] or f"x{model.objects.count() + 1}"
            while model.objects.filter(code=code).exists():
                code = f"{code[: max_length - 4]}-{model.objects.count() + 1}"
            return model.objects.create(code=code, name=label, created_by=user, updated_by=user)

        def save_row(row):
            sku, name = row.get("sku"), row.get("name")
            if not sku or not name:
                raise ValueError("sku and name are required.")
            if not row.get("category"):
                raise ValueError("category is required.")
            unit = units.get((row.get("unit") or "pcs").lower())
            if unit is None:
                raise ValueError(
                    f"Unknown unit {row.get('unit')!r}. Use one of: {', '.join(sorted(units))}."
                )
            values = {
                "name": name[:200],
                "name_ar": row.get("name_ar", "")[:200],
                "category": lookup(ProductCategory, row["category"], 40),
                "brand": lookup(Brand, row.get("brand"), 30),
                "uom": unit,
                "barcode": row.get("barcode") or None,
                "model_code": row.get("model_code", "")[:50],
                "rack_no": row.get("rack_no", "")[:40],
                "updated_by": user,
            }
            product, created = Product.objects.update_or_create(
                sku=sku[:50], defaults=values, create_defaults={**values, "created_by": user}
            )
            if row.get("price") and price_list is not None:
                try:
                    price = Decimal(row["price"])
                except InvalidOperation as exc:
                    raise ValueError(f"price {row['price']!r} is not a number.") from exc
                PriceListItem.objects.update_or_create(
                    price_list=price_list,
                    product=product,
                    min_quantity=1,
                    defaults={"unit_price": price, "updated_by": user},
                    create_defaults={"unit_price": price, "created_by": user, "updated_by": user},
                )
            return "created" if created else "updated"

        return Response(run_import(rows, save_row))


class PriceListViewSet(CompanyScopedModelViewSet):
    branch_roles_cover_company = True
    queryset = PriceList.objects.select_related("company", "currency").annotate(
        item_count=Count("items")
    )
    serializer_class = serializers.PriceListSerializer
    permission_resource = "catalog.price_list"
    action_permissions = {"price": "catalog.price_list.view"}
    filterset_fields = ["company", "currency", "is_active", "is_default"]
    search_fields = ["code", "name", "name_ar"]

    @extend_schema(
        parameters=[
            OpenApiParameter("product", int, required=True),
            OpenApiParameter("quantity", str, description="Defaults to 1"),
            OpenApiParameter("date", str, description="YYYY-MM-DD, defaults to today"),
        ]
    )
    @action(detail=True, methods=["get"])
    def price(self, request, pk=None):
        """The unit price this list gives a product for a quantity on a date."""
        price_list = self.get_object()
        params = request.query_params
        try:
            product = Product.objects.get(pk=params.get("product"))
            quantity = Decimal(params.get("quantity") or "1")
        except (Product.DoesNotExist, ValueError, InvalidOperation) as exc:
            raise ValidationError({"product": "Give a valid product and quantity."}) from exc
        on_date = parse_date(params.get("date") or "") or timezone.localdate()
        unit_price = get_unit_price(price_list, product, quantity, on_date)
        return Response(
            {
                "price_list": price_list.pk,
                "product": product.pk,
                "quantity": str(quantity),
                "date": on_date.isoformat(),
                "currency": price_list.currency_id,
                "unit_price": None if unit_price is None else str(unit_price),
            }
        )


class PriceListItemViewSet(CompanyScopedModelViewSet):
    """Prices inside a price list. Viewing needs price_list.view; changing needs price_list.update."""

    branch_roles_cover_company = True

    queryset = PriceListItem.objects.select_related(
        "price_list", "price_list__currency", "product", "product__uom"
    )
    serializer_class = serializers.PriceListItemSerializer
    company_lookup = "price_list__company"
    action_permissions = {
        "list": "catalog.price_list.view",
        "retrieve": "catalog.price_list.view",
        "create": "catalog.price_list.update",
        "update": "catalog.price_list.update",
        "partial_update": "catalog.price_list.update",
        "destroy": "catalog.price_list.update",
    }
    filterset_fields = ["price_list", "product"]
    search_fields = ["product__sku", "product__name", "product__model_code", "product__barcode"]

    def target_company(self, data, instance=None):
        price_list = data.get("price_list") or getattr(instance, "price_list", None)
        return price_list.company if price_list else None
