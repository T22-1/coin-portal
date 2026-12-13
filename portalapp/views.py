from __future__ import annotations
import csv
import hashlib
import re
from decimal import Decimal, InvalidOperation
from io import BytesIO
from io import StringIO
from pathlib import Path
from django.contrib import admin, messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.db import connection, transaction
from django.db.utils import DatabaseError
from django.db.models import Count, Q, Sum
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.dateparse import parse_date
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from reportlab.lib.units import inch
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from reportlab.graphics.barcode import code128
from pypdf import PdfReader, PdfWriter
from pypdf.generic import BooleanObject, NameObject, TextStringObject

from .invoice_parser import parse_invoice_file
from .models import LISTING_TYPE_CHOICES, IncomingInventoryBatch, IncomingInventoryLine, InventoryItem, Container, Location, PortalTask, Product, Sale, SaleItem, SaleTube, Store, StoreListing, Submission, SubmissionItem, SubmissionTube, PricingPlan


ITEM_PREFIXES = ("ID-", "INV-")
SELLABLE_STATUSES = {"IN_STOCK", "LISTED"}
ACTIVE_SUBMISSION_STATUSES = {"PREPARED", "SUBMITTED", "SHIPPED", "AT_GRADING"}
SUBMISSION_STATUS_CHOICES = (
    "PREPARED",
    "SUBMITTED",
    "SHIPPED",
    "AT_GRADING",
    "RECEIVED BY PCGS",
    "RECEIVED BY NGC",
    "RECEIVED BY CAC",
    "RECEIVED BY CACG",
    "RETURNED",
    "COMPLETE",
)
CAC_ALLOWED_HOLDERS = {"PCGS", "NGC"}
NGC_CUSTOMER_NUMBER = "CS463118"
INVOICE_BUSINESS_NAME = "TMC Marketplace, Inc."
INVOICE_BUSINESS_ADDRESS_LINES = (
    "1 Chase Corporate Drive",
    "Suite 400",
    "Birmingham, AL 35244",
)
SUBMISSION_SCAN_CODE_RE = re.compile(r"\b(?:ID|INV|TUBE)-[A-Z0-9-]+\b", re.IGNORECASE)


def _ensure_sale_tube_table() -> None:
    existing_tables = set(connection.introspection.table_names())
    if SaleTube._meta.db_table in existing_tables:
        return
    with connection.schema_editor() as schema_editor:
        schema_editor.create_model(SaleTube)


def _ensure_submission_tube_table() -> None:
    existing_tables = set(connection.introspection.table_names())
    if SubmissionTube._meta.db_table in existing_tables:
        return
    with connection.schema_editor() as schema_editor:
        schema_editor.create_model(SubmissionTube)


def _ensure_submission_item_table_shape() -> None:
    existing_tables = set(connection.introspection.table_names())
    if SubmissionItem._meta.db_table not in existing_tables:
        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(SubmissionItem)
        return

    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor,
                SubmissionItem._meta.db_table,
            )
        }

    missing_fields = [
        field_name
        for field_name in ("created_at", "declared_value")
        if SubmissionItem._meta.get_field(field_name).column not in columns
    ]
    if not missing_fields:
        return

    with connection.schema_editor() as schema_editor:
        for field_name in missing_fields:
            schema_editor.add_field(SubmissionItem, SubmissionItem._meta.get_field(field_name))


def _ensure_submission_table_shape() -> None:
    existing_tables = set(connection.introspection.table_names())
    if Submission._meta.db_table not in existing_tables:
        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(Submission)
        return

    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor,
                Submission._meta.db_table,
            )
        }

    missing_fields = [
        field_name
        for field_name in (
            "grading_submission_number",
            "submission_method",
            "carrier",
            "tracking_number",
            "show_name",
        )
        if Submission._meta.get_field(field_name).column not in columns
    ]
    if not missing_fields:
        return

    with connection.schema_editor() as schema_editor:
        for field_name in missing_fields:
            schema_editor.add_field(Submission, Submission._meta.get_field(field_name))


def _ensure_container_table_shape() -> None:
    existing_tables = set(connection.introspection.table_names())
    if Container._meta.db_table not in existing_tables:
        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(Container)
        return

    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor,
                Container._meta.db_table,
            )
        }

    missing_fields = [
        field_name
        for field_name in ("date_mm", "denomination", "series", "cost_basis", "listing_type", "status")
        if Container._meta.get_field(field_name).column not in columns
    ]
    if not missing_fields:
        return

    with connection.schema_editor() as schema_editor:
        for field_name in missing_fields:
            schema_editor.add_field(Container, Container._meta.get_field(field_name))


def _submission_item_table_columns() -> set[str]:
    with connection.cursor() as cursor:
        return {
            column.name
            for column in connection.introspection.get_table_description(
                cursor,
                SubmissionItem._meta.db_table,
            )
        }


def _raw_create_submission_item(submission: Submission, item: InventoryItem, declared_value) -> None:
    columns = _submission_item_table_columns()
    table_name = connection.ops.quote_name(SubmissionItem._meta.db_table)
    insert_columns = ["submission_id", "item_id"]
    values = [submission.id, item.id]

    if "created_at" in columns:
        insert_columns.append("created_at")
        values.append(timezone.now())
    if "declared_value" in columns:
        insert_columns.append("declared_value")
        values.append(declared_value)

    quoted_columns = ", ".join(connection.ops.quote_name(column) for column in insert_columns)
    placeholders = ", ".join(["%s"] * len(values))
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table_name} ({quoted_columns}) VALUES ({placeholders})",
            values,
        )


def _force_item_onto_submission(submission: Submission, item: InventoryItem, declared_value) -> bool:
    existing_line = (
        SubmissionItem.objects.filter(item=item)
        .only("id", "submission", "item")
        .order_by("-id")
        .first()
    )
    if existing_line:
        existing_line.submission = submission
        existing_line.save(update_fields=["submission"])
        return True

    _raw_create_submission_item(submission, item, declared_value)
    return True


def _sale_price_from_request(request: HttpRequest, code: str, fallback=None):
    price_raw = (request.POST.get(f"price_{code}") or "").strip().replace(",","")
    if not price_raw and fallback is not None:
        return fallback
    if price_raw:
        try:
            return Decimal(price_raw)
        except InvalidOperation:
            return fallback
    return None


def _money_value(value, default=Decimal("0")):
    cleaned = str(value or "").strip().replace("$", "").replace(",", "")
    if not cleaned:
        return default
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return default


def _listing_defaults(record):
    if isinstance(record, InventoryItem):
        return {"price": record.ask_price, "listing_type": record.listing_type, "quantity": 1}
    if isinstance(record, Container):
        return {"price": record.ask_price, "listing_type": record.listing_type, "quantity": record.quantity}
    return {"price": record.unit_price, "listing_type": record.listing_type, "quantity": record.quantity}


def _list_codes_in_store(store: Store, codes: list[str]) -> tuple[int, int, list[str]]:
    added = 0
    updated = 0
    warnings = []
    seen = set()
    for raw_code in codes:
        code = (raw_code or "").strip().upper()
        if not code or code in seen:
            continue
        seen.add(code)

        record = None
        field_name = ""
        if code.startswith(ITEM_PREFIXES):
            record = InventoryItem.objects.filter(internal_id__iexact=code).first()
            field_name = "item"
            if record and record.status not in SELLABLE_STATUSES:
                warnings.append(f"{code} is {record.get_status_display()} and cannot be listed.")
                continue
        elif code.startswith("TUBE-"):
            record = Container.objects.filter(internal_id__iexact=code).first()
            field_name = "tube"
            if record and record.status not in SELLABLE_STATUSES:
                warnings.append(f"{code} is {record.get_status_display()} and cannot be listed.")
                continue
        else:
            record = Product.objects.filter(Q(internal_id__iexact=code) | Q(sku__iexact=code)).first()
            field_name = "product"
            if record and record.quantity < 1:
                warnings.append(f"{code} has no available quantity.")
                continue

        if not record:
            warnings.append(f"{code} was not found.")
            continue

        listing, created = StoreListing.objects.get_or_create(
            store=store,
            **{field_name: record},
            defaults={**_listing_defaults(record), "channel_sku": record.internal_id, "status": "ACTIVE"},
        )
        if created:
            added += 1
        else:
            changed_fields = []
            if listing.status in {"ENDED", "PAUSED", "ERROR"}:
                listing.status = "ACTIVE"
                changed_fields.append("status")
            if changed_fields:
                changed_fields.append("updated_at")
                listing.save(update_fields=changed_fields)
            updated += 1

        if store.store_type in {"SHOW", "WHOLESALE"} and store.location:
            if isinstance(record, InventoryItem):
                record.location = store.location
                record.show_location = store.name
                record.save(update_fields=["location", "show_location"])
            elif isinstance(record, Product):
                record.location = store.location
                record.save(update_fields=["location"])
        if isinstance(record, InventoryItem) and record.status == "IN_STOCK":
            record.status = "LISTED"
            record.save(update_fields=["status"])
        if isinstance(record, Container) and record.status == "IN_STOCK":
            record.status = "LISTED"
            record.save(update_fields=["status"])
    return added, updated, warnings


def _close_store_listings_after_sale(*, item=None, tube=None, product=None, sold_store=None):
    listings = StoreListing.objects.filter(item=item) if item else StoreListing.objects.filter(tube=tube) if tube else StoreListing.objects.filter(product=product)
    active_statuses = {"DRAFT", "ACTIVE", "PAUSED", "ERROR"}
    listings.filter(status__in=active_statuses).exclude(store=sold_store).update(status="ENDED", updated_at=timezone.now())
    if sold_store:
        listings.filter(store=sold_store, status__in=active_statuses).update(status="SOLD", updated_at=timezone.now())
    else:
        listings.filter(status__in=active_statuses).update(status="ENDED", updated_at=timezone.now())


def _clean_scan_code(raw_code: str) -> str:
    return (
        (raw_code or "")
        .strip()
        .upper()
        .replace(" ", "")
        .replace("_", "-")
        .replace("–", "-")
        .replace("—", "-")
    )


def _resolve_sale_scan_code(raw_code: str) -> tuple[str, str | None]:
    code = _clean_scan_code(raw_code)
    if code.startswith(ITEM_PREFIXES):
        return "item", code
    if code.startswith("TUBE-"):
        return "tube", code
    if code.isdigit():
        item_code = f"ID-{code}"
        if InventoryItem.objects.filter(internal_id=item_code).exists():
            return "item", item_code
        tube_code = f"TUBE-{code}"
        if Container.objects.filter(internal_id=tube_code).exists():
            return "tube", tube_code
    return "", None

def login_view(request: HttpRequest):
    if request.method == "POST":
        username = request.POST.get("username","")
        password = request.POST.get("password","")
        user = authenticate(request, username=username, password=password)
        if user:
            login(request, user)
            return redirect("dashboard")
        return render(request, "login.html", {"error":"Invalid username/password"})
    return render(request, "login.html")

def logout_view(request: HttpRequest):
    logout(request)
    return redirect("login")

def home(request: HttpRequest):
    return pricing(request)


def pricing(request: HttpRequest):
    plans = PricingPlan.objects.filter(is_active=True, is_public=True).order_by("display_order", "price", "name")
    return render(request, "pricing.html", {"plans": plans})


def legal(request: HttpRequest):
    return render(request, "legal.html")


def privacy(request: HttpRequest):
    return render(request, "privacy.html")


def cookies(request: HttpRequest):
    return render(request, "cookies.html")


@login_required
def dashboard(request: HttpRequest):
    return render(request, "home.html")


def _global_search_results(query: str) -> dict:
    items = []
    tubes = []
    products = []
    submissions = []
    incoming_batches = []
    sales = []
    stores = []
    store_listings = []

    if query:
        items = list(
            InventoryItem.objects.filter(
                Q(internal_id__icontains=query)
                | Q(date_mm__icontains=query)
                | Q(denomination__icontains=query)
                | Q(series__icontains=query)
                | Q(variety__icontains=query)
                | Q(holder__icontains=query)
                | Q(grade_text__icontains=query)
                | Q(cert_number__icontains=query)
                | Q(notes__icontains=query)
                | Q(source__icontains=query)
            )
            .prefetch_related("submission_lines__submission")
            .order_by("-created_at", "internal_id")[:100]
        )
        tubes = list(
            Container.objects.filter(
                Q(internal_id__icontains=query)
                | Q(date_mm__icontains=query)
                | Q(denomination__icontains=query)
                | Q(series__icontains=query)
                | Q(label_text__icontains=query)
                | Q(notes__icontains=query)
            ).order_by("-created_at", "internal_id")[:100]
        )
        products = list(
            Product.objects.filter(
                Q(internal_id__icontains=query)
                | Q(sku__icontains=query)
                | Q(name__icontains=query)
                | Q(notes__icontains=query)
            ).order_by("name", "internal_id")[:100]
        )
        submissions = list(
            Submission.objects.filter(
                Q(internal_id__icontains=query)
                | Q(grading_submission_number__icontains=query)
                | Q(tracking_number__icontains=query)
                | Q(service__icontains=query)
                | Q(status__icontains=query)
                | Q(notes__icontains=query)
            )
            .annotate(
                coin_count=Count("lines", distinct=True),
                tube_count=Count("tube_lines", distinct=True),
            )
            .order_by("-created_at", "internal_id")[:100]
        )
        incoming_batches = list(
            IncomingInventoryBatch.objects.filter(
                Q(title__icontains=query)
                | Q(vendor__icontains=query)
                | Q(invoice_number__icontains=query)
                | Q(order_key__icontains=query)
                | Q(review_notes__icontains=query)
                | Q(parser_notes__icontains=query)
            ).order_by("-created_at")[:100]
        )
        sales = list(
            Sale.objects.filter(
                Q(internal_id__icontains=query)
                | Q(venue__icontains=query)
                | Q(external_order_id__icontains=query)
                | Q(store__name__icontains=query)
                | Q(notes__icontains=query)
            ).select_related("store").order_by("-created_at", "internal_id")[:100]
        )
        stores = list(
            Store.objects.filter(
                Q(name__icontains=query)
                | Q(external_account_id__icontains=query)
                | Q(notes__icontains=query)
            ).order_by("name")[:100]
        )
        store_listings = list(
            StoreListing.objects.filter(
                Q(channel_sku__icontains=query)
                | Q(external_listing_id__icontains=query)
                | Q(item__internal_id__icontains=query)
                | Q(tube__internal_id__icontains=query)
                | Q(product__internal_id__icontains=query)
                | Q(product__sku__icontains=query)
            ).select_related("store", "item", "tube", "product").order_by("store__name", "-updated_at")[:100]
        )

    result_count = sum(
        len(results)
        for results in (items, tubes, products, submissions, incoming_batches, sales, stores, store_listings)
    )
    return {
        "global_query": query,
        "items": items,
        "tubes": tubes,
        "products": products,
        "submissions": submissions,
        "incoming_batches": incoming_batches,
        "sales": sales,
        "stores": stores,
        "store_listings": store_listings,
        "result_count": result_count,
    }


@login_required
def global_search(request: HttpRequest):
    query = (request.GET.get("global_q") or "").strip()
    return render(request, "global_search.html", _global_search_results(query))


@staff_member_required
def admin_global_search(request: HttpRequest):
    query = (request.GET.get("global_q") or "").strip()
    context = {
        **admin.site.each_context(request),
        **_global_search_results(query),
        "title": "Search all records",
    }
    return render(request, "admin/global_search.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def tasks(request: HttpRequest):
    User = get_user_model()
    selected_view = request.GET.get("view", "mine")
    if selected_view != "all":
        selected_view = "mine"

    if request.method == "POST":
        action = request.POST.get("action", "create")
        if action == "create":
            title = request.POST.get("title", "").strip()
            assigned_to = User.objects.filter(pk=request.POST.get("assigned_to"), is_active=True).first()
            if not title or not assigned_to:
                messages.error(request, "Add a task name and choose who should handle it.")
            else:
                priority = request.POST.get("priority", "NORMAL")
                if priority not in dict(PortalTask.PRIORITY_CHOICES):
                    priority = "NORMAL"
                task = PortalTask.objects.create(
                    title=title,
                    details=request.POST.get("details", "").strip(),
                    assigned_to=assigned_to,
                    created_by=request.user,
                    priority=priority,
                    due_date=request.POST.get("due_date") or None,
                )
                if priority == "URGENT" and getattr(task, "_urgent_email_sent", False):
                    messages.success(request, f"Urgent task assigned and emailed to {assigned_to.email}.")
                elif priority == "URGENT" and not assigned_to.email:
                    messages.warning(
                        request,
                        f"Urgent task assigned to {assigned_to.get_username()}, but that user has no email address.",
                    )
                elif priority == "URGENT":
                    messages.warning(
                        request,
                        "Urgent task assigned, but the email could not be delivered. Check the mail settings in Render.",
                    )
                else:
                    messages.success(request, f"Task assigned to {assigned_to.get_username()}.")
                return redirect("tasks")
        else:
            task = get_object_or_404(PortalTask, pk=request.POST.get("task_id"))
            allowed = request.user in (task.assigned_to, task.created_by) or request.user.is_staff
            status = request.POST.get("status", "")
            if not allowed:
                messages.error(request, "Only the assignee or creator can update this task.")
            elif status in dict(PortalTask.STATUS_CHOICES):
                task.status = status
                task.save(update_fields=["status", "updated_at"])
                messages.success(request, "Task updated.")
            return redirect(f"{reverse('tasks')}?view={selected_view}")

    task_rows = PortalTask.objects.select_related("assigned_to", "created_by")
    if selected_view == "mine":
        task_rows = task_rows.filter(assigned_to=request.user)
    return render(
        request,
        "tasks.html",
        {
            "task_rows": task_rows,
            "users": User.objects.filter(is_active=True).order_by("username"),
            "selected_view": selected_view,
            "open_task_count": PortalTask.objects.filter(assigned_to=request.user).exclude(status="DONE").count(),
        },
    )


@login_required
def stores_dashboard(request: HttpRequest):
    stores = list(
        Store.objects.annotate(
            active_listing_count=Count("listings", filter=Q(listings__status="ACTIVE"), distinct=True),
            sale_count=Count("sales", distinct=True),
        ).order_by("-active", "store_type", "name")
    )
    item_totals = {
        row["sale__store_id"]: row["total"] or Decimal("0")
        for row in SaleItem.objects.filter(sale__store__isnull=False)
        .values("sale__store_id")
        .annotate(total=Sum("sold_price"))
    }
    tube_totals = {
        row["sale__store_id"]: row["total"] or Decimal("0")
        for row in SaleTube.objects.filter(sale__store__isnull=False)
        .values("sale__store_id")
        .annotate(total=Sum("sold_price"))
    }
    for store in stores:
        store.gross_sales = item_totals.get(store.id, Decimal("0")) + tube_totals.get(store.id, Decimal("0"))
    return render(
        request,
        "stores.html",
        {
            "stores": stores,
            "store_types": Store.TYPE_CHOICES,
            "active_store_count": sum(1 for store in stores if store.active),
            "active_listing_count": sum(store.active_listing_count for store in stores),
            "gross_sales": sum((store.gross_sales for store in stores), Decimal("0")),
        },
    )


@login_required
@require_http_methods(["POST"])
def store_create(request: HttpRequest):
    name = (request.POST.get("name") or "").strip()
    store_type = (request.POST.get("store_type") or "DIRECT").strip().upper()
    if not name:
        messages.warning(request, "Enter a store or show name.")
        return redirect("stores_dashboard")
    if store_type not in dict(Store.TYPE_CHOICES):
        store_type = "OTHER"
    if Store.objects.filter(name__iexact=name).exists():
        messages.warning(request, "A store with that name already exists.")
        return redirect("stores_dashboard")
    location_name = (request.POST.get("location") or "").strip()
    location = Location.objects.get_or_create(name=location_name)[0] if location_name else None
    event_start = parse_date(request.POST.get("event_start") or "")
    event_end = parse_date(request.POST.get("event_end") or "")
    if event_start and event_end and event_end < event_start:
        messages.warning(request, "The end date must be on or after the start date.")
        return redirect("stores_dashboard")
    store = Store.objects.create(
        name=name,
        store_type=store_type,
        external_account_id=(request.POST.get("external_account_id") or "").strip(),
        marketplace_url=(request.POST.get("marketplace_url") or "").strip(),
        location=location,
        event_start=event_start,
        event_end=event_end,
        notes=(request.POST.get("notes") or "").strip(),
    )
    messages.success(request, f"Created {store.name}.")
    return redirect("store_detail", store_slug=store.slug)


@login_required
def store_detail(request: HttpRequest, store_slug: str):
    store = get_object_or_404(Store, slug=store_slug)
    selected_status = (request.GET.get("status") or "").strip().upper()
    listings = store.listings.select_related("item", "tube", "product").order_by("status", "-updated_at")
    if selected_status in dict(StoreListing.STATUS_CHOICES):
        listings = listings.filter(status=selected_status)
    sales = list(store.sales.prefetch_related("lines", "tube_lines").order_by("-created_at")[:50])
    for sale in sales:
        sale.gross_total = sum((line.sold_price or Decimal("0") for line in sale.lines.all()), Decimal("0")) + sum(
            (line.sold_price or Decimal("0") for line in sale.tube_lines.all()), Decimal("0")
        )
        sale.net_total = sale.gross_total + sale.shipping_charged + sale.sales_tax - sale.marketplace_fees
    return render(
        request,
        "store_detail.html",
        {
            "store": store,
            "listings": listings[:500],
            "sales": sales,
            "selected_status": selected_status,
            "listing_statuses": StoreListing.STATUS_CHOICES,
            "listing_types": LISTING_TYPE_CHOICES,
            "store_types": Store.TYPE_CHOICES,
        },
    )


@login_required
@require_http_methods(["POST"])
def store_update(request: HttpRequest, store_slug: str):
    store = get_object_or_404(Store, slug=store_slug)
    name = (request.POST.get("name") or store.name).strip()
    if Store.objects.exclude(pk=store.pk).filter(name__iexact=name).exists():
        messages.warning(request, "Another store already uses that name.")
        return redirect("store_detail", store_slug=store.slug)
    event_start = parse_date(request.POST.get("event_start") or "")
    event_end = parse_date(request.POST.get("event_end") or "")
    if event_start and event_end and event_end < event_start:
        messages.warning(request, "The end date must be on or after the start date.")
        return redirect("store_detail", store_slug=store.slug)
    store.name = name
    store_type = (request.POST.get("store_type") or store.store_type).strip().upper()
    if store_type in dict(Store.TYPE_CHOICES):
        store.store_type = store_type
    store.active = request.POST.get("active") == "1"
    store.external_account_id = (request.POST.get("external_account_id") or "").strip()
    store.marketplace_url = (request.POST.get("marketplace_url") or "").strip()
    location_name = (request.POST.get("location") or "").strip()
    store.location = Location.objects.get_or_create(name=location_name)[0] if location_name else None
    store.event_start = event_start
    store.event_end = event_end
    store.notes = (request.POST.get("notes") or "").strip()
    store.save()
    messages.success(request, f"Updated {store.name}.")
    return redirect("store_detail", store_slug=store.slug)


@login_required
@require_http_methods(["POST"])
def store_add_listings(request: HttpRequest, store_slug: str):
    store = get_object_or_404(Store, slug=store_slug, active=True)
    raw_codes = request.POST.get("codes") or ""
    codes = [code for code in re.split(r"[\s,]+", raw_codes) if code]
    added, updated, warnings = _list_codes_in_store(store, codes)
    if added or updated:
        messages.success(request, f"Listed {added} new and updated {updated} existing record(s).")
    for warning in warnings:
        messages.warning(request, warning)
    if not codes:
        messages.warning(request, "Enter or scan at least one inventory ID or SKU.")
    return redirect("store_detail", store_slug=store.slug)


@login_required
@require_http_methods(["POST"])
def store_listing_update(request: HttpRequest, store_slug: str, listing_id: int):
    store = get_object_or_404(Store, slug=store_slug)
    listing = get_object_or_404(StoreListing, pk=listing_id, store=store)
    status = (request.POST.get("status") or listing.status).strip().upper()
    listing_type = (request.POST.get("listing_type") or listing.listing_type).strip().upper()
    if status in dict(StoreListing.STATUS_CHOICES):
        listing.status = status
    if listing_type in dict(LISTING_TYPE_CHOICES):
        listing.listing_type = listing_type
    listing.price = _money_value(request.POST.get("price"), default=None)
    quantity = (request.POST.get("quantity") or "").strip()
    if quantity.isdigit() and int(quantity) > 0:
        listing.quantity = int(quantity)
    listing.channel_sku = (request.POST.get("channel_sku") or listing.record_code).strip()
    listing.external_listing_id = (request.POST.get("external_listing_id") or "").strip()
    listing.save()
    messages.success(request, f"Updated {listing.record_code} in {store.name}.")
    return redirect("store_detail", store_slug=store.slug)


@login_required
def inventory_master_list(request: HttpRequest):
    query = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    holder = (request.GET.get("holder") or "").strip()
    category = (request.GET.get("category") or "all").strip().lower()
    workflow = (request.GET.get("workflow") or "inventory").strip().lower()
    if category not in {"all", "numismatic", "raw", "tubes", "products"}:
        category = "all"
    if workflow not in {"inventory", "prep", "returns"}:
        workflow = "inventory"

    items = InventoryItem.objects.select_related("location").order_by("-created_at", "internal_id")
    tubes = Container.objects.order_by("-created_at", "internal_id")
    products = Product.objects.select_related("location").order_by("name", "internal_id")

    if workflow == "prep":
        items = items.filter(status="PREP_GRADING")
        tubes = tubes.filter(status="PREP_GRADING")
        products = products.none()
    elif workflow == "returns":
        items = items.filter(status="RETURN_PENDING")
        tubes = tubes.filter(status="RETURN_PENDING")
        products = products.none()

    if category == "numismatic":
        items = items.exclude(holder__iexact="RAW")
    elif category == "raw":
        items = items.filter(holder__iexact="RAW")

    if query:
        items = items.filter(
            Q(internal_id__icontains=query)
            | Q(date_mm__icontains=query)
            | Q(denomination__icontains=query)
            | Q(series__icontains=query)
            | Q(variety__icontains=query)
            | Q(holder__icontains=query)
            | Q(grade_text__icontains=query)
            | Q(cert_number__icontains=query)
            | Q(notes__icontains=query)
        )
        tubes = tubes.filter(
            Q(internal_id__icontains=query)
            | Q(date_mm__icontains=query)
            | Q(denomination__icontains=query)
            | Q(series__icontains=query)
            | Q(label_text__icontains=query)
            | Q(notes__icontains=query)
        )
        products = products.filter(
            Q(internal_id__icontains=query)
            | Q(name__icontains=query)
            | Q(sku__icontains=query)
            | Q(notes__icontains=query)
        )
    if status:
        items = items.filter(status=status)
        if status in dict(Container._meta.get_field("status").choices):
            tubes = tubes.filter(status=status)
    if holder:
        items = items.filter(holder__iexact=holder)

    sold_tube_ids = set(SaleTube.objects.values_list("tube_id", flat=True))
    tube_rows = [
        {
            "tube": tube,
            "status": "Sold" if tube.id in sold_tube_ids else tube.get_status_display(),
            "location": "",
        }
        for tube in tubes[:250]
    ]
    product_rows = list(products[:250])
    items = items[:250]
    holders = (
        InventoryItem.objects.exclude(holder="")
        .order_by("holder")
        .values_list("holder", flat=True)
        .distinct()
    )
    category_tabs = [
        ("all", "All Inventory"),
        ("numismatic", "Numismatic"),
        ("raw", "Raw"),
        ("tubes", "Tubes"),
    ]
    if workflow == "inventory":
        category_tabs.append(("products", "Products"))
    return render(
        request,
        "inventory_master_list.html",
        {
            "items": items,
            "tube_rows": tube_rows,
            "products": product_rows,
            "query": query,
            "selected_category": category,
            "selected_status": status,
            "selected_holder": holder,
            "selected_workflow": workflow,
            "workspace_title": {"inventory": "Master Inventory", "prep": "Preparation for Grading", "returns": "Returns to Seller"}[workflow],
            "category_tabs": category_tabs,
            "status_choices": InventoryItem.STATUS_CHOICES,
            "status_tabs": [("", "All")] + list(InventoryItem.STATUS_CHOICES),
            "holders": holders,
            "submissions": _submission_stable_queryset().order_by("-created_at", "internal_id"),
            "stores": Store.objects.filter(active=True).order_by("store_type", "name"),
        },
    )


@login_required
def incoming_inventory(request: HttpRequest):
    batches = (
        IncomingInventoryBatch.objects.annotate(line_count=Count("lines"))
        .order_by("-created_at")[:25]
    )
    return render(request, "incoming_inventory.html", {"batches": batches})


@login_required
@require_http_methods(["POST"])
def incoming_inventory_upload(request: HttpRequest):
    invoice = request.FILES.get("invoice")
    if not invoice:
        messages.warning(request, "Choose an invoice file first.")
        return redirect("incoming_inventory")

    title = (request.POST.get("title") or invoice.name).strip()
    vendor = (request.POST.get("vendor") or "").strip()
    invoice_number = (request.POST.get("invoice_number") or "").strip()
    auto_import_ready = request.POST.get("auto_import_ready") == "on"
    batch = IncomingInventoryBatch.objects.create(
        title=title,
        vendor=vendor,
        invoice_number=invoice_number,
        source_file=invoice,
    )

    text, rows, notes = parse_invoice_file(batch.source_file)
    batch.source_text = text
    batch.parser_notes = notes
    batch.parser_status = "PARSED" if rows else "NEEDS_REVIEW"
    batch.save(update_fields=["source_text", "parser_notes", "parser_status"])

    for row in rows:
        IncomingInventoryLine.objects.create(batch=batch, **row)

    imported_count = _import_ready_incoming_lines(batch) if auto_import_ready else 0
    if imported_count:
        batch.parser_status = "IMPORTED"
        batch.save(update_fields=["parser_status"])

    if rows:
        message = f"Found {len(rows)} possible coin row(s)."
        if imported_count:
            message += f" Imported {imported_count} ready row(s) into inventory."
        else:
            message += " Review them before importing."
        messages.success(request, message)
    else:
        messages.warning(request, "I could not confidently find coin rows. You can add rows manually on the review screen.")
    return redirect("incoming_inventory_batch", batch_id=batch.id)


@login_required
def incoming_inventory_batch(request: HttpRequest, batch_id: int):
    batch = get_object_or_404(
        IncomingInventoryBatch.objects.prefetch_related("lines__imported_item"),
        pk=batch_id,
    )
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save":
            _save_incoming_lines(request, batch)
            batch.parser_status = "REVIEWED"
            batch.save(update_fields=["parser_status"])
            messages.success(request, "Incoming rows saved.")
            return redirect("incoming_inventory_batch", batch_id=batch.id)
        if action == "import":
            _save_incoming_lines(request, batch)
            imported_count = _import_incoming_lines(request, batch)
            if imported_count:
                batch.parser_status = "IMPORTED"
                batch.save(update_fields=["parser_status"])
                messages.success(request, f"Imported {imported_count} coin(s) into inventory.")
            else:
                messages.warning(request, "No selected rows were ready to import.")
            return redirect("incoming_inventory_batch", batch_id=batch.id)

    return render(request, "incoming_inventory_batch.html", {"batch": batch})


def _save_incoming_lines(request: HttpRequest, batch: IncomingInventoryBatch) -> None:
    for line in batch.lines.all():
        prefix = f"line_{line.id}_"
        line.raw_description = (request.POST.get(prefix + "raw_description") or "").strip()
        line.date_mm = (request.POST.get(prefix + "date_mm") or "").strip()
        line.denomination = (request.POST.get(prefix + "denomination") or "").strip()
        line.series = (request.POST.get(prefix + "series") or "").strip()
        line.variety = (request.POST.get(prefix + "variety") or "").strip()
        line.holder = (request.POST.get(prefix + "holder") or "").strip().upper()
        line.grade_text = (request.POST.get(prefix + "grade_text") or "").strip()
        line.cert_number = (request.POST.get(prefix + "cert_number") or "").strip()
        line.ask_price = _decimal_from_post(request.POST.get(prefix + "ask_price"))
        line.cost_basis = _decimal_from_post(request.POST.get(prefix + "cost_basis"))
        line.source = (request.POST.get(prefix + "source") or batch.vendor or "").strip()
        line.needs_review = not bool(line.date_mm and line.denomination and line.series)
        line.save()


def _import_incoming_lines(request: HttpRequest, batch: IncomingInventoryBatch) -> int:
    imported_count = 0
    selected_ids = {
        int(value)
        for value in request.POST.getlist("selected_lines")
        if value.isdigit()
    }
    for line in batch.lines.filter(id__in=selected_ids, imported_item__isnull=True):
        if line.needs_review:
            continue
        item = InventoryItem.objects.create(
            date_mm=line.date_mm,
            denomination=line.denomination,
            series=line.series,
            variety=line.variety,
            holder=line.holder,
            grade_text=line.grade_text,
            cert_number=line.cert_number,
            ask_price=line.ask_price,
            listing_type=line.listing_type,
            cost_basis=line.cost_basis,
            source=line.source or batch.vendor,
            notes=f"Imported from incoming batch {batch.id}. {line.raw_description}".strip(),
        )
        line.imported_item = item
        line.save(update_fields=["imported_item"])
        imported_count += 1
    return imported_count


def _import_ready_incoming_lines(batch: IncomingInventoryBatch) -> int:
    imported_count = 0
    for line in batch.lines.filter(needs_review=False, imported_item__isnull=True):
        item = InventoryItem.objects.create(
            date_mm=line.date_mm,
            denomination=line.denomination,
            series=line.series,
            variety=line.variety,
            holder=line.holder,
            grade_text=line.grade_text,
            cert_number=line.cert_number,
            ask_price=line.ask_price,
            listing_type=line.listing_type,
            cost_basis=line.cost_basis,
            source=line.source or batch.vendor,
            notes=f"Imported from incoming batch {batch.id}. {line.raw_description}".strip(),
        )
        line.imported_item = item
        line.save(update_fields=["imported_item"])
        imported_count += 1
    return imported_count


def _decimal_from_post(value):
    value = (value or "").replace("$", "").replace(",", "").strip()
    if not value:
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


@login_required
@require_http_methods(["GET", "POST"])
def active_submissions(request: HttpRequest):
    if request.method == "POST":
        service = (request.POST.get("service") or "").strip().upper()
        if service not in dict(Submission.SERVICE_CHOICES):
            messages.warning(request, "Choose a grading service.")
            return redirect("active_submissions")
        submission = Submission.objects.create(
            service=service,
            notes=(request.POST.get("notes") or "").strip(),
        )
        messages.success(request, f"Created {submission.internal_id}. Add its items below.")
        return redirect("submission_packet", submission_id=submission.id)

    selected_view = (request.GET.get("view") or "all").strip().lower()
    if selected_view not in {"all", "active", "complete"}:
        selected_view = "all"
    submissions = (
        _submission_stable_queryset()
        .annotate(
            coin_count=Count("lines", distinct=True),
            tube_count=Count("tube_lines", distinct=True),
        )
        .order_by("-created_at", "internal_id")
    )
    if selected_view == "active":
        submissions = submissions.filter(status__in=ACTIVE_SUBMISSION_STATUSES)
    elif selected_view == "complete":
        submissions = submissions.exclude(status__in=ACTIVE_SUBMISSION_STATUSES)
    return render(
        request,
        "active_submissions.html",
        {
            "submissions": submissions,
            "active_statuses": sorted(ACTIVE_SUBMISSION_STATUSES),
            "selected_view": selected_view,
        },
    )


@login_required
@require_http_methods(["POST"])
def inventory_bulk_move(request: HttpRequest):
    selections = request.POST.getlist("selected_records")
    action = (request.POST.get("bulk_action") or "").strip()
    if not selections:
        messages.warning(request, "Select at least one inventory record first.")
        return redirect("inventory_master_list")

    item_codes = [value.split(":", 1)[1] for value in selections if value.startswith("item:")]
    tube_codes = [value.split(":", 1)[1] for value in selections if value.startswith("tube:")]
    product_codes = [value.split(":", 1)[1] for value in selections if value.startswith("product:")]
    workflow_note = (request.POST.get("workflow_note") or "").strip()

    if action in {"prep", "return", "inventory"}:
        target_status = {"prep": "PREP_GRADING", "return": "RETURN_PENDING", "inventory": "IN_STOCK"}[action]
        items = list(InventoryItem.objects.filter(internal_id__in=item_codes).exclude(status="SOLD"))
        tubes = list(Container.objects.filter(internal_id__in=tube_codes).exclude(status="SOLD"))
        moved = 0
        with transaction.atomic():
            for item in items:
                if SubmissionItem.objects.filter(item=item, submission__status__in=ACTIVE_SUBMISSION_STATUSES).exclude(
                    submission__status="PREPARED"
                ).exists():
                    messages.warning(request, f"{item.internal_id} is on an active submission and was not moved.")
                    continue
                SubmissionItem.objects.filter(item=item, submission__status="PREPARED").delete()
                item.status = target_status
                if workflow_note:
                    item.notes = (item.notes + "\n" + workflow_note).strip()
                item.save(update_fields=["status", "notes"])
                if action in {"prep", "return"}:
                    _close_store_listings_after_sale(item=item)
                moved += 1
            for tube in tubes:
                if SubmissionTube.objects.filter(tube=tube, submission__status__in=ACTIVE_SUBMISSION_STATUSES).exclude(
                    submission__status="PREPARED"
                ).exists():
                    messages.warning(request, f"{tube.internal_id} is on an active submission and was not moved.")
                    continue
                SubmissionTube.objects.filter(tube=tube, submission__status="PREPARED").delete()
                tube.status = target_status
                if workflow_note:
                    tube.notes = (tube.notes + "\n" + workflow_note).strip()
                tube.save(update_fields=["status", "notes"])
                if action in {"prep", "return"}:
                    _close_store_listings_after_sale(tube=tube)
                moved += 1
        destination = {"prep": "Preparation for Grading", "return": "Returns to Seller", "inventory": "Inventory"}[action]
        messages.success(request, f"Moved {moved} selected record(s) to {destination}.")
        return redirect(f"{reverse('inventory_master_list')}?workflow={ {'prep': 'prep', 'return': 'returns', 'inventory': 'inventory'}[action] }")

    if action == "labels":
        items_by_code = InventoryItem.objects.in_bulk(item_codes, field_name="internal_id")
        tubes_by_code = Container.objects.in_bulk(tube_codes, field_name="internal_id")
        items = [items_by_code[code] for code in item_codes if code in items_by_code]
        tubes = [tubes_by_code[code] for code in tube_codes if code in tubes_by_code]
        if not items and not tubes:
            messages.warning(request, "No matching inventory records were found.")
            return redirect("inventory_master_list")
        return inventory_labels_pdf_response(items, tubes)

    if action == "sale":
        batch = request.session.get("sale_batch", [])
        if not isinstance(batch, list):
            batch = []
        valid_items = InventoryItem.objects.filter(
            internal_id__in=item_codes,
            status__in=SELLABLE_STATUSES,
        ).values_list("internal_id", flat=True)
        valid_tubes = Container.objects.filter(internal_id__in=tube_codes, status__in=SELLABLE_STATUSES).values_list("internal_id", flat=True)
        added_codes = list(valid_items) + list(valid_tubes)
        for code in added_codes:
            if code not in batch:
                batch.append(code)
        request.session["sale_batch"] = batch
        request.session.modified = True
        messages.success(request, f"Added {len(added_codes)} selected record(s) to the sale batch.")
        return redirect("sale_batch")

    if action == "submission":
        submission_id = (request.POST.get("submission_id") or "").strip()
        if not submission_id.isdigit():
            messages.warning(request, "Choose a submission before adding the selected records.")
            return redirect("inventory_master_list")
        submission = get_object_or_404(
            _submission_stable_queryset(),
            pk=submission_id,
        )
        added, warnings = _add_codes_to_submission(submission, item_codes + tube_codes)
        if added:
            messages.success(request, f"Added {added} selected record(s) to {submission.internal_id}.")
        for warning in warnings:
            messages.warning(request, warning)
        return redirect("submission_packet", submission_id=submission.id)

    if action == "store":
        store_id = (request.POST.get("store_id") or "").strip()
        store = Store.objects.filter(pk=store_id, active=True).first() if store_id.isdigit() else None
        if not store:
            messages.warning(request, "Choose a store before listing the selected records.")
            return redirect("inventory_master_list")
        added, updated, warnings = _list_codes_in_store(store, item_codes + tube_codes + product_codes)
        if added or updated:
            messages.success(request, f"Listed {added} new and updated {updated} existing record(s) in {store.name}.")
        for warning in warnings:
            messages.warning(request, warning)
        return redirect("store_detail", store_slug=store.slug)

    messages.warning(request, "Choose where to move the selected records.")
    return redirect("inventory_master_list")

@login_required
def scan(request: HttpRequest):
    # Simple scan box: scan code -> redirect to record
    if request.method == "POST":
        code = (request.POST.get("code") or "").strip()
        if code.upper().startswith("TUBE-"):
            return redirect("tube_by_code", code=code.upper())
        if code.upper().startswith(ITEM_PREFIXES):
            return redirect("item_by_code", code=code.upper())
        # Allow scanning raw numeric and treating it as internal id
        return render(
            request,
            "scan.html",
            {"error": "Code not recognized. Use ID-###### or TUBE-######."},
        )
    return render(request, "scan.html")

@login_required
def item_by_code(request: HttpRequest, code: str):
    item = get_object_or_404(InventoryItem, internal_id=code.upper())
    return render(request, "item.html", {"item": item})

@login_required
def tube_by_code(request: HttpRequest, code: str):
    try:
        _ensure_container_table_shape()
    except DatabaseError:
        pass
    tube = get_object_or_404(Container, internal_id=code.upper())
    return render(request, "tube.html", {"tube": tube})

@login_required
def sale_start(request: HttpRequest):
    # starts a sale batch in session
    request.session["sale_batch"] = []
    request.session.modified = True
    return redirect("sale_batch")

@login_required
@require_http_methods(["POST"])
def sale_add_scan(request: HttpRequest):
    raw_code = request.POST.get("code") or ""
    code_type, code = _resolve_sale_scan_code(raw_code)
    batch = request.session.get("sale_batch", [])
    if not isinstance(batch, list):
        batch = []
    if code_type == "item" and code:
        try:
            item = InventoryItem.objects.get(internal_id=code)
        except InventoryItem.DoesNotExist:
            messages.warning(request, f"{code} was not found.")
        else:
            if item.status not in SELLABLE_STATUSES:
                messages.warning(request, f"{code} is {item.get_status_display()} and cannot be added to a sale.")
            elif code not in batch:
                batch.append(code)
    elif code_type == "tube" and code:
        tube = Container.objects.filter(internal_id=code).first()
        if not tube:
            messages.warning(request, f"{code} was not found.")
        elif tube.status not in SELLABLE_STATUSES:
            messages.warning(request, f"{code} is {tube.get_status_display()} and cannot be added to a sale.")
        elif code not in batch:
            batch.append(code)
    else:
        cleaned_code = _clean_scan_code(raw_code)
        if cleaned_code:
            messages.warning(request, f"{cleaned_code} was not found.")
    request.session["sale_batch"] = batch
    request.session.modified = True
    return redirect("sale_batch")


@login_required
@require_http_methods(["POST"])
def sale_remove_scan(request: HttpRequest):
    raw_code = request.POST.get("code") or ""
    code_type, code = _resolve_sale_scan_code(raw_code)
    if not code:
        code = _clean_scan_code(raw_code)
    batch = request.session.get("sale_batch", [])
    if not isinstance(batch, list):
        batch = []
    if code in batch:
        batch.remove(code)
        messages.success(request, f"Removed {code} from the sale batch.")
    elif code:
        messages.warning(request, f"{code} was not in the sale batch.")
    request.session["sale_batch"] = batch
    request.session.modified = True
    return redirect("sale_batch")


@login_required
def sale_batch(request: HttpRequest):
    try:
        _ensure_container_table_shape()
    except DatabaseError:
        pass
    batch = request.session.get("sale_batch", [])
    items = []
    tubes = []
    for code in batch:
        if code.startswith(ITEM_PREFIXES):
            try:
                items.append(InventoryItem.objects.get(internal_id=code))
            except InventoryItem.DoesNotExist:
                pass
        elif code.startswith("TUBE-"):
            try:
                tubes.append(Container.objects.get(internal_id=code))
            except Container.DoesNotExist:
                pass
    return render(
        request,
        "sale_batch.html",
        {"items": items, "tubes": tubes, "stores": Store.objects.filter(active=True)},
    )

@login_required
@require_http_methods(["POST"])
def sale_complete(request: HttpRequest):
    _ensure_sale_tube_table()
    try:
        _ensure_container_table_shape()
    except DatabaseError:
        pass
    store_id = (request.POST.get("store_id") or "").strip()
    store = Store.objects.filter(pk=store_id, active=True).first() if store_id.isdigit() else None
    venue = (request.POST.get("venue") or "").strip() or (store.name if store else "")
    sale = Sale.objects.create(
        venue=venue,
        store=store,
        external_order_id=(request.POST.get("external_order_id") or "").strip(),
        marketplace_fees=_money_value(request.POST.get("marketplace_fees")),
        shipping_charged=_money_value(request.POST.get("shipping_charged")),
        sales_tax=_money_value(request.POST.get("sales_tax")),
    )

    # Items
    batch = request.session.get("sale_batch", [])
    for code in batch:
        if code.startswith(ITEM_PREFIXES):
            try:
                item = InventoryItem.objects.get(internal_id=code)
            except InventoryItem.DoesNotExist:
                continue
            if item.status not in SELLABLE_STATUSES:
                messages.warning(request, f"{code} is {item.get_status_display()} and was not sold.")
                continue
            sold_price = _sale_price_from_request(request, code, item.ask_price)
            SaleItem.objects.create(sale=sale, item=item, sold_price=sold_price)
            item.status = "SOLD"
            item.save(update_fields=["status"])
            _close_store_listings_after_sale(item=item, sold_store=store)
        elif code.startswith("TUBE-"):
            try:
                tube = Container.objects.get(internal_id=code)
            except Container.DoesNotExist:
                continue
            sold_price = _sale_price_from_request(request, code, tube.ask_price)
            if tube.status not in SELLABLE_STATUSES:
                messages.warning(request, f"{code} is {tube.get_status_display()} and was not sold.")
                continue
            SaleTube.objects.create(sale=sale, tube=tube, sold_price=sold_price)
            tube.status = "SOLD"
            tube.save(update_fields=["status"])
            _close_store_listings_after_sale(tube=tube, sold_store=store)

    request.session["sale_batch"] = []
    request.session.modified = True
    return redirect("sale_invoice_pdf", sale_id=sale.pk)


@login_required
def sale_invoice_pdf(request: HttpRequest, sale_id: int):
    _ensure_sale_tube_table()
    try:
        _ensure_container_table_shape()
    except DatabaseError:
        pass
    sale = get_object_or_404(Sale, pk=sale_id)
    items = list(sale.lines.select_related("item").order_by("id"))
    tubes = list(sale.tube_lines.select_related("tube").order_by("id"))
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    width, height = letter
    margin = 0.55 * inch
    y = height - margin

    def money(value) -> str:
        return f"${Decimal(value or 0):,.2f}"

    def draw_header() -> None:
        nonlocal y
        c.setFont("Helvetica-Bold", 16)
        c.drawString(margin, y, INVOICE_BUSINESS_NAME)
        c.setFont("Helvetica", 9)
        for index, line in enumerate(INVOICE_BUSINESS_ADDRESS_LINES, start=1):
            c.drawString(margin, y - (14 * index), line)
        c.setFont("Helvetica-Bold", 18)
        c.drawRightString(width - margin, y, "Invoice")
        c.setFont("Helvetica", 9)
        c.drawRightString(width - margin, y - 14, sale.internal_id)
        c.drawRightString(width - margin, y - 28, date_format(timezone.localtime(sale.created_at), "M j, Y"))
        if sale.venue:
            c.drawRightString(width - margin, y - 42, sale.venue)
        y -= 76

    def draw_table_header() -> None:
        nonlocal y
        code_x = margin
        desc_x = margin + 1.15 * inch
        cert_x = width - margin - 2.75 * inch
        amount_x = width - margin
        c.setFont("Helvetica-Bold", 9)
        c.drawString(code_x, y, "Code")
        c.drawString(desc_x, y, "Description")
        c.drawString(cert_x, y, "Cert Number")
        c.drawRightString(amount_x, y, "Amount")
        y -= 8
        c.line(margin, y, width - margin, y)
        y -= 14

    def ensure_space() -> None:
        nonlocal y
        if y < margin + 0.7 * inch:
            c.showPage()
            y = height - margin
            draw_table_header()

    draw_header()
    draw_table_header()
    total = Decimal("0.00")
    c.setFont("Helvetica", 9)
    code_x = margin
    desc_x = margin + 1.15 * inch
    cert_x = width - margin - 2.75 * inch
    amount_x = width - margin

    for line in items:
        ensure_space()
        item = line.item
        description = " ".join(part for part in [
            item.date_mm,
            item.denomination,
            item.series,
            item.holder,
            item.grade_text,
        ] if part)
        amount = Decimal(line.sold_price or 0)
        total += amount
        c.drawString(code_x, y, item.internal_id)
        c.drawString(desc_x, y, description[:42])
        c.drawString(cert_x, y, (item.cert_number or "N/A")[:18])
        c.drawRightString(amount_x, y, money(amount))
        y -= 18

    for line in tubes:
        ensure_space()
        tube = line.tube
        amount = Decimal(line.sold_price or 0)
        total += amount
        description = tube.display_label_text() or f"Tube quantity {tube.quantity}"
        c.drawString(code_x, y, tube.internal_id)
        c.drawString(desc_x, y, description[:42])
        c.drawString(cert_x, y, "N/A")
        c.drawRightString(amount_x, y, money(amount))
        y -= 18

    y -= 6
    c.line(width - margin - 2.2 * inch, y, width - margin, y)
    y -= 18
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(width - margin - 0.8 * inch, y, "Total")
    c.drawRightString(width - margin, y, money(total))
    c.showPage()
    c.save()
    buf.seek(0)
    return _label_pdf_response(buf, f"{sale.internal_id}-invoice.pdf")

def _label_pdf_response(buf: BytesIO, filename: str) -> HttpResponse:
    resp = HttpResponse(buf.getvalue(), content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{filename}"'
    return resp


LABEL_WIDTH = 2 * inch
LABEL_HEIGHT = 0.75 * inch
LABEL_MARGIN_X = 0.07 * inch
LABEL_BARCODE_HEIGHT = 0.20 * inch
LABEL_BARCODE_Y = 0.05 * inch
LABEL_BUSINESS_NAME = "SuppliesCorp"


def _draw_fit_text(
    c: canvas.Canvas,
    text: str,
    x: float,
    y: float,
    max_width: float,
    font_name: str,
    max_size: float,
    min_size: float,
) -> None:
    size = max_size
    while size > min_size and c.stringWidth(text, font_name, size) > max_width:
        size -= 0.25
    c.setFont(font_name, size)
    c.drawString(x, y, text)


def _fit_code128(
    value: str,
    max_width: float,
    max_bar_width: float,
    min_bar_width: float,
    bar_height: float = LABEL_BARCODE_HEIGHT,
):
    bar_width = max_bar_width
    while bar_width > min_bar_width:
        barcode = code128.Code128(
            value,
            barHeight=bar_height,
            barWidth=bar_width,
            humanReadable=False,
        )
        if barcode.width <= max_width:
            return barcode
        bar_width -= 0.0004 * inch
    return code128.Code128(
        value,
        barHeight=bar_height,
        barWidth=min_bar_width,
        humanReadable=False,
    )


def _ask_price_label(ask_price, listing_type="FIXED") -> str:
    if listing_type == "AUCTION":
        return f"AUCTION | START ${ask_price:,.2f}" if ask_price is not None else "AUCTION"
    return f"ASK ${ask_price:,.2f}" if ask_price is not None else "ASK $"


@login_required
def label_item_pdf(request: HttpRequest, code: str):

    item = get_object_or_404(InventoryItem, internal_id=code.upper())

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(LABEL_WIDTH, LABEL_HEIGHT))
    _draw_item_label(c, item)
    c.save()
    buf.seek(0)
    return _label_pdf_response(buf, f"{item.internal_id}.pdf")


def _draw_item_label(c: canvas.Canvas, item: InventoryItem) -> None:
    c.setPageSize((LABEL_WIDTH, LABEL_HEIGHT))

    x_margin = LABEL_MARGIN_X
    usable_width = LABEL_WIDTH - (2 * x_margin)
    y_top = 0.61 * inch

    # Line 1: internal id
    _draw_fit_text(c, item.internal_id, x_margin, y_top, usable_width, "Helvetica-Bold", 10.0, 7.0)

    # Line 2: details
    details = []
    if item.date_mm:
        details.append(item.date_mm)
    if item.denomination:
        details.append(item.denomination)
    if item.holder:
        details.append(item.holder)
    if item.grade_text:
        details.append(item.grade_text)
    if item.cacg_holder:
        details.append("CACG")
    elif item.cac_sticker:
        details.append("CAC")

    line2 = " | ".join(details)
    _draw_fit_text(c, line2, x_margin, y_top - 0.12 * inch, usable_width, "Helvetica-Bold", 6.5, 5.0)

    _draw_fit_text(c, _ask_price_label(item.ask_price, item.listing_type), x_margin, y_top - 0.225 * inch, usable_width, "Helvetica-Bold", 7.5, 5.5)

    footer = LABEL_BUSINESS_NAME
    if item.cert_number:
        footer = f"{footer} | CERT {item.cert_number}"
    _draw_fit_text(c, footer, x_margin, y_top - 0.325 * inch, usable_width, "Helvetica-Bold", 5.8, 3.5)

    # Barcode
    barcode = _fit_code128(item.internal_id, usable_width, 0.0078 * inch, 0.0045 * inch)
    barcode.drawOn(c, x_margin + ((usable_width - barcode.width) / 2), LABEL_BARCODE_Y)

    c.showPage()


@login_required
def label_tube_pdf(request: HttpRequest, code: str):
    try:
        _ensure_container_table_shape()
    except DatabaseError:
        pass
    tube = get_object_or_404(Container, internal_id=code.upper())
    return tube_labels_pdf_response([tube], f"{tube.internal_id}.pdf")


def _draw_tube_label(c: canvas.Canvas, tube: Container) -> None:
    c.setPageSize((LABEL_WIDTH, LABEL_HEIGHT))

    x_margin = LABEL_MARGIN_X
    usable_width = LABEL_WIDTH - (2 * x_margin)
    y_top = 0.58 * inch

    _draw_fit_text(c, tube.internal_id, x_margin, y_top, usable_width, "Helvetica-Bold", 10, 6.0)

    _draw_fit_text(c, tube.display_label_text(), x_margin, y_top - 0.12 * inch, usable_width, "Helvetica", 5.5, 4.5)

    _draw_fit_text(c, _ask_price_label(tube.ask_price, tube.listing_type), x_margin, y_top - 0.22 * inch, usable_width, "Helvetica-Bold", 6.5, 5.0)

    _draw_fit_text(c, LABEL_BUSINESS_NAME, x_margin, y_top - 0.31 * inch, usable_width, "Helvetica", 4.8, 4.0)

    barcode = _fit_code128(tube.internal_id, usable_width, 0.0078 * inch, 0.0045 * inch)
    barcode.drawOn(c, x_margin + ((usable_width - barcode.width) / 2), LABEL_BARCODE_Y)

    c.showPage()


def _draw_product_label(c: canvas.Canvas, product: Product) -> None:
    c.setPageSize((LABEL_WIDTH, LABEL_HEIGHT))

    x_margin = LABEL_MARGIN_X
    usable_width = LABEL_WIDTH - (2 * x_margin)
    y_top = 0.58 * inch

    _draw_fit_text(c, product.internal_id, x_margin, y_top, usable_width, "Helvetica-Bold", 9.0, 6.0)

    details = product.name
    if product.sku:
        details = f"{details} | {product.sku}"
    if product.quantity is not None:
        details = f"{details} QTY {product.quantity}"
    _draw_fit_text(c, details, x_margin, y_top - 0.12 * inch, usable_width, "Helvetica", 5.5, 4.5)

    _draw_fit_text(c, _ask_price_label(product.unit_price, product.listing_type), x_margin, y_top - 0.22 * inch, usable_width, "Helvetica-Bold", 6.5, 5.0)

    _draw_fit_text(c, LABEL_BUSINESS_NAME, x_margin, y_top - 0.31 * inch, usable_width, "Helvetica", 4.8, 4.0)

    barcode = _fit_code128(product.internal_id, usable_width, 0.0078 * inch, 0.0045 * inch)
    barcode.drawOn(c, x_margin + ((usable_width - barcode.width) / 2), LABEL_BARCODE_Y)

    c.showPage()


def item_labels_pdf_response(items, filename: str = "inventory-labels.pdf") -> HttpResponse:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(LABEL_WIDTH, LABEL_HEIGHT))
    for item in items:
        _draw_item_label(c, item)
    c.save()
    buf.seek(0)
    return _label_pdf_response(buf, filename)


def tube_labels_pdf_response(tubes, filename: str = "tube-labels.pdf") -> HttpResponse:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(LABEL_WIDTH, LABEL_HEIGHT))
    for tube in tubes:
        _draw_tube_label(c, tube)
    c.save()
    buf.seek(0)
    return _label_pdf_response(buf, filename)


def inventory_labels_pdf_response(items, tubes, filename: str = "inventory-labels.pdf") -> HttpResponse:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(LABEL_WIDTH, LABEL_HEIGHT))
    for item in items:
        _draw_item_label(c, item)
    for tube in tubes:
        _draw_tube_label(c, tube)
    c.save()
    buf.seek(0)
    return _label_pdf_response(buf, filename)


def product_labels_pdf_response(products, filename: str = "product-labels.pdf") -> HttpResponse:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(LABEL_WIDTH, LABEL_HEIGHT))
    for product in products:
        _draw_product_label(c, product)
    c.save()
    buf.seek(0)
    return _label_pdf_response(buf, filename)


def _submission_lines(submission: Submission):
    _ensure_submission_item_table_shape()
    return (
        SubmissionItem.objects.filter(submission=submission)
        .select_related("item")
        .order_by("created_at", "id")
    )


def _submission_tubes(submission: Submission):
    _ensure_submission_tube_table()
    return (
        SubmissionTube.objects.filter(submission=submission)
        .select_related("tube")
        .order_by("created_at", "id")
    )


def _item_description(item: InventoryItem) -> str:
    parts = [item.date_mm, item.denomination, item.series, item.variety]
    return " ".join(part for part in parts if part).strip()


def _submission_export_rows(submission: Submission):
    rows = []
    for line in _submission_lines(submission):
        item = line.item
        rows.append(
            {
                "kind": "item",
                "line_id": line.id,
                "quantity": 1,
                "portal_id": item.internal_id,
                "description": _item_description(item),
                "date_mm": item.date_mm,
                "denomination": item.denomination,
                "series": item.series,
                "variety": item.variety,
                "holder": item.holder,
                "grade": item.grade_text,
                "cert_number": item.cert_number,
                "declared_value": line.declared_value or item.cost_basis or item.ask_price or "",
                "notes": item.notes,
                "created_at": line.created_at,
            }
        )
    for line in _submission_tubes(submission):
        tube = line.tube
        rows.append(
            {
                "kind": "tube",
                "line_id": line.id,
                "quantity": tube.quantity,
                "portal_id": tube.internal_id,
                "description": tube.display_label_text(),
                "date_mm": tube.date_mm,
                "denomination": tube.denomination,
                "series": tube.series,
                "variety": "",
                "holder": "Tube",
                "grade": "",
                "cert_number": "",
                "declared_value": line.declared_value or tube.cost_basis or tube.ask_price or "",
                "notes": tube.notes,
                "created_at": line.created_at,
            }
        )
    return sorted(rows, key=lambda row: (row.get("created_at") or timezone.now(), row["line_id"]))


def _submission_stable_queryset():
    return Submission.objects.only(
        "id",
        "internal_id",
        "service",
        "status",
        "created_at",
        "notes",
    )


def _pcgs_submission_number(submission: Submission) -> str:
    return _submission_form_number(submission, "PCGS")


def _submission_form_number(submission: Submission, service: str) -> str:
    seed = f"{service}:{submission.pk}:{submission.internal_id}".encode("utf-8")
    digest = hashlib.sha256(seed).hexdigest()
    return str((int(digest[:12], 16) % 9_000_000) + 1_000_000)


def _active_submission_lines_for_item(item: InventoryItem):
    _ensure_submission_item_table_shape()
    return SubmissionItem.objects.filter(
        item=item,
        submission__status__in=ACTIVE_SUBMISSION_STATUSES,
    ).select_related("submission").only(
        "id",
        "item",
        "submission",
        "submission__id",
        "submission__internal_id",
        "submission__status",
    )


def _submission_rejection_reason(submission: Submission, item: InventoryItem) -> str:
    active_line = (
        _active_submission_lines_for_item(item)
        .exclude(submission=submission)
        .exclude(submission__status="PREPARED")
        .first()
    )
    if active_line:
        return f"{item.internal_id} is already on active submission {active_line.submission.internal_id}."

    if submission.service == "CAC" and item.holder.upper() not in CAC_ALLOWED_HOLDERS:
        return f"{item.internal_id} cannot be added to CAC unless it is already in a PCGS or NGC holder."

    return ""


def _move_prepared_submission_lines_to_submission(submission: Submission, item: InventoryItem) -> bool:
    _ensure_submission_item_table_shape()
    prepared_lines = list(
        SubmissionItem.objects.filter(
            item=item,
            submission__status="PREPARED",
        )
        .exclude(submission=submission)
        .order_by("created_at", "id")
    )
    if not prepared_lines:
        return False

    line_to_move = prepared_lines[0]
    line_to_move.submission = submission
    line_to_move.save(update_fields=["submission"])
    SubmissionItem.objects.filter(pk__in=[line.pk for line in prepared_lines[1:]]).delete()
    return True


@login_required
def submission_packet(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    return render(
        request,
        "submission_packet.html",
        {
            "submission": submission,
            "lines": _submission_lines(submission),
            "rows": _submission_export_rows(submission),
            "other_submissions": _submission_stable_queryset().exclude(pk=submission.id).order_by("-created_at"),
            "status_choices": SUBMISSION_STATUS_CHOICES,
        },
    )


@login_required
@require_http_methods(["POST"])
def submission_update(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(Submission, pk=submission_id)
    status = (request.POST.get("status") or "").strip().upper()
    if status not in SUBMISSION_STATUS_CHOICES:
        messages.warning(request, "Choose a valid submission status.")
        return redirect("submission_packet", submission_id=submission.id)
    submission.status = status
    submission.notes = (request.POST.get("notes") or "").strip()
    submission.save(update_fields=["status", "notes"])
    messages.success(request, f"Updated {submission.internal_id}.")
    return redirect("submission_packet", submission_id=submission.id)


def _add_codes_to_submission(submission: Submission, codes: list[str]) -> tuple[int, list[str]]:
    added = 0
    warnings = []
    seen = set()
    _ensure_submission_tube_table()

    for raw_code in codes:
        code = _clean_scan_code(raw_code)
        if not code or code in seen:
            continue
        seen.add(code)

        if code.startswith("TUBE-"):
            try:
                tube = Container.objects.get(internal_id=code)
            except Container.DoesNotExist:
                warnings.append(f"{code} was not found.")
                continue

            active_line = (
                SubmissionTube.objects.filter(
                    tube=tube,
                    submission__status__in=ACTIVE_SUBMISSION_STATUSES,
                )
                .exclude(submission=submission)
                .exclude(submission__status="PREPARED")
                .select_related("submission")
                .first()
            )
            if active_line:
                warnings.append(
                    f"{code} is already on active submission {active_line.submission.internal_id}."
                )
                continue
            if SubmissionTube.objects.filter(submission=submission, tube=tube).exists():
                warnings.append(f"{code} is already in this submission.")
                continue

            prepared_line = (
                SubmissionTube.objects.filter(tube=tube, submission__status="PREPARED")
                .exclude(submission=submission)
                .order_by("created_at", "id")
                .first()
            )
            if prepared_line:
                prepared_line.submission = submission
                prepared_line.save(update_fields=["submission"])
            else:
                SubmissionTube.objects.create(
                    submission=submission,
                    tube=tube,
                    declared_value=tube.cost_basis or tube.ask_price,
                )
            tube.status = "AT_GRADING"
            tube.save(update_fields=["status"])
            added += 1
            continue

        try:
            item = InventoryItem.objects.get(internal_id=code)
        except InventoryItem.DoesNotExist:
            warnings.append(f"{code} was not found.")
            continue

        rejection_reason = _submission_rejection_reason(submission, item)
        if rejection_reason:
            warnings.append(rejection_reason)
            continue
        if SubmissionItem.objects.filter(submission=submission, item=item).exists():
            warnings.append(f"{code} is already in this submission.")
            continue
        if not _move_prepared_submission_lines_to_submission(submission, item):
            declared_value = item.cost_basis or item.ask_price
            try:
                SubmissionItem.objects.create(
                    submission=submission,
                    item=item,
                    declared_value=declared_value,
                )
            except DatabaseError:
                _force_item_onto_submission(submission, item, declared_value)
        item.status = "AT_GRADING"
        item.save(update_fields=["status"])
        added += 1

    return added, warnings


@login_required
@require_http_methods(["POST"])
def submission_add_scan(request: HttpRequest, submission_id: int):
    try:
        _ensure_submission_table_shape()
    except DatabaseError:
        pass

    try:
        _ensure_submission_item_table_shape()
    except DatabaseError:
        messages.warning(request, "Submission items database setup failed. Please try again after the database finishes updating.")
        return redirect("submission_packet", submission_id=submission_id)

    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    raw_codes = (request.POST.get("codes") or "").replace(",", "\n")
    matched_codes = SUBMISSION_SCAN_CODE_RE.findall(raw_codes)
    if matched_codes:
        codes = [code.upper() for code in matched_codes]
    else:
        codes = [code.strip().upper() for code in raw_codes.splitlines() if code.strip()]

    try:
        added, warnings = _add_codes_to_submission(submission, codes)
    except DatabaseError as exc:
        added, warnings = 0, [f"Items could not be added because of a database issue: {exc}"]
    except Exception as exc:
        code_label = ", ".join(codes) or "Items"
        added, warnings = 0, [f"{code_label} could not be added: {exc}"]

    if added:
        messages.success(request, f"Added {added} coin{'s' if added != 1 else ''} to {submission.internal_id}.")
    for warning in warnings:
        messages.warning(request, warning)
    if not codes:
        messages.warning(request, "Scan or type at least one coin ID.")

    return redirect("submission_packet", submission_id=submission.id)


@login_required
@require_http_methods(["POST"])
def submission_bulk_move(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    selections = request.POST.getlist("selected_lines")
    action = (request.POST.get("bulk_action") or "").strip()
    if not selections:
        messages.warning(request, "Select at least one submission item first.")
        return redirect("submission_packet", submission_id=submission.id)

    item_line_ids = [value.split(":", 1)[1] for value in selections if value.startswith("item:")]
    tube_line_ids = [value.split(":", 1)[1] for value in selections if value.startswith("tube:")]
    item_lines = list(
        SubmissionItem.objects.filter(submission=submission, id__in=item_line_ids).select_related("item")
    )
    tube_lines = list(
        SubmissionTube.objects.filter(submission=submission, id__in=tube_line_ids).select_related("tube")
    )

    if action == "sale":
        batch = request.session.get("sale_batch", [])
        if not isinstance(batch, list):
            batch = []
        for line in item_lines:
            if line.item.internal_id not in batch:
                batch.append(line.item.internal_id)
            if line.item.status == "AT_GRADING":
                line.item.status = "IN_STOCK"
                line.item.save(update_fields=["status"])
        for line in tube_lines:
            if line.tube.internal_id not in batch:
                batch.append(line.tube.internal_id)
            if line.tube.status == "AT_GRADING":
                line.tube.status = "IN_STOCK"
                line.tube.save(update_fields=["status"])
        SubmissionItem.objects.filter(id__in=[line.id for line in item_lines]).delete()
        SubmissionTube.objects.filter(id__in=[line.id for line in tube_lines]).delete()
        request.session["sale_batch"] = batch
        request.session.modified = True
        messages.success(request, f"Moved {len(item_lines) + len(tube_lines)} record(s) to the sale batch.")
        return redirect("sale_batch")

    if action == "submission":
        target_id = (request.POST.get("target_submission_id") or "").strip()
        if not target_id.isdigit():
            messages.warning(request, "Choose the destination submission first.")
            return redirect("submission_packet", submission_id=submission.id)
        target = get_object_or_404(
            _submission_stable_queryset(),
            pk=target_id,
        )
        if target.id == submission.id:
            messages.warning(request, "Choose a different submission.")
            return redirect("submission_packet", submission_id=submission.id)
        moved = 0
        with transaction.atomic():
            for line in item_lines:
                if SubmissionItem.objects.filter(submission=target, item=line.item).exists():
                    line.delete()
                else:
                    line.submission = target
                    line.save(update_fields=["submission"])
                moved += 1
            for line in tube_lines:
                existing = SubmissionTube.objects.filter(submission=target, tube=line.tube).first()
                if existing:
                    line.delete()
                else:
                    line.submission = target
                    line.save(update_fields=["submission"])
                moved += 1
        messages.success(request, f"Moved {moved} record(s) to {target.internal_id}.")
        return redirect("submission_packet", submission_id=target.id)

    if action == "inventory":
        SubmissionItem.objects.filter(id__in=[line.id for line in item_lines]).delete()
        SubmissionTube.objects.filter(id__in=[line.id for line in tube_lines]).delete()
        for line in item_lines:
            if not SubmissionItem.objects.filter(item=line.item).exists() and line.item.status == "AT_GRADING":
                line.item.status = "IN_STOCK"
                line.item.save(update_fields=["status"])
        for line in tube_lines:
            if not SubmissionTube.objects.filter(tube=line.tube).exists() and line.tube.status == "AT_GRADING":
                line.tube.status = "IN_STOCK"
                line.tube.save(update_fields=["status"])
        messages.success(request, f"Returned {len(item_lines) + len(tube_lines)} record(s) to inventory.")
        return redirect("inventory_master_list")

    messages.warning(request, "Choose where to move the selected records.")
    return redirect("submission_packet", submission_id=submission.id)


@login_required
@require_http_methods(["POST"])
def submission_remove_item(request: HttpRequest, submission_id: int, line_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    line = get_object_or_404(SubmissionItem.objects.select_related("item"), pk=line_id, submission=submission)
    item = line.item
    item_code = item.internal_id
    line.delete()

    still_submitted = SubmissionItem.objects.filter(item=item).exists()
    if item.status == "AT_GRADING" and not still_submitted:
        item.status = "IN_STOCK"
        item.save(update_fields=["status"])

    messages.success(request, f"Removed {item_code} from {submission.internal_id}.")
    return redirect("submission_packet", submission_id=submission.id)


@login_required
def submission_packet_csv(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    out = StringIO()
    fieldnames = [
        "portal_id",
        "quantity",
        "description",
        "date_mm",
        "denomination",
        "series",
        "variety",
        "holder",
        "grade",
        "cert_number",
        "declared_value",
        "notes",
    ]
    writer = csv.DictWriter(out, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in _submission_export_rows(submission):
        writer.writerow(row)

    response = HttpResponse(out.getvalue(), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{submission.internal_id}-packet.csv"'
    return response


@login_required
def submission_packet_pdf(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    rows = _submission_export_rows(submission)

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    width, height = letter
    margin = 0.55 * inch
    y = height - margin

    def new_page():
        nonlocal y
        c.showPage()
        y = height - margin

    c.setFont("Helvetica-Bold", 16)
    c.drawString(margin, y, f"Submission Packet: {submission.internal_id}")
    y -= 0.25 * inch
    c.setFont("Helvetica", 10)
    c.drawString(margin, y, f"Service: {submission.service}    Status: {submission.status}    Items: {len(rows)}")
    y -= 0.35 * inch

    headers = ["ID", "Coin", "Holder", "Grade", "Cert", "Value"]
    x_positions = [margin, margin + 1.0 * inch, margin + 3.35 * inch, margin + 4.05 * inch, margin + 4.8 * inch, margin + 5.8 * inch]

    def draw_header():
        nonlocal y
        c.setFont("Helvetica-Bold", 8)
        for label, x in zip(headers, x_positions):
            c.drawString(x, y, label)
        y -= 0.16 * inch
        c.line(margin, y, width - margin, y)
        y -= 0.12 * inch

    draw_header()
    c.setFont("Helvetica", 7.5)
    for row in rows:
        if y < margin + 0.35 * inch:
            new_page()
            draw_header()
            c.setFont("Helvetica", 7.5)
        values = [
            row["portal_id"],
            row["description"][:42],
            row["holder"],
            row["grade"],
            row["cert_number"],
            str(row["declared_value"]),
        ]
        for value, x in zip(values, x_positions):
            c.drawString(x, y, str(value))
        y -= 0.2 * inch

    c.save()
    buf.seek(0)
    return _label_pdf_response(buf, f"{submission.internal_id}-packet.pdf")


def _pcgs_template_path() -> Path:
    return Path(__file__).resolve().parent / "pdf_templates" / "pcgs_show_submission.pdf"


def _submission_template_path(filename: str) -> Path:
    return Path(__file__).resolve().parent / "pdf_templates" / filename


def _format_declared_value(value) -> str:
    if value in ("", None):
        return ""
    try:
        return f"{Decimal(value):.2f}"
    except (InvalidOperation, TypeError, ValueError):
        return str(value)


def _write_pdf_fields(writer: PdfWriter, field_values: dict[str, str]) -> None:
    if "/AcroForm" in writer._root_object:
        writer._root_object["/AcroForm"].update({NameObject("/NeedAppearances"): BooleanObject(True)})

    for page in writer.pages:
        writer.update_page_form_field_values(page, field_values)
        annotations = page.get("/Annots")
        if not annotations:
            continue
        for annotation_ref in annotations.get_object():
            annotation = annotation_ref.get_object()
            field_name = annotation.get("/T")
            if field_name in field_values:
                annotation[NameObject("/V")] = TextStringObject(str(field_values[field_name]))
                if "/AP" in annotation:
                    del annotation["/AP"]


def _draw_pdf_field_values(writer: PdfWriter, field_values: dict[str, str]) -> None:
    for page in writer.pages:
        annotations = page.get("/Annots")
        if not annotations:
            continue

        page_width = float(page.mediabox.width)
        page_height = float(page.mediabox.height)
        overlay_buffer = BytesIO()
        overlay = canvas.Canvas(overlay_buffer, pagesize=(page_width, page_height))
        overlay.setFillColorRGB(0, 0, 0)

        drew_text = False
        for annotation_ref in annotations.get_object():
            annotation = annotation_ref.get_object()
            field_name = annotation.get("/T")
            value = field_values.get(field_name)
            if value in ("", None):
                continue

            rect = annotation.get("/Rect")
            if not rect:
                continue
            x1, y1, x2, y2 = [float(v) for v in rect]
            field_height = max(y2 - y1, 1)
            font_size = min(8.0, max(5.0, field_height - 3.0))
            overlay.setFont("Helvetica", font_size)
            overlay.drawString(x1 + 1.5, y1 + max(1.5, (field_height - font_size) / 2), str(value)[:80])
            drew_text = True

        overlay.save()
        if drew_text:
            overlay_buffer.seek(0)
            page.merge_page(PdfReader(overlay_buffer).pages[0])


@login_required
def submission_pcgs_pdf(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    rows = _submission_export_rows(submission)[:20]

    reader = PdfReader(str(_pcgs_template_path()))
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)

    field_values = {"SubmissionNumber": _pcgs_submission_number(submission)}
    total_declared_value = Decimal("0")
    for index, row in enumerate(rows, start=1):
        declared_value = row["declared_value"]
        if declared_value not in ("", None):
            try:
                total_declared_value += Decimal(declared_value)
            except (InvalidOperation, TypeError, ValueError):
                pass

        field_values.update(
            {
                f"QTY{index}": str(row.get("quantity") or 1),
                f"COIN NUMBER{index}": "",
                f"DATEMINT MARK{index}": row["date_mm"],
                f"DENOM{index}": row["denomination"],
                f"COIN DESCRIPTIONVARIETY{index}": "",
                f"GRADEM_{index}": "",
                f"CERTIFICATION NUMBERM_{index}": "",
                f"DECLARED VALUE REQUIREDM_{index}": _format_declared_value(declared_value),
            }
        )

    field_values["DECLARED VALUE REQUIREDTOTAL DECLARED VALUE"] = _format_declared_value(total_declared_value)
    _write_pdf_fields(writer, field_values)
    _draw_pdf_field_values(writer, field_values)

    buf = BytesIO()
    writer.write(buf)
    buf.seek(0)
    response = HttpResponse(buf.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{submission.internal_id}-pcgs.pdf"'
    return response


@login_required
def submission_ngc_pdf(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    rows = _submission_export_rows(submission)[:14]

    reader = PdfReader(str(_submission_template_path("ngc_submission.pdf")))
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)

    form_number = _submission_form_number(submission, "NGC")
    field_values = {
        "InvoiceNumber": form_number,
        "Invoice Number from NGC Submission": form_number,
        "CustomerNumber": NGC_CUSTOMER_NUMBER,
        "TotalCoins": str(sum(int(row.get("quantity") or 1) for row in rows)),
    }
    total_declared_value = Decimal("0")
    for index, row in enumerate(rows, start=1):
        declared_value = row["declared_value"]
        if declared_value not in ("", None):
            try:
                total_declared_value += Decimal(declared_value)
            except (InvalidOperation, TypeError, ValueError):
                pass

        field_values.update(
            {
                f"Qty {index}": str(row.get("quantity") or 1),
                f"Country {index}": "USA",
                f"Coin Date {index}": row["date_mm"],
                f"Denomination{index}": row["denomination"],
                f"Variety{index}": "",
                f"CrossOver Grade {index}": "",
                f"Certification{index}": "",
                f"Declare Value{index}": _format_declared_value(declared_value),
            }
        )

    field_values["TotalDeclaredValue"] = _format_declared_value(total_declared_value)
    _write_pdf_fields(writer, field_values)
    _draw_pdf_field_values(writer, field_values)

    buf = BytesIO()
    writer.write(buf)
    buf.seek(0)
    response = HttpResponse(buf.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{submission.internal_id}-ngc.pdf"'
    return response


def _fillable_submission_form_response(
    template_filename: str,
    submission: Submission,
    field_values: dict[str, str],
    service: str,
    draw_visible_values: bool = True,
) -> HttpResponse:
    reader = PdfReader(str(_submission_template_path(template_filename)))
    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    _write_pdf_fields(writer, field_values)
    if draw_visible_values:
        _draw_pdf_field_values(writer, field_values)

    buf = BytesIO()
    writer.write(buf)
    buf.seek(0)
    response = HttpResponse(buf.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{submission.internal_id}-{service.lower()}.pdf"'
    return response


def _cac_field_values(submission: Submission, rows: list[dict]) -> dict[str, str]:
    field_values = {
        "shipment_this_submission_number": "1",
        "shipment_total_submissions": "1",
    }
    total_declared_value = Decimal("0")
    for index, row in enumerate(rows[:20], start=1):
        declared_value = row["declared_value"]
        if declared_value not in ("", None):
            try:
                total_declared_value += Decimal(declared_value)
            except (InvalidOperation, TypeError, ValueError):
                pass

        prefix = f"coin_{index:02d}"
        field_values.update(
            {
                f"{prefix}_date": row["date_mm"],
                f"{prefix}_denom": row["denomination"],
                f"{prefix}_ms_pf": "",
                f"{prefix}_grade": row["grade"],
                f"{prefix}_service": row["holder"],
                f"{prefix}_variety": "",
                f"{prefix}_cert_number": "",
                f"{prefix}_declared_value": _format_declared_value(declared_value),
            }
        )
    return field_values


def _cacg_field_values(submission: Submission, rows: list[dict]) -> dict[str, str]:
    field_values = {
        "service_program_us": "Yes",
        "service_type_grading": "Yes",
    }
    for index, row in enumerate(rows[:20], start=1):
        declared_value = row["declared_value"]
        prefix = f"coin_{index:02d}"
        field_values.update(
            {
                f"{prefix}_date": row["date_mm"],
                f"{prefix}_denom": row["denomination"],
                f"{prefix}_description": "",
                f"{prefix}_current_grade": row["grade"],
                f"{prefix}_cert_number": "",
                f"{prefix}_minimum_grade": "",
                f"{prefix}_declared_value": _format_declared_value(declared_value),
            }
        )
    return field_values


@login_required
def submission_cac_pdf(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    rows = _submission_export_rows(submission)
    return _fillable_submission_form_response(
        "cac_stickering_submission.pdf",
        submission,
        _cac_field_values(submission, rows),
        "CAC",
        draw_visible_values=False,
    )


@login_required
def submission_cacg_pdf(request: HttpRequest, submission_id: int):
    submission = get_object_or_404(_submission_stable_queryset(), pk=submission_id)
    rows = _submission_export_rows(submission)
    return _fillable_submission_form_response(
        "cacg_submission.pdf",
        submission,
        _cacg_field_values(submission, rows),
        "CACG",
        draw_visible_values=False,
    )
