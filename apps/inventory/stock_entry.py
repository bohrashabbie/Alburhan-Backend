"""Add stock for one or several products (e.g. the colour variants of one model) to many stores, in
every country, at once. Each store gets its own posted stock adjustment, so the books, the stock
movements and the average cost are exactly as if the adjustments were entered one by one."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

from apps.accounting.models import Account
from apps.catalog.models import Product
from apps.organization.models import Company, Warehouse

from .models import ProductCost, StockAdjustment, StockAdjustmentLine, StockBalance, StockStatus
from .services import StockError, clear_minus, post_adjustment

ZERO = Decimal("0")
CREATE, POST = "inventory.adjustment.create", "inventory.adjustment.post"
OPENING_EQUITY = "3300"  # owners' current account: the other side of opening stock


def _allowed(user, warehouse: Warehouse) -> bool:
    if user.is_superuser:
        return True
    return all(
        user.has_erp_permission(code, warehouse.company_id, warehouse.branch_id)
        for code in (CREATE, POST)
    )


def grid(user, product_ids: list[int]) -> dict:
    """Every country and store the user may add stock to, with what each product has there now
    and its average cost in that country."""
    products = list(
        Product.objects.filter(pk__in=product_ids).select_related("uom").order_by("sku")
    )
    stores = (
        Warehouse.objects.filter(is_active=True, company__is_active=True)
        .exclude(warehouse_type=Warehouse.WarehouseType.TRANSIT)
        .select_related("company", "branch")
        .order_by("company__name", "name")
    )
    stores = [store for store in stores if _allowed(user, store)]
    on_hand = defaultdict(lambda: ZERO)
    for row in (
        StockBalance.objects.filter(
            warehouse__in=stores, product__in=products, status=StockStatus.AVAILABLE
        )
        .values("warehouse_id", "product_id")
        .annotate(quantity=Sum("quantity"))
    ):
        on_hand[(row["warehouse_id"], row["product_id"])] = row["quantity"]
    costs = {
        (row.company_id, row.product_id): row.average_cost
        for row in ProductCost.objects.filter(product__in=products)
    }
    countries: dict[int, dict] = {}
    for store in stores:
        company = store.company
        country = countries.setdefault(
            company.pk,
            {
                "id": company.pk,
                "code": company.code,
                "name": company.name,
                "currency": company.currency_id,
                "costs": {
                    str(product.pk): str(costs.get((company.pk, product.pk), ZERO))
                    for product in products
                },
                "stores": [],
            },
        )
        country["stores"].append(
            {
                "id": store.pk,
                "name": store.name,
                "branch_name": store.branch.name if store.branch_id else None,
                "on_hand": {
                    str(product.pk): str(on_hand[(store.pk, product.pk)]) for product in products
                },
            }
        )
    return {
        "products": [
            {
                "id": product.pk,
                "sku": product.sku,
                "name": product.name,
                "uom": product.uom.code,
                "model_code": product.model_code,
            }
            for product in products
        ],
        "countries": list(countries.values()),
    }


@transaction.atomic
def add_stock(
    user, on_date: date, reason: str, note: str, entries: list[dict], ignore_minus: bool = False
) -> list:
    """entries: [{warehouse, product, quantity, unit_cost}]. Returns the posted adjustments."""
    if reason not in (StockAdjustment.Reason.OPENING, StockAdjustment.Reason.CORRECTION):
        raise StockError("Choose opening stock or stock received.", "reason")
    wanted = [entry for entry in entries if entry["quantity"]]
    if not wanted:
        raise StockError("Enter a quantity for at least one store.", "entries")
    stores = {
        store.pk: store
        for store in Warehouse.objects.select_related("company").filter(
            pk__in={entry["warehouse"] for entry in wanted}
        )
    }
    products = {
        product.pk: product
        for product in Product.objects.filter(pk__in={entry["product"] for entry in wanted})
    }
    by_store: dict[int, list[dict]] = defaultdict(list)
    for entry in wanted:
        store = stores.get(entry["warehouse"])
        product = products.get(entry["product"])
        if store is None or product is None:
            raise StockError("A store or product on the sheet no longer exists.", "entries")
        if not _allowed(user, store):
            raise StockError(f"You can't add stock to {store.name}.", "entries")
        if store.warehouse_type == Warehouse.WarehouseType.TRANSIT:
            raise StockError(f"{store.name} only holds goods in transfer.", "entries")
        if entry["quantity"] < 0:
            raise StockError(
                "Quantities are added; use a stock adjustment to remove stock.", "entries"
            )
        if entry.get("unit_cost") is not None and entry["unit_cost"] < 0:
            raise StockError("A cost can't be negative.", "entries")
        if product.product_type == Product.ProductType.SERVICE:
            raise StockError(
                f"{product.sku} is saved as a Service, so it holds no stock. Open the product, "
                "change its Type to Stock item and save, then add the stock.",
                "entries",
            )
        by_store[store.pk].append(entry)

    equity: dict[int, Account | None] = {}
    posted = []
    for store_id, rows in by_store.items():
        store = stores[store_id]
        company: Company = store.company
        counter = None
        if reason == StockAdjustment.Reason.OPENING:
            if company.pk not in equity:
                equity[company.pk] = Account.objects.filter(
                    company=company, code=OPENING_EQUITY
                ).first()
            counter = equity[company.pk]
        if ignore_minus:
            clear_minus(company, store, [row["product"] for row in rows], on_date, user)
        adjustment = StockAdjustment.objects.create(
            company=company,
            date=on_date,
            warehouse=store,
            reason=reason,
            counter_account=counter,
            note=note,
            created_by=user,
            updated_by=user,
        )
        StockAdjustmentLine.objects.bulk_create(
            [
                StockAdjustmentLine(
                    adjustment=adjustment,
                    product=products[row["product"]],
                    quantity=row["quantity"],
                    unit_cost=row.get("unit_cost"),
                )
                for row in rows
            ]
        )
        posted.append(post_adjustment(adjustment, user))
    return posted
