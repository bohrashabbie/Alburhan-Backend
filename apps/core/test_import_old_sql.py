from decimal import Decimal

import pytest
from django.core.management import call_command

from apps.accounting.models import JournalLine
from apps.accounting.setup import set_up_company
from apps.catalog.models import PriceList, PriceListItem, Product, ProductCategory, UnitOfMeasure
from apps.inventory.models import StockBalance
from apps.partners.models import Customer
from apps.reports.models import LegacyDocument
from apps.sales.models import Invoice

pytestmark = pytest.mark.django_db

DUMP = """-- phpMyAdmin SQL Dump
CREATE TABLE `warehouses` (
  `id` int(10)
);
INSERT INTO `warehouses` (`id`, `name`) VALUES
(1, 'SR1'),
(2, 'Main');
INSERT INTO `units` (`id`, `unit_code`, `unit_name`) VALUES
(1, 'Pcs', 'Piece'),
(3, 'Mtrs', 'Meter');
INSERT INTO `brands` (`id`, `title`, `is_active`) VALUES
(1, 'MS', 1);
INSERT INTO `categories` (`id`, `name`, `name_ar`, `parent_id`, `is_active`) VALUES
(1, 'Step-Light', 'إضاءة درج', NULL, 1),
(2, ' Step-Light', NULL, NULL, 1);
INSERT INTO `products` (`id`, `name`, `code`, `brand_id`, `category_id`, `unit_id`, `cost`, `price`, `featured`, `is_active`, `power`, `ip`, `warranty`, `color_kelvin`, `beam`, `shape`, `cover`, `mounting`, `finish`, `size`, `led_chip`, `driver`, `rack_no`, `product_details`) VALUES
(1305, '086G-B-2W-3000K', '123010392322', 1, 1, 1, 1.5, 4.5, '1', 1, '10W', '20', '2Y', '3000K', '', 'Round', NULL, 'Recessed', 'White', NULL, NULL, NULL, NULL, '<p>Warm &amp; bright</p>'),
(1400, 'Cable', '555000111', NULL, 2, 3, 0.2, 0.5, NULL, 1, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
(1401, 'Copy, same code', '555000111', NULL, 9, 1, 0, 0, NULL, 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL);
INSERT INTO `product_warehouse` (`id`, `product_id`, `warehouse_id`, `qty`) VALUES
(1, 1305, 1, 12),
(2, 1305, 2, -4),
(3, 1400, 2, 7.5);
INSERT INTO `customer_groups` (`id`, `name`, `percentage`, `is_active`) VALUES
(1, 'General Customers', 0, 1);
INSERT INTO `customers` (`id`, `customer_group_id`, `customer_type`, `name`, `company_name`, `email`, `phone_number`, `tax_no`, `address`, `city`, `state`, `country`, `is_active`) VALUES
(7, 1, 'company', 'DELITE CO', 'Delite', 'info@delite.example', '99887766', NULL, 'Block 1', 'Kuwait', NULL, NULL, 1),
(8, 1, 'individual', 'Ali', NULL, NULL, '55443322', NULL, NULL, NULL, NULL, NULL, 1);
INSERT INTO `suppliers` (`id`, `name`, `company_name`, `vat_number`, `email`, `phone_number`, `address`, `city`, `is_active`) VALUES
(2, 'China', 'china', NULL, NULL, NULL, NULL, NULL, 1);
INSERT INTO `users` (`id`, `name`) VALUES
(20, 'Hawally Big Showroom');
INSERT INTO `accounts` (`id`, `name`, `total_balance`) VALUES
(1, 'Cash', 0);
INSERT INTO `sales` (`id`, `reference_no`, `user_id`, `customer_id`, `warehouse_id`, `item`, `grand_total`, `order_discount`, `shipping_cost`, `sale_status`, `is_sample`, `payment_status`, `paid_amount`, `sale_note`, `staff_note`, `created_at`) VALUES
(1, 'inv-1', 20, 7, 1, 1, '9', 0, 0, 1, 0, 4, '9', NULL, NULL, '2026-11-02 10:00:00'),
(2, 'inv-2', 20, 7, 1, 1, '100', 0, 0, 1, 0, 2, '30', NULL, 'Pays at month end', '2026-12-01 10:00:00'),
(3, 'inv-3', 20, 8, 1, 1, '20', 0, 0, 1, 0, 1, '25', NULL, NULL, '2026-12-02 10:00:00');
INSERT INTO `product_sales` (`id`, `sale_id`, `product_id`, `qty`, `sale_unit_id`, `net_unit_price`, `discount`, `total`) VALUES
(1, 1, 1305, 2, 1, 4.5, 0, 9),
(2, 2, 1400, 200, 3, 0.5, 0, 100);
INSERT INTO `returns` (`id`, `reference_no`, `user_id`, `sale_id`, `customer_id`, `warehouse_id`, `grand_total`, `refund_method`, `return_note`, `staff_note`, `created_at`) VALUES
(1, 'Ret-1', 20, 2, 7, 1, '10', 'Cash', NULL, NULL, '2026-12-03 10:00:00');
INSERT INTO `payments` (`id`, `purchase_id`, `sale_id`, `account_id`, `amount`, `change`, `paying_method`, `created_at`) VALUES
(1, NULL, 1, 1, '10', '1', 'Cash', '2026-11-02 10:00:00');
COMMIT;
"""


@pytest.fixture
def dump(tmp_path, kuwait, warehouses, make_user):
    make_user(is_superuser=True)
    set_up_company(kuwait, 2026)
    PriceList.objects.create(
        company=kuwait, code="retail", name="Retail", currency_id="KWD", is_default=True
    )
    # What was here before: a photographed product (the old code is its barcode) and a customer.
    family = ProductCategory.objects.create(code="step", name="Step-Light", group="outdoor")
    Product.objects.create(
        sku="086G-B-2W-3000K",
        barcode="123010392322",
        name="Old catalogue entry",
        category=family,
        uom=UnitOfMeasure.objects.get(code="PCS"),
        image="products/1/photo.jpg",
    )
    Customer.objects.create(company=kuwait, code="KW-CUS-00001", name="Someone from before")
    path = tmp_path / "old.sql"
    path.write_text(DUMP, encoding="utf-8")
    return path


def on_hand(sku, store):
    row = StockBalance.objects.filter(product__sku=sku, warehouse__name=store).first()
    return row.quantity if row else Decimal(0)


def test_starts_over_from_the_old_system(dump, kuwait):
    call_command("import_old_sql", str(dump), "--yes", "--date", "2026-12-19")

    # Products: rebuilt from the dump; the photo kept through the old code.
    assert Product.objects.filter(name="Old catalogue entry").count() == 0
    lamp = Product.objects.get(sku="123010392322")
    assert lamp.name == "086G-B-2W-3000K" and lamp.barcode == "123010392322"
    assert lamp.image.name == "products/1/photo.jpg"
    assert lamp.brand.name == "MS" and lamp.category.group == "outdoor"
    assert lamp.wattage == Decimal("10.00") and lamp.ip_rating == "IP20"
    assert lamp.warranty_months == 24 and lamp.cct == "3000K" and lamp.is_featured
    assert lamp.description == "Shape: Round\n\nWarm & bright"
    assert PriceListItem.objects.get(product=lamp).unit_price == Decimal("4.500")
    # Two old products shared a code: the second keeps it in its SKU, without a barcode.
    copy = Product.objects.get(sku="555000111-1401")
    assert copy.barcode is None and not copy.is_active and copy.category.name == "Uncategorised"
    cable = Product.objects.get(sku="555000111")
    assert cable.uom.code == "M" and cable.category == lamp.category  # " Step-Light" is the same

    # Customers carry their old number; nothing from before is left.
    assert list(Customer.objects.values_list("code", "name").order_by("code")) == [
        ("KW-CUS-00007", "DELITE CO"),
        ("KW-CUS-00008", "Ali"),
    ]
    assert Customer.objects.get(code="KW-CUS-00007").customer_type == "business"

    # Stock as it was there; minus starts at zero.
    assert on_hand("123010392322", "SR1") == 12
    assert on_hand("123010392322", "Main") == 0
    assert on_hand("555000111", "Main") == Decimal("7.5")  # metres keep their fraction
    lines = JournalLine.objects.filter(entry__company=kuwait)
    assert sum(line.debit for line in lines) == sum(line.credit for line in lines) > 0

    # What is still owed (100 less the 10 returned less 30 paid) is an invoice to pay here;
    # the paid invoice and the one paid above its total are not.
    owed = Invoice.objects.get()
    assert owed.customer.code == "KW-CUS-00007" and owed.reference == "inv-2"
    assert owed.total == Decimal("60.000") and owed.status == "posted"

    # The archive holds every old document with its lines.
    sale = LegacyDocument.objects.get(kind="sale", number="inv-2")
    assert sale.party == "DELITE CO" and sale.warehouse == "SR1" and sale.due == Decimal("60.000")
    assert sale.details["lines"] == [["555000111 · Cable", "200", "Mtrs", "0", "100.000"]]
    assert (
        sale.details["returned"] == "10.000" and sale.details["staff_note"] == "Pays at month end"
    )
    paid = LegacyDocument.objects.get(kind="sale", number="inv-1")
    assert (
        paid.payment_status == "Paid" and "Cash 10.000 (change 1.000)" in paid.details["payments"]
    )
    assert LegacyDocument.objects.get(kind="sale_return").details["invoice"] == "inv-2"


def test_dry_run_changes_nothing(dump):
    before = list(Product.objects.values_list("sku", flat=True))
    call_command("import_old_sql", str(dump), "--dry-run")
    assert list(Product.objects.values_list("sku", flat=True)) == before
    assert Customer.objects.get().name == "Someone from before"
