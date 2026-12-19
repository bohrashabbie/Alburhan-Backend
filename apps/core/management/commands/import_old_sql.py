"""Start the system over from the previous system's database dump (the go-live import).

Everything this system holds for sales, stock and partners is deleted first: every transaction
(as reset_transactions does), the archive, products, prices, brands, categories, customers,
customer groups and suppliers. Kept: companies, branches, warehouses, users and roles, the chart
of accounts, journals, settings, tills and the walk-in customer the tills use.

Then, from the dump:
  1. brands, categories, products (specifications and the photo of a product with the same code
     here are kept) and their prices in the default price list;
  2. customer groups, customers (the code carries the old customer number) and suppliers;
  3. opening stock in every store, at the old cost (minus quantities count as nothing);
  4. one opening invoice for every invoice the old system still shows as owed, so the customer
     can pay it here; bank balances;
  5. the archive ("Previous system" report): every sale, dummy invoice, quotation, purchase,
     return, transfer, stock adjustment, delivery note, expense, payment and money transfer,
     with its product lines. The archive is history only: it touches neither stock nor accounts.

    manage.py import_old_sql <dump.sql> --dry-run          # do it all, then roll back
    manage.py import_old_sql <dump.sql> --yes [--date 2026-12-19]

After going live, a newer dump brings the archive up to date without touching anything else:

    manage.py import_old_sql <dump.sql> --archive-only [--dry-run]

Only step 5 runs: the archive is replaced by the dump's. Products, customers, stock, invoices and
every transaction made here stay exactly as they are.

Everything happens in one transaction: if any step fails, nothing changes.
"""

import html
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import slugify

from apps.core.legacy_sql import read_dump

ZERO = Decimal(0)
MARK = "Previous system"
UNITS = {"1": "PCS", "2": "PCS", "3": "M", "4": "ROLL", "5": "BOX"}
PAYMENT = {"1": "Pending", "2": "Due", "3": "Partial", "4": "Paid"}
SALE_STATUS = {"1": "Completed", "2": "Pending", "3": "Draft"}
PURCHASE_STATUS = {"1": "Received", "2": "Partial", "3": "Pending", "4": "Ordered"}
PURCHASE_PAYMENT = {"1": "Due", "2": "Paid"}
# 11 and 12 are what the old screen shows as Pending and Approved.
QUOTATION_STATUS = {"1": "Pending", "2": "Sent", "11": "Pending", "12": "Approved"}
TRANSFER_STATUS = {"1": "Completed", "2": "Pending", "3": "Sent"}
MASTER_MODELS = [
    "reports.LegacyDocument",
    "catalog.PriceListItem",
    "inventory.ReorderRule",
    "pos.GiftCard",
    "partners.Contact",
]


def num(value) -> Decimal:
    try:
        return Decimal(str(value).replace(",", "").strip() or "0")
    except InvalidOperation:
        return ZERO


def money(value) -> Decimal:
    return num(value).quantize(Decimal("0.001"))


def qty(value) -> str:
    """A quantity as people write it: 2, 2.5, never 2.0000."""
    text = format(num(value).normalize(), "f")
    return text


def text(value) -> str:
    value = re.sub(r"<br\s*/?>", "\n", str(value or ""), flags=re.I)
    value = html.unescape(re.sub(r"<[^>]+>", "", value)).strip()
    return "" if value in ("-", "None") else value


def day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def cut(value: str, length: int) -> str:
    return (value or "")[:length]


class _DryRun(Exception):
    pass


class Command(BaseCommand):
    help = "Delete this system's data and start over from the previous system's SQL dump."

    def add_arguments(self, parser):
        parser.add_argument("dump", help="The previous system's .sql file.")
        parser.add_argument("--company", default="KW")
        parser.add_argument("--date", default=None, help="Opening date (default today).")
        parser.add_argument("--yes", action="store_true", help="Really do it.")
        parser.add_argument("--dry-run", action="store_true", help="Do it all, then roll back.")
        parser.add_argument(
            "--archive-only",
            action="store_true",
            help="Only replace the Previous system archive; nothing else here changes.",
        )

    def handle(self, *args, **options):
        if options["archive_only"]:
            return self.refresh_archive(options)
        if not options["yes"] and not options["dry_run"]:
            raise CommandError("This deletes the data here. Run with --dry-run first, then --yes.")
        from auditlog.context import disable_auditlog

        from apps.organization.models import Company
        from apps.users.models import User

        self.stdout.write("Reading the dump…")
        self.dump = read_dump(options["dump"])
        if not self.dump.count("products") or not self.dump.count("sales"):
            raise CommandError("This file has no products or sales: is it the right dump?")
        self.company = Company.objects.get(code=options["company"])
        self.user = User.objects.filter(is_superuser=True, is_active=True).order_by("id").first()
        self.audit = {"created_by": self.user, "updated_by": self.user}
        self.on = date.fromisoformat(options["date"]) if options["date"] else timezone.localdate()
        self.report: dict[str, object] = {}
        try:
            with disable_auditlog(), transaction.atomic():
                kept = self.remember()
                self.step("Deleting", self.wipe, kept)
                self.step("Products", self.catalog, kept)
                self.step("Customers and suppliers", self.partners, kept)
                self.step("Opening stock", self.stock)
                self.step("Opening balances", self.opening)
                self.step("Archive", self.archive)
                if options["dry_run"]:
                    raise _DryRun
        except _DryRun:
            self.stdout.write(self.style.WARNING("Dry run: everything was rolled back."))
        for key, value in self.report.items():
            self.stdout.write(f"  {key:<46} {value}")
        if not options["dry_run"]:
            self.stdout.write(self.style.SUCCESS("The previous system is in."))

    def refresh_archive(self, options):
        """Replace the archive with a newer dump's. Nothing else is read or written."""
        from apps.organization.models import Company
        from apps.reports.models import LegacyDocument

        self.stdout.write("Reading the dump…")
        self.dump = read_dump(options["dump"])
        if not self.dump.count("products") or not self.dump.count("sales"):
            raise CommandError("This file has no products or sales: is it the right dump?")
        self.company = Company.objects.get(code=options["company"])
        self.report = {}
        # Product codes as the first import made them (two products could share a code there).
        self.products, skus = {}, set()
        for row in sorted(self.dump.rows("products"), key=lambda r: int(r["id"])):
            code = text(row["code"])[:50]
            sku = code or f"OLD-{row['id']}"
            if sku.lower() in skus:
                sku = f"{code[:42]}-{row['id']}"
            skus.add(sku.lower())
            unit = UNITS.get(row["unit_id"] or "", "PCS")
            self.products[row["id"]] = (sku, cut(text(row["name"]) or sku, 200), unit)
        old = LegacyDocument.objects.filter(company=self.company)
        before = dict(old.values_list("kind").annotate(n=models.Count("id")))
        try:
            with transaction.atomic():
                old.delete()
                self.step("Archive", self.archive)
                after = dict(
                    LegacyDocument.objects.filter(company=self.company)
                    .values_list("kind")
                    .annotate(n=models.Count("id"))
                )
                if options["dry_run"]:
                    raise _DryRun
        except _DryRun:
            self.stdout.write(self.style.WARNING("Dry run: everything was rolled back."))
        for kind in sorted(set(before) | set(after)):
            was, now = before.get(kind, 0), after.get(kind, 0)
            self.stdout.write(f"  {kind:<22} {was:>7} -> {now:>7}  ({now - was:+d})")
        if not options["dry_run"]:
            self.stdout.write(self.style.SUCCESS("The archive is up to date."))

    def step(self, label, method, *args):
        started = timezone.now()
        self.stdout.write(f"{label}…")
        method(*args)
        self.stdout.write(f"  done in {(timezone.now() - started).seconds}s")

    # --- What survives the wipe ------------------------------------------------------------------

    def remember(self) -> dict:
        from apps.catalog.models import Product, ProductCategory
        from apps.partners.models import Supplier
        from apps.pos.models import Register

        return {
            # Photos and Arabic names set up here (the old system has neither), found again by
            # the old code (our barcode) or the old name (our SKU or model code).
            "photos": {
                key.strip().lower(): (image, name_ar)
                for sku, barcode, image, name_ar in Product.objects.values_list(
                    "sku", "barcode", "image", "name_ar"
                )
                if image or name_ar
                for key in (barcode, sku)
                if key
            },
            "groups": {
                name.strip().lower(): group
                for name, group in ProductCategory.objects.values_list("name", "group")
            },
            "intercompany": {
                name.strip().lower(): flag
                for name, flag in Supplier.objects.filter(company=self.company).values_list(
                    "name", "intercompany_id"
                )
            },
            "walk_in": set(Register.objects.values_list("walk_in_customer_id", flat=True)),
        }

    # --- 0. Delete ---------------------------------------------------------------------------------

    def wipe(self, kept):
        from apps.catalog.models import Brand, Product, ProductCategory
        from apps.core.management.commands.reset_transactions import (
            TRANSACTION_MODELS,
        )
        from apps.core.management.commands.reset_transactions import (
            Command as Reset,
        )
        from apps.partners.models import Customer, CustomerGroup, Supplier

        targets = [apps.get_model(label) for label in TRANSACTION_MODELS + MASTER_MODELS]
        deleted: dict[str, int] = {}
        Reset._unlink(targets, set(targets))
        Reset._delete(targets, deleted)
        Reset._reset_numbering()
        self.report["transactions and archive deleted"] = sum(deleted.values())

        self.report["products deleted"] = Product.objects.count()
        Product.objects.all().delete()
        ProductCategory.objects.update(parent=None)
        ProductCategory.objects.all().delete()
        Brand.objects.all().delete()

        customers = Customer.objects.filter(company=self.company).exclude(pk__in=kept["walk_in"])
        self.report["customers deleted"] = customers.count()
        customers.delete()
        # The tills' walk-in customer stays; its code makes way for the old customer numbers.
        Customer.objects.filter(pk__in=kept["walk_in"]).update(
            group=None, code=f"{self.company.code}-WALK-IN"
        )
        CustomerGroup.objects.filter(company=self.company).delete()
        Supplier.objects.filter(company=self.company).delete()

    # --- 1. Brands, categories, products, prices ---------------------------------------------------

    def catalog(self, kept):
        from apps.catalog.models import (
            Brand,
            PriceList,
            PriceListItem,
            Product,
            ProductCategory,
            UnitOfMeasure,
        )

        def code_for(model, label, length, taken):
            base = slugify(label)[:length] or "x"
            code, n = base, 1
            while code in taken:
                n += 1
                code = f"{base[: length - len(str(n)) - 1]}-{n}"
            taken.add(code)
            return code

        brands, taken = {}, set()
        for row in self.dump.rows("brands"):
            name = text(row["title"]) or f"Brand {row['id']}"
            brands[row["id"]] = Brand(
                code=code_for(Brand, name, 30, taken),
                name=cut(name, 100),
                is_active=row["is_active"] == "1",
                **self.audit,
            )
        Brand.objects.bulk_create(brands.values())

        categories, by_name, taken = {}, {}, set()
        for row in self.dump.rows("categories"):
            name = text(row["name"]) or "Uncategorised"
            key = name.lower()
            if key not in by_name:
                by_name[key] = ProductCategory(
                    code=code_for(ProductCategory, name, 40, taken),
                    name=cut(name, 100),
                    name_ar=cut(text(row["name_ar"]), 100) if text(row["name_ar"]) != name else "",
                    group=kept["groups"].get(key, ProductCategory.Group.INDOOR),
                    is_active=row["is_active"] == "1",
                    **self.audit,
                )
            categories[row["id"]] = by_name[key]
        if "uncategorised" not in by_name:
            by_name["uncategorised"] = ProductCategory(
                code=code_for(ProductCategory, "Uncategorised", 40, taken),
                name="Uncategorised",
                **self.audit,
            )
        ProductCategory.objects.bulk_create(by_name.values())
        fallback = by_name["uncategorised"]

        units = {unit.code: unit for unit in UnitOfMeasure.objects.all()}
        products, prices, skus, photos, arabic = [], {}, set(), 0, 0
        self.products = {}  # old id → (sku, name, unit code)
        for row in sorted(self.dump.rows("products"), key=lambda r: int(r["id"])):
            code = text(row["code"])[:50]
            sku = code or f"OLD-{row['id']}"
            barcode = code or None
            if sku.lower() in skus:  # the old system let two products share a code
                sku, barcode = f"{code[:42]}-{row['id']}", None
            skus.add(sku.lower())
            name = text(row["name"]) or sku
            product = Product(
                sku=sku,
                barcode=barcode,
                name=cut(name, 200),
                product_type="stock",
                category=categories.get(row["category_id"], fallback),
                brand=brands.get(row["brand_id"]),
                uom=units[UNITS.get(row["unit_id"] or "", "PCS")],
                standard_cost=max(money(row["cost"]), ZERO),
                is_active=row["is_active"] == "1",
                is_featured=row["featured"] == "1",
                notes=f"{MARK} product {row['id']}.",
                **self.specs(row),
                **self.audit,
            )
            image, name_ar = kept["photos"].get(code.lower()) or kept["photos"].get(
                name.strip().lower(), ("", "")
            )
            if image:
                product.image = image
                photos += 1
            if name_ar:
                product.name_ar = name_ar[:200]
                arabic += 1
            products.append(product)
            prices[sku] = money(row["price"])
            self.products[row["id"]] = (sku, product.name, product.uom.code)
        Product.objects.bulk_create(products, batch_size=500)
        self.product_ids = dict(Product.objects.values_list("sku", "id"))
        self.report["brands / categories"] = f"{len(brands)} / {len(by_name)}"
        self.report["products"] = len(products)
        self.report["products keeping their photo"] = photos
        self.report["products keeping their Arabic name"] = arabic

        price_list = PriceList.objects.filter(company=self.company, is_default=True).first()
        if price_list is None:
            raise CommandError("Mark one price list as the default first.")
        items = [
            PriceListItem(
                price_list=price_list,
                product_id=self.product_ids[sku],
                min_quantity=1,
                unit_price=price,
                **self.audit,
            )
            # A product with no price is listed at zero, so the till shows it and the
            # salesperson types the price, as in the previous system.
            for sku, price in prices.items()
        ]
        PriceListItem.objects.bulk_create(items, batch_size=1000)
        self.report[f"prices in {price_list.name}"] = len(items)

    @staticmethod
    def specs(row) -> dict:
        found = {}
        if match := re.search(r"(\d+(?:\.\d+)?)\s*w\b", text(row["power"]), re.I):
            watts = Decimal(match.group(1))
            if watts < 1_000_000:
                found["wattage"] = watts.quantize(Decimal("0.01"))
        if match := re.search(r"^\s*(?:ip\s*)?(\d{2})\b", text(row["ip"]), re.I):
            found["ip_rating"] = f"IP{match.group(1)}"
        if match := re.search(
            r"^\s*(\d{1,2})\s*(?:y|yr|year|years)\b", text(row["warranty"]), re.I
        ):
            found["warranty_months"] = int(match.group(1)) * 12
        for field, column, length in (
            ("cct", "color_kelvin", 40),
            ("mounting", "mounting", 80),
            ("cover", "cover", 80),
            ("finish", "finish", 60),
            ("dimensions", "size", 80),
            ("led_source", "led_chip", 80),
            ("driver", "driver", 80),
            ("rack_no", "rack_no", 40),
        ):
            if value := text(row[column]):
                found[field] = value[:length]
        if (beam := text(row["beam"])) and not beam.upper().startswith("IP"):
            found["beam_angle"] = beam[:30]
        description = [text(row["product_details"])]
        if shape := text(row["shape"]):
            description.insert(0, f"Shape: {shape}")
        found["description"] = "\n\n".join(part for part in description if part)
        return found

    # --- 2. Customer groups, customers, suppliers --------------------------------------------------

    def partners(self, kept):
        from apps.organization.models import DocumentSequence
        from apps.organization.services import next_document_number
        from apps.partners.models import Customer, CustomerGroup, Supplier

        groups = {}
        for row in self.dump.rows("customer_groups"):
            groups[row["id"]] = CustomerGroup.objects.create(
                company=self.company,
                name=cut(text(row["name"]), 100) or f"Group {row['id']}",
                discount_percent=min(abs(num(row["percentage"])), Decimal(100)),
                is_active=row["is_active"] == "1",
                **self.audit,
            )

        sequence, _ = DocumentSequence.objects.get_or_create(
            company=self.company,
            doc_type="CUS",
            defaults={"prefix": f"{self.company.code}-CUS-", "reset_yearly": False},
        )
        width = max(
            sequence.padding, len(str(max(int(r["id"]) for r in self.dump.rows("customers"))))
        )
        customers = []
        for row in self.dump.rows("customers"):
            name = text(row["name"]) or text(row["company_name"]) or f"Customer {row['id']}"
            address = ", ".join(
                part
                for part in (text(row[k]) for k in ("address", "city", "state", "country"))
                if part
            )
            notes = f"{MARK} customer {row['id']}."
            if text(row["company_name"]) and text(row["company_name"]) != name:
                notes += f" Company: {text(row['company_name'])}."
            customers.append(
                Customer(
                    company=self.company,
                    code=f"{sequence.prefix}{int(row['id']):0{width}d}",
                    name=cut(name, 200),
                    customer_type="business" if row["customer_type"] == "company" else "individual",
                    mobile=cut(text(row["phone_number"]), 32),
                    email=cut(text(row["email"]), 254) if "@" in text(row["email"]) else "",
                    tax_number=cut(text(row["tax_no"]), 60),
                    address=address,
                    group=groups.get(row["customer_group_id"]),
                    is_active=row["is_active"] == "1",
                    notes=notes,
                    **self.audit,
                )
            )
        Customer.objects.bulk_create(customers, batch_size=1000)
        sequence.next_number = max(int(r["id"]) for r in self.dump.rows("customers")) + 1
        sequence.save(update_fields=["next_number", "updated_at"])
        self.customers = {
            code[len(sequence.prefix) :].lstrip("0"): pk
            for code, pk in Customer.objects.filter(
                company=self.company, code__startswith=sequence.prefix
            ).values_list("code", "pk")
        }
        self.report["customer groups / customers"] = f"{len(groups)} / {len(customers)}"

        self.suppliers = {}
        for row in self.dump.rows("suppliers"):
            name = text(row["name"]) or text(row["company_name"]) or f"Supplier {row['id']}"
            self.suppliers[row["id"]] = Supplier.objects.create(
                company=self.company,
                code=next_document_number(self.company, "SUP", yearly=False),
                name=cut(name, 200),
                currency_id=self.company.currency_id,
                phone=cut(text(row["phone_number"]), 32),
                email=cut(text(row["email"]), 254) if "@" in text(row["email"]) else "",
                tax_number=cut(text(row["vat_number"]), 60),
                address=", ".join(p for p in (text(row["address"]), text(row["city"])) if p),
                intercompany_id=kept["intercompany"].get(name.lower()),
                is_active=row["is_active"] == "1",
                notes=f"{MARK} supplier {row['id']}.",
                **self.audit,
            )
        self.report["suppliers"] = len(self.suppliers)

    # --- 3. Opening stock --------------------------------------------------------------------------

    def warehouses(self) -> dict:
        """Old warehouse id → this system's warehouse of the same name (None if there is none)."""
        from apps.organization.models import Warehouse

        here = {w.name.strip().lower(): w for w in Warehouse.objects.filter(company=self.company)}
        return {
            row["id"]: here.get(text(row["name"]).lower()) for row in self.dump.rows("warehouses")
        }

    def stock(self):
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
        from apps.organization.services import currency_decimals, next_document_number

        equity = Account.objects.get(company=self.company, code="3300")
        inventory = AccountingSettings.objects.get(company=self.company).inventory
        if inventory is None:
            raise CommandError("Set the inventory account under Accounts → Default accounts first.")
        decimals = currency_decimals(self.company.currency_id)
        warehouses = self.warehouses()
        names = {row["id"]: text(row["name"]) for row in self.dump.rows("warehouses")}
        decimal_units = set(
            Product.objects.filter(uom__allow_decimal=True).values_list("id", flat=True)
        )
        costs = {row["id"]: max(money(row["cost"]), ZERO) for row in self.dump.rows("products")}

        per_warehouse: dict[str, dict[int, Decimal]] = defaultdict(dict)
        unit_cost: dict[int, Decimal] = {}
        skipped = defaultdict(int)
        for row in self.dump.rows("product_warehouse"):
            found = self.products.get(row["product_id"])
            quantity = num(row["qty"])
            if found is None:
                skipped["stock of unknown products"] += 1
                continue
            if quantity <= 0:
                skipped["minus quantities left at 0"] += quantity < 0
                continue
            product_id = self.product_ids[found[0]]
            if product_id not in decimal_units and quantity != quantity.to_integral_value():
                quantity = quantity.to_integral_value(rounding="ROUND_FLOOR")
                skipped["fractions of a piece rounded down"] += 1
                if quantity <= 0:
                    continue
            if warehouses.get(row["warehouse_id"]) is None:
                raise CommandError(
                    f"The old store {names.get(row['warehouse_id'])!r} has stock but there is no "
                    "warehouse of that name here. Add it under Settings → Warehouses first."
                )
            lines = per_warehouse[row["warehouse_id"]]
            lines[product_id] = lines.get(product_id, ZERO) + quantity
            unit_cost[product_id] = costs[row["product_id"]]

        totals: dict[int, list[Decimal]] = {}
        for old_id, lines in per_warehouse.items():
            warehouse = warehouses[old_id]
            adjustment = StockAdjustment.objects.create(
                company=self.company,
                date=self.on,
                warehouse=warehouse,
                reason=StockAdjustment.Reason.OPENING,
                counter_account=equity,
                note=f"{MARK}: opening stock.",
                number=next_document_number(self.company, "ADJ", self.on),
                **self.audit,
            )
            adjustment_lines, moves, balances, value = [], [], [], ZERO
            for product_id, quantity in lines.items():
                unit = unit_cost[product_id]
                line_value = round_money(quantity * unit, decimals)
                value += line_value
                total = totals.setdefault(product_id, [ZERO, ZERO])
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
                        warehouse=warehouse,
                        product_id=product_id,
                        status=StockStatus.AVAILABLE,
                        quantity=quantity,
                    )
                )
                moves.append(
                    StockMove(
                        company=self.company,
                        date=self.on,
                        warehouse=warehouse,
                        product_id=product_id,
                        status=StockStatus.AVAILABLE,
                        quantity=quantity,
                        unit_cost=unit,
                        value=line_value,
                        move_type=StockMove.MoveType.ADJUSTMENT,
                        reference=adjustment.number,
                        source_type="inventory.stockadjustment",
                        source_id=adjustment.pk,
                        note="Opening stock",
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
                    self.on,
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
            self.report[f"stock: {warehouse.name}"] = f"{len(lines)} products, value {value}"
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
        self.report["stock value"] = sum((value for _q, value in totals.values()), ZERO)
        for key, value in skipped.items():
            self.report[key] = value

    # --- 4. What customers owe, bank balances ------------------------------------------------------

    def owed(self) -> list[tuple[dict, Decimal, Decimal]]:
        """Old invoices not marked paid, with what is still owed: the total less returns and
        payments, as the old system's customer list counts it. [(sale, returned, owed)]"""
        returned = defaultdict(Decimal)
        for row in self.dump.rows("returns"):
            returned[row["sale_id"]] += money(row["grand_total"])
        result = []
        for sale in self.dump.rows("sales"):
            if sale["payment_status"] == "4":
                continue
            back = returned.get(sale["id"], ZERO)
            result.append(
                (sale, back, money(sale["grand_total"]) - back - money(sale["paid_amount"]))
            )
        return result

    def opening(self):
        from apps.accounting.models import Account, Journal, JournalEntry
        from apps.accounting.services import LineSpec, create_and_post
        from apps.catalog.models import Product, ProductCategory, UnitOfMeasure
        from apps.organization.models import Branch
        from apps.sales.models import Invoice, InvoiceLine
        from apps.sales.services import post_invoice, recompute

        equity = Account.objects.get(company=self.company, code="3300")
        category = ProductCategory.objects.create(
            code="opening-balances", name="Opening balances", group="service", **self.audit
        )
        item = Product.objects.create(
            sku="OPENING-BALANCE",
            name="Balance brought forward from the previous system",
            product_type="service",
            category=category,
            uom=UnitOfMeasure.objects.get(code="LS"),
            income_account=equity,
            **self.audit,
        )
        warehouses = self.warehouses()
        branches = Branch.objects.filter(company=self.company).order_by("id")
        office = branches.filter(branch_type="head_office").first() or branches.first()
        customers = {row["id"]: row for row in self.dump.rows("customers")}
        booked, total, credits, orphans = 0, ZERO, [], []
        for sale, back, owed in self.owed():
            if owed < 0:
                credits.append((sale, owed))
                continue
            if owed == 0:
                continue
            customer_id = self.customers.get((sale["customer_id"] or "").lstrip("0"))
            if customer_id is None:  # the customer was deleted there
                orphans.append((sale, owed))
                continue
            warehouse = warehouses.get(sale["warehouse_id"])
            invoice = Invoice.objects.create(
                company=self.company,
                date=self.on,
                due_date=self.on,
                branch=(warehouse.branch if warehouse and warehouse.branch_id else office),
                customer_id=customer_id,
                currency_id=self.company.currency_id,
                reference=cut(sale["reference_no"], 100),
                notes=(
                    f"Unpaid invoice {sale['reference_no']} of {str(sale['created_at'])[:10]} "
                    f"from the previous system: total {money(sale['grand_total'])}, returned {back}, "
                    f"paid {money(sale['paid_amount'])}."
                ),
                **self.audit,
            )
            line = InvoiceLine(invoice=invoice, product=item, quantity=Decimal(1), unit_price=owed)
            recompute(invoice, [line])
            line.save()
            invoice.save()
            post_invoice(invoice, self.user)
            booked += 1
            total += owed
        self.report["opening invoices (old invoices still owed)"] = f"{booked}, {total} owed"
        if orphans:
            self.report["old invoices owed with no customer there (not booked)"] = (
                f"{len(orphans)}, {sum(o for _s, o in orphans)}: "
                + "; ".join(f"{s['reference_no']} {o}" for s, o in orphans)
            )
        if credits:
            self.report["old invoices paid above their total (not booked)"] = (
                f"{len(credits)}, {sum(o for _s, o in credits)}: "
                + "; ".join(
                    f"{s['reference_no']} {text(customers.get(s['customer_id'], {}).get('name'))} {o}"
                    for s, o in credits
                )
            )

        added = 0
        for row in self.dump.rows("accounts"):
            balance = money(row["total_balance"])
            journal = Journal.objects.filter(
                company=self.company, name__iexact=text(row["name"])
            ).first()
            if balance <= 0 or journal is None or journal.default_account is None:
                continue
            reference = f"Opening balance {journal.code}"
            if JournalEntry.objects.filter(company=self.company, reference=reference).exists():
                continue
            create_and_post(
                self.company,
                "JV",
                self.on,
                [
                    LineSpec(journal.default_account, debit=balance, description=reference),
                    LineSpec(equity, credit=balance, description=reference),
                ],
                description=f"{journal.name}: balance brought forward from the previous system",
                reference=reference,
                user=self.user,
            )
            added += 1
        self.report["bank opening balances"] = added

    # --- 5. The archive ----------------------------------------------------------------------------

    def archive(self):
        from apps.reports.models import LegacyDocument

        d = self.dump
        customers = {row["id"]: text(row["name"]) for row in d.rows("customers")}
        phones = {row["id"]: text(row["phone_number"]) for row in d.rows("customers")}
        suppliers = {row["id"]: text(row["name"]) for row in d.rows("suppliers")}
        stores = {row["id"]: text(row["name"]) for row in d.rows("warehouses")}
        people = {row["id"]: text(row["name"]) for row in d.rows("users")}
        accounts = {row["id"]: text(row["name"]) for row in d.rows("accounts")}
        units = {row["id"]: text(row["unit_code"]) for row in d.rows("units")}
        expense_kinds = {row["id"]: text(row["name"]) for row in d.rows("expense_categories")}

        def label(product_id) -> str:
            found = self.products.get(product_id)
            return f"{found[0]} · {found[1]}" if found else f"Product {product_id} (deleted there)"

        def lines_of(table, key, price="net_unit_price", unit="sale_unit_id", extra=None):
            grouped = defaultdict(list)
            for row in d.rows(table):
                name = label(row["product_id"])
                if extra:
                    name = extra(row, name)
                grouped[row[key]].append(
                    [
                        name,
                        qty(row["qty"]),
                        units.get(row.get(unit) or "", ""),
                        str(money(row.get("discount"))) if num(row.get("discount")) else "0",
                        str(money(row.get("total") or num(row["qty"]) * num(row.get(price)))),
                    ]
                )
            return grouped

        payments = defaultdict(list)
        for row in d.rows("payments"):
            owner = ("sale", row["sale_id"]) if row["sale_id"] else ("purchase", row["purchase_id"])
            payments[owner].append(
                f"{str(row['created_at'])[:10]} {row['paying_method']} {money(row['amount'])}"
                + (f" (change {money(row['change'])})" if num(row["change"]) else "")
                + (f", {accounts.get(row['account_id'], '')}" if row["account_id"] else "")
            )
        returned = defaultdict(Decimal)
        for row in d.rows("returns"):
            returned[row["sale_id"]] += money(row["grand_total"])
        sale_numbers = {row["id"]: row["reference_no"] for row in d.rows("sales")}

        def details(**values):
            return {
                k: str(v) if isinstance(v, Decimal) else v
                for k, v in values.items()
                if v not in ("", None, "0", "0.000", [], ZERO)
            }

        documents = []

        def add(
            kind, row, number, party, warehouse, status, payment, total, paid, due, info, lines
        ):
            info = dict(info)
            if lines:
                info["lines"] = lines
            documents.append(
                LegacyDocument(
                    company=self.company,
                    kind=kind,
                    number=cut(text(number), 80),
                    date=day(row.get("created_at")),
                    party=cut(party or "", 200),
                    # Shop staff look an old invoice up by the customer's phone number.
                    phone=cut(phones.get(row.get("customer_id") or "", ""), 40),
                    warehouse=cut(warehouse or "", 200),
                    status=cut(status or "", 60),
                    payment_status=cut(payment or "", 60),
                    total=total,
                    paid=paid,
                    due=due,
                    details=info,
                )
            )

        for kind, header, line_table in (
            ("sale", "sales", "product_sales"),
            ("dummy_sale", "dummy_sales", "dummy_product_sales"),
        ):
            lines = lines_of(line_table, "sale_id")
            for row in d.rows(header):
                back = returned.get(row["id"], ZERO) if kind == "sale" else ZERO
                add(
                    kind,
                    row,
                    row["reference_no"],
                    customers.get(row["customer_id"]),
                    stores.get(row["warehouse_id"]),
                    (
                        "Sample invoice"
                        if row.get("is_sample") == "1"
                        else SALE_STATUS.get(row["sale_status"], row["sale_status"])
                    ),
                    PAYMENT.get(row["payment_status"], row["payment_status"]),
                    money(row["grand_total"]),
                    money(row["paid_amount"]),
                    max(money(row["grand_total"]) - back - money(row["paid_amount"]), ZERO),
                    details(
                        salesperson=people.get(row["user_id"]),
                        items=row["item"],
                        order_discount=money(row["order_discount"]),
                        shipping=money(row["shipping_cost"]),
                        returned=back,
                        original_invoice=sale_numbers.get(row.get("org_sale_id") or "")
                        if kind == "dummy_sale"
                        else None,
                        sale_note=text(row["sale_note"]),
                        staff_note=text(row["staff_note"]),
                        payments="\n".join(payments.get(("sale", row["id"]), []))
                        if kind == "sale"
                        else None,
                    ),
                    lines.get(row["id"]),
                )

        lines = lines_of("product_quotation", "quotation_id")
        for row in d.rows("quotations"):
            add(
                "quotation",
                row,
                row["reference_no"],
                customers.get(row["customer_id"]),
                stores.get(row["warehouse_id"]),
                QUOTATION_STATUS.get(row["quotation_status"], f"Status {row['quotation_status']}"),
                "",
                money(row["grand_total"]),
                None,
                None,
                details(
                    salesperson=people.get(row["user_id"]),
                    version=row["version"],
                    order_discount=money(row["order_discount"]),
                    shipping=money(row["shipping_cost"]),
                    note=text(row["note"]),
                ),
                lines.get(row["id"]),
            )

        lines = lines_of(
            "product_purchases", "purchase_id", price="net_unit_cost", unit="purchase_unit_id"
        )
        for row in d.rows("purchases"):
            add(
                "purchase",
                row,
                row["reference_no"],
                suppliers.get(row["supplier_id"] or "", ""),
                stores.get(row["warehouse_id"]),
                PURCHASE_STATUS.get(row["status"], row["status"]),
                PURCHASE_PAYMENT.get(row["payment_status"], row["payment_status"]),
                money(row["grand_total"]),
                money(row["paid_amount"]),
                max(money(row["grand_total"]) - money(row["paid_amount"]), ZERO),
                details(
                    by=people.get(row["user_id"]),
                    items=row["item"],
                    note=text(row["note"]),
                    payments="\n".join(payments.get(("purchase", row["id"]), [])),
                ),
                lines.get(row["id"]),
            )

        lines = lines_of("product_returns", "return_id")
        for row in d.rows("returns"):
            add(
                "sale_return",
                row,
                row["reference_no"],
                customers.get(row["customer_id"]),
                stores.get(row["warehouse_id"]),
                "Returned",
                "",
                money(row["grand_total"]),
                None,
                None,
                details(
                    invoice=sale_numbers.get(row["sale_id"] or ""),
                    refund_method=text(row["refund_method"]),
                    by=people.get(row["user_id"]),
                    return_note=text(row["return_note"]),
                    staff_note=text(row["staff_note"]),
                ),
                lines.get(row["id"]),
            )

        lines = lines_of(
            "product_transfer", "transfer_id", price="net_unit_cost", unit="purchase_unit_id"
        )
        for row in d.rows("transfers"):
            add(
                "transfer",
                row,
                row["reference_no"],
                "",
                f"{stores.get(row['from_warehouse_id'], '?')} → {stores.get(row['to_warehouse_id'], '?')}",
                TRANSFER_STATUS.get(row["status"], row["status"]),
                "",
                money(row["grand_total"]),
                None,
                None,
                details(
                    by=people.get(row["user_id"]),
                    items=row["item"],
                    quantity=qty(row["total_qty"]),
                    note=text(row["note"]),
                ),
                lines.get(row["id"]),
            )

        adjusted = defaultdict(list)
        for row in d.rows("product_adjustments"):
            sign = "-" if row["action"] == "-" else "+"
            adjusted[row["adjustment_id"]].append(
                [label(row["product_id"]), f"{sign}{qty(row['qty'])}", "", "0", "0"]
            )
        for row in d.rows("adjustments"):
            add(
                "adjustment",
                row,
                row["reference_no"],
                "",
                stores.get(row["warehouse_id"]),
                "",
                "",
                None,
                None,
                None,
                details(items=row["item"], quantity=qty(row["total_qty"]), note=text(row["note"])),
                adjusted.get(row["id"]),
            )

        lines = lines_of(
            "delivery_note_products",
            "delivery_note_id",
            extra=lambda row, name: (
                f"{name} (from {stores[row['source_warehouse_id']]})"
                if row.get("source_warehouse_id") in stores
                else name
            ),
        )
        for row in d.rows("delivery_notes"):
            add(
                "delivery",
                row,
                row["reference_no"],
                customers.get(row["customer_id"]),
                stores.get(row["warehouse_id"]),
                SALE_STATUS.get(row["sale_status"], row["sale_status"]),
                "",
                money(row["grand_total"]),
                None,
                None,
                details(
                    invoice=sale_numbers.get(row.get("org_sale_id") or ""),
                    project=text(row["project"]),
                    attention_to=text(row["attention_to"]),
                    by=people.get(row["user_id"]),
                    sale_note=text(row["sale_note"]),
                    staff_note=text(row["staff_note"]),
                ),
                lines.get(row["id"]),
            )

        for row in d.rows("expenses"):
            add(
                "expense",
                row,
                row["reference_no"],
                expense_kinds.get(row["expense_category_id"], ""),
                stores.get(row["warehouse_id"]),
                "",
                "",
                money(row["amount"]),
                None,
                None,
                details(
                    account=accounts.get(row["account_id"] or ""),
                    by=people.get(row["user_id"]),
                    note=text(row["note"]),
                ),
                None,
            )

        for row in d.rows("money_transfers"):
            add(
                "money_transfer",
                row,
                row["reference_no"],
                "",
                "",
                "",
                "",
                money(row["amount"]),
                None,
                None,
                details(
                    from_account=accounts.get(row["from_account_id"]),
                    to_account=accounts.get(row["to_account_id"]),
                ),
                None,
            )

        for row in d.rows("customer_transactions"):
            row = {**row, "created_at": row["transaction_date"] or row["created_at"]}
            add(
                "customer_payment",
                row,
                row["reference_no"],
                customers.get(row["customer_id"]),
                "",
                text(row["type"]),
                "",
                money(row["amount"]),
                None,
                None,
                details(
                    payment_method=text(row["payment_method"]),
                    bank=text(row["cheque_bank"]),
                    note=text(row["note"]),
                ),
                None,
            )

        project_lines = defaultdict(list)
        for row in d.rows("project_invoice_lines"):
            project_lines[row["project_invoice_id"]].append(
                [
                    text(row["description"]),
                    qty(row["qty"]),
                    units.get(row["unit_id"] or "", ""),
                    "0",
                    str(money(row["total"])),
                ]
            )
        for row in d.rows("project_invoices"):
            row = {**row, "created_at": row["invoice_date"] or row["created_at"]}
            add(
                "project_invoice",
                row,
                row["invoice_no"],
                customers.get(row["customer_id"]),
                "",
                "",
                "",
                money(row["grand_total"]),
                None,
                None,
                details(by=people.get(row["user_id"])),
                project_lines.get(row["id"]),
            )

        LegacyDocument.objects.bulk_create(documents, batch_size=1000)
        counts = defaultdict(int)
        with_lines = 0
        for document in documents:
            counts[document.kind] += 1
            with_lines += "lines" in document.details
        self.report["archive"] = ", ".join(f"{kind} {n}" for kind, n in counts.items())
        self.report["archive documents with product lines"] = with_lines
