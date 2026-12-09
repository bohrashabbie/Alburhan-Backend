"""Codes nobody has to type. When a form leaves `code` empty, one is made from the name
("Hawally Showroom" → HAWALLY-SHOWROOM, or hawally-showroom for slug codes) and numbered
("-2", "-3"…) if it is already taken. A code that is typed is kept as it is."""

import re
import secrets

from django.utils.text import slugify


def make_code(model, name: str, *, style: str = "upper", scope: dict | None = None) -> str:
    """A free code for `model` within `scope` (e.g. {"company": company}).

    style: "upper" → HAWALLY-SHOWROOM, "slug" → hawally-showroom, "short" → HS (initials, for
    journal codes that also prefix document numbers), "number" → 8 random digits (gift cards).
    """
    field = model._meta.get_field("code")
    limit = field.max_length or 20
    rows = model.objects.filter(**(scope or {}))

    if style == "number":
        while True:
            candidate = f"{secrets.randbelow(90_000_000) + 10_000_000}"[:limit]
            if not rows.filter(code=candidate).exists():
                return candidate

    words = re.findall(r"[A-Za-z0-9]+", slugify(name or "").replace("-", " "))
    if style == "slug":
        base, sep = "-".join(words).lower(), "-"
    elif style == "short":
        base, sep = "".join(word[0] for word in words).upper()[:4], ""
    else:
        base, sep = "-".join(words).upper(), "-"
    if not base:  # Arabic-only names: number them after the model, e.g. WAREHOUSE-3
        base = model._meta.model_name[:8]
        base = base.lower() if style == "slug" else base.upper()
    base = base[:limit].strip("-")

    taken = {
        code.lower() for code in rows.filter(code__istartswith=base).values_list("code", flat=True)
    }
    candidate, number = base, 2
    while candidate.lower() in taken:
        suffix = f"{sep}{number}"
        candidate = base[: limit - len(suffix)].rstrip("-") + suffix
        number += 1
    return candidate


class AutoCodeMixin:
    """For a ModelSerializer with a `code` field: the code is optional on create and made from
    the name when left empty. Set `code_style` and `code_scope` ("company" or None = global)."""

    code_style = "upper"
    code_scope: str | None = "company"

    def get_fields(self):
        fields = super().get_fields()
        code = fields.get("code")
        if code is not None and not code.read_only:
            code.required = False
            code.allow_blank = True
        return fields

    def to_internal_value(self, data):
        attrs = super().to_internal_value(data)
        if self.instance is None and not (attrs.get("code") or "").strip():
            scope = {}
            if self.code_scope:
                owner = attrs.get(self.code_scope)
                if owner is not None:
                    scope = {self.code_scope: owner}
            attrs["code"] = make_code(
                self.Meta.model, attrs.get("name", ""), style=self.code_style, scope=scope
            )
        elif self.instance is not None and "code" in attrs and not (attrs["code"] or "").strip():
            attrs["code"] = self.instance.code  # an emptied code keeps the old one
        return attrs
