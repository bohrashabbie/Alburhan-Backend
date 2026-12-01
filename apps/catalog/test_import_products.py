import io
from decimal import Decimal

import pytest
from django.core.management import call_command

from apps.accounting.models import JournalEntry
from apps.accounting.setup import set_up_company
from apps.catalog.models import Brand, PriceListItem, Product, ProductCategory, UnitOfMeasure
from apps.inventory.models import ReorderRule, StockAdjustment, StockBalance
from apps.inventory.stock_entry import add_stock

pytestmark = pytest.mark.django_db

HEAD = [
    "Product Image", "Product Category", "Brand", "Product Code/Name", "Shape", "Power", "Cost",
    "Min Price", "Market Price", "UNIT", "Cover", "Type", "Mounting ", "IP", "Color Kelvin",
    "Beam", "WARRANTY", "Size", "Finish", "Code",
]  # fmt: skip


def workbook(path):
    import openpyxl
    from openpyxl.drawing.image import Image as SheetImage
    from PIL import Image

    book = openpyxl.Workbook()
    first = book.active
    first.title = "MS-Vantage-Other"
    first.append(HEAD)
    for kelvin, barcode in (
        ("6000K", 100010001811),
        ("4000K", 100010001511),
        ("3000K", 100010001311),
    ):
        first.append([None, "Down-Light", "MS", f"MS-4530B-{kelvin}", "Round", "32W", 2.1, 3.5, 4.5, "Pcs", "Clear/Transparent", "Single", "Recessed", "IP20", kelvin, None, None, None, "White", barcode])  # fmt: skip
    first.append([None, "Down-Light", "Vantange", "Van-DL30-3000K", "ROUND", "30W", 1.25, 1.75, 2, "PCS", None, "Tripple", "RECESSED", "20", "3000k", "36", "2", "D215XH45mm", "BLACK + WHITE", "100020186311"])  # fmt: skip
    first.append([None, "STRIP LIGHT", "VAN", "HCL223-12W-3000K", None, "12W", None, None, 2.5, "MTR", None, None, None, "67", "3000K", None, None, None, None, 600010106312])  # fmt: skip
    first.append([None, "Strip light", "OTHER", "HCL223-12W-3000K", None, "-", None, None, 1.25, "MTR", None, None, None, "-", "-", None, None, None, None, "100010001811"])  # fmt: skip
    picture = io.BytesIO()
    Image.new("RGB", (60, 60), (200, 30, 30)).save(picture, format="PNG")
    picture.seek(0)
    first.add_image(SheetImage(picture), "A2")
    second = book.create_sheet("Hyundai")
    second.append(HEAD)
    second.append([None, "Panel Light", "HYUNDAI", "HYD-P7-5W-3000K", "Round", "5W", None, None, None, "PCS", None, "Single", None, None, "3000k", None, None, "Dia 102*25mm", None, "600051091311"])  # fmt: skip
    book.save(path)


@pytest.fixture
def books(kuwait):
    set_up_company(kuwait, 2026)


def test_import_cleans_groups_variants_and_sets_prices_and_photos(tmp_path, kuwait, books):
    path = tmp_path / "list.xlsx"
    workbook(path)
    call_command(
        "import_products_xlsx", str(path), "--company", "KW", "--photos", stdout=io.StringIO()
    )

    assert Product.objects.count() == 7
    variant = Product.objects.get(sku="MS-4530B-6000K")
    assert variant.model_code == "MS-4530B" and variant.name == "MS-4530B-6000K"
    assert (
        variant.wattage == Decimal("32") and variant.ip_rating == "IP20" and variant.cct == "6000K"
    )
    assert variant.standard_cost == Decimal("2.100") and variant.barcode == "100010001811"
    assert variant.description == "Shape: Round · Type: Single"
    assert variant.image.name.endswith(".png")
    assert Product.objects.filter(model_code="MS-4530B").count() == 3

    van = Product.objects.get(sku="Van-DL30-3000K")
    assert van.brand.name == "Vantage" and van.mounting == "Recessed" and van.ip_rating == "IP20"
    assert van.cct == "3000K" and van.beam_angle == "36°" and van.warranty_months == 24
    assert van.finish == "Black + White" and van.dimensions == "D215XH45mm"
    assert "Type: Triple" in van.description
    assert Brand.objects.filter(name="Vantage").count() == 1  # Vantange, VAN -> Vantage

    strip = Product.objects.get(sku="HCL223-12W-3000K")
    assert strip.uom == UnitOfMeasure.objects.get(code="M")
    twin = Product.objects.get(sku="HCL223-12W-3000K-2")  # the code appears twice
    assert twin.brand is None and twin.barcode is None  # its barcode was already taken
    assert (
        ProductCategory.objects.filter(name="Strip Light").count() == 1
    )  # STRIP LIGHT / Strip light

    def price(product, code):
        return PriceListItem.objects.get(product=product, price_list__code=code).unit_price

    assert price(variant, "retail") == Decimal("4.500") and price(variant, "minimum") == Decimal(
        "3.500"
    )
    hyundai = Product.objects.get(sku="HYD-P7-5W-3000K")
    assert not PriceListItem.objects.filter(product=hyundai).exists()

    # Running it again updates, it does not duplicate.
    call_command("import_products_xlsx", str(path), "--company", "KW", stdout=io.StringIO())
    assert Product.objects.count() == 7


def test_replace_removes_the_old_catalogue_and_keeps_the_books_balanced(
    tmp_path, kuwait, books, warehouses, make_user
):
    family = ProductCategory.objects.create(code="old", name="Old family")
    pcs = UnitOfMeasure.objects.get(code="PCS")
    gone = Product.objects.create(sku="OLD-1", name="Old one", category=family, uom=pcs)
    used = Product.objects.create(sku="OLD-2", name="Old two", category=family, uom=pcs)
    admin = make_user(is_superuser=True)
    add_stock(
        admin,
        "2026-03-01",
        "opening",
        "",
        [
            {"warehouse": warehouses["kw_main"].pk, "product": gone.pk, "quantity": Decimal("100"), "unit_cost": Decimal("2")},
            {"warehouse": warehouses["kw_main"].pk, "product": used.pk, "quantity": Decimal("10"), "unit_cost": Decimal("3")},
        ],
    )  # fmt: skip
    ReorderRule.objects.create(company=kuwait, warehouse=warehouses["kw_main"], product=used)
    from apps.inventory.models import StockCount, StockCountLine

    draft = StockCount.objects.create(
        company=kuwait, warehouse=warehouses["kw_sr1"], date="2026-03-02"
    )
    StockCountLine.objects.create(
        count=draft, product=gone, expected_quantity=0, counted_quantity=0
    )
    path = tmp_path / "list.xlsx"
    workbook(path)

    out = io.StringIO()
    call_command(
        "import_products_xlsx", str(path), "--company", "KW", "--replace", "--dry-run", stdout=out
    )
    assert "DRY RUN" in out.getvalue() and Product.objects.filter(sku="OLD-1").exists()

    call_command(
        "import_products_xlsx", str(path), "--company", "KW", "--replace", stdout=io.StringIO()
    )
    assert not Product.objects.filter(sku="OLD-1").exists()
    kept = Product.objects.get(sku="OLD-2")
    assert kept.is_active is False  # on a document: kept, switched off
    assert not StockBalance.objects.filter(product__sku="OLD-1").exists()
    assert StockBalance.objects.get(product=kept).quantity == 10
    adjustment = StockAdjustment.objects.get()
    assert [line.product_id for line in adjustment.lines.all()] == [kept.pk]
    entry = JournalEntry.objects.get(pk=adjustment.journal_entry_id)
    assert {(line.account.code, line.debit + line.credit) for line in entry.lines.all()} == {
        ("1140", Decimal("30.000")),
        ("3300", Decimal("30.000")),
    }
    assert ProductCategory.objects.filter(code="old").exists()  # still holds OLD-2
    assert not StockCount.objects.filter(pk=draft.pk).exists()  # draft count of removed products
    assert Product.objects.filter(is_active=True).count() == 7
