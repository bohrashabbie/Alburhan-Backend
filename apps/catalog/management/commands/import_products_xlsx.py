"""Load the Al-Burhan product list (Excel) as the product catalogue.

    manage.py import_products_xlsx "<file>.xlsx" --company KW [--dry-run] [--replace] [--photos]

Every sheet is read (same columns on each): Product Image, Product Category, Brand, Product
Code/Name, Shape, Power, Cost, Min Price, Market Price, UNIT, Cover, Type, Mounting, IP, Color
Kelvin, Beam, WARRANTY, Size, Finish, Code (barcode).

- The product code is the SKU (and the name, as staff know it). Re-running updates by SKU.
- Market price -> the company's retail price list; min price -> its "minimum" price list;
  cost -> the product's standard cost.
- Colour variants share a model code (the SKU without its -3000K / -4000K / -6000K ending), so
  stock can be added for all colours of a model at once.
- --photos: the pictures placed in the "Product Image" column are uploaded as product photos.
- --replace: first removes the products that are not in the list and have no sales, purchases or
  other documents: their price-list rows, costs and stock, with the opening-stock postings trimmed
  so the books stay balanced. Products that do have documents are kept and switched off.

Nothing is saved with --dry-run; the report says what would happen.
"""

import io
import posixpath
import re
import zipfile
from collections import Counter
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from django.apps import apps
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.text import slugify

from apps.catalog.models import (
    Brand,
    PriceList,
    PriceListItem,
    Product,
    ProductCategory,
    UnitOfMeasure,
)
from apps.organization.models import Company

ZERO = Decimal("0")
NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
}
BRAND_ALIASES = {"vantange": "Vantage", "vantage": "Vantage", "van": "Vantage", "osrm": "Osram"}
CATEGORY_FIXES = {
    "neaon profile": "Neon Profile",
    "extention": "Extension",
    "reflactor": "Reflector",
    "holer": "Holder",
    "sencor": "Sensor",
    "pendent light": "Pendant Light",
    "track linear light": "Track Linear Light",
}
NO_BRAND = {"", "other", "-", "none"}
SHAPES = {
    "cylinderlical": "Cylindrical",
    "cylindrcal": "Cylindrical",
    "cylinder": "Cylindrical",
    "sqaure": "Square",
    "rectangle": "Rectangular",
}
MOUNTINGS = {
    "surfacemounted": "Surface",
    "reccsessed": "Recessed",
    "surface/ hangigng": "Surface / Hanging",
    "surface/hangigng": "Surface / Hanging",
}
TYPES = {"tripple": "Triple"}
UNITS = {"MTR": "M", "M": "M", "PCS": "PCS", "": "PCS", "SET": "SET", "BOX": "BOX", "ROLL": "ROLL"}
VARIANT = re.compile(r"[-_ ]?\d{4}\s*K$", re.IGNORECASE)
# Document lines that keep a product alive; stock-side rows are removed with the product.
STOCK_SIDE = {
    "inventory.stockmove",
    "inventory.stockbalance",
    "inventory.stockadjustmentline",
    "inventory.productcost",
    "catalog.pricelistitem",
    "inventory.stockcountline",  # posted counts still keep their products; see replace()
}


def clean(value) -> str:
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return "" if text in {"-", "--", "N/A", "n/a"} else text


def nice(text: str) -> str:
    """ALL CAPS or all lower -> Title Case; mixed case is kept as typed."""
    if text and (text.isupper() or text.islower()) and len(text) > 3:
        return " ".join(part.capitalize() for part in text.split(" "))
    return text


def money(value) -> Decimal | None:
    if value in (None, "", "-"):
        return None
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return amount.quantize(Decimal("0.001")) if amount >= 0 else None


def barcode(value) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text if text and text not in {"-", "0"} else ""


class Command(BaseCommand):
    help = "Load the Al-Burhan product list (Excel) as the product catalogue."

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--company", default="KW", help="Company whose price lists get prices.")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--replace", action="store_true", help="Remove products not in the list."
        )
        parser.add_argument(
            "--photos", action="store_true", help="Upload the pictures in the file."
        )

    # --- reading the workbook ------------------------------------------------------------------

    def read_rows(self, path):
        try:
            import openpyxl
        except ImportError as exc:  # only needed for this one-off load
            raise CommandError("Install openpyxl (uv sync, or uv run --with openpyxl …).") from exc
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        rows = []
        for sheet_index, sheet in enumerate(book.worksheets):
            cells = sheet.iter_rows(values_only=True)
            head = [clean(h).lower() for h in next(cells)]
            col = {name: index for index, name in enumerate(head) if name}
            for row_number, row in enumerate(cells, start=2):
                values = {
                    name: row[index] if index < len(row) else None for name, index in col.items()
                }
                if clean(values.get("product code/name")):
                    rows.append((sheet_index, sheet.title, row_number, values))
        return rows

    def read_photos(self, path) -> dict[tuple[int, int], bytes]:
        """(sheet index, row number) -> picture bytes, from the drawings anchored on each row."""
        found: dict[tuple[int, int], bytes] = {}
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())

            def rels(part):
                folder, name = posixpath.split(part)
                rel_path = posixpath.join(folder, "_rels", name + ".rels")
                if rel_path not in names:
                    return {}
                root = ElementTree.fromstring(archive.read(rel_path))

                def resolve(target):  # "../media/x.png" (Excel) or "/xl/media/x.png"
                    if target.startswith("/"):
                        return target.lstrip("/")
                    return posixpath.normpath(posixpath.join(folder, target))

                return {
                    item.get("Id"): resolve(item.get("Target"))
                    for item in root.findall("rel:Relationship", NS)
                }

            workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
            book_rels = rels("xl/workbook.xml")
            for sheet_index, sheet in enumerate(workbook.find("main:sheets", NS)):
                sheet_part = book_rels.get(sheet.get(f"{{{NS['r']}}}id"))
                if not sheet_part:
                    continue
                for target in rels(sheet_part).values():
                    if "/drawings/" not in target:
                        continue
                    drawing = ElementTree.fromstring(archive.read(target))
                    images = rels(target)
                    for anchor in list(drawing):
                        start = anchor.find("xdr:from", NS)
                        blip = anchor.find(".//a:blip", NS)
                        if start is None or blip is None:
                            continue
                        row = int(start.find("xdr:row", NS).text) + 1
                        media = images.get(blip.get(f"{{{NS['r']}}}embed"))
                        if media and media in names and (sheet_index, row) not in found:
                            found[(sheet_index, row)] = archive.read(media)
        return found

    # --- normalising ---------------------------------------------------------------------------

    def category_for(self, name: str) -> ProductCategory:
        label = CATEGORY_FIXES.get(clean(name).lower(), nice(name)) or "Other"
        key = re.sub(r"[^a-z0-9]", "", label.lower())
        if key not in self.categories:
            category = ProductCategory.objects.filter(name__iexact=label).first()
            if category is None:
                code = slugify(label)[:40] or "other"
                while ProductCategory.objects.filter(code=code).exists():
                    code = f"{code[:36]}-{len(self.categories)}"
                category = ProductCategory.objects.create(code=code, name=label)
                self.report["categories created"] += 1
            elif not category.is_active:
                category.is_active = True
                category.save(update_fields=["is_active"])
            self.categories[key] = category
        return self.categories[key]

    def brand_for(self, name: str) -> Brand | None:
        text = clean(name)
        if text.lower() in NO_BRAND:
            return None
        label = BRAND_ALIASES.get(text.lower(), nice(text) if len(text) > 3 else text.upper())
        key = label.lower()
        if key not in self.brands:
            brand = Brand.objects.filter(name__iexact=label).first()
            if brand is None:
                code = slugify(label)[:30] or "brand"
                while Brand.objects.filter(code=code).exists():
                    code = f"{code[:26]}-{len(self.brands)}"
                brand = Brand.objects.create(code=code, name=label)
                self.report["brands created"] += 1
            elif not brand.is_active:
                brand.is_active = True
                brand.save(update_fields=["is_active"])
            self.brands[key] = brand
        return self.brands[key]

    def specs(self, values) -> dict:
        get = lambda name: clean(values.get(name))  # noqa: E731
        spec: dict = {}
        extra: list[str] = []
        power = get("power")
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*W", power, re.IGNORECASE)
        if match:
            spec["wattage"] = Decimal(match.group(1))
        elif power:
            extra.append(f"Power: {power}")
        ip = get("ip")
        match = re.search(r"(\d{2})", ip)
        spec["ip_rating"] = f"IP{match.group(1)}" if match else ""
        kelvin = get("color kelvin")
        if kelvin.lower() in {"without calvin", "surface"}:
            kelvin = ""
        kelvin = re.sub(r"^(\d{4})(?=\+|$)", r"\1K", kelvin.upper())
        spec["cct"] = kelvin[:40]
        beam = get("beam")
        spec["beam_angle"] = (f"{beam}°" if beam.isdigit() else beam)[:30]
        warranty = get("warranty")
        if warranty.isdigit():
            spec["warranty_months"] = int(warranty) * 12
        elif re.search(r"angle?l?\s*:", warranty, re.IGNORECASE) and not spec["beam_angle"]:
            spec["beam_angle"] = warranty.split(":", 1)[1].strip()[:30]
        mounting = get("mounting")
        spec["mounting"] = MOUNTINGS.get(mounting.lower(), nice(mounting))[:80]
        spec["cover"] = nice(get("cover"))[:80]
        finish = re.sub(r"\s*\+\s*", " + ", get("finish"))
        spec["finish"] = nice(finish.lower() if finish.isupper() else finish)[:60]
        spec["dimensions"] = get("size")[:80]
        shape = get("shape")
        if shape:
            extra.append(f"Shape: {SHAPES.get(shape.lower(), nice(shape.lower()))}")
        kind = get("type")
        if kind:
            extra.append(f"Type: {TYPES.get(kind.lower(), nice(kind.lower()))}")
        spec["description"] = " · ".join(extra)
        return spec

    # --- removing the old catalogue ------------------------------------------------------------

    def replace(self, keep_skus: set[str]):
        from apps.inventory.models import (
            ProductCost,
            StockAdjustment,
            StockAdjustmentLine,
            StockBalance,
            StockMove,
        )
        from apps.inventory.services import _post_value

        used: set[int] = set()
        for model in apps.get_models():
            if model._meta.label_lower in STOCK_SIDE:
                continue
            for field in model._meta.fields:
                if field.is_relation and field.related_model is Product:
                    used |= set(
                        model.objects.exclude(**{f"{field.name}__isnull": True}).values_list(
                            field.name, flat=True
                        )
                    )
        from apps.inventory.models import DocumentStatus, StockCount, StockCountLine

        used |= set(
            StockCountLine.objects.exclude(count__status=DocumentStatus.DRAFT).values_list(
                "product_id", flat=True
            )
        )
        # Stock moved by anything other than an adjustment (a sale, a transfer…) also keeps it.
        used |= set(
            StockMove.objects.exclude(source_type="inventory.stockadjustment").values_list(
                "product_id", flat=True
            )
        )
        old = Product.objects.exclude(sku__in=keep_skus)
        doomed = set(old.exclude(pk__in=used).values_list("pk", flat=True))
        kept = old.filter(pk__in=used)
        self.report["old products kept (used on documents)"] = kept.count()
        self.kept_products = [f"{p.sku} ({p.name})" for p in kept]

        # Opening stock: drop the doomed products' lines, re-post what is left of each adjustment.
        touched = StockAdjustment.objects.filter(lines__product_id__in=doomed).distinct()
        for adjustment in touched.select_related("company"):
            StockMove.objects.filter(
                source_type="inventory.stockadjustment",
                source_id=adjustment.pk,
                product_id__in=doomed,
            ).delete()
            StockAdjustmentLine.objects.filter(
                adjustment=adjustment, product_id__in=doomed
            ).delete()
            old_entry = adjustment.journal_entry
            adjustment.journal_entry = None
            adjustment.save(update_fields=["journal_entry"])
            if old_entry is not None:
                old_entry.delete()
                self.report["opening-stock journals removed"] += 1
            if not adjustment.lines.exists():
                adjustment.delete()
                self.report["opening-stock adjustments removed"] += 1
                continue
            value = (
                StockMove.objects.filter(
                    source_type="inventory.stockadjustment", source_id=adjustment.pk
                ).aggregate(total=Sum("value"))["total"]
                or ZERO
            )
            adjustment.journal_entry = _post_value(
                adjustment.company,
                adjustment.date,
                value,
                adjustment.counter_account,
                f"Stock adjustment {adjustment.number}",
                adjustment.number,
                adjustment,
                None,
            )
            adjustment.save(update_fields=["journal_entry"])
            self.report["opening-stock journals re-posted for kept products"] += 1
        # Draft stock counts of the removed products: nothing was posted, so the lines go.
        self.report["draft stock-count lines removed"] = StockCountLine.objects.filter(
            count__status=DocumentStatus.DRAFT, product_id__in=doomed
        ).delete()[0]
        self.report["empty draft stock counts removed"] = StockCount.objects.filter(
            status=DocumentStatus.DRAFT, lines__isnull=True
        ).delete()[0]
        left = StockMove.objects.filter(product_id__in=doomed).count()
        if left:
            raise CommandError(f"{left} stock movements still point at products to remove.")
        self.report["stock balances removed"] = StockBalance.objects.filter(
            product_id__in=doomed
        ).delete()[0]
        self.report["average costs removed"] = ProductCost.objects.filter(
            product_id__in=doomed
        ).delete()[0]
        self.report["old price-list rows removed"] = PriceListItem.objects.filter(
            product_id__in=doomed
        ).delete()[0]
        self.old_photos = [
            name
            for name in Product.objects.filter(pk__in=doomed)
            .exclude(image="")
            .values_list("image", flat=True)
        ]
        self.report["old products removed"] = Product.objects.filter(pk__in=doomed).delete()[0]
        # Kept old products leave the catalogue (switched off), except services such as the
        # opening-balance line.
        self.report["old products switched off"] = (
            kept.exclude(product_type=Product.ProductType.SERVICE)
            .filter(is_active=True)
            .update(is_active=False)
        )

    # --- main ----------------------------------------------------------------------------------

    def handle(self, *args, **options):
        try:
            company = Company.objects.get(code=options["company"])
        except Company.DoesNotExist as exc:
            raise CommandError(f"No company {options['company']}.") from exc
        rows = self.read_rows(options["path"])
        photos = self.read_photos(options["path"]) if options["photos"] else {}
        self.report = Counter()
        self.categories, self.brands = {}, {}
        self.kept_products, self.old_photos = [], []
        self.renamed, self.barcode_clashes, self.no_price = [], [], []
        self.report["rows in the file"] = len(rows)
        self.report["pictures in the file"] = len(photos)

        # SKUs: a code that appears twice gets -2, -3 … on the later rows.
        seen: Counter = Counter()
        planned = []
        for sheet_index, sheet, row_number, values in rows:
            code = clean(values.get("product code/name"))[:50]
            seen[code.upper()] += 1
            sku = code if seen[code.upper()] == 1 else f"{code[:47]}-{seen[code.upper()]}"
            if sku != code:
                self.renamed.append(f"{sheet} row {row_number}: {code} -> {sku}")
            planned.append((sheet_index, sheet, row_number, values, code, sku))

        from auditlog.context import disable_auditlog

        # Bulk work: one audit entry per deleted row would take hours over a remote database.
        # The backup and this command's report are the record of what changed.
        with disable_auditlog(), transaction.atomic():
            if options["replace"]:
                self.replace({sku for *_, sku in planned})
            retail, _ = PriceList.objects.get_or_create(
                company=company,
                code="retail",
                defaults={
                    "name": f"{company.name} retail",
                    "currency_id": company.currency_id,
                    "is_default": True,
                },
            )
            minimum, made = PriceList.objects.get_or_create(
                company=company,
                code="minimum",
                defaults={
                    "name": "Minimum price",
                    "currency_id": company.currency_id,
                    "is_default": False,
                },
            )
            units = {unit.code: unit for unit in UnitOfMeasure.objects.all()}
            used_barcodes = set(
                Product.objects.exclude(barcode__isnull=True)
                .exclude(barcode="")
                .values_list("barcode", flat=True)
            )
            # One query for what exists, then bulk writes: the database may be far away.
            existing = {product.sku.upper(): product for product in Product.objects.all()}
            to_create, to_update, priced, pictures = [], [], [], []
            now = timezone.now()
            field_names = []
            for sheet_index, _sheet, row_number, values, code, sku in planned:
                spec = self.specs(values)
                unit_code = UNITS.get(clean(values.get("unit")).upper(), "PCS")
                product = existing.get(sku.upper())
                code_barcode = barcode(values.get("code"))
                if product is not None and product.barcode:
                    used_barcodes.discard(product.barcode)
                if code_barcode and code_barcode in used_barcodes:
                    self.barcode_clashes.append(
                        f"{sku}: barcode {code_barcode} is already on another product"
                    )
                    code_barcode = ""
                if code_barcode:
                    used_barcodes.add(code_barcode)
                model = VARIANT.sub("", sku)
                fields = {
                    "name": code[:200],
                    "category": self.category_for(clean(values.get("product category"))),
                    "brand": self.brand_for(values.get("brand")),
                    "uom": units[unit_code],
                    "barcode": code_barcode or None,
                    "model_code": model if model != sku else "",
                    "standard_cost": money(values.get("cost")) or ZERO,
                    "is_active": True,
                    **spec,
                }
                field_names = list(fields)
                if product is None:
                    product = Product(sku=sku, product_type=Product.ProductType.STOCK, **fields)
                    to_create.append(product)
                else:
                    for name, value in fields.items():
                        setattr(product, name, value)
                    product.updated_at = now
                    to_update.append(product)
                priced.append((product, values))
                if money(values.get("market price")) is None:
                    self.no_price.append(sku)
                picture = photos.get((sheet_index, row_number))
                if picture and not product.image:
                    pictures.append((product, picture))
            self.stdout.write(
                f"Saving {len(to_create)} new and {len(to_update)} changed products..."
            )
            # Barcodes can move between products on an update: clear them first so none clash.
            if to_update:
                Product.objects.filter(pk__in=[p.pk for p in to_update]).update(barcode=None)
            Product.objects.bulk_create(to_create, batch_size=500)
            if to_update:
                Product.objects.bulk_update(to_update, [*field_names, "updated_at"], batch_size=500)
            self.report["products created"] = len(to_create)
            self.report["products updated"] = len(to_update)

            current = {
                (item.price_list_id, item.product_id): item
                for item in PriceListItem.objects.filter(
                    price_list__in=[retail, minimum], min_quantity=1
                )
            }
            new_items, changed = [], []
            for product, values in priced:
                for price_list, column in ((retail, "market price"), (minimum, "min price")):
                    price = money(values.get(column))
                    if price is None:
                        continue
                    item = current.get((price_list.pk, product.pk))
                    if item is None:
                        new_items.append(
                            PriceListItem(
                                price_list=price_list,
                                product=product,
                                min_quantity=1,
                                unit_price=price,
                            )
                        )
                    elif item.unit_price != price:
                        item.unit_price = price
                        changed.append(item)
                    self.report[f"prices set: {price_list.code}"] += 1
            PriceListItem.objects.bulk_create(new_items, batch_size=1000)
            PriceListItem.objects.bulk_update(changed, ["unit_price"], batch_size=1000)
            if options["replace"]:
                self.report["empty categories removed"] = ProductCategory.objects.filter(
                    products__isnull=True, children__isnull=True
                ).delete()[0]
                self.report["empty brands removed"] = Brand.objects.filter(
                    products__isnull=True
                ).delete()[0]
            if options["dry_run"]:
                self.report["pictures to upload"] = len(pictures)
                transaction.set_rollback(True)

        if not options["dry_run"]:
            if pictures:
                self.upload(pictures)
            from django.core.files.storage import default_storage

            for name in self.old_photos:
                try:
                    default_storage.delete(name)
                    self.report["old pictures deleted from storage"] += 1
                except Exception:  # noqa: BLE001 - a missing file must not stop the report
                    pass
        self.print_report(options["dry_run"])

    def upload(self, pictures):
        """Send the pictures to storage eight at a time, then record them in one go. Runs after
        the products are saved, so a slow upload never holds the database."""
        from concurrent.futures import ThreadPoolExecutor

        from django.core.files.storage import default_storage

        field = Product._meta.get_field("image")
        self.stdout.write(f"Uploading {len(pictures)} pictures...")

        def send(item):
            product, data = item
            name, payload = self.picture(product.sku, data)
            return product, default_storage.save(
                field.generate_filename(product, name), ContentFile(payload)
            )

        done = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for index, (product, saved) in enumerate(pool.map(send, pictures), start=1):
                product.image.name = saved
                done.append(product)
                if index % 250 == 0:
                    self.stdout.write(f"  {index} of {len(pictures)}")
        Product.objects.bulk_update(done, ["image"], batch_size=500)
        self.report["pictures uploaded"] = len(done)

    @staticmethod
    def picture(sku: str, data: bytes) -> tuple[str, bytes]:
        """Large pictures are scaled to 1200 px; small ones are kept as they are."""
        from PIL import Image

        stem = slugify(sku)[:60] or "product"
        with Image.open(io.BytesIO(data)) as image:
            fmt = (image.format or "PNG").upper()
            if len(data) <= 400_000 and fmt in {"JPEG", "PNG", "WEBP"}:
                return f"{stem}.{'jpg' if fmt == 'JPEG' else fmt.lower()}", data
            image.thumbnail((1200, 1200))
            out = io.BytesIO()
            if image.mode in ("RGBA", "LA", "P"):
                image.save(out, format="PNG", optimize=True)
                return f"{stem}.png", out.getvalue()
            image.convert("RGB").save(out, format="JPEG", quality=85, optimize=True)
            return f"{stem}.jpg", out.getvalue()

    def print_report(self, dry_run: bool):
        self.stdout.write(self.style.WARNING("DRY RUN - nothing saved.") if dry_run else "Done.")
        for key in sorted(self.report):
            self.stdout.write(f"  {key}: {self.report[key]}")
        for title, items in (
            ("Codes that appear twice (renamed)", self.renamed),
            ("Barcodes used twice (left empty on the second)", self.barcode_clashes),
            ("Old products kept because they are on documents", self.kept_products),
        ):
            if items:
                self.stdout.write(f"\n{title} ({len(items)}):")
                for item in items[:40]:
                    self.stdout.write(f"  {item}")
        self.stdout.write(f"\nProducts without a market price: {len(self.no_price)}")
