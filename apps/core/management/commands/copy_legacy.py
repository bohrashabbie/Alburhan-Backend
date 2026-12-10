"""Copy the previous system's products and stock onto the current catalogue.

The catalogue was rebuilt from the Al-Burhan product list on 1 Dec 2026, so the old products are
first matched to it (old code = our barcode, old model number = our SKU or model code). Old
products with no match are added, as sellable products under their old category and brand.
Then every store's quantity is set to what the previous system shows: one adjustment per
store, at the old cost, against 3300 Owners' current account. Minus quantities there start at
zero; fractions of a piece are rounded down. Safe to run again: a second run only posts the
differences.

    manage.py copy_legacy <folder> --company KW --dry-run
    manage.py copy_legacy <folder> --company KW --products
    manage.py copy_legacy <folder> --company KW --stock
"""

import json
import re
from collections import defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from .import_legacy import MARK, UNITS, number, text
from .import_legacy import Command as ImportLegacy

NOTE = "Copied from the previous system"


def key(value) -> str:
    """Codes compared without case, spaces or punctuation."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


class _DryRun(Exception):
    pass


class Command(BaseCommand):
    help = (
        "Match the previous system's products to the catalogue, add the missing ones, copy stock."
    )

    def add_arguments(self, parser):
        parser.add_argument("folder")
        parser.add_argument("--company", default="KW")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--products", action="store_true", help="Match and add products.")
        parser.add_argument("--stock", action="store_true", help="Set store quantities.")
        parser.add_argument(
            "--check", action="store_true", help="Only report how the products match; no writes."
        )

    def handle(self, *args, **options):
        from pathlib import Path

        from auditlog.context import disable_auditlog

        from apps.organization.models import Company
        from apps.users.models import User

        if not (options["products"] or options["stock"] or options["check"]):
            raise CommandError("Give --check, --products, --stock or both.")
        self.folder = Path(options["folder"])
        self.company = Company.objects.get(code=options["company"])
        self.user = User.objects.filter(is_superuser=True).order_by("id").first()
        self.audit = {"created_by": self.user, "updated_by": self.user}
        self.report = {}
        self.rows = json.loads((self.folder / "products.json").read_text(encoding="utf-8"))
        if options["check"]:
            self.products(add=False)
            for name, value in self.report.items():
                self.stdout.write(f"  {name:<40} {value}")
            return
        try:
            with disable_auditlog(), transaction.atomic():
                mapping = self.products(add=options["products"])
                if options["stock"]:
                    self.stock(mapping)
                if options["dry_run"]:
                    raise _DryRun
        except _DryRun:
            self.stdout.write(self.style.WARNING("Dry run: nothing was saved."))
        for name, value in self.report.items():
            self.stdout.write(f"  {name:<40} {value}")

    # --- Products ---------------------------------------------------------------------------------

    def products(self, add: bool) -> dict[int, int]:
        """Old product id → product id, adding the old products that have no match."""
        from apps.catalog.models import (
            Brand,
            PriceList,
            PriceListItem,
            Product,
            ProductCategory,
            UnitOfMeasure,
        )

        catalogue = list(
            Product.objects.values_list("id", "sku", "barcode", "model_code", "name", "notes")
        )
        by_old_id, by_barcode, by_sku = {}, {}, {}
        by_model, by_name = defaultdict(set), defaultdict(set)
        for pk, sku, barcode, model_code, name, notes in catalogue:
            if notes.startswith(MARK) and (found := re.search(r"\(id (\d+)\)", notes)):
                by_old_id[int(found.group(1))] = pk
            if barcode:
                by_barcode[key(barcode)] = pk
            by_sku[key(sku)] = pk
            if model_code:
                by_model[key(model_code)].add(pk)
            by_name[key(name)].add(pk)

        def only(found: set):
            return next(iter(found)) if len(found) == 1 else None

        mapping, missing, how = {}, [], defaultdict(int)
        for row in self.rows:
            old_id, code, model = int(row["id"]), text(row["code"]), text(row["name"])
            for label, pk in (
                ("previous import", by_old_id.get(old_id)),
                ("barcode = old code", by_barcode.get(key(code)) if key(code) else None),
                ("SKU = old model", by_sku.get(key(model)) if key(model) else None),
                ("SKU = old code", by_sku.get(key(code)) if key(code) else None),
                ("model code = old model", only(by_model.get(key(model), set()))),
                ("name = old model", only(by_name.get(key(model), set()))),
            ):
                if pk:
                    mapping[old_id] = pk
                    how[label] += 1
                    break
            else:
                missing.append(row)
        for label, count in how.items():
            self.report[f"matched by {label}"] = count
        self.report["old products not in the catalogue"] = len(missing)
        if not add or not missing:
            return mapping

        units = {unit.code: unit for unit in UnitOfMeasure.objects.all()}
        cache = {}

        def named(model, label, max_length):
            label = label.strip() or "Uncategorised"
            if (model, label.lower()) not in cache:
                found = model.objects.filter(name__iexact=label).first()
                if found is None:
                    code = slugify(label)[:max_length] or "x"
                    base, n = code, 2
                    while model.objects.filter(code=code).exists():
                        code = f"{base[: max_length - 4]}-{n}"
                        n += 1
                    found = model.objects.create(code=code, name=label[:100], **self.audit)
                    self.report[f"{model.__name__} added"] = (
                        self.report.get(f"{model.__name__} added", 0) + 1
                    )
                cache[(model, label.lower())] = found
            return cache[(model, label.lower())]

        skus = {key(sku) for _pk, sku, *_ in catalogue}
        barcodes = set(by_barcode)
        new, prices = [], {}
        for row in missing:
            old_id, code, model = int(row["id"]), text(row["code"]), text(row["name"])
            sku = next(
                (
                    value[:50]
                    for value in (model, code, f"{model or code}-{old_id}", f"LEGACY-{old_id}")
                    if value and key(value[:50]) not in skus
                ),
                f"LEGACY-{old_id}",
            )
            skus.add(key(sku))
            barcode = code[:50] if code and key(code) not in barcodes else None
            if barcode:
                barcodes.add(key(barcode))
            new.append(
                Product(
                    sku=sku,
                    barcode=barcode,
                    name=(model or code or sku)[:200],
                    model_code=(model or sku)[:50],
                    category=named(ProductCategory, text(row["category"]), 40),
                    brand=named(Brand, text(row["brand"]), 30) if text(row["brand"]) else None,
                    uom=units[UNITS.get(text(row["unit"]).lower(), "PCS")],
                    standard_cost=max(number(row["cost"]), Decimal(0)),
                    notes=f"{MARK} (id {old_id}).",
                    **self.audit,
                )
            )
            prices[sku] = (old_id, number(row["price"]))
        Product.objects.bulk_create(new, batch_size=500)
        ids = dict(Product.objects.filter(sku__in=list(prices)).values_list("sku", "id"))
        for sku, (old_id, _price) in prices.items():
            mapping[old_id] = ids[sku]
        self.report["products added"] = len(new)

        price_list = PriceList.objects.filter(company=self.company, is_default=True).first()
        if price_list is not None:
            items = [
                PriceListItem(
                    price_list=price_list,
                    product_id=ids[sku],
                    min_quantity=1,
                    unit_price=price,
                    **self.audit,
                )
                for sku, (_old_id, price) in prices.items()
                if price > 0
            ]
            PriceListItem.objects.bulk_create(items, batch_size=500)
            self.report[f"prices added to {price_list.code}"] = len(items)
        (self.folder / "product-map.json").write_text(json.dumps(mapping), encoding="utf-8")
        return mapping

    # --- Stock ------------------------------------------------------------------------------------

    def stock(self, mapping: dict[int, int]):
        from apps.accounting.models import Account, AccountingSettings
        from apps.accounting.services import LineSpec, create_and_post
        from apps.catalog.models import Product
        from apps.core.fields import round_money
        from apps.inventory.models import (
            ProductCost,
            StockAdjustment,
            StockAdjustmentLine,
            StockBalance,
            StockMove,
            StockStatus,
        )
        from apps.inventory.services import post_adjustment
        from apps.organization.services import currency_decimals, next_document_number

        # The warehouse list of the original import: old store name → warehouse, made if missing.
        helper = ImportLegacy()
        helper.folder, helper.company, helper.audit, helper.report = (
            self.folder,
            self.company,
            self.audit,
            self.report,
        )
        warehouses = helper.warehouses()

        products = Product.objects.select_related("uom").in_bulk(set(mapping.values()))
        costs = {}
        for row in self.rows:
            pk = mapping.get(int(row["id"]))
            if pk and not costs.get(pk):  # several old products may share one product
                costs[pk] = max(number(row["cost"]), Decimal(0))
        target = defaultdict(Decimal)  # (warehouse id, product id) → quantity there
        counted = defaultdict(int)
        stock = json.loads((self.folder / "stock.json").read_text(encoding="utf-8"))
        for old_id, entry in stock.items():
            pk = mapping.get(int(old_id))
            table = entry.get("product_warehouse") or []
            if pk is None or len(table) < 2:
                counted["stock rows with no product"] += 1
                continue
            for name, quantity in zip(table[0], table[1], strict=False):
                quantity = number(quantity)
                if quantity < 0:
                    counted["minus quantities set to 0"] += 1
                    quantity = Decimal(0)
                if not products[pk].uom.allow_decimal and quantity != quantity.to_integral_value():
                    counted["fractions of a piece rounded down"] += 1
                    quantity = quantity.to_integral_value(rounding="ROUND_FLOOR")
                target[(warehouses[name].pk, pk)] += quantity
        current = defaultdict(Decimal)
        for warehouse_id, product_id, quantity in StockBalance.objects.filter(
            company=self.company, status=StockStatus.AVAILABLE, product_id__in=products
        ).values_list("warehouse_id", "product_id", "quantity"):
            current[(warehouse_id, product_id)] += quantity
        held = set(
            ProductCost.objects.filter(
                company=self.company, product_id__in=products, quantity__gt=0
            ).values_list("product_id", flat=True)
        )
        held |= {product_id for (_w, product_id), quantity in current.items() if quantity}
        # Products with no stock anywhere in the company: written in bulk. Products that already
        # hold stock: posted the normal way, for the difference only, so their cost stays right.
        fresh, changes = defaultdict(dict), defaultdict(dict)
        for (warehouse_id, product_id), quantity in target.items():
            difference = quantity - current.get((warehouse_id, product_id), Decimal(0))
            if not difference:
                continue
            if product_id in held:
                changes[warehouse_id][product_id] = difference
            elif quantity > 0:
                fresh[warehouse_id][product_id] = quantity
        for name, value in counted.items():
            self.report[name] = value

        equity = Account.objects.get(company=self.company, code="3300")
        inventory = AccountingSettings.objects.get(company=self.company).inventory
        if inventory is None:
            raise CommandError("Set the inventory account under Accounts → Default accounts first.")
        decimals = currency_decimals(self.company.currency_id)
        day = timezone.localdate()
        names = {w.pk: w.name for w in warehouses.values()}
        totals: dict[int, list] = {}
        grand = Decimal(0)

        for warehouse_id, lines in fresh.items():
            ProductCost.objects.filter(company=self.company, product_id__in=lines).delete()
            StockBalance.objects.filter(warehouse_id=warehouse_id, product_id__in=lines).delete()
            adjustment = StockAdjustment.objects.create(
                company=self.company,
                date=day,
                warehouse_id=warehouse_id,
                reason=StockAdjustment.Reason.OPENING,
                counter_account=equity,
                note=f"{NOTE}: store quantities on {day:%d %b %Y}.",
                number=next_document_number(self.company, "ADJ", day),
                **self.audit,
            )
            adjustment_lines, moves, balances, value = [], [], [], Decimal(0)
            for product_id, quantity in lines.items():
                unit = costs.get(product_id) or products[product_id].standard_cost or Decimal(0)
                line_value = round_money(quantity * unit, decimals)
                value += line_value
                total = totals.setdefault(product_id, [Decimal(0), Decimal(0)])
                total[0] += quantity
                total[1] += line_value
                adjustment_lines.append(
                    StockAdjustmentLine(
                        adjustment=adjustment,
                        product_id=product_id,
                        quantity=quantity,
                        unit_cost=unit,
                    )
                )
                balances.append(
                    StockBalance(
                        company=self.company,
                        warehouse_id=warehouse_id,
                        product_id=product_id,
                        status=StockStatus.AVAILABLE,
                        quantity=quantity,
                    )
                )
                moves.append(
                    StockMove(
                        company=self.company,
                        date=day,
                        warehouse_id=warehouse_id,
                        product_id=product_id,
                        status=StockStatus.AVAILABLE,
                        quantity=quantity,
                        unit_cost=unit,
                        value=line_value,
                        move_type=StockMove.MoveType.ADJUSTMENT,
                        reference=adjustment.number,
                        source_type="inventory.stockadjustment",
                        source_id=adjustment.pk,
                        note="Stock copied from the previous system",
                        created_by=self.user,
                    )
                )
            StockAdjustmentLine.objects.bulk_create(adjustment_lines, batch_size=1000)
            StockBalance.objects.bulk_create(balances, batch_size=1000)
            StockMove.objects.bulk_create(moves, batch_size=1000)
            if value:
                description = f"Stock adjustment {adjustment.number}"
                adjustment.journal_entry = create_and_post(
                    self.company,
                    "JV",
                    day,
                    [
                        LineSpec(inventory, debit=value, description=description),
                        LineSpec(equity, credit=value, description=description),
                    ],
                    description=description,
                    reference=adjustment.number,
                    source_type="inventory.stockadjustment",
                    source_id=adjustment.pk,
                    user=self.user,
                )
            adjustment.status = "posted"
            adjustment.posted_at = timezone.now()
            adjustment.save()
            grand += value
            self.report[f"{names[warehouse_id]} ({adjustment.number})"] = (
                f"{len(lines)} products, {value} {self.company.currency_id}"
            )
        ProductCost.objects.bulk_create(
            [
                ProductCost(
                    company=self.company,
                    product_id=product_id,
                    quantity=quantity,
                    value=value,
                    average_cost=(value / quantity).quantize(Decimal("0.000001")),
                )
                for product_id, (quantity, value) in totals.items()
            ],
            batch_size=1000,
        )

        for warehouse_id, lines in changes.items():
            adjustment = StockAdjustment.objects.create(
                company=self.company,
                date=day,
                warehouse_id=warehouse_id,
                reason=StockAdjustment.Reason.CORRECTION,
                counter_account=equity,
                note=f"{NOTE}: differences on {day:%d %b %Y}.",
                **self.audit,
            )
            StockAdjustmentLine.objects.bulk_create(
                [
                    StockAdjustmentLine(
                        adjustment=adjustment,
                        product_id=product_id,
                        quantity=difference,
                        unit_cost=(
                            costs.get(product_id) or products[product_id].standard_cost
                            if difference > 0
                            else None
                        ),
                    )
                    for product_id, difference in lines.items()
                ]
            )
            adjustment = post_adjustment(adjustment, self.user)
            self.report[f"{names[warehouse_id]} differences ({adjustment.number})"] = (
                f"{len(lines)} products"
            )
        self.report["stock lines written"] = sum(len(v) for v in fresh.values()) + sum(
            len(v) for v in changes.values()
        )
        self.report["stock value added (new stock)"] = grand
