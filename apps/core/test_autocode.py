import pytest

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin_api(api, make_user):
    api.force_authenticate(make_user(is_superuser=True))
    return api


def test_codes_are_made_from_the_name_when_left_empty(admin_api, kuwait):
    url = "/api/v1/organization/warehouses/"
    payload = {"company": kuwait.id, "name": "Shuweikh Store", "warehouse_type": "main"}
    first = admin_api.post(url, payload, format="json")
    assert first.status_code == 201, first.json()
    assert first.json()["code"] == "SHUWEIKH-STORE"
    second = admin_api.post(url, {**payload, "code": ""}, format="json").json()
    assert second["code"] == "SHUWEIKH-STORE-2"
    # A typed code is kept, an emptied code on edit keeps the old one.
    typed = admin_api.post(url, {**payload, "code": "SHW"}, format="json").json()
    assert typed["code"] == "SHW"
    edited = admin_api.patch(f"{url}{typed['id']}/", {"code": ""}, format="json").json()
    assert edited["code"] == "SHW"

    brand = admin_api.post("/api/v1/catalog/brands/", {"name": "MS LED Lighting"}, format="json")
    assert brand.status_code == 201, brand.json()
    assert brand.json()["code"] == "ms-led-lighting"

    arabic = admin_api.post(url, {**payload, "name": "مخزن الشويخ"}, format="json").json()
    assert arabic["code"] == "WAREHOUS"
