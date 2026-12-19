from django.db import migrations


def grant(apps, schema_editor):
    """Whoever writes delivery notes may also delete them (the goods go back into stock)."""
    Permission = apps.get_model("access", "Permission")
    RolePermission = apps.get_model("access", "RolePermission")
    wanted = Permission.objects.filter(code="sales.delivery.delete").first()
    if wanted is None:  # a new database: the catalogue is filled after the migrations
        return
    writers = RolePermission.objects.filter(permission__code="sales.delivery.create")
    for role_id in writers.values_list("role_id", flat=True).distinct():
        RolePermission.objects.get_or_create(role_id=role_id, permission=wanted)
    from apps.access.cache import invalidate_all

    invalidate_all()


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0010_loose_delivery_stock"),
        ("access", "0002_initial"),
    ]

    operations = [migrations.RunPython(grant, migrations.RunPython.noop)]
