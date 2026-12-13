import os
import tempfile
import json
from io import BytesIO
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .intake import LineForm
from .intake_parser import read_purchase, rows_from_manual_text
from .models import IncomingInventoryBatch as Batch, IncomingInventoryLine as Line, InventoryItem, Container, Product


def purchase_post(batch, action="save", selected=()):
    data = {"title": batch.title, "vendor": batch.vendor, "invoice_number": batch.invoice_number,
            "shipping": str(batch.shipping), "tax": str(batch.tax), "action": action}
    pending = list(batch.lines.filter(imported_at__isnull=True, imported_item__isnull=True))
    data.update({"lines-TOTAL_FORMS": str(len(pending)), "lines-INITIAL_FORMS": str(len(pending))})
    for index, line in enumerate(pending):
        data[f"lines-{index}-id"] = str(line.pk)
        for field in LineForm.Meta.fields:
            value = getattr(line, field)
            if isinstance(value, bool):
                if value:
                    data[f"lines-{index}-{field}"] = "on"
            else:
                data[f"lines-{index}-{field}"] = "" if value is None else str(value)
        if line.pk in selected:
            data[f"lines-{index}-selected"] = "on"
    return data


class IntakeTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        settings = override_settings(MEDIA_ROOT=self.temp.name)
        settings.enable()
        self.addCleanup(settings.disable)
        env = patch.dict(os.environ, {"OPENAI_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.user = User.objects.create_superuser("intake", "", "password")
        self.client.force_login(self.user)
        self.batch = Batch.objects.create(title="eBay rolls", stage="QC", shipping=Decimal("5"), tax=Decimal("1"))

    def line(self, **kwargs):
        values = dict(raw_description="1943-D 1c roll", date_mm="1943-D", denomination="1c", series="Lincoln Cent",
                      destination="TUBES", quantity=1, received_quantity=1, checked=True, cost_basis=Decimal("10"))
        values.update(kwargs)
        return self.batch.lines.create(**values)

    def post(self, action, selected=()):
        return self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), purchase_post(self.batch, action, selected))

    def test_categories_costs_partial_approval_and_archive(self):
        tube = self.line()
        raw = self.line(destination="RAW")
        numismatic = self.line(destination="NUMISMATIC", holder="PCGS", cert_number="12345")
        product = self.line(destination="PRODUCTS", quantity=3, received_quantity=3)
        response = self.post("import", [tube.pk, raw.pk])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Container.objects.get().cost_basis, Decimal("11.50"))
        self.assertEqual(InventoryItem.objects.get().holder, "RAW")
        self.assertEqual(self.post("import", [numismatic.pk, product.pk]).status_code, 302)
        total = sum(Container.objects.values_list("cost_basis", flat=True)) + sum(InventoryItem.objects.values_list("cost_basis", flat=True))
        total += sum(p.cost_basis * p.quantity for p in Product.objects.all())
        self.assertEqual(total, Decimal("46.00"))
        self.assertEqual(self.post("archive").status_code, 302)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.stage, "ARCHIVED")
        self.assertContains(self.client.get(reverse("incoming_inventory_batch", args=[self.batch.pk])), "Reopen Purchase")

    def test_repeat_and_stale_post_cannot_duplicate(self):
        line = self.line()
        url = reverse("incoming_inventory_batch", args=[self.batch.pk])
        data = purchase_post(self.batch, "import", [line.pk])
        self.client.post(url, data)
        self.client.post(url, data)
        self.assertEqual(Container.objects.count(), 1)
        self.assertEqual(self.batch.lines.count(), 1)

    def test_auction_setting_flows_into_created_inventory(self):
        line = self.line(listing_type="AUCTION", ask_price=Decimal("25.00"))

        response = self.post("import", [line.pk])

        self.assertEqual(response.status_code, 302)
        tube = Container.objects.get()
        self.assertEqual(tube.listing_type, "AUCTION")
        self.assertEqual(tube.ask_price, Decimal("25.00"))

    def test_deleted_inventory_reopens_source_row(self):
        line = self.line()
        self.post("import", [line.pk])
        Container.objects.all().delete()

        response = self.client.get(reverse("incoming_inventory_batch", args=[self.batch.pk]))

        self.assertContains(response, "Approve &amp; Add to Tubes")
        line.refresh_from_db()
        self.assertIsNone(line.imported_at)
        self.assertEqual(line.imported_records, [])

    def test_completed_purchase_hides_dead_approval_action(self):
        line = self.line()
        self.post("import", [line.pk])

        response = self.client.get(reverse("incoming_inventory_batch", args=[self.batch.pk]))

        self.assertContains(response, "All items have been added.")
        self.assertNotContains(response, "Add ready items")

    def test_inspected_rows_are_approved_without_second_selection(self):
        self.line()

        response = self.post("import")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Container.objects.count(), 1)

    def test_failed_approval_preserves_review_edits(self):
        line = self.line(destination="NUMISMATIC", checked=False, received_quantity=1)
        data = purchase_post(self.batch, "import", [line.pk])
        data["lines-0-destination"] = "TUBES"
        data["lines-0-coins_per_roll"] = "50"
        data["lines-0-received_quantity"] = "50"

        response = self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), data)

        self.assertContains(response, "confirm inspection")
        self.assertContains(response, "Your review changes were saved.")
        line.refresh_from_db()
        self.assertEqual(line.destination, "TUBES")
        self.assertEqual(line.coins_per_roll, 50)
        self.assertEqual(line.received_quantity, 50)

    def test_review_page_has_one_visible_readiness_control(self):
        self.line()

        response = self.client.get(reverse("incoming_inventory_batch", args=[self.batch.pk]))

        self.assertContains(response, "Ready to add")
        self.assertContains(response, "Add ready items")
        self.assertNotContains(response, "Approve this row")

    def test_partial_inventory_deletion_does_not_duplicate_remaining_records(self):
        line = self.line(quantity=2, received_quantity=2)
        self.post("import", [line.pk])
        Container.objects.first().delete()

        response = self.client.get(reverse("incoming_inventory_batch", args=[self.batch.pk]))

        self.assertContains(response, "1 of 2 created inventory records remaining")
        self.assertNotContains(response, "Approve &amp; Add")
        line.refresh_from_db()
        self.assertIsNotNone(line.imported_at)

    def test_unreceived_or_unchecked_or_wrong_stage_blocked(self):
        line = self.line(received_quantity=0)
        self.assertContains(self.post("import", [line.pk]), "confirm inspection")
        line.received_quantity = 1
        line.checked = False
        line.save()
        self.post("import", [line.pk])
        line.checked = True
        line.save()
        self.batch.stage = "AWAITING"
        self.batch.save()
        self.assertContains(self.post("import", [line.pk]), "Quality Check after it arrives")
        self.assertFalse(Container.objects.exists())

    def test_atomic_approval_failure(self):
        one = self.line()
        two = self.line(destination="RAW", received_quantity=0)
        self.post("import", [one.pk, two.pk])
        self.assertFalse(Container.objects.exists())
        self.assertFalse(InventoryItem.objects.exists())

    def test_split_conserves_quantity_and_cost(self):
        line = self.line(quantity=3, cost_basis=Decimal("10"))
        self.assertEqual(self.post(f"split:{line.pk}").status_code, 302)
        self.assertEqual(sum(self.batch.lines.values_list("quantity", flat=True)), 3)
        self.assertEqual(sum(self.batch.lines.values_list("cost_basis", flat=True)), Decimal("10"))

    def test_archive_requires_resolved_rows(self):
        self.line()
        self.assertContains(self.post("archive"), "Approve or exclude")
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.stage, "QC")

    def test_invalid_cost_and_cross_batch_ids_rejected(self):
        line = self.line()
        url = reverse("incoming_inventory_batch", args=[self.batch.pk])
        data = purchase_post(self.batch, "import", [line.pk])
        data["lines-0-cost_basis"] = "-1"
        self.assertContains(self.client.post(url, data), "positive amount")
        other = Batch.objects.create()
        foreign = other.lines.create(quantity=1)
        data = purchase_post(self.batch, "import", [line.pk])
        data["lines-0-id"] = str(foreign.pk)
        self.client.post(url, data)
        self.assertFalse(Container.objects.exists())

    def test_file_duplicate_and_automatic_import_disabled(self):
        content = b"description,date,denom,cost\n1943-D cent roll,1943-D,1c,20\n"
        url = reverse("incoming_inventory_upload")
        first = self.client.post(url, {"invoice": SimpleUploadedFile("a.csv", content), "auto_import_ready": "on"})
        second = self.client.post(url, {"invoice": SimpleUploadedFile("b.csv", content)})
        self.assertEqual(first.url, second.url)
        self.assertEqual(Batch.objects.exclude(pk=self.batch.pk).count(), 1)
        self.assertFalse(Container.objects.exists())
        self.assertFalse(InventoryItem.objects.exists())

    def test_permission_required(self):
        user = User.objects.create_user("reader", password="password")
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("incoming_inventory")).status_code, 403)
        self.assertEqual(self.post("add").status_code, 403)

    def test_filters_and_manual_row(self):
        self.assertEqual(self.post("add").status_code, 302)
        self.assertEqual(self.batch.lines.count(), 1)
        self.assertContains(self.client.get(reverse("incoming_inventory"), {"stage": "QC"}), "eBay rolls")
        self.assertNotContains(self.client.get(reverse("incoming_inventory"), {"stage": "ARCHIVED"}), "eBay rolls")

    def test_mixed_mint_rolls_local(self):
        _, rows, _, _ = read_purchase(SimpleUploadedFile("order.txt", b"3 rolls 1943 P,D,S Lincoln cent $90.00"))
        self.assertEqual([row["date_mm"] for row in rows], ["1943-P", "1943-D", "1943-S"])
        self.assertEqual(sum(row["cost_basis"] for row in rows), Decimal("90"))
        self.assertTrue(all(row["destination"] == "TUBES" and row["quantity"] == 1 for row in rows))
        self.assertTrue(all(row["coins_per_roll"] is None for row in rows))

    def test_scanned_document_without_ai_keeps_manual_path(self):
        response = self.client.post(reverse("incoming_inventory_upload"), {"invoice": SimpleUploadedFile("order.png", b"image")})
        self.assertEqual(response.status_code, 302)
        batch = Batch.objects.exclude(pk=self.batch.pk).get()
        self.assertEqual(batch.stage, "REVIEW")
        self.assertEqual(batch.lines.count(), 0)

    def test_creation_failure_rolls_back_all_inventory(self):
        line = self.line(quantity=2, received_quantity=2)
        from django.db import IntegrityError
        with patch("portalapp.intake.Container.objects.create", side_effect=IntegrityError("collision")):
            self.post("import", [line.pk])
        line.refresh_from_db()
        self.assertIsNone(line.imported_at)
        self.assertFalse(Container.objects.exists())

    def test_excel_and_pdf_readers(self):
        from openpyxl import Workbook
        from reportlab.pdfgen.canvas import Canvas
        book = Workbook()
        book.active.append(["description", "date", "denom", "quantity", "line total"])
        book.active.append(["1943-D cent roll", "1943-D", "1c", 3, 90])
        out = BytesIO()
        book.save(out)
        _, rows, _, _ = read_purchase(SimpleUploadedFile("order.xlsx", out.getvalue()))
        self.assertEqual(rows[0]["quantity"], 3)
        self.assertEqual(rows[0]["cost_basis"], Decimal("90"))
        out = BytesIO()
        pdf = Canvas(out)
        pdf.drawString(40, 700, "1943-D 1c Lincoln Cent roll $30.00")
        pdf.save()
        _, rows, _, _ = read_purchase(SimpleUploadedFile("order.pdf", out.getvalue()))
        self.assertEqual(rows[0]["destination"], "TUBES")

    def test_ai_image_metadata_and_duplicate_order(self):
        payload = {"vendor": "Example seller", "invoice_number": "ORDER-10", "shipping": "5.00", "tax": "2.00",
                   "purchase_date": "2026-11-07", "items": [{"raw_description": "1943-D roll", "quantity": 1,
                   "destination": "TUBES", "date_mm": "1943-D", "denomination": "1c", "cost_basis": "30"}]}
        def response(*args, **kwargs):
            return BytesIO(json.dumps({"output_text": json.dumps(payload)}).encode())
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), patch("urllib.request.urlopen", side_effect=response) as api:
            first = self.client.post(reverse("incoming_inventory_upload"), {"invoice": SimpleUploadedFile("a.png", b"first")})
            second = self.client.post(reverse("incoming_inventory_upload"), {"invoice": SimpleUploadedFile("b.png", b"second")})
            self.assertEqual(first.url, second.url)
            self.assertIn(b"input_image", api.call_args.args[0].data)
        batch = Batch.objects.exclude(pk=self.batch.pk).get()
        self.assertEqual(batch.shipping, Decimal("5"))
        self.assertEqual(batch.lines.count(), 1)

    def test_missing_cost_blocks_approval_and_document_requires_permission(self):
        line = self.line(cost_basis=None)
        self.assertContains(self.post("import", [line.pk]), "Enter merchandise costs")
        self.client.logout()
        response = self.client.get(reverse("incoming_document", args=[self.batch.pk]))
        self.assertEqual(response.status_code, 302)

    def test_roll_receipt_uses_total_coin_count(self):
        line = self.line(coins_per_roll=50, received_quantity=50)
        response = self.post("import", [line.pk])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Container.objects.count(), 1)

    def test_approval_moves_review_purchase_to_quality_check(self):
        self.batch.stage = "REVIEW"
        self.batch.save(update_fields=["stage"])
        line = self.line(coins_per_roll=50, received_quantity=50)
        response = self.post("import", [line.pk])
        self.assertEqual(response.status_code, 302)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.stage, "QC")
        self.assertEqual(Container.objects.count(), 1)

    def test_coins_per_roll_requires_tube_destination(self):
        line = self.line(destination="NUMISMATIC", coins_per_roll=50, received_quantity=50)
        response = self.post("save")
        self.assertContains(response, "Choose Tubes when using Coins per roll")

    def test_database_document_survives_missing_media_file(self):
        self.batch.source_file = "incoming_invoices/missing.png"
        self.batch.source_blob = b"original-image"
        self.batch.source_name = "purchase.png"
        self.batch.source_content_type = "image/png"
        self.batch.save()
        response = self.client.get(reverse("incoming_document", args=[self.batch.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"original-image")

    def test_missing_legacy_document_is_404_not_500(self):
        self.batch.source_file = "incoming_invoices/missing.pdf"
        self.batch.save()
        response = self.client.get(reverse("incoming_document", args=[self.batch.pk]))
        self.assertEqual(response.status_code, 404)

    def test_replacing_document_ignores_invalid_row_and_stores_durably(self):
        self.line(quantity=1, received_quantity=50)
        response = self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), {
            "action": "replace_document",
            "original_document": SimpleUploadedFile("replacement.pdf", b"replacement", content_type="application/pdf"),
        })
        self.assertEqual(response.status_code, 302)
        self.batch.refresh_from_db()
        self.assertEqual(bytes(self.batch.source_blob), b"replacement")
        self.assertEqual(self.batch.source_name, "replacement.pdf")
        self.assertTrue(self.batch.source_file)
        self.assertTrue(self.batch.source_file.storage.exists(self.batch.source_file.name))

    def test_save_review_also_stores_selected_document(self):
        self.line()
        data = purchase_post(self.batch, "save")
        data["original_document"] = SimpleUploadedFile(
            "ebay-order.pdf", b"purchase-document", content_type="application/pdf"
        )
        response = self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith("#review-quality-check"))
        self.batch.refresh_from_db()
        self.assertEqual(bytes(self.batch.source_blob), b"purchase-document")
        self.assertEqual(self.batch.source_name, "ebay-order.pdf")

    def test_ai_timeout_falls_back_to_local_reader(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), patch("urllib.request.urlopen", side_effect=TimeoutError):
            response = self.client.post(reverse("incoming_inventory_upload"), {
                "invoice": SimpleUploadedFile("timeout.txt", b"1943-D 1c Lincoln Cent roll $30.00")})
        self.assertEqual(response.status_code, 302)
        batch = Batch.objects.exclude(pk=self.batch.pk).get()
        self.assertEqual(batch.lines.count(), 1)
        self.assertIn("Local extraction", batch.parser_notes)
        self.assertTrue(batch.source_file.storage.exists(batch.source_file.name))
        self.assertFalse(Container.objects.exists())

    def test_ai_receives_original_pdf_layout_even_when_text_is_extractable(self):
        from reportlab.pdfgen.canvas import Canvas
        out = BytesIO()
        pdf = Canvas(out)
        pdf.drawString(40, 700, "1943-D 1c Lincoln Cent roll $30.00")
        pdf.save()
        payload = {"items": [{"raw_description": "1943-D roll", "destination": "TUBES",
                              "date_mm": "1943-D", "denomination": "1c", "quantity": 1,
                              "cost_basis": "30"}]}

        def response(*args, **kwargs):
            return BytesIO(json.dumps({"output_text": json.dumps(payload)}).encode())

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), patch("urllib.request.urlopen", side_effect=response) as api:
            _, rows, _, note = read_purchase(SimpleUploadedFile("invoice.pdf", out.getvalue()))

        self.assertEqual(len(rows), 1)
        self.assertIn("AI", note)
        request_body = json.loads(api.call_args.args[0].data)
        content = request_body["input"][0]["content"]
        self.assertTrue(any(part.get("type") == "input_file" for part in content))

    def test_ai_invoice_date_and_summary_rows_are_not_created_as_items(self):
        payload = {
            "purchase_date": "2026-11-03",
            "items": [
                {"raw_description": "Invoice Date 11/03/2026", "date_mm": "2026-11-03"},
                {"raw_description": "Grand Total $125.00", "cost_basis": "125.00"},
                {"raw_description": "1943-D Lincoln cent roll", "date_mm": "1943-D",
                 "denomination": "1c", "series": "Lincoln Cent", "destination": "TUBES",
                 "quantity": 1, "cost_basis": "125.00"},
            ],
        }

        def response(*args, **kwargs):
            return BytesIO(json.dumps({"output_text": json.dumps(payload)}).encode())

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), patch("urllib.request.urlopen", side_effect=response):
            _, rows, _, _ = read_purchase(SimpleUploadedFile("invoice.png", b"image"))

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["date_mm"], "1943-D")

    def test_unwanted_draft_item_can_be_deleted_without_validating_other_rows(self):
        unwanted = self.line(raw_description="Invoice Date 11/03/2026", date_mm="2026-11-03",
                             denomination="", series="", cost_basis=None, checked=False)

        response = self.client.post(
            reverse("incoming_inventory_batch", args=[self.batch.pk]),
            {"action": f"delete:{unwanted.pk}"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Line.objects.filter(pk=unwanted.pk).exists())
        page = self.client.get(reverse("incoming_inventory_batch", args=[self.batch.pk]))
        self.assertNotContains(page, "Invoice Date 11/03/2026")

    def test_reread_replaces_drafts_only_after_success(self):
        old = self.line(raw_description="Bad extraction")
        self.batch.source_blob = b"invoice"
        self.batch.source_name = "invoice.png"
        self.batch.source_content_type = "image/png"
        self.batch.save()
        extracted = rows_from_manual_text("1881-S Morgan dollar PCGS MS64 $95")

        with patch("portalapp.intake.read_purchase", return_value=("text", extracted, {}, "Invoice read with AI.")):
            response = self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), {"action": "reparse"})

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Line.objects.filter(pk=old.pk).exists())
        self.assertEqual(self.batch.lines.count(), 1)
        self.assertIn("1881-S", self.batch.lines.get().raw_description)

    def test_failed_reread_keeps_existing_drafts(self):
        old = self.line(raw_description="Keep this draft")
        self.batch.source_blob = b"invoice"
        self.batch.source_name = "invoice.png"
        self.batch.save()

        with patch("portalapp.intake.read_purchase", return_value=("", [], {}, "Reader found no items.")):
            response = self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), {"action": "reparse"})

        self.assertEqual(response.status_code, 302)
        self.assertTrue(Line.objects.filter(pk=old.pk).exists())

        with patch("portalapp.intake.read_purchase", side_effect=RuntimeError("reader failure")):
            response = self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), {"action": "reparse"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your existing drafts were not changed")
        self.assertTrue(Line.objects.filter(pk=old.pk).exists())

    def test_manual_paste_creates_editable_draft_per_line(self):
        response = self.client.post(reverse("incoming_inventory_batch", args=[self.batch.pk]), {
            "action": "quick_add",
            "manual_lines": "1943-D Lincoln cent roll $30\n1881-S Morgan dollar PCGS MS64 $95",
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.batch.lines.count(), 2)
        self.assertTrue(all(line.needs_review for line in self.batch.lines.all()))
