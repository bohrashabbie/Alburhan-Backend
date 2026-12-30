"""Management dashboard, financial statements, ageing and country compliance outputs.
Everything is computed from posted documents and journal entries in the company currency."""

from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal
from xml.sax.saxutils import escape

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Max, Q, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from apps.accounting.models import (
    Account,
    AccountingSettings,
    AccountType,
    Journal,
    JournalEntry,
    JournalLine,
)
from apps.core.fields import round_money
from apps.inventory.models import ProductCost
from apps.organization.models import Branch, Company
from apps.organization.services import currency_decimals
from apps.purchasing.models import PurchaseOrder, SupplierInvoice
from apps.sales.models import CreditNote, Invoice, InvoiceLine

ZERO = Decimal("0")
AMOUNT = DecimalField(max_digits=24, decimal_places=6)
BASE = ExpressionWrapper(F("subtotal") * F("exchange_rate"), output_field=AMOUNT)
TAX_BASE = ExpressionWrapper(F("tax_total") * F("exchange_rate"), output_field=AMOUNT)
DUE_BASE = ExpressionWrapper(
    (F("total") - F("amount_paid") - F("amount_credited")) * F("exchange_rate"), output_field=AMOUNT
)
BILL_DUE = ExpressionWrapper(
    (F("total") - F("amount_paid")) * F("exchange_rate"), output_field=AMOUNT
)
OPEN_SALES = (Invoice.Status.POSTED, Invoice.Status.PARTIALLY_PAID)
BOOKED_SALES = (Invoice.Status.POSTED, Invoice.Status.PARTIALLY_PAID, Invoice.Status.PAID)
# The product the go-live import puts on what customers still owed in the previous system.
OPENING_SKU = "OPENING-BALANCE"
OPEN_BILLS = (SupplierInvoice.Status.POSTED, SupplierInvoice.Status.PARTIALLY_PAID)
BOOKED_BILLS = (*OPEN_BILLS, SupplierInvoice.Status.PAID)


def _money(company: Company):
    decimals = currency_decimals(company.currency_id)
    return lambda value: str(round_money(value or ZERO, decimals))


def _posted_lines(company: Company):
    return JournalLine.objects.filter(
        entry__company=company, entry__status=JournalEntry.Status.POSTED
    )


# --- Dashboard ------------------------------------------------------------------------------------


def _old_by_day(company: Company, since: date, until: date, branch_ids=None) -> dict:
    """What the previous system recorded from `since` to `until`, day by day:
    {"sale" | "sale_return" | "purchase" | "cost" | "invoices": {date: amount}}. The dashboard adds these to
    this system's own figures, so "this month" and "this year" cover the time before the move.
    `cost` is what the goods sold (less the goods returned) cost, at today's cost of each.
    The old records only change when an administrator corrects one, so this is kept an hour."""
    from django.core.cache import cache

    from apps.organization.models import Warehouse

    from .models import LegacyDocument

    key = f"old-by-day3:{company.pk}:{since}:{until}:{','.join(map(str, sorted(branch_ids or [])))}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    docs = LegacyDocument.objects.filter(
        company=company,
        kind__in=("sale", "sale_return", "purchase"),
        date__gte=since,
        date__lte=until,
    ).exclude(status__iexact="Sample invoice")
    if branch_ids:
        names = Warehouse.objects.filter(company=company, branch_id__in=branch_ids)
        match = Q(pk__in=[])
        for name in names.values_list("name", flat=True):
            match |= Q(warehouse__iexact=name)
        docs = docs.filter(match)
    # A product's average cost here, else its usual purchase cost from the product list (KWD).
    from apps.catalog.models import Product

    costs = {}
    if company.currency_id == "KWD":
        costs = {
            sku.upper(): cost
            for sku, cost in Product.objects.filter(standard_cost__gt=0)
            .values_list("sku", "standard_cost")
            .iterator()
        }
    costs.update(
        {
            sku.upper(): cost
            for sku, cost in ProductCost.objects.filter(company=company, average_cost__gt=0)
            .values_list("product__sku", "average_cost")
            .iterator()
        }
    )
    out: dict = {"sale": {}, "sale_return": {}, "purchase": {}, "cost": {}, "invoices": {}}
    for kind, day, total, details in docs.values_list(
        "kind", "date", "total", "details"
    ).iterator():
        out[kind][day] = out[kind].get(day, ZERO) + (total or ZERO)
        if kind == "purchase":
            continue
        if kind == "sale":
            out["invoices"][day] = out["invoices"].get(day, 0) + 1
        sign = 1 if kind == "sale" else -1
        for line in (details or {}).get("lines") or []:
            try:
                code = str(line[0]).split(" · ")[0].strip().upper()
                quantity = Decimal(str(line[1] or 0))
            except (ArithmeticError, IndexError, TypeError, ValueError):
                continue
            cost = costs.get(code)
            if cost:
                out["cost"][day] = out["cost"].get(day, ZERO) + sign * quantity * cost
    cache.set(key, out, 3600)
    return out


def _old_sum(days: dict, start: date, end: date) -> Decimal:
    return sum((amount for day, amount in days.items() if start <= day <= end), ZERO)


def _sales(company: Company):
    """Booked invoices that are real sales. The unpaid invoices carried over from the previous
    system are what customers owe, not something sold now, so sales figures leave them out."""
    return Invoice.objects.filter(company=company, status__in=BOOKED_SALES).exclude(
        lines__product__sku=OPENING_SKU
    )


def dashboard(
    company: Company, today: date | None = None, branch_ids=None, show_profit=True
) -> dict:
    """The home page. `sales.month` is what was sold this month less what customers returned in
    it, the figure a shop's target is measured by; `month_gross` and `month_returned` are its
    two parts."""
    today = today or timezone.localdate()
    money = _money(company)
    month_start = today.replace(day=1)
    prev_month_end = month_start - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)
    invoices = _sales(company)
    returns = CreditNote.objects.filter(company=company, status=CreditNote.Status.POSTED)
    if branch_ids:
        invoices = invoices.filter(branch_id__in=branch_ids)
        returns = returns.filter(branch_id__in=branch_ids)

    def booked(start, end):
        window = invoices.filter(date__gte=start, date__lte=end)
        return window.aggregate(amount=Sum(BASE, default=ZERO))["amount"] or ZERO, window.count()

    def given_back(start, end):
        window = returns.filter(date__gte=start, date__lte=end)
        return window.aggregate(amount=Sum(BASE, default=ZERO))["amount"] + _old_sum(
            old["sale_return"], start, end
        )

    today_amount, today_count = booked(today, today)
    month_gross, month_count = booked(month_start, today)
    prev_amount, _ = booked(prev_month_start, prev_month_end)
    # The month the move happened in, and the one before, are partly in the previous system.
    old = _old_by_day(company, prev_month_start, today, branch_ids)
    old_sales = old["sale"]
    today_amount += _old_sum(old_sales, today, today)
    month_gross += _old_sum(old_sales, month_start, today)
    month_count += int(_old_sum(old["invoices"], month_start, today))
    month_returned = given_back(month_start, today)
    month_amount = month_gross - month_returned
    prev_amount += _old_sum(old_sales, prev_month_start, prev_month_end)
    prev_amount -= given_back(prev_month_start, prev_month_end)
    series_start = today - timedelta(days=29)
    daily = {
        row["date"].isoformat(): row["amount"]
        for row in invoices.filter(date__gte=series_start, date__lte=today)
        .values("date")
        .annotate(amount=Sum(BASE, default=ZERO))
    }
    sales_series = []
    for i in range(30):
        day = (series_start + timedelta(days=i)).isoformat()
        sales_series.append({"date": day, "amount": money(daily.get(day, ZERO))})
    by_branch = [
        {"branch": row["branch_id"], "name": row["branch__name"], "amount": money(row["amount"])}
        for row in invoices.filter(date__gte=month_start, date__lte=today)
        .values("branch_id", "branch__name")
        .annotate(amount=Sum(BASE, default=ZERO))
        .order_by("-amount")
    ]
    line_base = ExpressionWrapper(
        F("net_amount") * F("invoice__exchange_rate"), output_field=AMOUNT
    )
    top_products = [
        {
            "product": row["product_id"],
            "sku": row["product__sku"],
            "name": row["product__name"],
            "quantity": f"{row['quantity'].normalize():f}",
            "amount": money(row["amount"]),
        }
        for row in InvoiceLine.objects.filter(
            invoice__in=invoices.filter(date__gte=month_start, date__lte=today)
        )
        .values("product_id", "product__sku", "product__name")
        .annotate(quantity=Sum("quantity", default=ZERO), amount=Sum(line_base, default=ZERO))
        .order_by("-amount")[:6]
    ]

    open_invoices = Invoice.objects.filter(company=company, status__in=OPEN_SALES)
    receivable = open_invoices.aggregate(due=Sum(DUE_BASE, default=ZERO))["due"]
    overdue_qs = open_invoices.filter(due_date__lt=today)
    overdue = overdue_qs.aggregate(due=Sum(DUE_BASE, default=ZERO))["due"]
    open_bills = SupplierInvoice.objects.filter(company=company, status__in=OPEN_BILLS)
    payable = open_bills.aggregate(due=Sum(BILL_DUE, default=ZERO))["due"]
    bills_overdue = open_bills.filter(due_date__lt=today).aggregate(
        due=Sum(BILL_DUE, default=ZERO)
    )["due"]

    cash_accounts = list(
        Journal.objects.filter(
            company=company, journal_type__in=("cash", "bank"), default_account__isnull=False
        )
        .exclude(code="GC")
        .values_list("default_account_id", flat=True)
    )
    cash_rows = list(
        _posted_lines(company)
        .filter(account_id__in=cash_accounts, entry__date__lte=today)
        .values("account_id", "account__code", "account__name")
        .annotate(balance=Sum(F("debit_base") - F("credit_base"), default=ZERO))
        .order_by("account__code")
    )
    cash_total = sum((r["balance"] for r in cash_rows), ZERO)
    stock_value = ProductCost.objects.filter(company=company).aggregate(
        v=Sum("value", default=ZERO)
    )["v"]

    from apps.installation.models import WorkOrder
    from apps.pos.models import Shift
    from apps.projects.models import Project

    projects = Project.objects.filter(company=company, status__in=("won", "in_progress"))
    open_orders = PurchaseOrder.objects.filter(company=company, status__in=("sent", "partial"))
    po_value = ExpressionWrapper(F("total") * F("exchange_rate"), output_field=AMOUNT)
    change = (
        str(round((month_amount - prev_amount) / prev_amount * 100, 1)) if prev_amount > 0 else None
    )
    return {
        "currency": company.currency_id,
        "today": today.isoformat(),
        "sales": {
            "today": money(today_amount),
            "today_count": today_count,
            "month": money(month_amount),
            "month_gross": money(month_gross),
            "month_returned": money(month_returned),
            "month_count": month_count,
            "previous_month": money(prev_amount),
            "change_percent": change,
            "series": sales_series,
            "by_branch": by_branch,
            "top_products": top_products,
            "targets": shop_targets(company, today.year, today.month, branch_ids or None),
        },
        "receivables": {
            "total": money(receivable),
            "count": open_invoices.count(),
            "overdue": money(overdue),
            "overdue_count": overdue_qs.count(),
        },
        "payables": {
            "total": money(payable),
            "count": open_bills.count(),
            "overdue": money(bills_overdue),
        },
        "cash": {
            "total": money(cash_total),
            "accounts": [
                {
                    "account": r["account_id"],
                    "code": r["account__code"],
                    "name": r["account__name"],
                    "balance": money(r["balance"]),
                }
                for r in cash_rows
            ],
        },
        "stock_value": money(stock_value),
        "projects": {
            "active": projects.count(),
            "contract_value": money(projects.aggregate(v=Sum("contract_value", default=ZERO))["v"]),
        },
        "jobs_today": WorkOrder.objects.filter(company=company, scheduled_date=today)
        .exclude(status="cancelled")
        .count(),
        "open_shifts": Shift.objects.filter(company=company, status="open").count(),
        "purchase_orders": {
            "open": open_orders.count(),
            "value": money(open_orders.aggregate(v=Sum(po_value, default=ZERO))["v"]),
        },
        **business_overview(company, today, branch_ids, show_profit),
    }


def _month_starts(today: date, count: int) -> list[date]:
    """The first day of the last `count` months, oldest first."""
    months, year, month = [], today.year, today.month
    for _ in range(count):
        months.append(date(year, month, 1))
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return months[::-1]


def business_overview(company: Company, today: date, branch_ids=None, show_profit=True) -> dict:
    """The figures staff know from their previous system's home page: totals for today, the
    last 7 days, the month and the year; money in and out by month; bought against sold through
    the year; the latest documents; and the best sellers. Profit and expense are for those who
    may see the accounts (`show_profit`); others get zeros, and the page hides the boxes."""
    from apps.sales.models import Quotation, Receipt

    money = _money(company)
    year_start = today.replace(month=1, day=1)
    month_start = today.replace(day=1)
    starts = {
        "today": today,
        "week": today - timedelta(days=6),
        "month": month_start,
        "year": year_start,
    }
    earliest = min(starts.values())

    def by_period(queryset, expression, date_field="date"):
        row = queryset.filter(**{f"{date_field}__gte": earliest, f"{date_field}__lte": today})
        return row.aggregate(
            **{
                key: Sum(expression, filter=Q(**{f"{date_field}__gte": start}), default=ZERO)
                for key, start in starts.items()
            }
        )

    invoices = _sales(company)
    returns = CreditNote.objects.filter(company=company, status=CreditNote.Status.POSTED)
    bills = SupplierInvoice.objects.filter(company=company, status__in=BOOKED_BILLS)
    if branch_ids:
        invoices = invoices.filter(branch_id__in=branch_ids)
        returns = returns.filter(branch_id__in=branch_ids)
    sold = by_period(invoices, BASE)
    returned = by_period(returns, BASE)
    bought = by_period(bills, BASE)
    lines = _posted_lines(company)
    # Correcting a stock quantity is not money spent or earned, so profit leaves it out. The
    # accounts themselves keep it.
    trading = lines.exclude(
        account__in=AccountingSettings.objects.filter(
            company=company, inventory_adjustment__isnull=False
        ).values("inventory_adjustment"),
        entry__source_type__startswith="inventory.",
    )
    if branch_ids:
        trading = trading.filter(branch_id__in=branch_ids)
    income = by_period(
        trading.filter(account__account_type=AccountType.INCOME),
        F("credit_base") - F("debit_base"),
        "entry__date",
    )
    expense = by_period(
        trading.filter(account__account_type=AccountType.EXPENSE),
        F("debit_base") - F("credit_base"),
        "entry__date",
    )
    # The previous system's sales, returns and purchases of the same days are added in, so the
    # periods differ as they should: its profit is its sales less returns less the goods' cost.
    old = _old_by_day(company, earliest, today, branch_ids)

    def old_in(kind, key):
        return _old_sum(old[kind], starts[key], today)

    periods = {
        key: {
            "sale": money(sold[key] + old_in("sale", key)),
            "sale_return": money(returned[key] + old_in("sale_return", key)),
            "purchase": money(bought[key] + old_in("purchase", key)),
            "profit": money(
                income[key]
                - expense[key]
                + old_in("sale", key)
                - old_in("sale_return", key)
                - old_in("cost", key)
                if show_profit
                else ZERO
            ),
        }
        for key in starts
    }

    def monthly(queryset, expression, since, date_field="date"):
        rows = (
            queryset.filter(**{f"{date_field}__gte": since, f"{date_field}__lte": today})
            .annotate(month=TruncMonth(date_field))
            .values("month")
            .annotate(amount=Sum(expression, default=ZERO))
        )
        return {row["month"].strftime("%Y-%m"): row["amount"] for row in rows}

    # Money in and out of the cash and bank accounts, last 7 months.
    flow_months = _month_starts(today, 7)
    cash_accounts = (
        Journal.objects.filter(
            company=company, journal_type__in=("cash", "bank"), default_account__isnull=False
        )
        .exclude(code="GC")
        .values_list("default_account_id", flat=True)
    )
    cash_lines = lines.filter(account_id__in=list(cash_accounts))
    received = monthly(cash_lines, F("debit_base"), flow_months[0], "entry__date")
    sent = monthly(cash_lines, F("credit_base"), flow_months[0], "entry__date")
    cash_flow = [
        {
            "month": f"{m:%Y-%m}",
            "received": money(received.get(f"{m:%Y-%m}", ZERO)),
            "sent": money(sent.get(f"{m:%Y-%m}", ZERO)),
        }
        for m in flow_months
    ]

    sold_by_month = monthly(invoices, BASE, year_start)
    bought_by_month = monthly(bills, BASE, year_start)
    for kind, target in (("sale", sold_by_month), ("purchase", bought_by_month)):
        for day, amount in old[kind].items():
            if day >= year_start:
                target[f"{day:%Y-%m}"] = target.get(f"{day:%Y-%m}", ZERO) + amount
    yearly = [
        {
            "month": f"{today.year}-{m:02d}",
            "purchased": money(bought_by_month.get(f"{today.year}-{m:02d}", ZERO)),
            "sold": money(sold_by_month.get(f"{today.year}-{m:02d}", ZERO)),
        }
        for m in range(1, 13)
    ]

    def latest(queryset, party, amount="total"):
        rows = queryset.select_related(party).order_by("-date", "-id")[:5]
        return [
            {
                "id": row.id,
                "date": row.date.isoformat(),
                "number": row.number,
                "party": getattr(row, party).name,
                "status": row.status,
                "status_label": row.get_status_display(),
                "amount": str(getattr(row, amount)),
                "currency": getattr(row, "currency_id", company.currency_id),
            }
            for row in rows
        ]

    scoped = {"branch_id__in": branch_ids} if branch_ids else {}
    recent = {
        "sales": latest(
            Invoice.objects.filter(company=company, **scoped)
            .exclude(status="draft")
            .exclude(lines__product__sku=OPENING_SKU),
            "customer",
        ),
        "purchases": latest(
            PurchaseOrder.objects.filter(company=company).exclude(status="draft"), "supplier"
        ),
        "quotations": latest(Quotation.objects.filter(company=company, **scoped), "customer"),
        "payments": latest(
            Receipt.objects.filter(company=company, status="posted", **scoped),
            "customer",
            "amount",
        ),
    }

    line_base = ExpressionWrapper(
        F("net_amount") * F("invoice__exchange_rate"), output_field=AMOUNT
    )

    def best(since, order):
        rows = (
            InvoiceLine.objects.filter(
                invoice__in=invoices.filter(date__gte=since, date__lte=today),
                product__product_type="stock",
            )
            .values("product_id", "product__sku", "product__name")
            .annotate(quantity=Sum("quantity", default=ZERO), amount=Sum(line_base, default=ZERO))
            .order_by(f"-{order}")[:5]
        )
        return [
            {
                "product": row["product_id"],
                "sku": row["product__sku"],
                "name": row["product__name"],
                "quantity": f"{row['quantity'].normalize():f}",
                "amount": money(row["amount"]),
            }
            for row in rows
        ]

    return {
        "show_profit": show_profit,
        "periods": periods,
        "cash_flow": cash_flow,
        "month_mix": {
            "purchase": periods["month"]["purchase"],
            "revenue": periods["month"]["sale"],
            "expense": money(expense["month"] if show_profit else ZERO),
        },
        "yearly": yearly,
        "recent": recent,
        "best_sellers": {
            "month_quantity": best(month_start, "quantity"),
            "year_quantity": best(year_start, "quantity"),
            "year_amount": best(year_start, "amount"),
        },
    }


# --- Financial statements -------------------------------------------------------------------------


def _top_group(account: Account, by_id: dict) -> Account:
    node = account
    while node.parent_id and node.parent_id in by_id:
        node = by_id[node.parent_id]
    return node


def _balances(company: Company, date_from: date | None, date_to: date) -> dict[int, Decimal]:
    """Debit-positive balance per account over the window (all history when date_from is None)."""
    lines = _posted_lines(company).filter(entry__date__lte=date_to)
    if date_from:
        lines = lines.filter(entry__date__gte=date_from)
    return {
        row["account_id"]: row["dr"] - row["cr"]
        for row in lines.values("account_id").annotate(
            dr=Sum("debit_base", default=ZERO), cr=Sum("credit_base", default=ZERO)
        )
    }


def _grouped(accounts: dict, balances: dict[int, Decimal], types: tuple, sign: int) -> list[dict]:
    """Rows per account under their top-level group, as positive 'natural' amounts."""
    groups: dict[int, dict] = {}
    for account_id, balance in balances.items():
        account = accounts.get(account_id)
        if account is None or account.account_type not in types:
            continue
        amount = balance * sign
        if amount == 0:
            continue
        top = _top_group(account, accounts)
        group = groups.setdefault(
            top.pk,
            {"code": top.code, "name": top.name, "name_ar": top.name_ar, "rows": [], "total": ZERO},
        )
        group["rows"].append(
            {
                "account": account.pk,
                "code": account.code,
                "name": account.name,
                "name_ar": account.name_ar,
                "amount": amount,
            }
        )
        group["total"] += amount
    result = sorted(groups.values(), key=lambda g: g["code"])
    for group in result:
        group["rows"].sort(key=lambda r: r["code"])
    return result


def _stringify(groups: list[dict], money) -> list[dict]:
    for group in groups:
        group["total"] = money(group["total"])
        for row in group["rows"]:
            row["amount"] = money(row["amount"])
    return groups


def profit_and_loss(company: Company, date_from: date, date_to: date) -> dict:
    money = _money(company)
    accounts = {a.pk: a for a in Account.objects.filter(company=company)}
    balances = _balances(company, date_from, date_to)
    income = _grouped(accounts, balances, (AccountType.INCOME,), -1)
    expenses = _grouped(accounts, balances, (AccountType.EXPENSE,), 1)
    cost_groups = [g for g in expenses if g["code"].startswith("5")]
    operating_groups = [g for g in expenses if not g["code"].startswith("5")]
    total_income = sum((g["total"] for g in income), ZERO)
    cost_of_sales = sum((g["total"] for g in cost_groups), ZERO)
    operating = sum((g["total"] for g in operating_groups), ZERO)
    gross = total_income - cost_of_sales
    net = gross - operating
    return {
        "currency": company.currency_id,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "income": _stringify(income, money),
        "cost_of_sales": _stringify(cost_groups, money),
        "expenses": _stringify(operating_groups, money),
        "totals": {
            "income": money(total_income),
            "cost_of_sales": money(cost_of_sales),
            "gross_profit": money(gross),
            "expenses": money(operating),
            "net_profit": money(net),
            "gross_margin_percent": str(round(gross / total_income * 100, 1))
            if total_income
            else None,
        },
    }


def balance_sheet(company: Company, as_of: date) -> dict:
    money = _money(company)
    accounts = {a.pk: a for a in Account.objects.filter(company=company)}
    balances = _balances(company, None, as_of)
    assets = _grouped(accounts, balances, (AccountType.ASSET,), 1)
    liabilities = _grouped(accounts, balances, (AccountType.LIABILITY,), -1)
    equity = _grouped(accounts, balances, (AccountType.EQUITY,), -1)
    # Income and expense balances not yet closed to retained earnings: credit-positive.
    earnings = ZERO
    for account_id, balance in balances.items():
        account = accounts.get(account_id)
        if account and account.account_type in (AccountType.INCOME, AccountType.EXPENSE):
            earnings -= balance
    total_assets = sum((g["total"] for g in assets), ZERO)
    total_liabilities = sum((g["total"] for g in liabilities), ZERO)
    total_equity = sum((g["total"] for g in equity), ZERO) + earnings
    decimals = currency_decimals(company.currency_id)
    return {
        "currency": company.currency_id,
        "as_of": as_of.isoformat(),
        "assets": _stringify(assets, money),
        "liabilities": _stringify(liabilities, money),
        "equity": _stringify(equity, money),
        "current_earnings": money(earnings),
        "totals": {
            "assets": money(total_assets),
            "liabilities": money(total_liabilities),
            "equity": money(total_equity),
            "liabilities_and_equity": money(total_liabilities + total_equity),
            "balanced": round_money(total_assets, decimals)
            == round_money(total_liabilities + total_equity, decimals),
        },
    }


# --- Ageing -----------------------------------------------------------------------------------------

BUCKETS = ["current", "1_30", "31_60", "61_90", "over_90"]


def _bucket(days: int) -> str:
    if days <= 0:
        return "current"
    if days <= 30:
        return "1_30"
    if days <= 60:
        return "31_60"
    if days <= 90:
        return "61_90"
    return "over_90"


def ageing(company: Company, kind: str, as_of: date) -> dict:
    money = _money(company)
    if kind == "receivable":
        docs = Invoice.objects.filter(
            company=company, status__in=OPEN_SALES, date__lte=as_of
        ).select_related("customer")
        partners = [(doc, doc.customer) for doc in docs]
    else:
        docs = SupplierInvoice.objects.filter(
            company=company, status__in=OPEN_BILLS, date__lte=as_of
        ).select_related("supplier")
        partners = [(doc, doc.supplier) for doc in docs]
    rows: dict[int, dict] = {}
    totals = dict.fromkeys(BUCKETS, ZERO)
    for doc, partner in partners:
        bucket = _bucket((as_of - (doc.due_date or doc.date)).days)
        amount = doc.amount_due * doc.exchange_rate
        row = rows.setdefault(
            partner.pk,
            {
                "partner": partner.pk,
                "code": partner.code,
                "name": partner.name,
                "count": 0,
                "total": ZERO,
                **dict.fromkeys(BUCKETS, ZERO),
            },
        )
        row[bucket] += amount
        row["total"] += amount
        row["count"] += 1
        totals[bucket] += amount
    result = sorted(rows.values(), key=lambda r: -r["total"])
    for row in result:
        for key in [*BUCKETS, "total"]:
            row[key] = money(row[key])
    grand = sum(totals.values(), ZERO)
    return {
        "currency": company.currency_id,
        "kind": kind,
        "as_of": as_of.isoformat(),
        "rows": result,
        "totals": {**{k: money(v) for k, v in totals.items()}, "total": money(grand)},
    }


# --- Compliance ------------------------------------------------------------------------------------


def vat_return(company: Company, date_from: date, date_to: date) -> dict:
    """VAT summary for a period (UAE VAT 201 boxes / Egypt return): outputs from sales and credit
    notes, inputs from supplier bills, all in the company currency."""
    money = _money(company)
    sales = Invoice.objects.filter(
        company=company, status__in=BOOKED_SALES, date__gte=date_from, date__lte=date_to
    )
    standard = sales.filter(tax_total__gt=0).aggregate(
        net=Sum(BASE, default=ZERO), tax=Sum(TAX_BASE, default=ZERO)
    )
    zero_rated = sales.filter(tax_total=0).aggregate(net=Sum(BASE, default=ZERO))["net"]
    credits = CreditNote.objects.filter(
        company=company, status="posted", date__gte=date_from, date__lte=date_to
    ).aggregate(net=Sum(BASE, default=ZERO), tax=Sum(TAX_BASE, default=ZERO))
    bills = SupplierInvoice.objects.filter(
        company=company, status__in=BOOKED_BILLS, date__gte=date_from, date__lte=date_to
    )
    purchases = bills.filter(tax_total__gt=0).aggregate(
        net=Sum(BASE, default=ZERO), tax=Sum(TAX_BASE, default=ZERO)
    )
    untaxed = bills.filter(tax_total=0).aggregate(net=Sum(BASE, default=ZERO))["net"]
    output_tax = standard["tax"] - credits["tax"]
    input_tax = purchases["tax"]
    by_branch = [
        {
            "branch": r["branch_id"],
            "name": r["branch__name"],
            "net": money(r["net"]),
            "tax": money(r["tax"]),
        }
        for r in sales.values("branch_id", "branch__name")
        .annotate(net=Sum(BASE, default=ZERO), tax=Sum(TAX_BASE, default=ZERO))
        .order_by("branch__name")
    ]
    return {
        "currency": company.currency_id,
        "country": company.country_id,
        "tax_registration_number": company.tax_registration_number,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "sales": {
            "standard_rated_net": money(standard["net"] - credits["net"]),
            "standard_rated_tax": money(output_tax),
            "zero_rated_net": money(zero_rated),
            "credit_notes_net": money(credits["net"]),
            "credit_notes_tax": money(credits["tax"]),
            "by_branch": by_branch,
        },
        "purchases": {
            "taxable_net": money(purchases["net"]),
            "input_tax": money(input_tax),
            "untaxed_net": money(untaxed),
        },
        "totals": {
            "output_tax": money(output_tax),
            "input_tax": money(input_tax),
            "net_payable": money(output_tax - input_tax),
        },
    }


def xbrl_instance(company: Company, date_from: date, date_to: date) -> str:
    """A minimal IFRS-taxonomy XBRL instance with the headline figures (Kuwait MOCI/CMA filing)."""
    pnl = profit_and_loss(company, date_from, date_to)
    bs = balance_sheet(company, date_to)
    entity = escape(company.commercial_registration_number or company.code)
    scheme = "http://www.moci.gov.kw"
    duration = (
        f'<xbrli:context id="D"><xbrli:entity><xbrli:identifier scheme="{scheme}">{entity}</xbrli:identifier>'
        f"</xbrli:entity><xbrli:period><xbrli:startDate>{date_from.isoformat()}</xbrli:startDate>"
        f"<xbrli:endDate>{date_to.isoformat()}</xbrli:endDate></xbrli:period></xbrli:context>"
    )
    instant = (
        f'<xbrli:context id="I"><xbrli:entity><xbrli:identifier scheme="{scheme}">{entity}</xbrli:identifier>'
        f"</xbrli:entity><xbrli:period><xbrli:instant>{date_to.isoformat()}</xbrli:instant></xbrli:period></xbrli:context>"
    )
    currency = company.currency_id
    unit = f'<xbrli:unit id="{currency}"><xbrli:measure>iso4217:{currency}</xbrli:measure></xbrli:unit>'
    decimals = currency_decimals(currency)

    def fact(name, context, value):
        return f'<ifrs-full:{name} contextRef="{context}" unitRef="{currency}" decimals="{decimals}">{value}</ifrs-full:{name}>'

    facts = [
        fact("Revenue", "D", pnl["totals"]["income"]),
        fact("CostOfSales", "D", pnl["totals"]["cost_of_sales"]),
        fact("GrossProfit", "D", pnl["totals"]["gross_profit"]),
        fact("OperatingExpense", "D", pnl["totals"]["expenses"]),
        fact("ProfitLoss", "D", pnl["totals"]["net_profit"]),
        fact("Assets", "I", bs["totals"]["assets"]),
        fact("Liabilities", "I", bs["totals"]["liabilities"]),
        fact("Equity", "I", bs["totals"]["equity"]),
        fact("EquityAndLiabilities", "I", bs["totals"]["liabilities_and_equity"]),
    ]
    for group in bs["assets"]:
        if group["code"].startswith("11"):
            facts.append(fact("CurrentAssets", "I", group["total"]))
        elif group["code"].startswith("12"):
            facts.append(fact("NoncurrentAssets", "I", group["total"]))
    for group in bs["liabilities"]:
        if group["code"].startswith("21"):
            facts.append(fact("CurrentLiabilities", "I", group["total"]))
        elif group["code"].startswith("22"):
            facts.append(fact("NoncurrentLiabilities", "I", group["total"]))
    body = "\n  ".join([duration, instant, unit, *facts])
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:link="http://www.xbrl.org/2003/linkbase" '
        'xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
        'xmlns:ifrs-full="https://xbrl.ifrs.org/taxonomy/2024-03-27/ifrs-full">\n'
        '  <link:schemaRef xlink:type="simple" '
        'xlink:href="https://xbrl.ifrs.org/taxonomy/2024-03-27/full_ifrs_entry_point_2024-03-27.xsd"/>\n'
        f"  {body}\n</xbrli:xbrl>\n"
    )


def egypt_einvoice(invoice: Invoice) -> dict:
    """An unsigned ETA (Egyptian Tax Authority) e-invoice document, version 1.0, ready for signing
    and submission with the company's ETA certificate."""
    company = invoice.company
    customer = invoice.customer

    def amount(value) -> float:
        return float(round_money(value, 5))

    lines = []
    gross_total = ZERO
    for line in invoice.lines.select_related("product"):
        gross = line.quantity * line.unit_price
        gross_total += gross
        rate = float(line.tax_rate)
        lines.append(
            {
                "description": line.description or line.product.name,
                "itemType": "EGS",
                "itemCode": f"EG-{company.tax_registration_number or company.code}-{line.product.sku}",
                "unitType": "EA",
                "quantity": float(line.quantity),
                "internalCode": line.product.sku,
                "unitValue": {
                    "currencySold": invoice.currency_id,
                    "amountEGP": amount(line.unit_price * invoice.exchange_rate),
                    "amountSold": amount(line.unit_price),
                    "currencyExchangeRate": float(invoice.exchange_rate),
                },
                "salesTotal": amount(gross),
                "total": amount(line.total_amount),
                "valueDifference": 0,
                "totalTaxableFees": 0,
                "netTotal": amount(line.net_amount),
                "itemsDiscount": 0,
                "discount": {
                    "rate": float(line.discount_percent),
                    "amount": amount(gross - line.net_amount),
                },
                "taxableItems": [
                    {
                        "taxType": "T1",
                        "amount": amount(line.tax_amount),
                        "subType": "V009" if rate > 0 else "V003",
                        "rate": rate,
                    }
                ],
            }
        )
    issued = (
        (invoice.posted_at or timezone.now())
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    return {
        "issuer": {
            "type": "B",
            "id": company.tax_registration_number,
            "name": company.legal_name or company.name,
            "address": {
                "branchID": "0",
                "country": "EG",
                "governate": "",
                "regionCity": "",
                "street": company.address,
                "buildingNumber": "",
            },
        },
        "receiver": {
            "type": "P" if customer.customer_type == "individual" else "B",
            "id": customer.tax_number or customer.civil_id,
            "name": customer.name,
            "address": {
                "country": "EG",
                "governate": "",
                "regionCity": customer.area,
                "street": customer.address,
                "buildingNumber": "",
            },
        },
        "documentType": "I",
        "documentTypeVersion": "1.0",
        "dateTimeIssued": issued,
        "taxpayerActivityCode": "4759",
        "internalID": invoice.number,
        "purchaseOrderReference": invoice.reference,
        "invoiceLines": lines,
        "totalDiscountAmount": amount(gross_total - invoice.subtotal),
        "totalSalesAmount": amount(gross_total),
        "netAmount": amount(invoice.subtotal),
        "taxTotals": [{"taxType": "T1", "amount": amount(invoice.tax_total)}],
        "totalAmount": amount(invoice.total),
        "extraDiscountAmount": 0,
        "totalItemsDiscountAmount": 0,
        "signatures": [],
        "note": "Unsigned. Sign with the company's ETA certificate and submit through the ETA API.",
    }


def check_xbrl(xml: str, company: Company, date_from: date, date_to: date) -> dict:
    """Read a generated XBRL instance back and check what can be checked here: XBRL 2.1
    structure (contexts, units, decimals, taxonomy reference), the entity identifier, duplicate
    facts, and that the statements add up. Full taxonomy validation (every concept's data type
    and the filing rules) is done by the MOCI/CMA portal on upload, or beforehand with an XBRL
    validator such as Arelle."""
    import xml.etree.ElementTree as ET  # noqa: N817 - our own generated file, not user input

    ns = {
        "xbrli": "http://www.xbrl.org/2003/instance",
        "link": "http://www.xbrl.org/2003/linkbase",
        "xlink": "http://www.w3.org/1999/xlink",
        "ifrs": "https://xbrl.ifrs.org/taxonomy/2024-03-27/ifrs-full",
    }
    checks = []

    def check(name, ok, detail, level="error"):
        checks.append(
            {"name": name, "ok": bool(ok), "level": "ok" if ok else level, "detail": detail}
        )

    try:
        root = ET.fromstring(xml.encode("utf-8"))
    except ET.ParseError as exc:
        check("Well-formed XML", False, f"The file can't be read: {exc}")
        return {"checks": checks, "facts": []}
    check("Well-formed XML", True, "The file is valid XML with the XBRL 2.1 instance root.")

    ref = root.find("link:schemaRef", ns)
    href = ref.get(f"{{{ns['xlink']}}}href", "") if ref is not None else ""
    check(
        "Taxonomy reference",
        href.startswith("https://xbrl.ifrs.org/taxonomy/") and href.endswith(".xsd"),
        f"Points to the IFRS taxonomy entry point: {href}" if href else "No schemaRef found.",
    )

    contexts = {c.get("id"): c for c in root.findall("xbrli:context", ns)}
    units = {u.get("id"): u for u in root.findall("xbrli:unit", ns)}
    identifier = root.find("xbrli:context/xbrli:entity/xbrli:identifier", ns)
    has_cr = bool(company.commercial_registration_number)
    check(
        "Entity identifier",
        has_cr,
        f"Identified by commercial registration {identifier.text}."
        if has_cr
        else f"Uses the company code '{company.code}'. Enter the commercial registration number "
        "under Settings > Companies before filing.",
        level="warning",
    )

    period_ok = True
    for ctx in contexts.values():
        start = ctx.find("xbrli:period/xbrli:startDate", ns)
        end = ctx.find("xbrli:period/xbrli:endDate", ns)
        instant = ctx.find("xbrli:period/xbrli:instant", ns)
        if start is not None and end is not None:
            period_ok &= start.text == date_from.isoformat() and end.text == date_to.isoformat()
        elif instant is not None:
            period_ok &= instant.text == date_to.isoformat()
        else:
            period_ok = False
    check(
        "Periods",
        period_ok and contexts,
        f"{len(contexts)} contexts: the period {date_from} to {date_to} and the balance date {date_to}.",
    )

    facts, problems, seen = [], [], {}
    for element in root:
        if not element.tag.startswith(f"{{{ns['ifrs']}}}"):
            continue
        concept = element.tag.split("}")[1]
        ctx, unit, dec = element.get("contextRef"), element.get("unitRef"), element.get("decimals")
        if ctx not in contexts:
            problems.append(f"{concept}: unknown context '{ctx}'")
        if unit not in units:
            problems.append(f"{concept}: unknown unit '{unit}'")
        if dec is None:
            problems.append(f"{concept}: missing decimals")
        try:
            value = Decimal(element.text or "")
        except Exception:  # noqa: BLE001
            problems.append(f"{concept}: '{element.text}' is not a number")
            continue
        key = (concept, ctx)
        if key in seen and seen[key] != value:
            problems.append(f"{concept}: reported twice with different values")
        seen[key] = value
        facts.append(
            {
                "concept": concept,
                "context": "period" if ctx == "D" else "balance date",
                "value": str(value),
            }
        )
    measure = next(iter(units.values())).find("xbrli:measure", ns).text if units else ""
    check(
        "Facts, units and decimals",
        not problems,
        "; ".join(problems)
        if problems
        else f"{len(facts)} figures, each with a valid context, unit {measure} and decimals.",
    )

    v = {concept: value for (concept, _ctx), value in seen.items()}
    required = ["Revenue", "ProfitLoss", "Assets", "Liabilities", "Equity"]
    missing = [c for c in required if c not in v]
    check(
        "Required figures",
        not missing,
        "Revenue, profit, assets, liabilities and equity are all present."
        if not missing
        else f"Missing: {', '.join(missing)}",
    )
    if not missing:
        tolerance = Decimal("0.01")
        balance = v["Assets"] - (v["Liabilities"] + v["Equity"])
        check(
            "Balance sheet balances",
            abs(balance) <= tolerance,
            f"Assets {v['Assets']} = liabilities {v['Liabilities']} + equity {v['Equity']}."
            if abs(balance) <= tolerance
            else f"Off by {balance}: assets {v['Assets']}, liabilities + equity {v['Liabilities'] + v['Equity']}.",
        )
        gross = v.get("Revenue", 0) - v.get("CostOfSales", 0) - v.get("GrossProfit", 0)
        net = v.get("GrossProfit", 0) - v.get("OperatingExpense", 0) - v["ProfitLoss"]
        check(
            "Profit adds up",
            abs(gross) <= tolerance and abs(net) <= tolerance,
            f"Revenue {v['Revenue']} - cost of sales {v.get('CostOfSales', 0)} = gross profit {v.get('GrossProfit', 0)}; "
            f"minus expenses {v.get('OperatingExpense', 0)} = profit {v['ProfitLoss']}.",
        )
    return {"checks": checks, "facts": facts}


# --- Customer statement and balances ------------------------------------------------------------


def _customer_movements(company: Company, customer_id=None):
    """Every posted document that changes what a customer owes, in the company currency:
    (date, customer id, kind, number, id, debit, credit)."""
    from apps.sales.models import Receipt

    total_base = ExpressionWrapper(F("total") * F("exchange_rate"), output_field=AMOUNT)
    amount_base = ExpressionWrapper(F("amount") * F("exchange_rate"), output_field=AMOUNT)
    scope = {"company": company, **({"customer_id": customer_id} if customer_id else {})}
    rows = []
    for row in Invoice.objects.filter(status__in=BOOKED_SALES, **scope).values(
        "id", "date", "number", "customer_id", base=total_base
    ):
        rows.append(
            (
                row["date"],
                row["customer_id"],
                "invoice",
                row["number"],
                row["id"],
                row["base"],
                ZERO,
            )
        )
    for row in Receipt.objects.filter(status="posted", **scope).values(
        "id", "date", "number", "customer_id", base=amount_base
    ):
        rows.append(
            (
                row["date"],
                row["customer_id"],
                "receipt",
                row["number"],
                row["id"],
                ZERO,
                row["base"],
            )
        )
    for row in CreditNote.objects.filter(status="posted", **scope).values(
        "id", "date", "number", "customer_id", base=total_base
    ):
        rows.append(
            (row["date"], row["customer_id"], "return", row["number"], row["id"], ZERO, row["base"])
        )
    return rows


def customer_statement(company: Company, customer, date_from: date, date_to: date) -> dict:
    """What the customer was charged and what they paid, in date order, with a running balance."""
    money = _money(company)
    order = {"invoice": 0, "return": 1, "receipt": 2}
    movements = sorted(
        _customer_movements(company, customer.pk), key=lambda r: (r[0], order[r[2]], r[4])
    )
    opening = sum((r[5] - r[6] for r in movements if r[0] < date_from), ZERO)
    balance = opening
    rows, debit_total, credit_total = [], ZERO, ZERO
    for day, _customer, kind, number, pk, debit, credit in movements:
        if day < date_from or day > date_to:
            continue
        balance += debit - credit
        debit_total += debit
        credit_total += credit
        rows.append(
            {
                "date": day.isoformat(),
                "kind": kind,
                "number": number,
                "id": pk,
                "debit": money(debit),
                "credit": money(credit),
                "balance": money(balance),
            }
        )
    return {
        "currency": company.currency_id,
        "customer": {"id": customer.pk, "code": customer.code, "name": customer.name},
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "opening": money(opening),
        "debit": money(debit_total),
        "credit": money(credit_total),
        "closing": money(balance),
        "rows": rows,
    }


def customer_balances(company: Company, as_of: date) -> dict:
    """One line per customer: charged, returned, paid and what is left (a minus is a deposit)."""
    from apps.partners.models import Customer

    money = _money(company)
    totals: dict[int, dict] = {}
    for day, customer_id, kind, _number, _pk, debit, credit in _customer_movements(company):
        if day > as_of:
            continue
        row = totals.setdefault(customer_id, {"invoice": ZERO, "return": ZERO, "receipt": ZERO})
        row[kind] += debit if kind == "invoice" else credit
    names = {
        c.pk: c for c in Customer.objects.filter(pk__in=totals).only("id", "code", "name", "phone")
    }
    rows = []
    for customer_id, row in totals.items():
        balance = row["invoice"] - row["return"] - row["receipt"]
        customer = names[customer_id]
        rows.append(
            {
                "customer": customer_id,
                "code": customer.code,
                "name": customer.name,
                "phone": customer.phone,
                "invoiced": money(row["invoice"]),
                "returned": money(row["return"]),
                "paid": money(row["receipt"]),
                "balance": money(balance),
                "_sort": balance,
            }
        )
    rows.sort(key=lambda r: -r.pop("_sort"))
    sums = {
        key: money(sum((Decimal(r[key]) for r in rows), ZERO))
        for key in ("invoiced", "returned", "paid", "balance")
    }
    return {
        "currency": company.currency_id,
        "as_of": as_of.isoformat(),
        "rows": rows,
        "totals": sums,
    }


# --- Sales and stock reports from the previous system ---------------------------------------------


def best_sellers(
    company: Company, date_from: date, date_to: date, branch_ids=None, limit=50
) -> dict:
    money = _money(company)
    invoices = Invoice.objects.filter(
        company=company, status__in=BOOKED_SALES, date__gte=date_from, date__lte=date_to
    )
    if branch_ids:
        invoices = invoices.filter(branch_id__in=branch_ids)
    line_base = ExpressionWrapper(
        F("net_amount") * F("invoice__exchange_rate"), output_field=AMOUNT
    )
    rows = (
        InvoiceLine.objects.filter(invoice__in=invoices, product__product_type="stock")
        .values("product_id", "product__sku", "product__name", "product__brand__name")
        .annotate(quantity=Sum("quantity", default=ZERO), amount=Sum(line_base, default=ZERO))
        .order_by("-quantity")[:limit]
    )
    return {
        "currency": company.currency_id,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "rows": [
            {
                "product": row["product_id"],
                "sku": row["product__sku"],
                "name": row["product__name"],
                "brand": row["product__brand__name"],
                "quantity": f"{row['quantity'].normalize():f}",
                "amount": money(row["amount"]),
            }
            for row in rows
        ],
    }


def trade_calendar(
    company: Company, kind: str, year: int, month: int | None, branch_ids=None
) -> dict:
    """Sales or purchases day by day for a month, or month by month for a year."""
    import calendar

    money = _money(company)
    if kind == "purchase":
        documents = SupplierInvoice.objects.filter(company=company, status__in=BOOKED_BILLS)
    else:
        documents = _sales(company)
        if branch_ids:
            documents = documents.filter(branch_id__in=branch_ids)
    tax = ExpressionWrapper(F("tax_total") * F("exchange_rate"), output_field=AMOUNT)
    total = ExpressionWrapper(F("total") * F("exchange_rate"), output_field=AMOUNT)
    if month:
        start, end = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
        bucket, keys = F("date"), [date(year, month, d) for d in range(1, end.day + 1)]
    else:
        start, end = date(year, 1, 1), date(year, 12, 31)
        bucket, keys = TruncMonth("date"), [date(year, m, 1) for m in range(1, 13)]
    found = {
        row["bucket"]: row
        for row in documents.filter(date__gte=start, date__lte=end)
        .annotate(bucket=bucket)
        .values("bucket")
        .annotate(
            count=Count("id"),
            net=Sum(BASE, default=ZERO),
            tax=Sum(tax, default=ZERO),
            total=Sum(total, default=ZERO),
        )
    }
    rows = []
    sums = {"count": 0, "net": ZERO, "tax": ZERO, "total": ZERO}
    for key in keys:
        row = found.get(key, {"count": 0, "net": ZERO, "tax": ZERO, "total": ZERO})
        for name in sums:
            sums[name] += row[name]
        rows.append(
            {
                "date": key.isoformat(),
                "count": row["count"],
                "net": money(row["net"]),
                "tax": money(row["tax"]),
                "total": money(row["total"]),
            }
        )
    return {
        "currency": company.currency_id,
        "kind": kind,
        "year": year,
        "month": month,
        "rows": rows,
        "totals": {
            "count": sums["count"],
            "net": money(sums["net"]),
            "tax": money(sums["tax"]),
            "total": money(sums["total"]),
        },
    }


def warehouse_stock(company: Company, hidden=()) -> dict:
    """How much stock each warehouse holds: pieces, products and value at average cost."""
    from apps.inventory.models import StockBalance

    money = _money(company)
    costs = {
        row["product_id"]: (row["value"] / row["quantity"] if row["quantity"] else ZERO)
        for row in ProductCost.objects.filter(company=company).values(
            "product_id", "quantity", "value"
        )
    }
    by_warehouse: dict[int, dict] = {}
    for row in (
        StockBalance.objects.filter(company=company, quantity__gt=0)
        .exclude(status="in_transit")
        .exclude(warehouse__in=hidden)
        .values("warehouse_id", "warehouse__name", "product_id")
        .annotate(quantity=Sum("quantity"))
    ):
        entry = by_warehouse.setdefault(
            row["warehouse_id"],
            {"name": row["warehouse__name"], "quantity": ZERO, "products": 0, "value": ZERO},
        )
        entry["quantity"] += row["quantity"]
        entry["products"] += 1
        entry["value"] += row["quantity"] * costs.get(row["product_id"], ZERO)
    rows = sorted(
        (
            {
                "warehouse": pk,
                "name": entry["name"],
                "quantity": f"{entry['quantity'].normalize():f}",
                "products": entry["products"],
                "value": money(entry["value"]),
            }
            for pk, entry in by_warehouse.items()
        ),
        key=lambda r: -Decimal(r["value"]),
    )
    return {
        "currency": company.currency_id,
        "rows": rows,
        "total_value": money(sum((Decimal(r["value"]) for r in rows), ZERO)),
    }


def shop_month(branch, start: date, end: date) -> dict:
    """What one shop sold between two days, here and in the previous system, and what customers
    returned to it in that time: {"gross", "returned", "sold": gross less returned, "invoices"}.
    A return counts on the day it was taken back, whenever the goods were sold."""
    from apps.organization.models import Warehouse

    from .models import LegacyDocument

    here = (
        _sales(branch.company)
        .filter(branch=branch, date__gte=start, date__lte=end)
        .aggregate(amount=Sum(BASE, default=ZERO), count=Count("id"))
    )
    match = Q(pk__in=[])
    for name in Warehouse.objects.filter(branch=branch).values_list("name", flat=True):
        match |= Q(warehouse__iexact=name)
    old = LegacyDocument.objects.filter(
        match, company=branch.company, date__gte=start, date__lte=end
    ).exclude(status__iexact="Sample invoice")
    before = old.filter(kind="sale").aggregate(amount=Sum("total", default=ZERO), count=Count("id"))
    returned = (
        CreditNote.objects.filter(
            branch=branch, status=CreditNote.Status.POSTED, date__gte=start, date__lte=end
        ).aggregate(amount=Sum(BASE, default=ZERO))["amount"]
        + old.filter(kind="sale_return").aggregate(amount=Sum("total", default=ZERO))["amount"]
    )
    gross = here["amount"] + before["amount"]
    return {
        "gross": gross,
        "returned": returned,
        "sold": gross - returned,
        "invoices": here["count"] + before["count"],
    }


def month_of(day: date) -> tuple[date, date]:
    import calendar

    last = calendar.monthrange(day.year, day.month)[1]
    return day.replace(day=1), day.replace(day=last)


def shop_targets(company: Company, year: int, month: int, branch_ids=None) -> list[dict]:
    """Each shop with a target: what it sold in the month against it. `branch_ids` limits the
    shops to those the viewer works in (None = all)."""
    money = _money(company)
    start, end = month_of(date(year, month, 1))
    shops = Branch.objects.filter(company=company, is_active=True, monthly_target__gt=0)
    if branch_ids is not None:
        shops = shops.filter(pk__in=branch_ids)
    rows = []
    for shop in shops.select_related("company").order_by("name"):
        month_of_shop = shop_month(shop, start, end)
        rows.append(
            {
                "branch": shop.pk,
                "name": shop.name,
                "name_ar": shop.name_ar,
                "target": money(shop.monthly_target),
                "gross": money(month_of_shop["gross"]),
                "returned": money(month_of_shop["returned"]),
                "sold": money(month_of_shop["sold"]),
                "invoices": month_of_shop["invoices"],
                "percent": str(round(month_of_shop["sold"] / shop.monthly_target * 100, 1)),
            }
        )
    return rows


def sales_targets(company: Company, year: int, month: int) -> dict:
    """Each salesperson's invoiced sales for the month against their monthly target."""
    import calendar

    from apps.users.models import User

    money = _money(company)
    start, end = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    sold = {
        row["salesperson_id"]: row
        for row in _sales(company)
        .filter(date__gte=start, date__lte=end)
        .values("salesperson_id")
        .annotate(amount=Sum(BASE, default=ZERO), count=Count("id"))
    }
    people = User.objects.filter(
        Q(pk__in=[pk for pk in sold if pk]) | Q(monthly_target__gt=0, user_roles__company=company)
    ).distinct()
    rows = []
    for person in people:
        amount = sold.get(person.pk, {}).get("amount", ZERO)
        target = person.monthly_target
        rows.append(
            {
                "user": person.pk,
                "name": person.get_full_name() or person.username,
                "target": money(target),
                "sold": money(amount),
                "invoices": sold.get(person.pk, {}).get("count", 0) or 0,
                "percent": str(round(amount / target * 100, 1)) if target else None,
            }
        )
    rows.sort(key=lambda r: -Decimal(r["sold"]))
    unassigned = sold.get(None)
    return {
        "currency": company.currency_id,
        "year": year,
        "month": month,
        "rows": rows,
        "unassigned": money(unassigned["amount"]) if unassigned else money(ZERO),
    }


# --- Fast and slow selling products ---------------------------------------------------------------

LOW_COVER_DAYS = 14  # a fast seller with less stock than this many days of sales needs reordering
REORDER_FOR_DAYS = 30  # the suggested quantity covers this many days of sales
REORDER_TAG = "[Reorder]"
CLEARANCE_TAG = "[Slow stock]"


def _quantity(value) -> str:
    return f"{(value or ZERO).normalize():f}"


def product_movement(
    company: Company, days: int = 30, today: date | None = None, branch_ids=None, limit: int = 50
) -> dict:
    """What sells fast and what does not move.

    Fast: the products sold most in the last `days` days, with the stock left, how many days it
    lasts at that pace and how many to reorder. Slow: products in stock with no sale in that time,
    the ones holding the most money first.
    """
    from apps.catalog.models import Product
    from apps.inventory.models import StockBalance
    from apps.users.models import Reminder

    today = today or timezone.localdate()
    money = _money(company)
    start = today - timedelta(days=days - 1)
    previous_start = start - timedelta(days=days)
    invoices = _sales(company)
    if branch_ids:
        invoices = invoices.filter(branch_id__in=branch_ids)
    lines = InvoiceLine.objects.filter(invoice__in=invoices, product__product_type="stock")
    line_base = ExpressionWrapper(
        F("net_amount") * F("invoice__exchange_rate"), output_field=AMOUNT
    )
    sold = {
        row["product_id"]: row
        for row in lines.filter(invoice__date__gte=start, invoice__date__lte=today)
        .values("product_id")
        .annotate(quantity=Sum("quantity", default=ZERO), amount=Sum(line_base, default=ZERO))
    }
    before = dict(
        lines.filter(invoice__date__gte=previous_start, invoice__date__lt=start)
        .values("product_id")
        .annotate(quantity=Sum("quantity", default=ZERO))
        .values_list("product_id", "quantity")
    )
    last_sold = dict(
        lines.values("product_id")
        .annotate(last=Max("invoice__date"))
        .values_list("product_id", "last")
    )

    stock: dict[int, Decimal] = {}
    places: dict[int, list] = {}
    for row in (
        StockBalance.objects.filter(company=company, quantity__gt=0)
        .exclude(status="in_transit")
        .values("product_id", "warehouse_id", "warehouse__name", "warehouse__warehouse_type")
        .annotate(quantity=Sum("quantity"))
        .order_by("-quantity")
    ):
        stock[row["product_id"]] = stock.get(row["product_id"], ZERO) + row["quantity"]
        places.setdefault(row["product_id"], []).append(
            {
                "warehouse": row["warehouse_id"],
                "name": row["warehouse__name"],
                "showroom": row["warehouse__warehouse_type"] == "showroom",
                "quantity": _quantity(row["quantity"]),
            }
        )

    asked = set()
    for message in Reminder.objects.filter(
        done_at__isnull=True, message__startswith="["
    ).values_list("message", flat=True)[:2000]:
        head = message.split("\n", 1)[0]
        for tag in (REORDER_TAG, CLEARANCE_TAG):
            if head.startswith(tag):
                asked.add((tag, head[len(tag) :].strip().split(" · ", 1)[0]))

    fast_ids = sorted(
        (pk for pk, row in sold.items() if row["quantity"] > 0),
        key=lambda pk: -sold[pk]["quantity"],
    )
    slow_candidates = [pk for pk in stock if pk not in sold or sold[pk]["quantity"] <= 0]
    costs = {
        row["product_id"]: (row["value"] / row["quantity"] if row["quantity"] else ZERO)
        for row in ProductCost.objects.filter(company=company, quantity__gt=0).values(
            "product_id", "quantity", "value"
        )
    }
    slow_ids = sorted(slow_candidates, key=lambda pk: -(stock[pk] * costs.get(pk, ZERO)))
    slow_value = sum((stock[pk] * costs.get(pk, ZERO) for pk in slow_candidates), ZERO)

    def need(pk):
        """(status, days left, suggested quantity) of a product that sells."""
        per_day = sold[pk]["quantity"] / days
        have = stock.get(pk, ZERO)
        left = int(have / per_day) if per_day else None
        suggested = max((per_day * REORDER_FOR_DAYS - have).to_integral_value(ROUND_CEILING), ZERO)
        status = (
            "out" if have <= 0 else "low" if left is not None and left < LOW_COVER_DAYS else "ok"
        )
        return status, left, suggested

    needs = {pk: need(pk) for pk in fast_ids}
    to_reorder = [pk for pk in fast_ids if needs[pk][0] != "ok"]
    shown_fast, shown_slow = fast_ids[:limit], slow_ids[:limit]
    alert_ids = to_reorder[:limit]
    products = {
        product.pk: product
        for product in Product.objects.filter(
            pk__in={*shown_fast, *shown_slow, *alert_ids}
        ).select_related("brand")
    }

    def base(pk):
        product = products[pk]
        return {
            "product": pk,
            "sku": product.sku,
            "name": product.name,
            "brand": product.brand.name if product.brand_id else "",
            "stock": _quantity(stock.get(pk)),
            "places": places.get(pk, []),
        }

    def fast_row(pk):
        status, left, suggested = needs[pk]
        was = before.get(pk, ZERO)
        now = sold[pk]["quantity"]
        return {
            **base(pk),
            "sold": _quantity(now),
            "amount": money(sold[pk]["amount"]),
            "sold_before": _quantity(was),
            "trend": "up" if now > was else "down" if now < was else "same",
            "days_left": left,
            "status": status,
            "suggested": _quantity(suggested),
            "asked": (REORDER_TAG, products[pk].sku) in asked,
        }

    def slow_row(pk):
        last = last_sold.get(pk)
        return {
            **base(pk),
            "value": money(stock[pk] * costs.get(pk, ZERO)),
            "last_sold": last.isoformat() if last else None,
            "days_idle": (today - last).days if last else None,
            "asked": (CLEARANCE_TAG, products[pk].sku) in asked,
        }

    return {
        "currency": company.currency_id,
        "days": days,
        "date_from": start.isoformat(),
        "date_to": today.isoformat(),
        "low_cover_days": LOW_COVER_DAYS,
        "summary": {
            "selling": len(fast_ids),
            "to_reorder": len(to_reorder),
            "not_selling": len(slow_candidates),
            "not_selling_value": money(slow_value),
        },
        "fast": [fast_row(pk) for pk in shown_fast],
        "alerts": [fast_row(pk) for pk in alert_ids],
        "slow": [slow_row(pk) for pk in shown_slow],
    }


def ask_showroom(user, company: Company, product, warehouse, kind: str, quantity, note: str) -> int:
    """Tell the staff of a showroom or store about a product: reorder a fast seller, or push a slow
    one. It lands under their bell and stays until someone ticks it off. Returns how many people
    were told."""
    from apps.users.models import Reminder, User

    people = User.objects.filter(
        is_active=True, user_roles__is_active=True, user_roles__company=company
    ).exclude(pk=user.pk)
    staff = (
        list(people.filter(user_roles__branch_id=warehouse.branch_id).distinct())
        if warehouse.branch_id
        else []
    )
    if not staff:  # nobody is tied to that branch: tell the people who cover the whole company
        staff = list(people.filter(user_roles__branch__isnull=True).distinct())
    if not staff:
        return 0
    if kind == "clearance":
        head = f"{CLEARANCE_TAG} {product.sku} · {warehouse.name}"
        body = f"{product.name} is not selling. Please display it better or offer a discount."
    else:
        head = f"{REORDER_TAG} {product.sku} · {warehouse.name}"
        amount = f" Quantity to order: {_quantity(quantity)}." if quantity else ""
        body = f"{product.name} is selling fast and stock is running low. Please reorder.{amount}"
    message = "\n".join(part for part in (head, body, note.strip()) if part)
    Reminder.objects.bulk_create(
        [Reminder(sender=user, recipient=person, message=message) for person in staff]
    )
    return len(staff)
