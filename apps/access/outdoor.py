"""Outdoor stores belong to one engineer each. An engineer never sees, chooses or moves what is in
another engineer's Outdoor store. Shops, stores and the office see them like any other store.

A store is an Outdoor store when the code of its branch starts with OUTDOOR.
"""

PREFIX = "OUTDOOR"
WAREHOUSE_KEYS = {"warehouse", "from_warehouse", "to_warehouse", "frozen_warehouse", "reserve_at"}


def hidden_branches(user) -> set[int]:
    """The Outdoor branches of other engineers; empty for everybody who isn't limited to an
    Outdoor store."""
    from apps.organization.models import Branch

    from .services import load_grants

    if user.is_superuser:
        return set()
    if not hasattr(user, "_hidden_branches"):
        own = {grant.branch_id for grant in load_grants(user)}
        hidden: set[int] = set()
        if own and None not in own:
            outdoor = set(
                Branch.objects.filter(code__startswith=PREFIX).values_list("pk", flat=True)
            )
            if own <= outdoor:
                hidden = outdoor - own
        user._hidden_branches = hidden
    return user._hidden_branches


def hidden_warehouses(user) -> set[int]:
    from apps.organization.models import Warehouse

    branches = hidden_branches(user)
    if not branches:
        return set()
    if not hasattr(user, "_hidden_warehouses"):
        user._hidden_warehouses = set(
            Warehouse.objects.filter(branch__in=branches).values_list("pk", flat=True)
        )
    return user._hidden_warehouses


def _named_warehouses(data) -> set[str]:
    """Every warehouse id a request names, at any depth (a till line lists its own stores)."""
    found: set[str] = set()
    if isinstance(data, dict):
        for key, value in data.items():
            if key in WAREHOUSE_KEYS and not isinstance(value, dict | list):
                found.add(str(value))
            else:
                found |= _named_warehouses(value)
    elif isinstance(data, list):
        for value in data:
            found |= _named_warehouses(value)
    return found


def names_hidden_warehouse(request) -> bool:
    named = _named_warehouses(request.query_params.dict())
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        named |= _named_warehouses(request.data)
    return bool(named) and bool(named & {str(pk) for pk in hidden_warehouses(request.user)})
