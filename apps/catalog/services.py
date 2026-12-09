from datetime import date
from decimal import Decimal

from django.db.models import Q

from .models import PriceList, PriceListItem, Product


def active_price_list_q(on_date: date) -> Q:
    return (
        Q(is_active=True)
        & (Q(valid_from__isnull=True) | Q(valid_from__lte=on_date))
        & (Q(valid_to__isnull=True) | Q(valid_to__gte=on_date))
    )


def get_unit_price(
    price_list: PriceList, product: Product, quantity: Decimal, on_date: date
) -> Decimal | None:
    """Price for `quantity` units: the row with the highest min_quantity not above `quantity`.
    None if the list isn't valid on that date or has no price for the product."""
    if not PriceList.objects.filter(pk=price_list.pk).filter(active_price_list_q(on_date)).exists():
        return None
    item = (
        PriceListItem.objects.filter(
            price_list=price_list, product=product, min_quantity__lte=quantity
        )
        .order_by("-min_quantity")
        .first()
    )
    return item.unit_price if item else None


def spec_text(product) -> str:
    """The product's specification as lines of text, the way Al-Burhan's quotations describe
    an item: brand, power and name, light figures, then size, finish and body."""
    if product is None:
        return ""
    lines = []
    if product.brand_id:
        lines.append(product.brand.name.upper())
    watts = f"{product.wattage.normalize():f}W, " if product.wattage else ""
    voltage = f"{product.input_voltage}, " if product.input_voltage else ""
    lines.append(f"{watts}{voltage}{product.name}".strip(", "))
    light = [
        f"{product.lumens}lm" if product.lumens else "",
        product.cct,
        f"CRI>{product.cri}" if product.cri else "",
        product.ip_rating,
        f"{product.beam_angle} beam" if product.beam_angle else "",
    ]
    if any(light):
        lines.append(", ".join(part for part in light if part))
    for label, value in (
        ("Chip", product.led_source),
        ("Driver", product.driver),
        ("Size", product.dimensions),
        ("Cut-out", product.cutout),
        ("Mounting", product.mounting),
        ("Cover", product.cover),
        ("Finish", product.finish),
        ("Body", product.body_material),
        ("Working hours", f">{product.lifetime_hours:,}Hrs" if product.lifetime_hours else ""),
    ):
        if value:
            lines.append(f"{label}-{value}")
    if product.description:
        lines.append(product.description)
    return "\n".join(lines)
