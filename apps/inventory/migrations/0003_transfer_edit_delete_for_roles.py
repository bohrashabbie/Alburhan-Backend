from django.db import migrations


def grant(apps, schema_editor):
    """Whoever makes transfers may also edit and delete them (the quantities go back first)."""
    Permission = apps.get_model("access", "Permission")
    RolePermission = apps.get_model("access", "RolePermission")
    makers = list(
        RolePermission.objects.filter(permission__code="inventory.transfer.create")
        .values_list("role_id", flat=True)
        .distinct()
    )
    for code in ("inventory.transfer.update", "inventory.transfer.delete"):
        wanted = Permission.objects.filter(code=code).first()
        if wanted is None:  # a new database: the catalogue is filled after the migrations
            continue
        for role_id in makers:
            RolePermission.objects.get_or_create(role_id=role_id, permission=wanted)
    from apps.access.cache import invalidate_all

    invalidate_all()


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0002_negative_available_stock"),
        ("access", "0002_initial"),
    ]

    operations = [migrations.RunPython(grant, migrations.RunPython.noop)]
