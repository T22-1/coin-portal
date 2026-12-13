from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib import messages
import csv
from datetime import datetime, time
from decimal import Decimal
from io import BytesIO, StringIO
import html
import zipfile
import xml.etree.ElementTree as ET
from django.db import connection
from django.db.utils import DatabaseError
from django.db.models import Count, OuterRef, Subquery, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas

from .invoice_parser import parse_invoice_file
from .models import Location, IncomingInventoryBatch, IncomingInventoryLine, InventoryItem, ItemPhoto, TubePhoto, Certification, Submission, SubmissionItem, SubmissionTube, CrackoutEvent, Sale, SaleItem, SaleTube, Container, PortalTask, Product, Store, StoreListing, NumismaticItem, RawItem, Report, _next_code
from .views import ACTIVE_SUBMISSION_STATUSES, _add_codes_to_submission, _ensure_container_table_shape, _list_codes_in_store, item_labels_pdf_response, product_labels_pdf_response, tube_labels_pdf_response


PORTALAPP_ADMIN_ACTIONS_JS = "portalapp/admin_inventory_actions.js"


def _clean_decimal(value):
    value = str(value or "").strip().replace("$", "").replace(",", "")
    if not value:
        return None
    try:
        return Decimal(value)
    except Exception:
        return None


def _clean_int(value, default=0):
    value = str(value or "").strip().replace(",", "")
    if not value:
        return default
    try:
        return int(Decimal(value))
    except Exception:
        return default


def _first_value(row, *names):
    for name in names:
        normalized_name = name.lower().strip()
        if row.get(normalized_name):
            return row[normalized_name]
    return ""


def _bulk_rows_from_upload(uploaded_file):
    filename = uploaded_file.name.lower()
    data = uploaded_file.read()
    uploaded_file.seek(0)
    if filename.endswith(".xlsx"):
        return _xlsx_rows(data)

    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("utf-8", errors="ignore")
    delimiter = "\t" if filename.endswith(".tsv") else ","
    reader = csv.DictReader(StringIO(text), delimiter=delimiter)
    return [
        {str(key or "").strip().lower(): str(value or "").strip() for key, value in row.items()}
        for row in reader
    ]


def _xlsx_rows(data):
    rows = []
    with zipfile.ZipFile(BytesIO(data)) as archive:
        shared_strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for node in shared_root.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"):
                shared_strings.append(node.text or "")
        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in archive.namelist():
            return rows
        root = ET.fromstring(archive.read(sheet_name))

    namespace = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    table = []
    for row in root.findall(".//main:sheetData/main:row", namespace):
        cells = []
        for cell in row.findall("main:c", namespace):
            value_node = cell.find("main:v", namespace)
            inline_node = cell.find("main:is/main:t", namespace)
            if inline_node is not None:
                cells.append(inline_node.text or "")
            elif value_node is None:
                cells.append("")
            elif cell.get("t") == "s":
                index = int(value_node.text or 0)
                cells.append(shared_strings[index] if index < len(shared_strings) else "")
            else:
                cells.append(value_node.text or "")
        table.append(cells)
    if not table:
        return rows

    headers = [str(value).strip().lower() for value in table[0]]
    for values in table[1:]:
        rows.append({header: str(values[index]).strip() if index < len(values) else "" for index, header in enumerate(headers)})
    return rows


def _inventory_fields_from_row(row):
    return {
        "internal_id": _first_value(row, "internal id", "internal_id", "id", "code"),
        "date_mm": _first_value(row, "date / mint mark", "date mint mark", "date/mm", "date_mm", "date", "year"),
        "denomination": _first_value(row, "denomination", "denom"),
        "series": _first_value(row, "series", "type"),
        "holder": _first_value(row, "grading company", "holder", "service", "grading service"),
        "grade_text": _first_value(row, "grade", "grade text", "grade_text"),
        "cert_number": _first_value(row, "cert number", "cert_number", "cert", "cert #"),
        "cac_sticker": _first_value(row, "cac sticker", "cac_sticker").lower() in {"yes", "true", "1", "y"},
        "variety": _first_value(row, "variety", "vam", "overton"),
        "notes": _first_value(row, "notes", "note"),
        "ask_price": _clean_decimal(_first_value(row, "ask price", "ask_price", "ask", "price", "retail")),
        "cost_basis": _clean_decimal(_first_value(row, "cost", "cost basis", "cost_basis", "wholesale", "paid")),
        "source": _first_value(row, "source", "vendor", "dealer"),
    }


def _inventory_fields_from_detected_row(row):
    fields = {
        "internal_id": "",
        "date_mm": str(row.get("date_mm") or "").strip(),
        "denomination": str(row.get("denomination") or "").strip(),
        "series": str(row.get("series") or "").strip(),
        "holder": str(row.get("holder") or "").strip().upper(),
        "grade_text": str(row.get("grade_text") or "").strip(),
        "cert_number": str(row.get("cert_number") or "").strip(),
        "cac_sticker": str(row.get("holder") or "").strip().upper() == "CAC",
        "variety": str(row.get("variety") or "").strip(),
        "notes": str(row.get("raw_description") or "").strip(),
        "ask_price": row.get("ask_price"),
        "cost_basis": row.get("cost_basis"),
        "source": str(row.get("source") or "").strip(),
    }
    if fields["holder"] == "CAC":
        fields["holder"] = ""
    return fields


def _has_inventory_signal(fields):
    return any(fields.get(name) for name in ("date_mm", "denomination", "series", "holder", "grade_text", "cert_number", "notes"))


def _inventory_fields_from_upload(upload):
    exact_rows = [_inventory_fields_from_row(row) for row in _bulk_rows_from_upload(upload)]
    if any(_has_inventory_signal(fields) for fields in exact_rows):
        return exact_rows, ""

    filename = upload.name.lower()
    if not filename.endswith((".csv", ".tsv", ".txt", ".pdf")):
        return exact_rows, ""

    _source_text, detected_rows, notes = parse_invoice_file(upload)
    return [_inventory_fields_from_detected_row(row) for row in detected_rows], notes


def _tube_fields_from_row(row):
    return {
        "internal_id": _first_value(row, "internal id", "internal_id", "id", "code", "tube id", "tube_id"),
        "date_mm": _first_value(row, "date / mint mark", "date mint mark", "date/mm", "date_mm", "date", "year"),
        "denomination": _first_value(row, "denomination", "denom"),
        "series": _first_value(row, "series", "type"),
        "label_text": _first_value(row, "label", "label text", "label_text", "description", "name"),
        "quantity": _clean_int(_first_value(row, "quantity", "qty"), default=1),
        "cost_basis": _clean_decimal(_first_value(row, "cost", "cost basis", "cost_basis", "wholesale", "paid")),
        "ask_price": _clean_decimal(_first_value(row, "ask price", "ask_price", "ask", "price", "retail")),
        "notes": _first_value(row, "notes", "note"),
    }


class PortalBulkActionsMixin:
    class Media:
        js = (PORTALAPP_ADMIN_ACTIONS_JS,)


class AdminBulkMoveMixin:
    actions = ("move_selected_records",)

    def _selected_codes(self, queryset):
        return list(queryset.values_list("internal_id", flat=True))

    def _is_inventory_model(self):
        return issubclass(self.model, InventoryItem)

    @admin.action(description="Move selected records...")
    def move_selected_records(self, request, queryset):
        codes = self._selected_codes(queryset)
        destination = (request.POST.get("destination") or "").strip()

        if request.POST.get("apply"):
            if destination in {"prep", "return"}:
                status = "PREP_GRADING" if destination == "prep" else "RETURN_PENDING"
                note = (request.POST.get("workflow_note") or "").strip()
                moved = 0
                for record in queryset.exclude(status="SOLD"):
                    if self._is_inventory_model():
                        SubmissionItem.objects.filter(item=record, submission__status="PREPARED").delete()
                        StoreListing.objects.filter(item=record, status__in={"DRAFT", "ACTIVE", "PAUSED", "ERROR"}).update(status="ENDED")
                    else:
                        SubmissionTube.objects.filter(tube=record, submission__status="PREPARED").delete()
                        StoreListing.objects.filter(tube=record, status__in={"DRAFT", "ACTIVE", "PAUSED", "ERROR"}).update(status="ENDED")
                    record.status = status
                    if note:
                        record.notes = (record.notes + "\n" + note).strip()
                    record.save(update_fields=["status", "notes"])
                    moved += 1
                label = "Preparation for Grading" if destination == "prep" else "Returns to Seller"
                self.message_user(request, f"Moved {moved} record(s) to {label}.", level=messages.SUCCESS)
                return redirect(request.path)

            if destination == "submission":
                submission_id = (request.POST.get("submission_id") or "").strip()
                if not submission_id.isdigit():
                    self.message_user(request, "Choose a destination submission.", level=messages.WARNING)
                else:
                    submission = Submission.objects.filter(pk=submission_id).first()
                    if not submission:
                        self.message_user(request, "That submission could not be found.", level=messages.ERROR)
                    else:
                        added, warnings = _add_codes_to_submission(submission, codes)
                        if added:
                            self.message_user(
                                request,
                                f"Moved {added} record(s) to {submission.internal_id}.",
                                level=messages.SUCCESS,
                            )
                        for warning in warnings:
                            self.message_user(request, warning, level=messages.WARNING)
                        return redirect(request.path)

            elif destination == "sale":
                batch = request.session.get("sale_batch", [])
                if not isinstance(batch, list):
                    batch = []
                for code in codes:
                    if code not in batch:
                        batch.append(code)
                request.session["sale_batch"] = batch
                request.session.modified = True
                self.message_user(request, f"Moved {len(codes)} record(s) to the sale batch.", level=messages.SUCCESS)
                return redirect(request.path)

            elif destination == "inventory":
                if self._is_inventory_model():
                    SubmissionItem.objects.filter(
                        item__in=queryset,
                        submission__status__in=ACTIVE_SUBMISSION_STATUSES,
                    ).delete()
                    queryset.update(status="IN_STOCK")
                else:
                    SubmissionTube.objects.filter(
                        tube__in=queryset,
                        submission__status__in=ACTIVE_SUBMISSION_STATUSES,
                    ).delete()
                    queryset.update(status="IN_STOCK")
                self.message_user(request, f"Returned {len(codes)} record(s) to inventory.", level=messages.SUCCESS)
                return redirect(request.path)
            elif destination == "store":
                store_id = (request.POST.get("store_id") or "").strip()
                store = Store.objects.filter(pk=store_id, active=True).first() if store_id.isdigit() else None
                if not store:
                    self.message_user(request, "Choose a destination store.", level=messages.WARNING)
                else:
                    added, updated, warnings = _list_codes_in_store(store, codes)
                    self.message_user(
                        request,
                        f"Listed {added} new and updated {updated} existing record(s) in {store.name}.",
                        level=messages.SUCCESS,
                    )
                    for warning in warnings:
                        self.message_user(request, warning, level=messages.WARNING)
                    return redirect(request.path)
            else:
                self.message_user(request, "Choose a destination.", level=messages.WARNING)

        context = {
            **self.admin_site.each_context(request),
            "title": f"Move {len(codes)} selected record(s)",
            "opts": self.model._meta,
            "records": queryset,
            "codes": codes,
            "submissions": Submission.objects.order_by("-created_at", "internal_id"),
            "stores": Store.objects.filter(active=True).order_by("store_type", "name"),
            "action_checkbox_name": ACTION_CHECKBOX_NAME,
        }
        return render(request, "admin/portalapp/bulk_move.html", context)


class TubeSaleStatusListFilter(admin.SimpleListFilter):
    title = "sale status"
    parameter_name = "sold_status"

    def lookups(self, request, model_admin):
        return (
            ("in_stock", "In Stock"),
            ("sold", "Sold"),
        )

    def queryset(self, request, queryset):
        if self.value() == "in_stock":
            return queryset.filter(sale_lines__isnull=True)
        if self.value() == "sold":
            return queryset.filter(sale_lines__isnull=False).distinct()
        return queryset


def _ensure_incoming_inventory_tables():
    existing_tables = set(connection.introspection.table_names())
    with connection.schema_editor() as schema_editor:
        if IncomingInventoryBatch._meta.db_table not in existing_tables:
            schema_editor.create_model(IncomingInventoryBatch)
            existing_tables.add(IncomingInventoryBatch._meta.db_table)
        if IncomingInventoryLine._meta.db_table not in existing_tables:
            schema_editor.create_model(IncomingInventoryLine)


def _ensure_product_table():
    existing_tables = set(connection.introspection.table_names())
    if Product._meta.db_table not in existing_tables:
        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(Product)
        return

    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor,
                Product._meta.db_table,
            )
        }

    missing_fields = [
        field_name
        for field_name in ("cost_basis",)
        if Product._meta.get_field(field_name).column not in columns
    ]
    if not missing_fields:
        return

    with connection.schema_editor() as schema_editor:
        for field_name in missing_fields:
            schema_editor.add_field(Product, Product._meta.get_field(field_name))


def _money(value):
    if value in (None, ""):
        value = Decimal("0.00")
    return f"${Decimal(value):,.2f}"


def _sum_money(values):
    total = Decimal("0.00")
    for value in values:
        if value not in (None, ""):
            total += Decimal(value)
    return total


def _age_days(value):
    if not value:
        return ""
    now = timezone.now()
    if not hasattr(value, "hour"):
        value = timezone.make_aware(
            datetime.combine(value, time.min),
            timezone.get_current_timezone(),
        )
    return max((now - value).days, 0)


def _aging_summary(objects, date_attr="created_at"):
    buckets = {
        "0-30 days": 0,
        "31-60 days": 0,
        "61-90 days": 0,
        "91+ days": 0,
    }
    for obj in objects:
        days = _age_days(getattr(obj, date_attr, None))
        if days == "":
            continue
        if days <= 30:
            buckets["0-30 days"] += 1
        elif days <= 60:
            buckets["31-60 days"] += 1
        elif days <= 90:
            buckets["61-90 days"] += 1
        else:
            buckets["91+ days"] += 1
    return list(buckets.items())


def _report_filename(report, extension):
    return f"{report['key']}-report.{extension}"


def _report_csv_response(context):
    out = StringIO()
    writer = csv.writer(out)
    writer.writerow([context["title"]])
    writer.writerow([])
    writer.writerow(["Summary"])
    writer.writerows(context["summary"])
    if context["aging_summary"]:
        writer.writerow([])
        writer.writerow(["Aging Summary"])
        writer.writerows(context["aging_summary"])
    writer.writerow([])
    writer.writerow(context["headers"])
    writer.writerows(context["rows"])
    response = HttpResponse(out.getvalue(), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{_report_filename(context["report"], "csv")}"'
    return response


def _xlsx_cell(value, cell_type="inlineStr"):
    value = "" if value is None else str(value)
    escaped = html.escape(value)
    if cell_type == "inlineStr":
        return f'<c t="inlineStr"><is><t>{escaped}</t></is></c>'
    return f"<c><v>{escaped}</v></c>"


def _xlsx_row(values):
    return "<row>" + "".join(_xlsx_cell(value) for value in values) + "</row>"


def _report_xlsx_response(context):
    rows = [
        [context["title"]],
        [],
        ["Summary"],
        *([list(row) for row in context["summary"]]),
    ]
    if context["aging_summary"]:
        rows.extend([[], ["Aging Summary"], *([list(row) for row in context["aging_summary"]])])
    rows.extend([[], context["headers"], *context["rows"]])
    sheet_data = "".join(_xlsx_row(row) for row in rows)
    worksheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{sheet_data}</sheetData>"
        "</worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Report" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )

    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", worksheet)
    response = HttpResponse(
        output.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{_report_filename(context["report"], "xlsx")}"'
    return response


def _report_pdf_response(context):
    buf = BytesIO()
    pdf = canvas.Canvas(buf, pagesize=letter)
    width, height = letter
    margin = 0.5 * inch
    y = height - margin

    def new_page():
        nonlocal y
        pdf.showPage()
        y = height - margin

    def draw_line(text, font="Helvetica", size=9, gap=0.18 * inch):
        nonlocal y
        if y < margin + gap:
            new_page()
        pdf.setFont(font, size)
        pdf.drawString(margin, y, str(text))
        y -= gap

    draw_line(context["title"], "Helvetica-Bold", 16, 0.24 * inch)
    draw_line(context["report"]["description"], "Helvetica", 9, 0.28 * inch)
    draw_line("Summary", "Helvetica-Bold", 11)
    for label, value in context["summary"]:
        draw_line(f"{label}: {value}", "Helvetica", 9)
    if context["aging_summary"]:
        y -= 0.08 * inch
        draw_line("Aging Summary", "Helvetica-Bold", 11)
        for label, value in context["aging_summary"]:
            draw_line(f"{label}: {value}", "Helvetica", 9)
    y -= 0.1 * inch

    headers = context["headers"]
    rows = context["rows"]
    available_width = width - (2 * margin)
    header_weights = {
        "ID": 0.8,
        "Product ID": 0.95,
        "Code": 0.8,
        "Coin": 1.8,
        "Name": 1.5,
        "Description": 1.8,
        "Grading Company": 1.15,
        "Cert Number": 1.0,
        "Declared Value": 1.0,
        "Total Value": 1.0,
        "Location": 1.2,
        "Age": 0.65,
        "Margin": 0.7,
    }
    weights = [header_weights.get(header, 1.0) for header in headers]
    weight_total = sum(weights) or 1.0
    col_widths = [(available_width * weight) / weight_total for weight in weights]
    col_positions = [margin]
    for column_width in col_widths[:-1]:
        col_positions.append(col_positions[-1] + column_width)

    def fit_cell_text(text, max_width, font_name="Helvetica", font_size=6.5, max_chars=40):
        text = str(text)
        if pdf.stringWidth(text, font_name, font_size) <= max_width:
            return text
        clipped = text[:max_chars]
        while clipped and pdf.stringWidth(f"{clipped}...", font_name, font_size) > max_width:
            clipped = clipped[:-1]
        return f"{clipped}..." if clipped else ""

    def draw_table_header():
        nonlocal y
        if y < margin + 0.4 * inch:
            new_page()
        pdf.setFont("Helvetica-Bold", 6.5)
        for index, header in enumerate(headers):
            pdf.drawString(
                col_positions[index],
                y,
                fit_cell_text(header, col_widths[index] - 2, "Helvetica-Bold", 6.5, 28),
            )
        y -= 0.12 * inch
        pdf.line(margin, y, width - margin, y)
        y -= 0.12 * inch

    draw_table_header()
    pdf.setFont("Helvetica", 6.5)
    for row in rows:
        if y < margin + 0.25 * inch:
            new_page()
            draw_table_header()
            pdf.setFont("Helvetica", 6.5)
        for index, value in enumerate(row):
            pdf.drawString(
                col_positions[index],
                y,
                fit_cell_text(value, col_widths[index] - 2),
            )
        y -= 0.18 * inch

    pdf.save()
    buf.seek(0)
    response = HttpResponse(buf.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{_report_filename(context["report"], "pdf")}"'
    return response


@admin.register(Location)
class LocationAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    search_fields = ("name",)


class IncomingInventoryLineInline(admin.TabularInline):
    model = IncomingInventoryLine
    extra = 0
    readonly_fields = ("imported_item", "confidence", "needs_review")
    fields = (
        "date_mm",
        "denomination",
        "series",
        "holder",
        "grade_text",
        "cert_number",
        "cost_basis",
        "ask_price",
        "listing_type",
        "needs_review",
        "confidence",
        "imported_item",
    )


@admin.register(IncomingInventoryBatch)
class IncomingInventoryBatchAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("created_at", "title", "vendor", "invoice_number", "stage", "line_count")
    list_filter = ("stage", "created_at")
    search_fields = ("title", "vendor", "invoice_number", "source_text", "parser_notes")
    readonly_fields = ("created_at", "source_text", "parser_notes")
    inlines = [IncomingInventoryLineInline]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(line_count_value=Count("lines"))

    @admin.display(description="Rows")
    def line_count(self, obj):
        return getattr(obj, "line_count_value", obj.lines.count())

    def changelist_view(self, request, extra_context=None):
        try:
            _ensure_incoming_inventory_tables()
        except DatabaseError as exc:
            context = {
                **self.admin_site.each_context(request),
                "title": "Incoming inventory setup",
                "error": exc,
            }
            return render(request, "admin/portalapp/incominginventorybatch/setup_error.html", context)
        return super().changelist_view(request, extra_context=extra_context)

    def add_view(self, request, form_url="", extra_context=None):
        return redirect("incoming_inventory")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return redirect("incoming_inventory_batch", batch_id=object_id)


class PhotoInline(admin.TabularInline):
    model = ItemPhoto
    extra = 0


class TubePhotoInline(admin.TabularInline):
    model = TubePhoto
    extra = 0


class CertInline(admin.TabularInline):
    model = Certification
    extra = 0

@admin.register(InventoryItem)
class InventoryItemAdmin(AdminBulkMoveMixin, PortalBulkActionsMixin, admin.ModelAdmin):
    change_list_template = "admin/portalapp/inventoryitem/change_list.html"
    list_per_page = 250
    list_display = (
        "internal_id",
        "label_link",
        "denomination",
        "date_mm",
        "series",
        "variety",
        "holder",
        "grade_text",
        "cert_number",
        "ask_price",
        "listing_type",
        "status",
        "location",
    )
    list_filter = ("listing_type", "holder", "status", "cac_sticker", "location")
    list_select_related = ("location",)
    search_fields = (
        "internal_id",
        "denomination",
        "date_mm",
        "series",
        "cert_number",
        "variety",
        "notes",
        "grade_text",
    )
    ordering = ("-created_at",)
    exclude = ("cacg_holder",)
    fields = (
        "internal_id",
        "date_mm",
        "denomination",
        "series",
        "holder",
        "grade_text",
        "cert_number",
        "cac_sticker",
        "variety",
        "notes",
        "ask_price",
        "listing_type",
        "status",
        "location",
        "show_location",
        "cost_basis",
        "source",
        "acquired_date",
        "created_at",
    )
    inlines = [PhotoInline, CertInline]

    class Media:
        js = ("portalapp/admin_inventory_actions.js",)

    def bulk_upload_defaults(self):
        return {}

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["bulk_upload_url"] = reverse(f"admin:portalapp_{self.model._meta.model_name}_bulk_upload")
        extra_context["bulk_upload_label"] = f"Bulk Upload {self.model._meta.verbose_name_plural.title()}"
        selected_status = request.GET.get("status__exact", "")
        extra_context["inventory_status_tabs"] = [
            {
                "label": "All",
                "url": ".",
                "active": not selected_status,
            },
            *[
                {
                    "label": label,
                    "url": f".?status__exact={value}",
                    "active": selected_status == value,
                }
                for value, label in InventoryItem.STATUS_CHOICES
            ],
        ]
        return super().changelist_view(request, extra_context=extra_context)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "print-labels/",
                self.admin_site.admin_view(self.print_labels_view),
                name="portalapp_inventoryitem_print_labels",
            ),
            path(
                "bulk-upload/",
                self.admin_site.admin_view(self.bulk_upload_view),
                name=f"portalapp_{self.model._meta.model_name}_bulk_upload",
            ),
        ]
        return custom_urls + urls

    @admin.display(description="Label")
    def label_link(self, obj):
        return format_html(
            '<a href="/labels/item/{}.pdf" target="_blank" rel="noopener">Print</a>',
            obj.internal_id,
        )

    def print_labels_view(self, request):
        raw_ids = request.GET.get("ids", "")
        item_ids = []
        for raw_id in raw_ids.split(","):
            raw_id = raw_id.strip()
            if raw_id.isdigit():
                item_ids.append(int(raw_id))

        if not item_ids:
            self.message_user(request, "Select one or more inventory items first.", level=messages.WARNING)
            return redirect("..")

        items_by_id = InventoryItem.objects.in_bulk(item_ids)
        items = [items_by_id[item_id] for item_id in item_ids if item_id in items_by_id]
        if not items:
            self.message_user(request, "No matching inventory items found.", level=messages.WARNING)
            return redirect("..")

        filename = "inventory-labels.pdf" if len(items) > 1 else f"{items[0].internal_id}.pdf"
        return item_labels_pdf_response(items, filename)

    def bulk_upload_view(self, request):
        if request.method == "POST":
            upload = request.FILES.get("bulk_file")
            if not upload:
                self.message_user(request, "Choose a CSV, PDF, text, or Excel file first.", level=messages.WARNING)
                return redirect(".")
            imported = 0
            skipped = 0
            parsed_rows, parser_notes = _inventory_fields_from_upload(upload)
            existing_ids = set(
                InventoryItem.objects.filter(
                    internal_id__in=[fields.get("internal_id") for fields in parsed_rows if fields.get("internal_id")]
                ).values_list("internal_id", flat=True)
            )
            seen_ids = set()
            for fields in parsed_rows:
                fields.update({key: value for key, value in self.bulk_upload_defaults().items() if not fields.get(key)})
                internal_id = fields.pop("internal_id", "")
                if internal_id and (internal_id in existing_ids or internal_id in seen_ids):
                    skipped += 1
                    continue
                if internal_id:
                    fields["internal_id"] = internal_id
                    seen_ids.add(internal_id)
                if not _has_inventory_signal(fields):
                    skipped += 1
                    continue
                InventoryItem.objects.create(**fields)
                imported += 1
            message = f"Imported {imported} {self.model._meta.verbose_name_plural} row(s). Skipped {skipped} row(s)."
            if parser_notes:
                message = f"{message} {parser_notes}"
            self.message_user(
                request,
                message,
                level=messages.SUCCESS if imported else messages.WARNING,
            )
            return redirect("..")

        context = {
            **self.admin_site.each_context(request),
            "title": f"Bulk upload {self.model._meta.verbose_name_plural}",
            "opts": self.model._meta,
            "columns": [
                "internal_id",
                "date / mint mark",
                "denomination",
                "series",
                "grading company",
                "grade",
                "cert number",
                "cac sticker",
                "variety",
                "ask price",
                "cost",
                "source",
                "notes",
            ],
        }
        return render(request, "admin/portalapp/bulk_upload.html", context)


@admin.register(NumismaticItem)
class NumismaticItemAdmin(InventoryItemAdmin):
    pass


@admin.register(RawItem)
class RawItemAdmin(InventoryItemAdmin):
    def get_queryset(self, request):
        return super().get_queryset(request).filter(holder__iexact="RAW")

    def bulk_upload_defaults(self):
        return {"holder": "RAW"}

@admin.register(Submission)
class SubmissionAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("internal_id","packet_link","service","status","created_at")
    list_filter = ("service","status")
    search_fields = ("internal_id","notes")
    fields = ("internal_id", "service", "status", "notes")

    class Media:
        js = (PORTALAPP_ADMIN_ACTIONS_JS, "portalapp/admin_submission_packet.js")

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "delete-selected/",
                self.admin_site.admin_view(self.delete_selected_view),
                name="portalapp_submission_delete_selected",
            ),
        ]
        return custom_urls + urls

    def get_queryset(self, request):
        return super().get_queryset(request).only("id", "internal_id", "service", "status", "created_at", "notes")

    @admin.display(description="Packet")
    def packet_link(self, obj):
        return format_html(
            '<a href="/submissions/{}/" target="_blank" rel="noopener">Open</a>',
            obj.id,
        )

    def _submission_table_columns(self):
        with connection.cursor() as cursor:
            return {
                column.name
                for column in connection.introspection.get_table_description(cursor, "portalapp_submission")
            }

    def save_model(self, request, obj, form, change):
        if not obj.internal_id:
            obj.internal_id = _next_code("SUB", Submission, "internal_id")

        values = {
            "internal_id": obj.internal_id,
            "service": obj.service,
            "status": obj.status,
            "notes": obj.notes,
            "grading_submission_number": "",
            "submission_method": "SHIPPED",
            "carrier": "",
            "tracking_number": "",
            "show_name": "",
        }
        table_columns = self._submission_table_columns()
        writable_values = {
            column: value
            for column, value in values.items()
            if column in table_columns
        }

        if change:
            assignments = ", ".join(f"{column} = %s" for column in writable_values)
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE portalapp_submission SET {assignments} WHERE id = %s",
                    [*writable_values.values(), obj.pk],
                )
            return

        obj.created_at = timezone.now()
        writable_values["created_at"] = obj.created_at
        columns = ", ".join(writable_values)
        placeholders = ", ".join(["%s"] * len(writable_values))
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO portalapp_submission ({columns}) VALUES ({placeholders}) RETURNING id",
                list(writable_values.values()),
            )
            obj.pk = cursor.fetchone()[0]

    def _delete_submission_ids(self, submission_ids):
        submission_ids = [int(submission_id) for submission_id in submission_ids]
        if not submission_ids:
            return

        item_ids = list(
            SubmissionItem.objects.filter(submission_id__in=submission_ids).values_list("item_id", flat=True)
        )
        SubmissionItem.objects.filter(submission_id__in=submission_ids).delete()
        CrackoutEvent.objects.filter(to_submission_id__in=submission_ids).update(to_submission=None)

        placeholders = ", ".join(["%s"] * len(submission_ids))
        with connection.cursor() as cursor:
            cursor.execute(f"DELETE FROM portalapp_submission WHERE id IN ({placeholders})", submission_ids)

        for item in InventoryItem.objects.filter(id__in=item_ids, status="AT_GRADING"):
            if not SubmissionItem.objects.filter(item=item).exists():
                item.status = "IN_STOCK"
                item.save(update_fields=["status"])

    def delete_model(self, request, obj):
        self._delete_submission_ids([obj.pk])

    def delete_queryset(self, request, queryset):
        self._delete_submission_ids(queryset.values_list("pk", flat=True))

    def delete_view(self, request, object_id, extra_context=None):
        submission = get_object_or_404(self.get_queryset(request), pk=object_id)
        if request.method == "POST" and request.POST.get("post"):
            submission_id = submission.pk
            submission_name = submission.internal_id
            self._delete_submission_ids([submission_id])
            self.message_user(request, f"Deleted submission {submission_name}.", level=messages.SUCCESS)
            return redirect(reverse("admin:portalapp_submission_changelist"))

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "submission": submission,
            "title": f"Delete submission {submission.internal_id}",
        }
        return render(request, "admin/portalapp/submission/delete_confirmation.html", context)

    def delete_selected_view(self, request):
        raw_ids = request.GET.get("ids") or request.POST.get("ids") or ""
        submission_ids = [int(raw_id) for raw_id in raw_ids.split(",") if raw_id.strip().isdigit()]
        submissions = list(self.get_queryset(request).filter(pk__in=submission_ids).order_by("internal_id"))
        if not submissions:
            self.message_user(request, "Select one or more submissions first.", level=messages.WARNING)
            return redirect(reverse("admin:portalapp_submission_changelist"))

        if request.method == "POST" and request.POST.get("post"):
            deleted_count = len(submissions)
            self._delete_submission_ids([submission.pk for submission in submissions])
            self.message_user(request, f"Deleted {deleted_count} submission(s).", level=messages.SUCCESS)
            return redirect(reverse("admin:portalapp_submission_changelist"))

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "submissions": submissions,
            "ids": ",".join(str(submission.pk) for submission in submissions),
            "title": f"Delete {len(submissions)} submissions",
        }
        return render(request, "admin/portalapp/submission/delete_confirmation.html", context)

@admin.register(SubmissionItem)
class SubmissionItemAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("submission_code","item_code","declared_value","created_at")
    search_fields = ("submission__internal_id","item__internal_id")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "submission":
            kwargs["queryset"] = Submission.objects.only("id", "internal_id").order_by("-created_at")
        elif db_field.name == "item":
            kwargs["queryset"] = InventoryItem.objects.only("id", "internal_id").order_by("-created_at")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                submission_internal_id=Subquery(
                    Submission.objects.filter(pk=OuterRef("submission_id")).values("internal_id")[:1]
                ),
                item_internal_id=Subquery(
                    InventoryItem.objects.filter(pk=OuterRef("item_id")).values("internal_id")[:1]
                ),
            )
        )

    @admin.display(description="Submission", ordering="submission_internal_id")
    def submission_code(self, obj):
        return obj.submission_internal_id or obj.submission_id

    @admin.display(description="Item", ordering="item_internal_id")
    def item_code(self, obj):
        return obj.item_internal_id or obj.item_id


@admin.register(SubmissionTube)
class SubmissionTubeAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("submission", "tube", "declared_value", "created_at")
    list_select_related = ("submission", "tube")
    search_fields = ("submission__internal_id", "tube__internal_id", "tube__label_text")

@admin.register(CrackoutEvent)
class CrackoutAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("item","from_service","from_grade","outcome","created_at")
    search_fields = ("item__internal_id","from_cert","reason","outcome")
    fields = ("item", "from_service", "from_grade", "from_cert", "to_submission", "reason", "outcome")
    list_select_related = ("item", "to_submission")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "item":
            kwargs["queryset"] = InventoryItem.objects.only("id", "internal_id").order_by("-created_at")
        elif db_field.name == "to_submission":
            kwargs["queryset"] = Submission.objects.only("id", "internal_id").order_by("-created_at")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

@admin.register(Sale)
class SaleAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("internal_id", "store", "venue", "external_order_id", "marketplace_fees", "created_at")
    list_filter = ("store",)
    list_select_related = ("store",)
    search_fields = ("internal_id", "venue", "external_order_id", "notes", "store__name")


@admin.register(Product)
class ProductAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    actions = ("list_selected_in_store",)
    list_per_page = 250
    list_display = ("internal_id", "name", "sku", "quantity", "cost_basis", "unit_price", "listing_type", "location", "updated_at")
    list_filter = ("listing_type", "location")
    list_select_related = ("location",)
    search_fields = ("internal_id", "name", "sku", "notes")
    readonly_fields = ("created_at", "updated_at")
    fields = (
        "internal_id",
        "name",
        "sku",
        "quantity",
        "cost_basis",
        "unit_price",
        "listing_type",
        "location",
        "notes",
        "created_at",
        "updated_at",
    )

    @admin.action(description="List selected products in a store...")
    def list_selected_in_store(self, request, queryset):
        store_id = (request.POST.get("store_id") or "").strip()
        if request.POST.get("apply"):
            store = Store.objects.filter(pk=store_id, active=True).first() if store_id.isdigit() else None
            if not store:
                self.message_user(request, "Choose a store.", level=messages.WARNING)
            else:
                added, updated, warnings = _list_codes_in_store(store, list(queryset.values_list("internal_id", flat=True)))
                self.message_user(request, f"Listed {added} new and updated {updated} existing product(s) in {store.name}.", level=messages.SUCCESS)
                for warning in warnings:
                    self.message_user(request, warning, level=messages.WARNING)
                return redirect(request.path)
        return render(
            request,
            "admin/portalapp/store_list.html",
            {
                **self.admin_site.each_context(request),
                "title": f"List {queryset.count()} selected product(s)",
                "opts": self.model._meta,
                "records": queryset,
                "stores": Store.objects.filter(active=True).order_by("store_type", "name"),
                "action_checkbox_name": ACTION_CHECKBOX_NAME,
            },
        )

    def changelist_view(self, request, extra_context=None):
        _ensure_product_table()
        return super().changelist_view(request, extra_context=extra_context)

    def add_view(self, request, form_url="", extra_context=None):
        _ensure_product_table()
        return super().add_view(request, form_url=form_url, extra_context=extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        _ensure_product_table()
        return super().change_view(request, object_id, form_url=form_url, extra_context=extra_context)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "print-labels/",
                self.admin_site.admin_view(self.print_labels_view),
                name="portalapp_product_print_labels",
            ),
        ]
        return custom_urls + urls

    def print_labels_view(self, request):
        _ensure_product_table()
        raw_ids = request.GET.get("ids", "")
        product_ids = []
        for raw_id in raw_ids.split(","):
            raw_id = raw_id.strip()
            if raw_id.isdigit():
                product_ids.append(int(raw_id))

        if not product_ids:
            self.message_user(request, "Select one or more products first.", level=messages.WARNING)
            return redirect("..")

        products_by_id = Product.objects.in_bulk(product_ids)
        products = [products_by_id[product_id] for product_id in product_ids if product_id in products_by_id]
        if not products:
            self.message_user(request, "No matching products found.", level=messages.WARNING)
            return redirect("..")

        filename = "product-labels.pdf" if len(products) > 1 else f"{products[0].internal_id}.pdf"
        return product_labels_pdf_response(products, filename)


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    change_list_template = "admin/portalapp/report/change_list.html"
    report_template = "admin/portalapp/report/detail.html"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_staff

    def has_delete_permission(self, request, obj=None):
        return False

    def get_model_perms(self, request):
        if not self.has_change_permission(request):
            return {}
        return {"view": True}

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<str:report_type>/<str:export_format>/",
                self.admin_site.admin_view(self.report_export_view),
                name="portalapp_report_export",
            ),
            path(
                "<str:report_type>/",
                self.admin_site.admin_view(self.report_view),
                name="portalapp_report_detail",
            ),
        ]
        return custom_urls + urls

    def _report_links(self):
        return [
            {
                "key": "inventory",
                "title": "Inventory",
                "description": "All coin inventory with status, grading company, grade, cert, ask price, and location.",
            },
            {
                "key": "tubes",
                "title": "Tubes",
                "description": "Tube inventory with in-stock and sold views.",
            },
            {
                "key": "products",
                "title": "Products",
                "description": "Quantity-based product inventory with SKU, unit price, and location.",
            },
            {
                "key": "submissions",
                "title": "Submissions",
                "description": "Submission packets by service and status.",
            },
            {
                "key": "submission-items",
                "title": "Submission Items",
                "description": "Coins attached to grading submissions with declared values.",
            },
            {
                "key": "sales",
                "title": "Sales",
                "description": "Completed sales and invoice history.",
            },
            {
                "key": "profit-loss",
                "title": "Profit & Loss",
                "description": "Sold inventory revenue, cost basis, gross profit, and margin.",
            },
            {
                "key": "incoming",
                "title": "Incoming Inventory",
                "description": "Uploaded invoice batches and imported inventory rows.",
            },
            {
                "key": "crackouts",
                "title": "Crackout Events",
                "description": "Crackout workflow history and submission routing.",
            },
            {
                "key": "locations",
                "title": "Locations",
                "description": "Inventory location list for office, show, and storage tracking.",
            },
        ]

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["report_links"] = [
            {
                **report,
                "url": reverse("admin:portalapp_report_detail", kwargs={"report_type": report["key"]}),
            }
            for report in self._report_links()
        ]
        extra_context["title"] = "Reports"
        context = {
            **self.admin_site.each_context(request),
            **extra_context,
            "opts": self.model._meta,
        }
        return render(request, self.change_list_template, context)

    def _build_report_context(self, request, report_type):
        report = next((item for item in self._report_links() if item["key"] == report_type), None)
        if report is None:
            return None

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"{report['title']} Report",
            "report": report,
            "headers": [],
            "rows": [],
            "summary": [],
            "aging_summary": [],
        }

        if report_type == "inventory":
            items = list(InventoryItem.objects.select_related("location").order_by("-created_at", "internal_id")[:500])
            full_queryset = InventoryItem.objects.select_related("location").order_by("-created_at", "internal_id")
            ask_total = _sum_money(item.ask_price for item in full_queryset)
            cost_total = _sum_money(item.cost_basis for item in full_queryset)
            context["summary"] = [
                ("Total items", full_queryset.count()),
                ("Total ask value", _money(ask_total)),
                ("Total cost", _money(cost_total)),
                ("Potential gross", _money(ask_total - cost_total)),
                ("In stock", full_queryset.filter(status="IN_STOCK").count()),
                ("At grading", full_queryset.filter(status="AT_GRADING").count()),
                ("Sold", full_queryset.filter(status="SOLD").count()),
            ]
            context["aging_summary"] = _aging_summary(items)
            context["headers"] = [
                "ID",
                "Coin",
                "Grading Company",
                "Grade",
                "Cert Number",
                "Cost",
                "Ask",
                "Status",
                "Location",
                "Age",
            ]
            context["rows"] = [
                [
                    item.internal_id,
                    " ".join(part for part in [item.date_mm, item.denomination, item.series] if part),
                    item.holder,
                    item.grade_text,
                    item.cert_number,
                    _money(item.cost_basis) if item.cost_basis is not None else "",
                    _money(item.ask_price) if item.ask_price is not None else "",
                    item.get_status_display(),
                    item.location or item.show_location,
                    f"{_age_days(item.created_at)} days",
                ]
                for item in items
            ]
        elif report_type == "tubes":
            _ensure_container_table_shape()
            tubes = list(Container.objects.order_by("-created_at", "internal_id")[:500])
            queryset = Container.objects.order_by("-created_at", "internal_id")
            sold_ids = SaleTube.objects.values("tube_id")
            visible_sold_ids = set(
                SaleTube.objects.filter(tube_id__in=[tube.id for tube in tubes]).values_list("tube_id", flat=True)
            )
            ask_total = _sum_money(tube.ask_price for tube in queryset)
            cost_total = _sum_money(tube.cost_basis for tube in queryset)
            context["summary"] = [
                ("Total tubes", queryset.count()),
                ("Total quantity", sum(tube.quantity for tube in queryset)),
                ("Total ask value", _money(ask_total)),
                ("Total cost", _money(cost_total)),
                ("Potential gross", _money(ask_total - cost_total)),
                ("In stock", queryset.exclude(id__in=sold_ids).count()),
                ("Sold", queryset.filter(id__in=sold_ids).count()),
            ]
            context["aging_summary"] = _aging_summary(tubes)
            context["headers"] = ["ID", "Label", "Quantity", "Cost", "Ask", "Status", "Created", "Age"]
            context["rows"] = [
                [
                    tube.internal_id,
                    tube.display_label_text(),
                    tube.quantity,
                    _money(tube.cost_basis) if tube.cost_basis is not None else "",
                    _money(tube.ask_price) if tube.ask_price is not None else "",
                    "Sold" if tube.id in visible_sold_ids else "In Stock",
                    timezone.localtime(tube.created_at).strftime("%b %-d, %Y"),
                    f"{_age_days(tube.created_at)} days",
                ]
                for tube in tubes
            ]
        elif report_type == "products":
            _ensure_product_table()
            products = list(Product.objects.select_related("location").order_by("name", "internal_id")[:500])
            queryset = Product.objects.select_related("location").order_by("name", "internal_id")
            total_value = sum(
                Decimal(product.quantity) * Decimal(product.unit_price or 0)
                for product in queryset
            )
            total_cost = sum(
                Decimal(product.quantity) * Decimal(product.cost_basis or 0)
                for product in queryset
            )
            context["summary"] = [
                ("Total products", queryset.count()),
                ("Total quantity", queryset.aggregate(total=Sum("quantity"))["total"] or 0),
                ("Total value", _money(total_value)),
                ("Total cost", _money(total_cost)),
                ("Potential gross", _money(total_value - total_cost)),
            ]
            context["aging_summary"] = _aging_summary(products)
            context["headers"] = ["Product ID", "Name", "SKU", "Quantity", "Cost", "Unit Price", "Total Value", "Location", "Updated", "Age"]
            context["rows"] = [
                [
                    product.internal_id,
                    product.name,
                    product.sku,
                    product.quantity,
                    _money(product.cost_basis) if product.cost_basis is not None else "",
                    _money(product.unit_price) if product.unit_price is not None else "",
                    _money(Decimal(product.quantity) * Decimal(product.unit_price or 0)),
                    product.location or "",
                    timezone.localtime(product.updated_at).strftime("%b %-d, %Y"),
                    f"{_age_days(product.created_at)} days",
                ]
                for product in products
            ]
        elif report_type == "submissions":
            submissions = list(
                Submission.objects.annotate(item_count=Count("lines")).order_by("-created_at", "internal_id")[:500]
            )
            queryset = Submission.objects.annotate(item_count=Count("lines")).order_by("-created_at", "internal_id")
            declared_total = _sum_money(
                SubmissionItem.objects.filter(submission__in=queryset).values_list("declared_value", flat=True)
            )
            context["summary"] = [
                ("Total submissions", queryset.count()),
                ("Total declared value", _money(declared_total)),
                ("Total cost", "N/A"),
                ("Prepared", queryset.filter(status="PREPARED").count()),
            ]
            context["aging_summary"] = _aging_summary(submissions)
            context["headers"] = ["ID", "Service", "Status", "Items", "Declared Value", "Created", "Age"]
            context["rows"] = [
                [
                    submission.internal_id,
                    submission.service,
                    submission.status,
                    submission.item_count,
                    _money(_sum_money(line.declared_value for line in submission.lines.all())),
                    timezone.localtime(submission.created_at).strftime("%b %-d, %Y"),
                    f"{_age_days(submission.created_at)} days",
                ]
                for submission in submissions
            ]
        elif report_type == "submission-items":
            lines = list(SubmissionItem.objects.select_related("submission", "item").order_by("-created_at", "id")[:500])
            queryset = SubmissionItem.objects.select_related("submission", "item").order_by("-created_at", "id")
            declared_total = _sum_money(line.declared_value for line in queryset)
            cost_total = _sum_money(line.item.cost_basis for line in queryset)
            context["summary"] = [
                ("Total submission items", queryset.count()),
                ("Total declared value", _money(declared_total)),
                ("Total item cost", _money(cost_total)),
            ]
            context["aging_summary"] = _aging_summary(lines)
            context["headers"] = ["Submission", "Item", "Coin", "Cost", "Declared Value", "Status", "Created", "Age"]
            context["rows"] = [
                [
                    line.submission.internal_id,
                    line.item.internal_id,
                    " ".join(part for part in [line.item.date_mm, line.item.denomination, line.item.series] if part),
                    _money(line.item.cost_basis) if line.item.cost_basis is not None else "",
                    _money(line.declared_value) if line.declared_value is not None else "",
                    line.item.get_status_display(),
                    timezone.localtime(line.created_at).strftime("%b %-d, %Y"),
                    f"{_age_days(line.created_at)} days",
                ]
                for line in lines
            ]
        elif report_type == "sales":
            sales = list(Sale.objects.annotate(item_count=Count("lines"), tube_count=Count("tube_lines")).order_by("-created_at")[:500])
            queryset = Sale.objects.annotate(item_count=Count("lines"), tube_count=Count("tube_lines")).order_by("-created_at")
            item_total = _sum_money(SaleItem.objects.filter(sale__in=queryset).values_list("sold_price", flat=True))
            tube_total = _sum_money(SaleTube.objects.filter(sale__in=queryset).values_list("sold_price", flat=True))
            context["summary"] = [
                ("Total sales", queryset.count()),
                ("Total sold value", _money(item_total + tube_total)),
                ("Inventory sold value", _money(item_total)),
                ("Tube sold value", _money(tube_total)),
            ]
            context["aging_summary"] = _aging_summary(sales)
            context["headers"] = ["Sale", "Venue", "Items", "Tubes", "Sold Value", "Created", "Age"]
            context["rows"] = [
                [
                    sale.internal_id,
                    sale.venue,
                    sale.item_count,
                    sale.tube_count,
                    _money(
                        _sum_money(line.sold_price for line in sale.lines.all())
                        + _sum_money(line.sold_price for line in sale.tube_lines.all())
                    ),
                    timezone.localtime(sale.created_at).strftime("%b %-d, %Y"),
                    f"{_age_days(sale.created_at)} days",
                ]
                for sale in sales
            ]
        elif report_type == "profit-loss":
            sale_items = list(
                SaleItem.objects.select_related("sale", "item").order_by("-sale__created_at", "id")[:500]
            )
            all_sale_items = SaleItem.objects.select_related("sale", "item").all()
            revenue_total = _sum_money(line.sold_price for line in all_sale_items)
            cost_total = _sum_money(line.item.cost_basis for line in all_sale_items)
            gross_profit = revenue_total - cost_total
            margin = f"{((gross_profit / revenue_total) * Decimal('100')):.1f}%" if revenue_total else "0.0%"
            context["summary"] = [
                ("Sold inventory items", all_sale_items.count()),
                ("Revenue", _money(revenue_total)),
                ("Cost basis", _money(cost_total)),
                ("Gross profit", _money(gross_profit)),
                ("Gross margin", margin),
            ]
            context["aging_summary"] = _aging_summary([line.sale for line in sale_items])
            context["headers"] = ["Sale", "Sold Date", "Item", "Coin", "Revenue", "Cost", "Profit", "Margin"]
            context["rows"] = []
            for line in sale_items:
                revenue = Decimal(line.sold_price or 0)
                cost = Decimal(line.item.cost_basis or 0)
                profit = revenue - cost
                row_margin = f"{((profit / revenue) * Decimal('100')):.1f}%" if revenue else "0.0%"
                context["rows"].append(
                    [
                        line.sale.internal_id,
                        timezone.localtime(line.sale.created_at).strftime("%b %-d, %Y"),
                        line.item.internal_id,
                        " ".join(part for part in [line.item.date_mm, line.item.denomination, line.item.series] if part),
                        _money(revenue),
                        _money(cost),
                        _money(profit),
                        row_margin,
                    ]
                )
        elif report_type == "incoming":
            _ensure_incoming_inventory_tables()
            batches = list(IncomingInventoryBatch.objects.annotate(line_count=Count("lines")).order_by("-created_at")[:500])
            queryset = IncomingInventoryBatch.objects.annotate(line_count=Count("lines")).order_by("-created_at")
            incoming_lines = IncomingInventoryLine.objects.filter(batch__in=queryset)
            context["summary"] = [
                ("Total incoming batches", queryset.count()),
                ("Total rows", incoming_lines.count()),
                ("Total ask value", _money(_sum_money(incoming_lines.values_list("ask_price", flat=True)))),
                ("Total cost", _money(_sum_money(incoming_lines.values_list("cost_basis", flat=True)))),
            ]
            context["aging_summary"] = _aging_summary(batches)
            context["headers"] = ["Batch", "Vendor", "Invoice", "Status", "Rows", "Ask Value", "Cost", "Created", "Age"]
            context["rows"] = [
                [
                    batch.title or str(batch),
                    batch.vendor,
                    batch.invoice_number,
                    batch.get_stage_display(),
                    batch.line_count,
                    _money(_sum_money(line.ask_price for line in batch.lines.all())),
                    _money(_sum_money(line.cost_basis for line in batch.lines.all())),
                    timezone.localtime(batch.created_at).strftime("%b %-d, %Y"),
                    f"{_age_days(batch.created_at)} days",
                ]
                for batch in batches
            ]
        elif report_type == "crackouts":
            events = list(CrackoutEvent.objects.select_related("item", "to_submission").order_by("-created_at")[:500])
            queryset = CrackoutEvent.objects.select_related("item", "to_submission").order_by("-created_at")
            context["summary"] = [
                ("Total crackout events", queryset.count()),
                ("Total item ask value", _money(_sum_money(event.item.ask_price for event in queryset))),
                ("Total item cost", _money(_sum_money(event.item.cost_basis for event in queryset))),
            ]
            context["aging_summary"] = _aging_summary(events)
            context["headers"] = ["Item", "From Service", "From Grade", "To Submission", "Cost", "Ask", "Outcome", "Created", "Age"]
            context["rows"] = [
                [
                    event.item.internal_id,
                    event.from_service,
                    event.from_grade,
                    event.to_submission.internal_id if event.to_submission else "",
                    _money(event.item.cost_basis) if event.item.cost_basis is not None else "",
                    _money(event.item.ask_price) if event.item.ask_price is not None else "",
                    event.outcome,
                    timezone.localtime(event.created_at).strftime("%b %-d, %Y"),
                    f"{_age_days(event.created_at)} days",
                ]
                for event in events
            ]
        elif report_type == "locations":
            _ensure_product_table()
            locations = list(Location.objects.annotate(item_count=Count("items"), product_count=Count("products")).order_by("name")[:500])
            queryset = Location.objects.annotate(item_count=Count("items"), product_count=Count("products")).order_by("name")
            context["summary"] = [
                ("Total locations", queryset.count()),
                ("Inventory ask value", _money(_sum_money(item.ask_price for item in InventoryItem.objects.filter(location__in=queryset)))),
                ("Inventory cost", _money(_sum_money(item.cost_basis for item in InventoryItem.objects.filter(location__in=queryset)))),
            ]
            context["headers"] = ["Location", "Inventory Items", "Products", "Inventory Ask", "Inventory Cost"]
            context["rows"] = [
                [
                    location.name,
                    location.item_count,
                    location.product_count,
                    _money(_sum_money(item.ask_price for item in location.items.all())),
                    _money(_sum_money(item.cost_basis for item in location.items.all())),
                ]
                for location in locations
            ]

        context["export_links"] = [
            ("CSV", reverse("admin:portalapp_report_export", kwargs={"report_type": report_type, "export_format": "csv"})),
            ("Excel", reverse("admin:portalapp_report_export", kwargs={"report_type": report_type, "export_format": "xlsx"})),
            ("PDF", reverse("admin:portalapp_report_export", kwargs={"report_type": report_type, "export_format": "pdf"})),
        ]
        return context

    def report_view(self, request, report_type):
        context = self._build_report_context(request, report_type)
        if context is None:
            self.message_user(request, "Choose a valid report.", level=messages.WARNING)
            return redirect(reverse("admin:portalapp_report_changelist"))
        return render(request, self.report_template, context)

    def report_export_view(self, request, report_type, export_format):
        context = self._build_report_context(request, report_type)
        if context is None:
            self.message_user(request, "Choose a valid report.", level=messages.WARNING)
            return redirect(reverse("admin:portalapp_report_changelist"))
        if export_format == "csv":
            return _report_csv_response(context)
        if export_format == "xlsx":
            return _report_xlsx_response(context)
        if export_format == "pdf":
            return _report_pdf_response(context)
        self.message_user(request, "Choose CSV, Excel, or PDF.", level=messages.WARNING)
        return redirect(reverse("admin:portalapp_report_detail", kwargs={"report_type": report_type}))


@admin.register(Container)
class ContainerAdmin(AdminBulkMoveMixin, PortalBulkActionsMixin, admin.ModelAdmin):
    change_list_template = "admin/portalapp/container/change_list.html"
    list_per_page = 250
    list_display = ("internal_id","label_link","date_mm","denomination","series","label_text","quantity","cost_basis","ask_price","listing_type","status","created_at")
    list_filter = ("listing_type", "status", TubeSaleStatusListFilter)
    search_fields = ("internal_id","date_mm","denomination","series","label_text","notes")
    fields = (
        "internal_id",
        "date_mm",
        "denomination",
        "series",
        "label_text",
        "quantity",
        "cost_basis",
        "ask_price",
        "listing_type",
        "status",
        "notes",
        "created_at",
    )
    inlines = [TubePhotoInline]

    def changelist_view(self, request, extra_context=None):
        _ensure_container_table_shape()
        extra_context = extra_context or {}
        extra_context["bulk_upload_url"] = reverse("admin:portalapp_container_bulk_upload")
        extra_context["bulk_upload_label"] = "Bulk Upload Tubes"
        selected_status = request.GET.get("status__exact", "")
        selected_sale_status = request.GET.get("sold_status", "")
        extra_context["tube_status_tabs"] = [
            {"label": "All", "url": ".", "active": not selected_status and not selected_sale_status},
            {"label": "In Stock", "url": ".?sold_status=in_stock", "active": selected_sale_status == "in_stock"},
            {"label": "Preparation for Grading", "url": ".?status__exact=PREP_GRADING", "active": selected_status == "PREP_GRADING"},
            {"label": "At Grading", "url": ".?status__exact=AT_GRADING", "active": selected_status == "AT_GRADING"},
            {"label": "Return to Seller", "url": ".?status__exact=RETURN_PENDING", "active": selected_status == "RETURN_PENDING"},
            {"label": "Listed", "url": ".?status__exact=LISTED", "active": selected_status == "LISTED"},
            {"label": "Sold", "url": ".?sold_status=sold", "active": selected_sale_status == "sold"},
        ]
        return super().changelist_view(request, extra_context=extra_context)

    def add_view(self, request, form_url="", extra_context=None):
        _ensure_container_table_shape()
        return super().add_view(request, form_url=form_url, extra_context=extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        _ensure_container_table_shape()
        return super().change_view(request, object_id, form_url=form_url, extra_context=extra_context)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "print-labels/",
                self.admin_site.admin_view(self.print_labels_view),
                name="portalapp_container_print_labels",
            ),
            path(
                "bulk-upload/",
                self.admin_site.admin_view(self.bulk_upload_view),
                name="portalapp_container_bulk_upload",
            ),
        ]
        return custom_urls + urls

    @admin.display(description="Label")
    def label_link(self, obj):
        return format_html(
            '<a href="/labels/tube/{}.pdf" target="_blank" rel="noopener">Print</a>',
            obj.internal_id,
        )

    def print_labels_view(self, request):
        _ensure_container_table_shape()
        raw_ids = request.GET.get("ids", "")
        tube_ids = []
        for raw_id in raw_ids.split(","):
            raw_id = raw_id.strip()
            if raw_id.isdigit():
                tube_ids.append(int(raw_id))

        if not tube_ids:
            self.message_user(request, "Select one or more tubes first.", level=messages.WARNING)
            return redirect("..")

        tubes_by_id = Container.objects.in_bulk(tube_ids)
        tubes = [tubes_by_id[tube_id] for tube_id in tube_ids if tube_id in tubes_by_id]
        if not tubes:
            self.message_user(request, "No matching tubes found.", level=messages.WARNING)
            return redirect("..")

        filename = "tube-labels.pdf" if len(tubes) > 1 else f"{tubes[0].internal_id}.pdf"
        return tube_labels_pdf_response(tubes, filename)

    def bulk_upload_view(self, request):
        _ensure_container_table_shape()
        if request.method == "POST":
            upload = request.FILES.get("bulk_file")
            if not upload:
                self.message_user(request, "Choose a CSV or Excel file first.", level=messages.WARNING)
                return redirect(".")
            imported = 0
            skipped = 0
            parsed_rows = [_tube_fields_from_row(row) for row in _bulk_rows_from_upload(upload)]
            existing_ids = set(
                Container.objects.filter(
                    internal_id__in=[fields.get("internal_id") for fields in parsed_rows if fields.get("internal_id")]
                ).values_list("internal_id", flat=True)
            )
            seen_ids = set()
            for fields in parsed_rows:
                internal_id = fields.pop("internal_id", "")
                if internal_id and (internal_id in existing_ids or internal_id in seen_ids):
                    skipped += 1
                    continue
                if internal_id:
                    fields["internal_id"] = internal_id
                    seen_ids.add(internal_id)
                if not any(fields.get(name) for name in ("date_mm", "denomination", "series", "label_text", "notes")):
                    skipped += 1
                    continue
                Container.objects.create(**fields)
                imported += 1
            self.message_user(
                request,
                f"Imported {imported} tube rows. Skipped {skipped} rows.",
                level=messages.SUCCESS if imported else messages.WARNING,
            )
            return redirect("..")

        context = {
            **self.admin_site.each_context(request),
            "title": "Bulk upload tubes",
            "opts": self.model._meta,
            "columns": [
                "internal_id",
                "date / mint mark",
                "denomination",
                "series",
                "label text",
                "quantity",
                "ask price",
                "cost",
                "notes",
            ],
        }
        return render(request, "admin/portalapp/bulk_upload.html", context)

from django.contrib import admin

admin.site.site_header = "CoinPortal 365 Administration"
admin.site.site_title = "CoinPortal 365"
admin.site.index_title = "CoinPortal Management"


@admin.register(PortalTask)
class PortalTaskAdmin(admin.ModelAdmin):
    list_display = ("title", "assigned_to", "priority", "status", "due_date", "created_by", "updated_at")
    list_filter = ("status", "priority", "assigned_to")
    search_fields = ("title", "details", "assigned_to__username", "created_by__username")


@admin.register(Store)
class StoreAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("name", "store_type", "active", "connection_status", "location", "event_start", "event_end", "last_sync_at")
    list_filter = ("store_type", "active", "connection_status")
    search_fields = ("name", "external_account_id", "marketplace_url", "notes")
    list_select_related = ("location",)
    readonly_fields = ("slug", "last_sync_at", "created_at", "updated_at")


@admin.register(StoreListing)
class StoreListingAdmin(PortalBulkActionsMixin, admin.ModelAdmin):
    list_display = ("record_code", "store", "listing_type", "price", "quantity", "status", "sync_status", "external_listing_id", "updated_at")
    list_filter = ("store", "status", "sync_status", "listing_type")
    list_select_related = ("store", "item", "tube", "product")
    search_fields = (
        "channel_sku",
        "external_listing_id",
        "store__name",
        "item__internal_id",
        "item__cert_number",
        "tube__internal_id",
        "product__internal_id",
        "product__sku",
    )
    readonly_fields = ("created_at", "updated_at", "last_sync_at")
