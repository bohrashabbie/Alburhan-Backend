from decimal import Decimal

import pytest

from apps.accounting.models import JournalEntry
from apps.accounting.setup import set_up_company
from apps.catalog.models import Product, ProductCategory, UnitOfMeasure
from apps.inventory.models import ProductCost, StockAdjustment, StockBalance

pytestmark = pytest.mark.django_db
URL = "/api/v1/inventory/stock-entry/"


@pytest.fixture
def variants(db):
    family = ProductCategory.objects.create(code="dl", name="Downlights")
    pcs = UnitOfMeasure.objects.get(code="PCS")
    return [
        Product.objects.create(
            sku=f"MS-4530B-{k}K",
            model_code="MS-4530B",
            name=f"Downlight {k}K",
            category=family,
            uom=pcs,
        )
        for k in (3000, 4000, 6000)
    ]


@pytest.fixture
def books(kuwait, uae):
    set_up_company(kuwait, 2026)
    set_up_company(uae, 2026)


def test_grid_lists_every_country_and_store_and_saves_one_adjustment_per_store(
    api, make_user, warehouses, variants, books, kuwait, uae
):
    api.force_authenticate(make_user(is_superuser=True))
    ids = ",".join(str(product.pk) for product in variants)
    grid = api.get(URL, {"products": ids}).json()
    assert [product["sku"] for product in grid["products"]] == [p.sku for p in variants]
    countries = {country["code"]: country for country in grid["countries"]}
    assert set(countries) == {"KW", "AE"}
    assert {store["name"] for store in countries["KW"]["stores"]} == {"Main", "SR1", "SR2"}
    assert countries["AE"]["currency"] == "AED"

    entries = [
        {
            "warehouse": warehouses[key].pk,
            "product": product.pk,
            "quantity": "10",
            "unit_cost": "2.1",
        }
        for key in ("kw_main", "kw_sr1")
        for product in variants
    ] + [
        {
            "warehouse": warehouses["ae_main"].pk,
            "product": variants[0].pk,
            "quantity": "4",
            "unit_cost": "25",
        }
    ]
    entries.append(
        {"warehouse": warehouses["kw_sr2"].pk, "product": variants[0].pk, "quantity": "0"}
    )
    done = api.post(
        URL,
        {"date": "2026-03-10", "reason": "opening", "note": "First stock", "entries": entries},
        format="json",
    )
    assert done.status_code == 200, done.json()
    assert sorted(row["warehouse"] for row in done.json()["adjustments"]) == [
        "Dubai",
        "Main",
        "SR1",
    ]
    assert StockAdjustment.objects.filter(status="posted").count() == 3
    assert (
        StockBalance.objects.get(warehouse=warehouses["kw_sr1"], product=variants[2]).quantity == 10
    )
    assert ProductCost.objects.get(company=kuwait, product=variants[0]).average_cost == Decimal(
        "2.1"
    )
    assert ProductCost.objects.get(company=uae, product=variants[0]).average_cost == Decimal("25")
    # Opening stock is booked against the owners' current account (3300), per country.
    main = StockAdjustment.objects.get(warehouse=warehouses["kw_main"])
    credits = JournalEntry.objects.get(pk=main.journal_entry_id).lines.filter(credit__gt=0)
    assert {(line.account.code, line.credit) for line in credits} == {("3300", Decimal("63.000"))}

    again = api.get(URL, {"products": ids}).json()
    kw = next(country for country in again["countries"] if country["code"] == "KW")
    main_row = next(store for store in kw["stores"] if store["name"] == "Main")
    assert Decimal(main_row["on_hand"][str(variants[1].pk)]) == 10


def test_rules_and_store_permissions(
    api, make_user, make_role, warehouses, variants, books, kuwait, showroom1
):
    role = make_role("store", "inventory.adjustment.create", "inventory.adjustment.post")
    api.force_authenticate(make_user((role, kuwait, showroom1)))
    grid = api.get(URL, {"products": variants[0].pk}).json()
    assert [store["name"] for country in grid["countries"] for store in country["stores"]] == [
        "SR1"
    ]
    other = api.post(
        URL,
        {
            "date": "2026-03-10",
            "reason": "correction",
            "entries": [
                {"warehouse": warehouses["kw_main"].pk, "product": variants[0].pk, "quantity": "1"}
            ],
        },
        format="json",
    )
    assert other.status_code == 400
    nothing = api.post(
        URL,
        {
            "date": "2026-03-10",
            "reason": "correction",
            "entries": [
                {"warehouse": warehouses["kw_sr1"].pk, "product": variants[0].pk, "quantity": "0"}
            ],
        },
        format="json",
    )
    assert nothing.status_code == 400
    minus = api.post(
        URL,
        {
            "date": "2026-03-10",
            "reason": "correction",
            "entries": [
                {"warehouse": warehouses["kw_sr1"].pk, "product": variants[0].pk, "quantity": "-2"}
            ],
        },
        format="json",
    )
    assert minus.status_code == 400
    ok = api.post(
        URL,
        {
            "date": "2026-03-10",
            "reason": "correction",
            "entries": [
                {"warehouse": warehouses["kw_sr1"].pk, "product": variants[0].pk, "quantity": "3"}
            ],
        },
        format="json",
    )
    assert ok.status_code == 200, ok.json()
    api.force_authenticate(make_user())
    assert api.get(URL, {"products": variants[0].pk}).status_code == 403
