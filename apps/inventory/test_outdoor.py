"""Each engineer has an Outdoor store of their own; they never see or touch each other's."""

from decimal import Decimal

import pytest

from apps.inventory.models import StockBalance, StockTransfer
from apps.inventory.services import reserve
from apps.organization.models import Branch, Warehouse

from .tests import books, downlight  # noqa: F401

pytestmark = pytest.mark.django_db

CODES = (
    "catalog.product.view",
    "inventory.stock.view",
    "inventory.report.view",
    "inventory.reservation.view",
    "inventory.reservation.create",
    "inventory.transfer.view",
    "inventory.transfer.create",
    "organization.warehouse.view",
)


@pytest.fixture
def outdoor(kuwait, books, downlight, make_role, make_user):  # noqa: F811
    role = make_role("engineer", *CODES)
    found = {}
    for name in ("ONE", "TWO"):
        branch = Branch.objects.create(company=kuwait, code=f"OUTDOOR-{name}", name=f"Out {name}")
        store = Warehouse.objects.create(
            company=kuwait, branch=branch, code=f"OUTDOOR-{name}", name=f"Out {name}"
        )
        StockBalance.objects.create(
            company=kuwait,
            warehouse=store,
            product=downlight,
            status="available",
            quantity=Decimal(10),
        )
        user = make_user((role, kuwait, branch))
        reserve(kuwait, store, downlight, Decimal(2), reference=f"RES-{name}", user=user)
        found[name] = (user, store)
    return found


def test_an_engineer_sees_only_their_own_outdoor_store(
    api,
    outdoor,
    kuwait,
    downlight,  # noqa: F811
    warehouses,
):
    main = warehouses["kw_main"]
    StockBalance.objects.create(
        company=kuwait, warehouse=main, product=downlight, status="available", quantity=Decimal(5)
    )
    reserve(kuwait, main, downlight, Decimal(1), reference="AT-MAIN", user=outdoor["TWO"][0])
    StockTransfer.objects.create(
        company=kuwait, date="2026-03-10", from_warehouse=main, to_warehouse=outdoor["TWO"][1]
    )
    api.force_authenticate(outdoor["ONE"][0])
    base = "/api/v1"
    for url in (
        f"/inventory/available/?company={kuwait.id}&products={downlight.id}",
        f"/catalog/products/?company={kuwait.id}",
        f"/reports/warehouse-stock/?company={kuwait.id}",
        f"/organization/warehouses/?company={kuwait.id}",
    ):
        answer = api.get(base + url)
        assert answer.status_code == 200, url
        text = answer.content.decode()
        assert "Out ONE" in text and main.name in text and "Out TWO" not in text, url
    held = api.get(f"{base}/inventory/reservations/").json()["results"]
    assert [row["reference"] for row in held] == ["RES-ONE"]
    assert api.get(f"{base}/inventory/transfers/").json()["count"] == 0


def test_an_engineer_cannot_use_another_engineers_store(
    api,
    outdoor,
    kuwait,
    downlight,  # noqa: F811
):
    mine, theirs = outdoor["ONE"][1], outdoor["TWO"][1]
    api.force_authenticate(outdoor["ONE"][0])
    body = {"company": kuwait.id, "warehouse": theirs.id, "product": downlight.id, "quantity": "1"}
    url = "/api/v1/inventory/reservations/"
    assert api.post(url, body, format="json").status_code == 403
    assert api.post(url, {**body, "warehouse": mine.id}, format="json").status_code == 201
    move = {
        "company": kuwait.id,
        "date": "2026-03-10",
        "from_warehouse": theirs.id,
        "to_warehouse": mine.id,
        "lines": [{"product": downlight.id, "quantity": "1"}],
    }
    assert api.post("/api/v1/inventory/transfers/", move, format="json").status_code == 403


def test_a_shop_still_sees_the_outdoor_stores(
    api, outdoor, kuwait, showroom1, make_role, make_user
):
    api.force_authenticate(make_user((make_role("shop", *CODES), kuwait, showroom1)))
    text = api.get(f"/api/v1/organization/warehouses/?company={kuwait.id}").content.decode()
    assert "Out ONE" in text and "Out TWO" in text
