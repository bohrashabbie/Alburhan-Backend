from django.db import migrations


def list_unpriced(apps, schema_editor):
    """The till shows what is on the price list. Products that came over with no price are put
    on each company's default list at zero, so they show and the salesperson types the price."""
    PriceList = apps.get_model("catalog", "PriceList")
    PriceListItem = apps.get_model("catalog", "PriceListItem")
    Product = apps.get_model("catalog", "Product")
    for price_list in PriceList.objects.filter(is_default=True, is_active=True):
        listed = PriceListItem.objects.filter(price_list=price_list).values("product_id")
        if not listed.exists():
            continue  # a company that sells nothing yet
        missing = Product.objects.filter(product_type="stock", is_active=True).exclude(
            pk__in=listed
        )
        PriceListItem.objects.bulk_create(
            [
                PriceListItem(price_list=price_list, product=product, min_quantity=1, unit_price=0)
                for product in missing
            ],
            batch_size=500,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("pos", "0004_sale_notes_shipping_link"),
        ("catalog", "0007_product_standard_cost"),
    ]

    operations = [migrations.RunPython(list_unpriced, migrations.RunPython.noop)]
