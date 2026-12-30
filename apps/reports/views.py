from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.cache import cache
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.access.outdoor import hidden_warehouses
from apps.core.permissions import ErpPermission
from apps.organization.models import Company
from apps.sales.models import Invoice

from .services import (
    ageing,
    ask_showroom,
    balance_sheet,
    best_sellers,
    customer_balances,
    customer_statement,
    dashboard,
    egypt_einvoice,
    product_movement,
    profit_and_loss,
    sales_targets,
    shop_targets,
    trade_calendar,
    vat_return,
    warehouse_stock,
    xbrl_instance,
)

COMPANY = OpenApiParameter("company", int, required=True)
DATE_FROM = OpenApiParameter("date_from", str)
DATE_TO = OpenApiParameter("date_to", str)


def _company_for(request, code: str, any_branch: bool = False) -> Company:
    """The company asked for. `any_branch` also lets in someone who holds `code` for one branch
    only; the report must then keep them to their branches."""
    from apps.access.services import companies_with

    try:
        company = Company.objects.get(pk=request.query_params.get("company"))
    except (Company.DoesNotExist, ValueError, TypeError) as exc:
        raise NotFound("Company not found.") from exc
    user = request.user
    allowed = user.has_erp_permission(code, company_id=company.pk) or (
        any_branch and user.is_active and company.pk in companies_with(user, code)
    )
    if not allowed:
        raise PermissionDenied("You do not have this permission for that company.")
    return company


def _range(request, default_from_year_start=True):
    params = request.query_params
    date_to = parse_date(params.get("date_to") or "") or timezone.localdate()
    date_from = parse_date(params.get("date_from") or "")
    if date_from is None and default_from_year_start:
        date_from = date_to.replace(month=1, day=1)
    if date_from and date_from > date_to:
        raise ValidationError({"date_from": "Must be on or before the end date."})
    return date_from, date_to


class ReportView(APIView):
    permission_classes = [ErpPermission]
    action_permissions = {"api": "accounting.report.view"}
    action = "api"  # a fixed key into action_permissions (also lets the API schema build)
    code = "accounting.report.view"


class DashboardView(ReportView):
    action_permissions = {"api": "reports.dashboard.view"}

    @extend_schema(parameters=[COMPANY, OpenApiParameter("branch", int)])
    def get(self, request):
        company = _company_for(request, "reports.dashboard.view", any_branch=True)
        user = request.user
        _, branches = user.permission_scope("reports.dashboard.view")
        scope = None if user.is_superuser or not branches else list(branches)
        chosen = request.query_params.get("branch")
        if chosen:
            scope = [int(chosen)] if scope is None or int(chosen) in scope else scope
        # What the company earns and spends is for the office: those who may see the accounts.
        office = user.has_erp_permission("accounting.report.view", company_id=company.pk)
        return Response(dashboard(company, branch_ids=scope, show_profit=office))


class ProfitAndLossView(ReportView):
    @extend_schema(parameters=[COMPANY, DATE_FROM, DATE_TO])
    def get(self, request):
        company = _company_for(request, self.code)
        date_from, date_to = _range(request)
        return Response(profit_and_loss(company, date_from, date_to))


class BalanceSheetView(ReportView):
    @extend_schema(parameters=[COMPANY, DATE_TO])
    def get(self, request):
        company = _company_for(request, self.code)
        _, date_to = _range(request, default_from_year_start=False)
        return Response(balance_sheet(company, date_to))


class AgeingView(ReportView):
    @extend_schema(parameters=[COMPANY, OpenApiParameter("kind", str), DATE_TO])
    def get(self, request):
        company = _company_for(request, self.code)
        kind = request.query_params.get("kind", "receivable")
        if kind not in ("receivable", "payable"):
            raise ValidationError({"kind": "receivable or payable"})
        _, date_to = _range(request, default_from_year_start=False)
        return Response(ageing(company, kind, date_to))


class VatReturnView(ReportView):
    action_permissions = {"api": "reports.compliance.view"}

    @extend_schema(parameters=[COMPANY, DATE_FROM, DATE_TO])
    def get(self, request):
        company = _company_for(request, "reports.compliance.view")
        date_from, date_to = _range(request, default_from_year_start=False)
        if date_from is None:
            date_from = (date_to.replace(day=1) - timedelta(days=1)).replace(day=1)
        return Response(vat_return(company, date_from, date_to))


class XbrlView(ReportView):
    action_permissions = {"api": "reports.compliance.view"}

    @extend_schema(parameters=[COMPANY, DATE_FROM, DATE_TO])
    def get(self, request):
        company = _company_for(request, "reports.compliance.view")
        date_from, date_to = _range(request)
        xml = xbrl_instance(company, date_from, date_to)
        response = HttpResponse(xml, content_type="application/xml")
        response["Content-Disposition"] = (
            f'attachment; filename="{company.code}-{date_to.year}-xbrl.xml"'
        )
        return response


class EgyptEInvoiceView(ReportView):
    action_permissions = {"api": "reports.compliance.view"}

    def get(self, request, pk):
        try:
            invoice = Invoice.objects.select_related("company", "customer").get(pk=pk)
        except Invoice.DoesNotExist as exc:
            raise NotFound("Invoice not found.") from exc
        if not request.user.has_erp_permission(
            "reports.compliance.view", company_id=invoice.company_id
        ):
            raise PermissionDenied("You do not have this permission for that company.")
        if invoice.status == Invoice.Status.DRAFT:
            raise ValidationError({"detail": "Post the invoice first."})
        return Response(egypt_einvoice(invoice))


class XbrlCheckView(ReportView):
    """GET /reports/compliance/xbrl/check/: build the XBRL file for the period and check it."""

    action_permissions = {"api": "reports.compliance.view"}

    @extend_schema(parameters=[COMPANY, DATE_FROM, DATE_TO])
    def get(self, request):
        from .services import check_xbrl

        company = _company_for(request, "reports.compliance.view")
        date_from, date_to = _range(request)
        return Response(
            check_xbrl(xbrl_instance(company, date_from, date_to), company, date_from, date_to)
        )


class CustomerStatementView(ReportView):
    action_permissions = {"api": "sales.invoice.view"}

    @extend_schema(parameters=[COMPANY, OpenApiParameter("customer", int, required=True)])
    def get(self, request):
        from apps.partners.models import Customer

        company = _company_for(request, "sales.invoice.view", any_branch=True)
        try:
            customer = Customer.objects.get(
                pk=request.query_params.get("customer"), company=company
            )
        except (Customer.DoesNotExist, ValueError, TypeError) as exc:
            raise NotFound("Choose a customer.") from exc
        date_from, date_to = _range(request)
        return Response(customer_statement(company, customer, date_from, date_to))


class CustomerBalancesView(ReportView):
    action_permissions = {"api": "sales.invoice.view"}

    @extend_schema(parameters=[COMPANY])
    def get(self, request):
        company = _company_for(request, "sales.invoice.view", any_branch=True)
        _, as_of = _range(request)
        return Response(customer_balances(company, as_of))


def _year_month(request, month_required=False):
    today = timezone.localdate()
    try:
        year = int(request.query_params.get("year") or today.year)
        raw = request.query_params.get("month")
        month = int(raw) if raw else (today.month if month_required else None)
    except ValueError as exc:
        raise ValidationError({"year": "Choose a year and month."}) from exc
    if not 2000 <= year <= 2100 or (month is not None and not 1 <= month <= 12):
        raise ValidationError({"year": "Choose a year and month."})
    return year, month


def _dashboard_scope(request):
    user = request.user
    _, branches = user.permission_scope("reports.dashboard.view")
    return None if user.is_superuser or not branches else list(branches)


class BestSellersView(ReportView):
    action_permissions = {"api": "reports.dashboard.view"}

    @extend_schema(parameters=[COMPANY, DATE_FROM, DATE_TO])
    def get(self, request):
        company = _company_for(request, "reports.dashboard.view", any_branch=True)
        date_from, date_to = _range(request)
        return Response(best_sellers(company, date_from, date_to, _dashboard_scope(request)))


class ProductMovementView(ReportView):
    """Fast and slow selling products. A short answer (the bell, the dashboard) is kept for a few
    minutes, so opening a page does not count the whole catalogue again."""

    action_permissions = {"api": "reports.dashboard.view"}

    @extend_schema(
        parameters=[COMPANY, OpenApiParameter("days", int), OpenApiParameter("limit", int)]
    )
    def get(self, request):
        company = _company_for(request, "reports.dashboard.view", any_branch=True)
        try:
            days = min(max(int(request.query_params.get("days") or 30), 1), 365)
            limit = min(max(int(request.query_params.get("limit") or 50), 1), 200)
        except ValueError as exc:
            raise ValidationError({"days": "Enter a number of days."}) from exc
        scope = _dashboard_scope(request)
        stamp = cache.get(f"movement-version:{company.pk}", 0)
        key = f"movement:{company.pk}:{stamp}:{days}:{limit}:{sorted(scope) if scope else 'all'}"
        data = cache.get(key) if limit <= 10 else None
        if data is None:
            data = product_movement(company, days, branch_ids=scope, limit=limit)
            if limit <= 10:
                cache.set(key, data, 300)
        return Response(data)

    @extend_schema(request=None, responses=None)
    def post(self, request):
        """Tell a showroom or store to reorder a fast seller or to push a slow one."""
        from apps.catalog.models import Product
        from apps.organization.models import Warehouse

        company = _company_for(request, "reports.dashboard.view")
        data = request.data
        product = Product.objects.filter(pk=data.get("product") or 0).first()
        warehouse = Warehouse.objects.filter(
            pk=data.get("warehouse") or 0, company=company, is_active=True
        ).first()
        errors = {}
        if product is None:
            errors["product"] = "Choose a product."
        if warehouse is None:
            errors["warehouse"] = "Choose the showroom or store."
        quantity = None
        if data.get("quantity") not in (None, ""):
            try:
                quantity = Decimal(str(data["quantity"]))
            except InvalidOperation:
                quantity = Decimal("-1")
            if quantity < 0:
                errors["quantity"] = "Enter a quantity."
        if errors:
            raise ValidationError(errors)
        kind = "clearance" if data.get("kind") == "clearance" else "reorder"
        told = ask_showroom(
            request.user, company, product, warehouse, kind, quantity, str(data.get("note") or "")
        )
        if not told:
            raise ValidationError(
                {
                    "warehouse": "No other staff are set up for this place. Add users to its branch first."
                }
            )
        stamp = f"movement-version:{company.pk}"
        cache.set(stamp, cache.get(stamp, 0) + 1, None)
        return Response({"told": told})


class TradeCalendarView(ReportView):
    action_permissions = {"api": "reports.dashboard.view"}

    @extend_schema(
        parameters=[
            COMPANY,
            OpenApiParameter("kind", str),
            OpenApiParameter("year", int),
            OpenApiParameter("month", int),
        ]
    )
    def get(self, request):
        company = _company_for(request, "reports.dashboard.view", any_branch=True)
        kind = "purchase" if request.query_params.get("kind") == "purchase" else "sale"
        year, month = _year_month(request)
        return Response(trade_calendar(company, kind, year, month, _dashboard_scope(request)))


class WarehouseStockView(ReportView):
    action_permissions = {"api": "inventory.report.view"}

    @extend_schema(parameters=[COMPANY])
    def get(self, request):
        return Response(
            warehouse_stock(
                _company_for(request, "inventory.report.view", any_branch=True),
                hidden_warehouses(request.user),
            )
        )


class SalesTargetsView(ReportView):
    action_permissions = {"api": "reports.dashboard.view"}

    @extend_schema(
        parameters=[COMPANY, OpenApiParameter("year", int), OpenApiParameter("month", int)]
    )
    def get(self, request):
        company = _company_for(request, "reports.dashboard.view", any_branch=True)
        year, month = _year_month(request, month_required=True)
        user = request.user
        shops = None
        if not user.is_superuser:
            companies, branches = user.permission_scope("reports.dashboard.view")
            shops = None if company.pk in companies else list(branches)
        return Response(
            {
                **sales_targets(company, year, month),
                "shops": shop_targets(company, year, month, shops),
            }
        )


class LegacyDocumentsView(ReportView):
    """The previous system's documents, to look up. Read only."""

    action_permissions = {"api": "reports.legacy.view"}

    @extend_schema(
        parameters=[
            COMPANY,
            DATE_FROM,
            DATE_TO,
            OpenApiParameter("kind", str),
            OpenApiParameter("warehouse", str),
            OpenApiParameter("search", str),
            OpenApiParameter("page", int),
        ]
    )
    def get(self, request):
        from django.db.models import Count, Q, Sum

        from apps.organization.models import Warehouse

        from .models import LegacyDocument

        company = _company_for(request, "reports.legacy.view", any_branch=True)
        params = request.query_params
        base = LegacyDocument.objects.filter(company=company)
        user = request.user
        whole, branches = user.permission_scope("reports.legacy.view")
        if not user.is_superuser and company.pk not in whole:
            # Someone kept to their own showroom sees that showroom's history, as before the move.
            names = Warehouse.objects.filter(company=company, branch__in=branches).values_list(
                "name", flat=True
            )
            mine = Q(pk__in=[])
            for name in names:
                mine |= Q(warehouse__iexact=name) | Q(
                    kind=LegacyDocument.Kind.TRANSFER, warehouse__icontains=name
                )
            base = base.filter(mine)
        stores = [
            {"name": row["warehouse"], "count": row["n"]}
            for row in base.exclude(warehouse="")
            .exclude(kind=LegacyDocument.Kind.TRANSFER)
            .values("warehouse")
            .annotate(n=Count("id"))
            .order_by("-n")
        ]
        if params.get("warehouse"):
            base = base.filter(warehouse=params["warehouse"])
        kinds = [
            {
                "kind": row["kind"],
                "label": str(LegacyDocument.Kind(row["kind"]).label),
                "count": row["n"],
            }
            for row in base.values("kind").annotate(n=Count("id")).order_by("-n")
        ]
        rows = base
        if params.get("kind"):
            rows = rows.filter(kind=params["kind"])
        if params.get("payment_status"):
            rows = rows.filter(payment_status__iexact=params["payment_status"])
        if params.get("search"):
            term = params["search"].strip()
            rows = rows.filter(
                Q(number__icontains=term)
                | Q(party__icontains=term)
                | Q(phone__icontains=term.replace(" ", ""))
                # A return or delivery note is also found by the invoice it was made for.
                | Q(details__invoice__icontains=term)
            )
        date_from, date_to = (
            parse_date(params.get("date_from") or ""),
            parse_date(params.get("date_to") or ""),
        )
        if date_from:
            rows = rows.filter(date__gte=date_from)
        if date_to:
            rows = rows.filter(date__lte=date_to)
        try:
            page = max(int(params.get("page") or 1), 1)
        except ValueError:
            page = 1
        size = 50
        sums = rows.aggregate(n=Count("id"), total=Sum("total"), paid=Sum("paid"), due=Sum("due"))
        return Response(
            {
                "kinds": kinds,
                "warehouses": stores,
                "count": sums["n"],
                "total": str(sums["total"] or 0),
                "paid": str(sums["paid"] or 0),
                "due": str(sums["due"] or 0),
                "page": page,
                "pages": max(1, -(-sums["n"] // size)),
                "results": [
                    {
                        "id": row.pk,
                        "kind": row.kind,
                        "number": row.number,
                        "date": row.date.isoformat() if row.date else None,
                        "party": row.party,
                        "phone": row.phone,
                        "warehouse": row.warehouse,
                        "status": row.status,
                        "payment_status": row.payment_status,
                        "total": None if row.total is None else str(row.total),
                        "paid": None if row.paid is None else str(row.paid),
                        "due": None if row.due is None else str(row.due),
                        "details": row.details,
                    }
                    for row in rows[(page - 1) * size : page * size]
                ],
            }
        )
