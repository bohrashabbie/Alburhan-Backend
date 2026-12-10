import json
from decimal import Decimal

import pytest
from django.core.management import call_command

from apps.accounting.models import JournalLine
from apps.accounting.setup import set_up_company
from apps.catalog.models import PriceList, PriceListItem, Product, ProductCategory, UnitOfMeasure
from apps.inventory.models import ProductCost, StockBalance

pytestmark = pytest.mark.django_db


def row(old_id, name, code, price="2", cost="1"):
    return {
        "id": str(old_id),
        "name": name,
        "code": code,
        "brand": "MS",
        "category": "Step-Light",
        "unit": "Piece",
        "price": price,
        "cost": cost,
    }


@pytest.fixture
def folder(tmp_path, kuwait, make_user):
    make_user(is_superuser=True)
    set_up_company(kuwait, 2026)
    PriceList.objects.create(
        company=kuwait, code="retail", name="Retail", currency_id="KWD", is_default=True
    )
    family = ProductCategory.objects.create(code="step", name="Step light")
    pcs = UnitOfMeasure.objects.get(code="PCS")
    # The catalogue from the product list: the old code is its barcode.
    Product.objects.create(
        sku="086G-B-2W-3000K", barcode="123010392322", name="086G-B-2W", category=family, uom=pcs
    )
    files = {
        "warehouses": [["0", "1", "Shuwaikh Store", "", "", ""]],
        "products": [
            row(1305, "086G-B-2W-3000K", "123010392322", cost="1.5"),
            row(1400, "OLD-ONLY-7W", "555000111", price="3.25"),
        ],
        "stock": {
            "1305": {"product_warehouse": [["Shuwaikh Store", "Jahra Showroom"], [5000, -4]]},
            "1400": {"product_warehouse": [["Shuwaikh Store", "Jahra Showroom"], [2, 7.5]]},
        },
    }
    for name, content in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(content), encoding="utf-8")
    return tmp_path


def on_hand(sku, store):
    return sum(
        StockBalance.objects.filter(
            product__sku=sku, warehouse__name=store, status="available"
        ).values_list("quantity", flat=True),
        Decimal(0),
    )


def test_matches_adds_and_copies_stock_as_it_is(folder, kuwait):
    call_command("copy_legacy", str(folder), "--company", "KW", "--products", "--stock")

    added = Product.objects.get(sku="OLD-ONLY-7W")
    assert added.barcode == "555000111" and added.is_active
    assert added.category.name == "Step-Light" and added.brand.name == "MS"
    assert PriceListItem.objects.get(product=added).unit_price == Decimal("3.25")
    assert Product.objects.count() == 2  # the matched one is not duplicated

    assert on_hand("086G-B-2W-3000K", "Shuwaikh Store") == 5000  # placeholders copied as they are
    assert on_hand("086G-B-2W-3000K", "Jahra Showroom") == 0  # minus there starts at zero
    assert on_hand("OLD-ONLY-7W", "Jahra Showroom") == 7  # fractions of a piece rounded down
    cost = ProductCost.objects.get(company=kuwait, product__sku="086G-B-2W-3000K")
    assert cost.quantity == 5000 and cost.value == Decimal("7500.000")
    lines = JournalLine.objects.filter(entry__company=kuwait)
    assert sum(line.debit for line in lines) == sum(line.credit for line in lines) > 0


def test_running_again_only_posts_the_differences(folder, kuwait):
    call_command("copy_legacy", str(folder), "--company", "KW", "--products", "--stock")
    stock = json.loads((folder / "stock.json").read_text())
    stock["1305"]["product_warehouse"][1] = [4990, 3]
    (folder / "stock.json").write_text(json.dumps(stock))

    call_command("copy_legacy", str(folder), "--company", "KW", "--products", "--stock")

    assert Product.objects.count() == 2
    assert on_hand("086G-B-2W-3000K", "Shuwaikh Store") == 4990
    assert on_hand("086G-B-2W-3000K", "Jahra Showroom") == 3
    assert on_hand("OLD-ONLY-7W", "Shuwaikh Store") == 2
