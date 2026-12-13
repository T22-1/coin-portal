from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core import mail
from django.db import connection
from django.db.utils import DatabaseError
from django.test import TestCase
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from decimal import Decimal
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from pypdf import PdfReader
from PIL import Image

from .models import Container, CrackoutEvent, IncomingInventoryBatch, InventoryItem, ItemPhoto, Location, PortalTask, PricingPlan, Product, Sale, SaleItem, SaleTube, Store, StoreListing, Submission, SubmissionItem, SubmissionTube, TubePhoto
from .views import LABEL_BUSINESS_NAME, LABEL_MARGIN_X, LABEL_WIDTH, NGC_CUSTOMER_NUMBER, _fit_code128, _pcgs_submission_number, _submission_form_number


def pdf_annotation_values(response):
    reader = PdfReader(BytesIO(response.content))
    values = {}
    for page in reader.pages:
        annotations = page.get("/Annots")
        if not annotations:
            continue
        for annotation_ref in annotations.get_object():
            annotation = annotation_ref.get_object()
            field_name = annotation.get("/T")
            if field_name:
                values[str(field_name)] = annotation.get("/V")
    return values


class PortalSmokeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="admin",
            password="admin12345",
            is_staff=True,
            is_superuser=True,
        )

    def test_tasks_page_creates_assignment_and_filters_mine(self):
        teammate = User.objects.create_user(username="teammate", password="password123")
        self.client.force_login(self.user)
        response = self.client.post(reverse("tasks"), {"action": "create", "title": "Pack submission", "assigned_to": teammate.id, "priority": "HIGH"})
        self.assertRedirects(response, reverse("tasks"))
        task = PortalTask.objects.get(title="Pack submission")
        self.assertEqual(task.assigned_to, teammate)
        self.assertEqual(task.created_by, self.user)
        self.assertNotContains(self.client.get(reverse("tasks")), "Pack submission")
        self.assertContains(self.client.get(f"{reverse('tasks')}?view=all"), "Pack submission")

    def test_store_dashboard_creates_a_show_channel(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("store_create"),
            {
                "name": "FUN Show 2027",
                "store_type": "SHOW",
                "location": "Booth 412 Case 2",
                "event_start": "2027-01-07",
                "event_end": "2027-01-10",
            },
        )

        store = Store.objects.get(name="FUN Show 2027")
        self.assertRedirects(response, reverse("store_detail", args=[store.slug]))
        self.assertEqual(store.store_type, "SHOW")
        self.assertEqual(store.location.name, "Booth 412 Case 2")
        self.assertContains(self.client.get(reverse("stores_dashboard")), "FUN Show 2027")

    def test_store_forms_reject_conflicting_names_and_backwards_dates(self):
        self.client.force_login(self.user)
        first = Store.objects.create(name="Primary eBay", store_type="EBAY")
        second = Store.objects.create(name="Wholesale", store_type="WHOLESALE")

        response = self.client.post(
            reverse("store_update", args=[second.slug]),
            {"name": first.name, "store_type": "WHOLESALE", "active": "1"},
        )
        self.assertRedirects(response, reverse("store_detail", args=[second.slug]))
        second.refresh_from_db()
        self.assertEqual(second.name, "Wholesale")

        response = self.client.post(
            reverse("store_create"),
            {
                "name": "Backwards Show",
                "store_type": "SHOW",
                "event_start": "2027-05-10",
                "event_end": "2027-05-01",
            },
        )
        self.assertRedirects(response, reverse("stores_dashboard"))
        self.assertFalse(Store.objects.filter(name="Backwards Show").exists())

    def test_global_search_finds_stores_and_store_listings(self):
        self.client.force_login(self.user)
        store = Store.objects.create(name="Treasure Coast eBay", store_type="EBAY")
        item = InventoryItem.objects.create(internal_id="ID-STORE-SEARCH")
        StoreListing.objects.create(
            store=store,
            item=item,
            channel_sku="EBAY-CHANNEL-55",
            external_listing_id="LISTING-987654",
        )

        store_response = self.client.get(reverse("global_search"), {"global_q": "Treasure Coast"})
        listing_response = self.client.get(reverse("global_search"), {"global_q": "LISTING-987654"})

        self.assertContains(store_response, store.name)
        self.assertContains(listing_response, item.internal_id)

    def test_inventory_bulk_lists_items_tubes_and_products_in_store(self):
        self.client.force_login(self.user)
        store = Store.objects.create(name="Wholesale Floor", store_type="WHOLESALE")
        item = InventoryItem.objects.create(internal_id="ID-STORE-001", ask_price=Decimal("125.00"))
        tube = Container.objects.create(internal_id="TUBE-STORE-001", quantity=20, ask_price=Decimal("300.00"))
        product = Product.objects.create(internal_id="PROD-STORE-001", name="Coin Flips", quantity=10, unit_price=Decimal("4.00"))

        response = self.client.post(
            reverse("inventory_bulk_move"),
            {
                "bulk_action": "store",
                "store_id": store.id,
                "selected_records": [
                    f"item:{item.internal_id}",
                    f"tube:{tube.internal_id}",
                    f"product:{product.internal_id}",
                ],
            },
        )

        self.assertRedirects(response, reverse("store_detail", args=[store.slug]))
        self.assertEqual(StoreListing.objects.filter(store=store).count(), 3)
        self.assertEqual(StoreListing.objects.get(store=store, item=item).price, Decimal("125.00"))
        self.assertEqual(StoreListing.objects.get(store=store, tube=tube).quantity, 20)
        self.assertEqual(StoreListing.objects.get(store=store, product=product).quantity, 10)

    def test_inventory_workflow_moves_coins_and_tubes_to_prep_and_returns(self):
        self.client.force_login(self.user)
        raw = InventoryItem.objects.create(internal_id="ID-PREP-RAW", holder="RAW")
        numismatic = InventoryItem.objects.create(internal_id="ID-PREP-NUM", holder="PCGS")
        tube = Container.objects.create(internal_id="TUBE-PREP-001")

        response = self.client.post(
            reverse("inventory_bulk_move"),
            {
                "bulk_action": "prep",
                "workflow_note": "Photograph before NGC submission",
                "selected_records": [
                    f"item:{raw.internal_id}",
                    f"item:{numismatic.internal_id}",
                    f"tube:{tube.internal_id}",
                ],
            },
        )

        self.assertRedirects(response, f"{reverse('inventory_master_list')}?workflow=prep")
        raw.refresh_from_db()
        numismatic.refresh_from_db()
        tube.refresh_from_db()
        self.assertEqual({raw.status, numismatic.status, tube.status}, {"PREP_GRADING"})
        self.assertIn("Photograph before NGC", raw.notes)
        prep_page = self.client.get(reverse("inventory_master_list"), {"workflow": "prep"})
        self.assertContains(prep_page, raw.internal_id)
        self.assertContains(prep_page, numismatic.internal_id)
        self.assertContains(prep_page, tube.internal_id)

        response = self.client.post(
            reverse("inventory_bulk_move"),
            {
                "bulk_action": "return",
                "workflow_note": "Failed in-hand inspection",
                "selected_records": [f"item:{raw.internal_id}", f"tube:{tube.internal_id}"],
            },
        )
        self.assertRedirects(response, f"{reverse('inventory_master_list')}?workflow=returns")
        raw.refresh_from_db()
        tube.refresh_from_db()
        self.assertEqual(raw.status, "RETURN_PENDING")
        self.assertEqual(tube.status, "RETURN_PENDING")
        self.assertIn("Failed in-hand inspection", tube.notes)

    def test_inventory_page_separates_raw_and_numismatic_categories(self):
        self.client.force_login(self.user)
        raw = InventoryItem.objects.create(internal_id="ID-RAW-FOLDER", holder="RAW")
        slab = InventoryItem.objects.create(internal_id="ID-NUM-FOLDER", holder="NGC")

        raw_page = self.client.get(reverse("inventory_master_list"), {"category": "raw"})
        numismatic_page = self.client.get(reverse("inventory_master_list"), {"category": "numismatic"})

        self.assertContains(raw_page, raw.internal_id)
        self.assertNotContains(raw_page, slab.internal_id)
        self.assertContains(numismatic_page, slab.internal_id)
        self.assertNotContains(numismatic_page, raw.internal_id)

    def test_show_listing_updates_physical_location(self):
        self.client.force_login(self.user)
        location = Location.objects.create(name="FUN Booth 412")
        store = Store.objects.create(name="FUN Show", store_type="SHOW", location=location)
        item = InventoryItem.objects.create(internal_id="ID-SHOW-001")

        self.client.post(
            reverse("store_add_listings", args=[store.slug]),
            {"codes": item.internal_id},
        )

        item.refresh_from_db()
        self.assertEqual(item.location, location)
        self.assertEqual(item.show_location, store.name)
        self.assertEqual(item.status, "LISTED")

    def test_store_sale_closes_cross_listings(self):
        self.client.force_login(self.user)
        sold_store = Store.objects.create(name="eBay Main", store_type="EBAY")
        other_store = Store.objects.create(name="eBay Wholesale", store_type="EBAY")
        item = InventoryItem.objects.create(internal_id="ID-CROSS-001", ask_price=Decimal("500.00"))
        sold_listing = StoreListing.objects.create(store=sold_store, item=item, price=Decimal("500.00"))
        other_listing = StoreListing.objects.create(store=other_store, item=item, price=Decimal("525.00"))
        session = self.client.session
        session["sale_batch"] = [item.internal_id]
        session.save()

        response = self.client.post(
            reverse("sale_complete"),
            {
                "store_id": sold_store.id,
                "external_order_id": "EBAY-ORDER-55",
                "marketplace_fees": "65.00",
                f"price_{item.internal_id}": "500.00",
            },
        )

        sale = Sale.objects.get(external_order_id="EBAY-ORDER-55")
        self.assertRedirects(response, reverse("sale_invoice_pdf", args=[sale.id]))
        self.assertEqual(sale.store, sold_store)
        self.assertEqual(sale.marketplace_fees, Decimal("65.00"))
        sold_listing.refresh_from_db()
        other_listing.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(sold_listing.status, "SOLD")
        self.assertEqual(other_listing.status, "ENDED")
        self.assertEqual(item.status, "SOLD")

    def test_ebay_sale_marks_tube_sold_and_keeps_order_number(self):
        self.client.force_login(self.user)
        store = Store.objects.create(name="Primary eBay", store_type="EBAY")
        tube = Container.objects.create(internal_id="TUBE-EBAY-SOLD", ask_price=Decimal("225.00"))
        session = self.client.session
        session["sale_batch"] = [tube.internal_id]
        session.save()

        self.client.post(
            reverse("sale_complete"),
            {
                "store_id": store.id,
                "external_order_id": "EBAY-ORDER-7788",
                f"price_{tube.internal_id}": "210.00",
            },
        )

        tube.refresh_from_db()
        sale = Sale.objects.get(external_order_id="EBAY-ORDER-7788")
        self.assertEqual(tube.status, "SOLD")
        self.assertEqual(sale.store, store)
        self.assertEqual(sale.tube_lines.get().sold_price, Decimal("210.00"))

    def test_admin_bulk_move_lists_inventory_in_store(self):
        self.client.force_login(self.user)
        store = Store.objects.create(name="Admin Store", store_type="DIRECT")
        item = InventoryItem.objects.create(internal_id="ID-ADMIN-STORE")

        response = self.client.post(
            reverse("admin:portalapp_inventoryitem_changelist"),
            {
                "action": "move_selected_records",
                "_selected_action": [item.id],
                "destination": "store",
                "store_id": store.id,
                "apply": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(StoreListing.objects.filter(store=store, item=item).exists())

    def test_authenticated_pages_show_global_search(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("global_search"))
        self.assertContains(response, "Search any SKU")

    def test_global_search_finds_products_items_tubes_and_submissions(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-GLOBAL-001",
            holder="RAW",
            cert_number="CERT-MASS-77",
        )
        tube = Container.objects.create(
            internal_id="TUBE-GLOBAL-001",
            label_text="MASS-SEARCH tube",
        )
        product = Product.objects.create(
            internal_id="PROD-GLOBAL-001",
            name="Coin Flips",
            sku="MASS-SEARCH-SKU",
        )
        submission = Submission.objects.create(
            internal_id="SUB-GLOBAL-001",
            service="NGC",
            tracking_number="MASS-SEARCH-TRACKING",
        )

        for query, expected in (
            ("CERT-MASS-77", item.internal_id),
            ("MASS-SEARCH tube", tube.internal_id),
            ("MASS-SEARCH-SKU", product.internal_id),
            ("MASS-SEARCH-TRACKING", submission.internal_id),
        ):
            with self.subTest(query=query):
                response = self.client.get(reverse("global_search"), {"global_q": query})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, expected)

    def test_global_search_requires_a_query_before_showing_results(self):
        self.client.force_login(self.user)
        Product.objects.create(internal_id="PROD-HIDDEN-001", name="Hidden product", sku="HIDDEN-SKU")

        response = self.client.get(reverse("global_search"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a SKU or identifier above")
        self.assertNotContains(response, "PROD-HIDDEN-001")

    def test_admin_pages_show_global_search(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("admin_global_search"))
        self.assertContains(response, "Search all records")

    def test_admin_global_search_finds_product_sku_with_edit_link(self):
        self.client.force_login(self.user)
        product = Product.objects.create(
            internal_id="PROD-ADMIN-SEARCH",
            name="Guardhouse Box",
            sku="BACKEND-SKU-55",
        )

        response = self.client.get(reverse("admin_global_search"), {"global_q": "BACKEND-SKU-55"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, product.internal_id)
        self.assertContains(response, reverse("admin:portalapp_product_change", args=[product.id]))

    def test_admin_inventory_bulk_move_adds_selected_items_to_submission(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-ADMIN-MOVE", service="NGC")
        item = InventoryItem.objects.create(internal_id="ID-ADMIN-MOVE", status="IN_STOCK")

        response = self.client.post(
            reverse("admin:portalapp_inventoryitem_changelist"),
            {
                "action": "move_selected_records",
                "_selected_action": [item.id],
                "destination": "submission",
                "submission_id": submission.id,
                "apply": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(SubmissionItem.objects.filter(submission=submission, item=item).exists())
        item.refresh_from_db()
        self.assertEqual(item.status, "AT_GRADING")

    def test_admin_inventory_bulk_move_shows_destination_screen(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-ADMIN-PICK")

        response = self.client.post(
            reverse("admin:portalapp_inventoryitem_changelist"),
            {
                "action": "move_selected_records",
                "_selected_action": [item.id],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Move selected records")
        self.assertContains(response, "Sale batch")
        self.assertContains(response, "Choose when moving to a submission")

    def test_admin_tube_bulk_move_returns_selected_tube_to_inventory(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-ADMIN-TUBE", service="NGC")
        tube = Container.objects.create(internal_id="TUBE-ADMIN-MOVE", quantity=20)
        SubmissionTube.objects.create(submission=submission, tube=tube)

        response = self.client.post(
            reverse("admin:portalapp_container_changelist"),
            {
                "action": "move_selected_records",
                "_selected_action": [tube.id],
                "destination": "inventory",
                "apply": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(SubmissionTube.objects.filter(tube=tube).exists())

    def test_task_assignee_can_complete_task(self):
        teammate = User.objects.create_user(username="teammate", password="password123")
        task = PortalTask.objects.create(title="Check inventory", assigned_to=teammate, created_by=self.user)
        self.client.force_login(teammate)
        response = self.client.post(reverse("tasks"), {"action": "status", "task_id": task.id, "status": "DONE"})
        self.assertEqual(response.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.status, "DONE")

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="tasks@example.com",
        PORTAL_BASE_URL="https://portal.example.com",
    )
    def test_urgent_task_emails_assignee(self):
        teammate = User.objects.create_user(
            username="urgent-user",
            email="urgent@example.com",
            password="password123",
        )

        task = PortalTask.objects.create(
            title="Ship grading package",
            details="Use overnight service.",
            assigned_to=teammate,
            created_by=self.user,
            priority="URGENT",
        )

        self.assertTrue(task._urgent_email_sent)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["urgent@example.com"])
        self.assertIn("[URGENT]", mail.outbox[0].subject)
        self.assertIn("Ship grading package", mail.outbox[0].body)
        self.assertIn("https://portal.example.com/tasks/", mail.outbox[0].body)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_non_urgent_task_does_not_email_assignee(self):
        teammate = User.objects.create_user(
            username="normal-user",
            email="normal@example.com",
            password="password123",
        )

        PortalTask.objects.create(
            title="Count supplies",
            assigned_to=teammate,
            created_by=self.user,
            priority="HIGH",
        )

        self.assertEqual(len(mail.outbox), 0)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_urgent_task_reports_unsent_without_mail_provider(self):
        teammate = User.objects.create_user(
            username="unconfigured-email-user",
            email="recipient@example.com",
            password="password123",
        )

        task = PortalTask.objects.create(
            title="Urgent task without provider",
            assigned_to=teammate,
            created_by=self.user,
            priority="URGENT",
        )

        self.assertFalse(task._urgent_email_sent)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_urgent_task_only_reemails_when_assignee_changes(self):
        first = User.objects.create_user(username="first-user", email="first@example.com", password="password123")
        second = User.objects.create_user(username="second-user", email="second@example.com", password="password123")
        task = PortalTask.objects.create(
            title="Urgent follow-up",
            assigned_to=first,
            created_by=self.user,
            priority="URGENT",
        )
        task.details = "More detail"
        task.save()
        self.assertEqual(len(mail.outbox), 1)

        task.assigned_to = second
        task.save()

        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[-1].to, ["second@example.com"])

    def test_login_page_loads(self):
        response = self.client.get(reverse("login"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Coin Portal Login")
        self.assertNotContains(response, "admin12345")

    def test_home_shows_pricing_when_signed_out(self):
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CoinPortal 365 Pricing")

    def test_pricing_shows_when_signed_out(self):
        response = self.client.get(reverse("pricing"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CoinPortal 365 Pricing")
        self.assertContains(response, "/privacy/")
        self.assertContains(response, "cookie-banner")

    def test_legal_pages_load_publicly(self):
        for route_name, heading in (
            ("legal", "Legal Terms"),
            ("privacy", "Privacy Policy"),
            ("cookies", "Cookie Policy"),
        ):
            with self.subTest(route_name=route_name):
                response = self.client.get(reverse(route_name))

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, heading)
                self.assertContains(response, "Keystone Capital Holdings")
                self.assertContains(response, "5020 Old Ellis Point")

    def test_dashboard_redirects_to_login_when_signed_out(self):
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_item_page_shows_attached_photos(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-PHOTO-001")
        ItemPhoto.objects.create(item=item, image="item_photos/example.jpg", tag="obverse")

        response = self.client.get(reverse("item_by_code", kwargs={"code": item.internal_id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/media/item_photos/example.jpg")
        self.assertContains(response, "Obverse")
        self.assertContains(response, "Add or manage photos")

    def test_item_photo_is_resized_and_saved_as_jpeg(self):
        item = InventoryItem.objects.create(internal_id="ID-PHOTO-002")
        source = BytesIO()
        Image.new("RGB", (3000, 1800), "navy").save(source, format="PNG")
        upload = SimpleUploadedFile("large-photo.png", source.getvalue(), content_type="image/png")
        photo = ItemPhoto(item=item, image=upload, tag="reverse")

        with patch("django.db.models.Model.save") as model_save:
            photo.save()

        model_save.assert_called_once()
        self.assertTrue(photo.image.name.endswith(".jpg"))
        optimized = Image.open(photo.image)
        self.assertEqual(optimized.format, "JPEG")
        self.assertLessEqual(max(optimized.size), 2400)

    def test_tube_page_shows_attached_photos(self):
        self.client.force_login(self.user)
        tube = Container.objects.create(internal_id="TUBE-PHOTO-001", label_text="1943-D cents", quantity=50)
        TubePhoto.objects.create(tube=tube, image="tube_photos/example.jpg", tag="full tube")

        response = self.client.get(reverse("tube_by_code", kwargs={"code": tube.internal_id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/media/tube_photos/example.jpg")
        self.assertContains(response, "Full Tube")
        self.assertContains(response, "Add or manage photos")

    def test_tube_photo_is_resized_and_saved_as_jpeg(self):
        tube = Container.objects.create(internal_id="TUBE-PHOTO-002", label_text="Wheat cents", quantity=50)
        source = BytesIO()
        Image.new("RGB", (3000, 1800), "navy").save(source, format="PNG")
        upload = SimpleUploadedFile("large-tube-photo.png", source.getvalue(), content_type="image/png")
        photo = TubePhoto(tube=tube, image=upload, tag="contents")

        with patch("django.db.models.Model.save") as model_save:
            photo.save()

        model_save.assert_called_once()
        self.assertTrue(photo.image.name.endswith(".jpg"))
        optimized = Image.open(photo.image)
        self.assertEqual(optimized.format, "JPEG")
        self.assertLessEqual(max(optimized.size), 2400)

    def test_tube_admin_includes_photo_uploads(self):
        self.client.force_login(self.user)
        tube = Container.objects.create(internal_id="TUBE-PHOTO-003", label_text="Wheat cents", quantity=50)

        response = self.client.get(reverse("admin:portalapp_container_change", args=[tube.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Tube photos")

    def test_tubes_page_has_single_and_bulk_label_controls(self):
        self.client.force_login(self.user)
        tube = Container.objects.create(internal_id="TUBE-LABEL-001", label_text="1943-D cents", quantity=50)

        response = self.client.get(f"{reverse('inventory_master_list')}?category=tubes")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Print Selected Labels")
        self.assertContains(response, reverse("label_tube_pdf", kwargs={"code": tube.internal_id}))

    def test_inventory_bulk_labels_renders_selected_tube_labels(self):
        self.client.force_login(self.user)
        tube = Container.objects.create(internal_id="TUBE-LABEL-002", label_text="1950-D halves", quantity=20)

        response = self.client.post(
            reverse("inventory_bulk_move"),
            {"selected_records": [f"tube:{tube.internal_id}"], "bulk_action": "labels"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("inventory-labels.pdf", response["Content-Disposition"])

    def test_admin_tube_list_has_per_row_label_link(self):
        self.client.force_login(self.user)
        tube = Container.objects.create(internal_id="TUBE-LABEL-003", label_text="1964 halves", quantity=20)

        response = self.client.get(reverse("admin:portalapp_container_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("label_tube_pdf", kwargs={"code": tube.internal_id}))

    def test_pricing_page_shows_public_active_plans(self):
        self.client.force_login(self.user)
        PricingPlan.objects.create(
            name="Dealer Pro",
            slug="dealer-pro",
            tagline="Built for active coin dealers.",
            price="149.00",
            stripe_price_id="price_test_123",
            feature_bullets="Inventory\nSubmission forms\nSales workflow",
            is_featured=True,
        )
        PricingPlan.objects.create(
            name="Hidden",
            slug="hidden",
            price="1.00",
            is_public=False,
        )

        response = self.client.get(reverse("pricing"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dealer Pro")
        self.assertContains(response, "price_test_123")
        self.assertNotContains(response, "Hidden")

    def test_pricing_plan_is_hidden_from_admin_index(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Pricing plans")

    def test_sale_line_models_are_hidden_from_admin_index(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sales")
        self.assertNotContains(response, "Sale items")
        self.assertNotContains(response, "Sale tubes")

    def test_label_printing_admin_pages_show_250_rows(self):
        from .admin import ContainerAdmin, InventoryItemAdmin, ProductAdmin

        self.assertEqual(InventoryItemAdmin.list_per_page, 250)
        self.assertEqual(ContainerAdmin.list_per_page, 250)
        self.assertEqual(ProductAdmin.list_per_page, 250)

    def test_incoming_inventory_batches_plural_is_spelled_correctly(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Incoming inventory batches")
        self.assertNotContains(response, "Incoming inventory batchs")

    def test_admin_uses_inventory_and_numismatic_labels(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Inventory")
        self.assertContains(response, "Numismatic")
        self.assertContains(response, "Raw")
        self.assertNotContains(response, "Inventory items")

    def test_admin_reports_tab_opens_report_chooser(self):
        self.client.force_login(self.user)

        index_response = self.client.get(reverse("admin:index"))
        reports_response = self.client.get(reverse("admin:portalapp_report_changelist"))

        self.assertEqual(index_response.status_code, 200)
        self.assertContains(index_response, "Reports")
        self.assertEqual(reports_response.status_code, 200)
        self.assertContains(reports_response, "Choose the report area you want to open.")
        self.assertContains(reports_response, "Inventory")
        self.assertContains(reports_response, "Tubes")
        self.assertContains(reports_response, "Products")
        self.assertContains(reports_response, "Submissions")
        self.assertContains(reports_response, "Sales")
        self.assertContains(reports_response, "Profit &amp; Loss")
        self.assertContains(reports_response, reverse("admin:portalapp_report_detail", kwargs={"report_type": "inventory"}))
        self.assertContains(reports_response, reverse("admin:portalapp_report_detail", kwargs={"report_type": "tubes"}))
        self.assertContains(reports_response, reverse("admin:portalapp_report_detail", kwargs={"report_type": "products"}))

    def test_admin_product_report_shows_quantity_summary(self):
        self.client.force_login(self.user)
        Product.objects.create(name="Storage Boxes", sku="BOX-100", quantity=500, cost_basis="1.00", unit_price="2.50")
        Product.objects.create(name="Display Stands", sku="STAND-25", quantity=25, cost_basis="2.00", unit_price="5.00")

        response = self.client.get(reverse("admin:portalapp_report_detail", kwargs={"report_type": "products"}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Products Report")
        self.assertContains(response, "Total products")
        self.assertContains(response, "Total quantity")
        self.assertContains(response, "525")
        self.assertContains(response, "Total value")
        self.assertContains(response, "$1,375.00")
        self.assertContains(response, "Total cost")
        self.assertContains(response, "$550.00")
        self.assertContains(response, "Potential gross")
        self.assertContains(response, "$825.00")
        self.assertContains(response, "Aging Summary")
        self.assertContains(response, "Storage Boxes")
        self.assertContains(response, "BOX-100")

    def test_admin_tube_report_uses_tube_cost(self):
        self.client.force_login(self.user)
        Container.objects.create(label_text="BU roll", quantity=10, cost_basis="50.00", ask_price="125.00")

        response = self.client.get(reverse("admin:portalapp_report_detail", kwargs={"report_type": "tubes"}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Tubes Report")
        self.assertContains(response, "Total cost")
        self.assertContains(response, "$50.00")
        self.assertContains(response, "Potential gross")
        self.assertContains(response, "$75.00")

    def test_admin_inventory_report_opens_report_page(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-REPORT-001",
            date_mm="1889",
            denomination="1c",
            series="Indian Head Cent",
            holder="PCGS",
            grade_text="PR66BN",
            cert_number="51076687",
            ask_price="2000.00",
            cost_basis="1200.00",
        )
        InventoryItem.objects.filter(pk=item.pk).update(created_at=timezone.now() - timedelta(days=95))

        response = self.client.get(reverse("admin:portalapp_report_detail", kwargs={"report_type": "inventory"}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Inventory Report")
        self.assertContains(response, "Total items")
        self.assertContains(response, "Total ask value")
        self.assertContains(response, "$2,000.00")
        self.assertContains(response, "Total cost")
        self.assertContains(response, "$1,200.00")
        self.assertContains(response, "Potential gross")
        self.assertContains(response, "$800.00")
        self.assertContains(response, "Aging Summary")
        self.assertContains(response, "91+ days")
        self.assertContains(response, "ID-REPORT-001")
        self.assertContains(response, "51076687")
        self.assertContains(response, reverse("admin:portalapp_report_export", kwargs={"report_type": "inventory", "export_format": "csv"}))
        self.assertContains(response, reverse("admin:portalapp_report_export", kwargs={"report_type": "inventory", "export_format": "xlsx"}))
        self.assertContains(response, reverse("admin:portalapp_report_export", kwargs={"report_type": "inventory", "export_format": "pdf"}))

    def test_admin_report_exports_csv_xlsx_and_pdf(self):
        self.client.force_login(self.user)
        InventoryItem.objects.create(internal_id="ID-EXPORT-001", date_mm="1889", denomination="1c")

        csv_response = self.client.get(
            reverse("admin:portalapp_report_export", kwargs={"report_type": "inventory", "export_format": "csv"})
        )
        xlsx_response = self.client.get(
            reverse("admin:portalapp_report_export", kwargs={"report_type": "inventory", "export_format": "xlsx"})
        )
        pdf_response = self.client.get(
            reverse("admin:portalapp_report_export", kwargs={"report_type": "inventory", "export_format": "pdf"})
        )

        self.assertEqual(csv_response.status_code, 200)
        self.assertEqual(csv_response["Content-Type"], "text/csv")
        self.assertIn("ID-EXPORT-001", csv_response.content.decode())
        self.assertEqual(xlsx_response.status_code, 200)
        self.assertEqual(
            xlsx_response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertTrue(xlsx_response.content.startswith(b"PK"))
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response["Content-Type"], "application/pdf")
        self.assertTrue(pdf_response.content.startswith(b"%PDF"))

    def test_admin_profit_loss_report_shows_revenue_cost_and_profit(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-PL-001",
            date_mm="1950-D",
            denomination="50c",
            series="Franklin Half Dollar",
            cost_basis="900.00",
        )
        sale = Sale.objects.create()
        SaleItem.objects.create(sale=sale, item=item, sold_price="1500.00")

        response = self.client.get(reverse("admin:portalapp_report_detail", kwargs={"report_type": "profit-loss"}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Profit &amp; Loss Report")
        self.assertContains(response, "Revenue")
        self.assertContains(response, "$1,500.00")
        self.assertContains(response, "Cost basis")
        self.assertContains(response, "$900.00")
        self.assertContains(response, "Gross profit")
        self.assertContains(response, "$600.00")
        self.assertContains(response, "40.0%")

    def test_product_admin_tab_supports_quantity_products(self):
        self.client.force_login(self.user)
        product = Product.objects.create(name="Storage Boxes", sku="BOX-100", quantity=500, cost_basis="1.25", unit_price="2.50")

        index_response = self.client.get(reverse("admin:index"))
        list_response = self.client.get(reverse("admin:portalapp_product_changelist"))
        add_response = self.client.get(reverse("admin:portalapp_product_add"))

        self.assertEqual(index_response.status_code, 200)
        self.assertContains(index_response, "Products")
        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, product.internal_id)
        self.assertContains(list_response, "Storage Boxes")
        self.assertContains(list_response, "500")
        self.assertContains(list_response, "1.25")
        self.assertEqual(add_response.status_code, 200)
        self.assertContains(add_response, "Leave blank to generate automatically.")
        self.assertContains(add_response, "Cost")

    def test_numismatic_admin_bulk_upload_imports_csv_rows(self):
        self.client.force_login(self.user)
        upload = SimpleUploadedFile(
            "coins.csv",
            b"internal_id,date / mint mark,denomination,series,grading company,grade,cert number,ask price,cost\n"
            b"ID-BULK-001,1889,1c,Indian Head Cent,PCGS,PR66BN,51076687,2000.00,1200.00\n",
            content_type="text/csv",
        )

        list_response = self.client.get(reverse("admin:portalapp_numismaticitem_changelist"))
        response = self.client.post(
            reverse("admin:portalapp_numismaticitem_bulk_upload"),
            {"bulk_file": upload},
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, "Bulk Upload Numismatic")
        self.assertEqual(response.status_code, 302)
        item = InventoryItem.objects.get(internal_id="ID-BULK-001")
        self.assertEqual(item.date_mm, "1889")
        self.assertEqual(item.denomination, "1c")
        self.assertEqual(item.holder, "PCGS")
        self.assertEqual(item.grade_text, "PR66BN")
        self.assertEqual(item.cert_number, "51076687")
        self.assertEqual(item.ask_price, Decimal("2000.00"))
        self.assertEqual(item.cost_basis, Decimal("1200.00"))

    def test_numismatic_admin_bulk_upload_auto_detects_headerless_csv_rows(self):
        self.client.force_login(self.user)
        upload = SimpleUploadedFile(
            "coins.csv",
            b"1939,50c,Walking Liberty Half Dollar,CACG,PR67+,8991015409,2500.00\n",
            content_type="text/csv",
        )

        response = self.client.post(
            reverse("admin:portalapp_numismaticitem_bulk_upload"),
            {"bulk_file": upload},
        )

        self.assertEqual(response.status_code, 302)
        item = InventoryItem.objects.get(cert_number="8991015409")
        self.assertEqual(item.date_mm, "1939")
        self.assertEqual(item.denomination, "50c")
        self.assertEqual(item.series, "Walking Liberty Half Dollar")
        self.assertEqual(item.holder, "CACG")
        self.assertEqual(item.grade_text, "PR67+")
        self.assertEqual(item.cost_basis, Decimal("2500.00"))

    def test_numismatic_admin_bulk_upload_auto_detects_pdf_rows(self):
        self.client.force_login(self.user)
        pdf = BytesIO()
        c = canvas.Canvas(pdf)
        c.drawString(72, 720, "1889 1c Indian Head Cent PCGS PR66BN cert 51076687 $1200.00")
        c.save()
        upload = SimpleUploadedFile("invoice.pdf", pdf.getvalue(), content_type="application/pdf")

        response = self.client.post(
            reverse("admin:portalapp_numismaticitem_bulk_upload"),
            {"bulk_file": upload},
        )

        self.assertEqual(response.status_code, 302)
        item = InventoryItem.objects.get(cert_number="51076687")
        self.assertEqual(item.date_mm, "1889")
        self.assertEqual(item.denomination, "1c")
        self.assertEqual(item.holder, "PCGS")
        self.assertEqual(item.grade_text, "PR66BN")
        self.assertEqual(item.cost_basis, Decimal("1200.00"))

    def test_raw_admin_tab_filters_and_bulk_uploads_raw_inventory(self):
        self.client.force_login(self.user)
        raw = InventoryItem.objects.create(internal_id="ID-RAW-LIST", holder="RAW", date_mm="1919-S")
        graded = InventoryItem.objects.create(internal_id="ID-GRADED-LIST", holder="PCGS", date_mm="1889")
        upload = SimpleUploadedFile(
            "raw.csv",
            b"internal_id,date / mint mark,denomination,series,grade,ask price,cost\n"
            b"ID-RAW-BULK,1919-S,1c,Lincoln Cent,BU,100.00,40.00\n",
            content_type="text/csv",
        )

        list_response = self.client.get(reverse("admin:portalapp_rawitem_changelist"))
        upload_response = self.client.post(
            reverse("admin:portalapp_rawitem_bulk_upload"),
            {"bulk_file": upload},
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, "Bulk Upload Raw")
        self.assertContains(list_response, raw.internal_id)
        self.assertNotContains(list_response, graded.internal_id)
        self.assertEqual(upload_response.status_code, 302)
        item = InventoryItem.objects.get(internal_id="ID-RAW-BULK")
        self.assertEqual(item.holder, "RAW")
        self.assertEqual(item.date_mm, "1919-S")
        self.assertEqual(item.denomination, "1c")
        self.assertEqual(item.ask_price, Decimal("100.00"))
        self.assertEqual(item.cost_basis, Decimal("40.00"))

    def test_tube_admin_bulk_upload_imports_csv_rows_and_skips_duplicates(self):
        self.client.force_login(self.user)
        Container.objects.create(internal_id="TUBE-BULK-DUPE", label_text="Already here")
        upload = SimpleUploadedFile(
            "tubes.csv",
            b"internal_id,date / mint mark,denomination,series,label text,quantity,ask price,cost\n"
            b"TUBE-BULK-001,1943-D,1c,Lincoln Cent,1943-D BU QTY 50,50,200.00,100.00\n"
            b"TUBE-BULK-DUPE,1944-D,1c,Lincoln Cent,Duplicate,20,50.00,25.00\n",
            content_type="text/csv",
        )

        list_response = self.client.get(reverse("admin:portalapp_container_changelist"))
        response = self.client.post(
            reverse("admin:portalapp_container_bulk_upload"),
            {"bulk_file": upload},
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, "Bulk Upload Tubes")
        self.assertEqual(response.status_code, 302)
        tube = Container.objects.get(internal_id="TUBE-BULK-001")
        self.assertEqual(tube.date_mm, "1943-D")
        self.assertEqual(tube.denomination, "1c")
        self.assertEqual(tube.series, "Lincoln Cent")
        self.assertEqual(tube.quantity, 50)
        self.assertEqual(tube.ask_price, Decimal("200.00"))
        self.assertEqual(tube.cost_basis, Decimal("100.00"))
        self.assertEqual(Container.objects.filter(internal_id="TUBE-BULK-DUPE").count(), 1)

    def test_tube_admin_add_page_explains_auto_internal_id(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:portalapp_container_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Leave blank to generate automatically.")
        self.assertContains(response, "Date / Mint Mark")
        self.assertContains(response, "Cost")
        self.assertContains(response, "Denomination")
        self.assertContains(response, "Series")
        self.assertContains(response, "portalapp/admin_inventory_actions.js")
        self.assertRegex(
            response.content.decode(),
            r'id="id_quantity"[^>]*value="1"|value="1"[^>]*id="id_quantity"',
        )

    def test_tube_default_quantity_is_one(self):
        tube = Container.objects.create()

        self.assertEqual(tube.quantity, 1)

    def test_tube_save_infers_series_and_label_text(self):
        tube = Container.objects.create(date_mm="1950-D", denomination="50c", quantity=20)

        self.assertEqual(tube.series, "Franklin Half Dollar")
        self.assertEqual(tube.label_text, "1950-D 50c Franklin Half Dollar QTY 20")

    def test_tube_admin_series_autofill_runs_while_typing(self):
        script = Path("portalapp/static/portalapp/admin_inventory_actions.js").read_text()

        self.assertIn("function bindAutoEvents", script)
        self.assertIn("'input'", script)
        self.assertIn("bindAutoEvents(denominationInput, fillSeriesIfAutoManaged)", script)
        self.assertIn("bindAutoEvents(dateInput, fillSeriesIfAutoManaged)", script)
        self.assertIn("fillSeriesIfAutoManaged();", script)

    def test_inventory_admin_add_page_uses_coin_friendly_labels(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:portalapp_inventoryitem_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Leave blank to generate automatically.")
        self.assertContains(response, "Date / Mint Mark")
        self.assertContains(response, "Grading Company")
        self.assertContains(response, "Grade")
        self.assertContains(response, "Cert Number")
        self.assertContains(response, "CAC Sticker")
        self.assertNotContains(response, "Cacg holder")
        content = response.content.decode()
        self.assertLess(content.index("Date / Mint Mark"), content.index("Series"))
        self.assertLess(content.index("Date / Mint Mark"), content.index("Denomination"))
        self.assertLess(content.index("Denomination"), content.index("Series"))
        self.assertLess(content.index("Series"), content.index("Grading Company"))
        self.assertLess(content.index("Grading Company"), content.index("Grade"))
        self.assertLess(content.index("Acquired date"), content.index("Created at"))
        self.assertContains(response, "portalapp/admin_inventory_actions.js")

    def test_raw_and_numismatic_admin_pages_use_series_autofill_script(self):
        self.client.force_login(self.user)

        raw_response = self.client.get(reverse("admin:portalapp_rawitem_add"))
        numismatic_response = self.client.get(reverse("admin:portalapp_numismaticitem_add"))

        self.assertEqual(raw_response.status_code, 200)
        self.assertEqual(numismatic_response.status_code, 200)
        self.assertContains(raw_response, "portalapp/admin_inventory_actions.js")
        self.assertContains(numismatic_response, "portalapp/admin_inventory_actions.js")

        script = Path("portalapp/static/portalapp/admin_inventory_actions.js").read_text()
        self.assertIn("model-numismaticitem", script)
        self.assertIn("model-rawitem", script)

    def test_inventory_item_save_infers_series_when_blank(self):
        item = InventoryItem.objects.create(date_mm="1919-S", denomination="1c")

        self.assertEqual(item.series, "Lincoln Cent")

    def test_inventory_admin_changelist_shows_status_subsections(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:portalapp_inventoryitem_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "inventory-status-tabs")
        self.assertContains(response, "In Stock")
        self.assertContains(response, "At Grading")
        self.assertContains(response, "Sold")
        self.assertContains(response, ".?status__exact=AT_GRADING")

    def test_tube_admin_changelist_shows_stock_and_sold_subsections(self):
        self.client.force_login(self.user)
        available_tube = Container.objects.create(internal_id="TUBE-AVAILABLE", label_text="Available tube")
        sold_tube = Container.objects.create(internal_id="TUBE-SOLD", label_text="Sold tube")
        sale = Sale.objects.create()
        SaleTube.objects.create(sale=sale, tube=sold_tube, sold_price="100.00")

        response = self.client.get(reverse("admin:portalapp_container_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "inventory-status-tabs")
        self.assertContains(response, "In Stock")
        self.assertContains(response, ".?sold_status=in_stock")
        self.assertContains(response, "Sold")
        self.assertContains(response, ".?sold_status=sold")
        self.assertContains(response, available_tube.internal_id)
        self.assertContains(response, sold_tube.internal_id)

        stock_response = self.client.get(reverse("admin:portalapp_container_changelist"), {"sold_status": "in_stock"})

        self.assertEqual(stock_response.status_code, 200)
        self.assertContains(stock_response, available_tube.internal_id)
        self.assertNotContains(stock_response, sold_tube.internal_id)

        sold_response = self.client.get(reverse("admin:portalapp_container_changelist"), {"sold_status": "sold"})

        self.assertEqual(sold_response.status_code, 200)
        self.assertNotContains(sold_response, available_tube.internal_id)
        self.assertContains(sold_response, sold_tube.internal_id)

    def test_inventory_master_list_searches_core_coin_fields(self):
        self.client.force_login(self.user)
        matched = InventoryItem.objects.create(
            internal_id="ID-MASTER-001",
            date_mm="1889",
            denomination="1c",
            series="Indian Head Cent",
            holder="PCGS",
            grade_text="PR66BN",
            cert_number="51076687",
            ask_price="1000.00",
        )
        InventoryItem.objects.create(internal_id="ID-MASTER-002", date_mm="1939", holder="CACG")

        response = self.client.get(reverse("inventory_master_list"), {"q": "51076687"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, matched.internal_id)
        self.assertContains(response, "Indian Head Cent")
        self.assertNotContains(response, "ID-MASTER-002")

    def test_inventory_master_list_includes_numismatic_tubes_and_products(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-MASTER-003", date_mm="1889", denomination="1c")
        tube = Container.objects.create(internal_id="TUBE-MASTER-001", label_text="1943-D BU QTY 50")
        product = Product.objects.create(internal_id="PROD-MASTER-001", name="Storage Boxes", sku="BOX-100", quantity=12)

        response = self.client.get(reverse("inventory_master_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "All Inventory")
        self.assertContains(response, "Numismatic")
        self.assertContains(response, "Tubes")
        self.assertContains(response, "Products")
        self.assertContains(response, item.internal_id)
        self.assertContains(response, tube.internal_id)
        self.assertContains(response, product.internal_id)
        self.assertContains(response, "BOX-100")

    def test_inventory_master_list_filters_to_products(self):
        self.client.force_login(self.user)
        InventoryItem.objects.create(internal_id="ID-MASTER-004", date_mm="1889", denomination="1c")
        Product.objects.create(internal_id="PROD-MASTER-002", name="Display Stands", sku="STAND-25", quantity=25)

        response = self.client.get(reverse("inventory_master_list"), {"category": "products"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Display Stands")
        self.assertNotContains(response, "ID-MASTER-004")

    def test_inventory_master_list_shows_status_subsections(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("inventory_master_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/inventory/?category=all"')
        self.assertContains(response, 'href="/inventory/?category=all&status=IN_STOCK"', html=False)
        self.assertContains(response, "In Stock")
        self.assertContains(response, 'href="/inventory/?category=all&status=AT_GRADING"', html=False)
        self.assertContains(response, "At Grading")
        self.assertContains(response, 'href="/inventory/?category=all&status=SOLD"', html=False)
        self.assertContains(response, "Sold")

    def test_inventory_and_tube_auto_ids_use_separate_six_digit_ranges(self):
        item = InventoryItem.objects.create()
        tube = Container.objects.create()

        self.assertEqual(item.internal_id, "ID-281947")
        self.assertEqual(tube.internal_id, "TUBE-864203")

    def test_submission_auto_ids_use_distinct_seven_digit_range(self):
        submission = Submission.objects.create(service="PCGS")

        self.assertEqual(submission.internal_id, "SUB-9263841")

    def test_inventory_and_tube_auto_ids_increment_from_existing_new_ranges(self):
        InventoryItem.objects.create(internal_id="ID-281947")
        Container.objects.create(internal_id="TUBE-864203")

        item = InventoryItem.objects.create()
        tube = Container.objects.create()

        self.assertEqual(item.internal_id, "ID-281948")
        self.assertEqual(tube.internal_id, "TUBE-864204")

    def test_inventory_and_tube_auto_ids_skip_collisions(self):
        InventoryItem.objects.create(internal_id="ID-281947")
        InventoryItem.objects.create(internal_id="ID-281948")
        Container.objects.create(internal_id="TUBE-864203")
        Container.objects.create(internal_id="TUBE-864204")

        item = InventoryItem.objects.create()
        tube = Container.objects.create()

        self.assertEqual(item.internal_id, "ID-281949")
        self.assertEqual(tube.internal_id, "TUBE-864205")

    def test_sale_auto_ids_use_seven_digit_random_range(self):
        sale = Sale.objects.create()

        self.assertEqual(sale.internal_id, "SALE-7384921")

    def test_sale_auto_ids_increment_and_skip_collisions(self):
        Sale.objects.create(internal_id="SALE-7384921")
        Sale.objects.create(internal_id="SALE-7384922")

        sale = Sale.objects.create()

        self.assertEqual(sale.internal_id, "SALE-7384923")

    def test_incoming_inventory_upload_stages_rows_for_review(self):
        self.client.force_login(self.user)
        invoice = SimpleUploadedFile(
            "invoice.csv",
            b"description,date,denom,series,holder,grade,cert,cost\n"
            b"1889 1c Indian Head Cent PCGS PR66BN 51076687,1889,1c,Indian Head Cent,PCGS,PR66BN,51076687,1000.00\n",
            content_type="text/csv",
        )

        response = self.client.post(
            reverse("incoming_inventory_upload"),
            {"vendor": "Test Dealer", "invoice": invoice},
        )

        batch = IncomingInventoryBatch.objects.get()
        line = batch.lines.get()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(batch.stage, "REVIEW")
        self.assertEqual(line.date_mm, "1889")
        self.assertEqual(line.denomination, "1c")
        self.assertEqual(line.series, "Indian Head Cent")
        self.assertTrue(line.needs_review)

    def test_incoming_inventory_upload_detects_headerless_csv_rows(self):
        self.client.force_login(self.user)
        invoice = SimpleUploadedFile(
            "coins.csv",
            b"1939,50c,Walking Liberty Half Dollar,CACG,PR67+,8991015409,2500.00\n",
            content_type="text/csv",
        )

        response = self.client.post(
            reverse("incoming_inventory_upload"),
            {"vendor": "Show Dealer", "invoice": invoice},
        )

        batch = IncomingInventoryBatch.objects.get()
        line = batch.lines.get()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(batch.stage, "REVIEW")
        self.assertEqual(line.date_mm, "1939")
        self.assertEqual(line.denomination, "50c")
        self.assertEqual(line.series, "Walking Liberty Half Dollar")
        self.assertEqual(line.holder, "CACG")
        self.assertEqual(line.cert_number, "8991015409")
        self.assertTrue(line.needs_review)

    def test_incoming_inventory_upload_requires_explicit_approval(self):
        self.client.force_login(self.user)
        invoice = SimpleUploadedFile(
            "invoice.csv",
            b"description,date,denom,holder,grade,cert,cost\n"
            b"1909-S 1c Lincoln Cent PCGS MS67RD 1234567,1909-S,1c,PCGS,MS67RD,1234567,1500.00\n",
            content_type="text/csv",
        )

        response = self.client.post(
            reverse("incoming_inventory_upload"),
            {"vendor": "Test Dealer", "invoice": invoice, "auto_import_ready": "on"},
        )

        batch = IncomingInventoryBatch.objects.get()
        line = batch.lines.get()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(batch.stage, "REVIEW")
        self.assertIsNone(line.imported_item)
        self.assertFalse(InventoryItem.objects.filter(cert_number="1234567").exists())

    def test_legacy_incoming_post_cannot_bypass_receiving_and_approval(self):
        self.client.force_login(self.user)
        batch = IncomingInventoryBatch.objects.create(title="Test Intake", vendor="Show Dealer")
        line = batch.lines.create(
            raw_description="1889 1c Indian Head Cent PCGS PR66BN 51076687",
            date_mm="1889",
            denomination="1c",
            series="Indian Head Cent",
            holder="PCGS",
            grade_text="PR66BN",
            cert_number="51076687",
            cost_basis="1000.00",
            needs_review=False,
            confidence=95,
        )

        response = self.client.post(
            reverse("incoming_inventory_batch", args=[batch.id]),
            {
                "action": "import",
                "selected_lines": [str(line.id)],
                f"line_{line.id}_raw_description": line.raw_description,
                f"line_{line.id}_date_mm": line.date_mm,
                f"line_{line.id}_denomination": line.denomination,
                f"line_{line.id}_series": line.series,
                f"line_{line.id}_variety": "",
                f"line_{line.id}_holder": line.holder,
                f"line_{line.id}_grade_text": line.grade_text,
                f"line_{line.id}_cert_number": line.cert_number,
                f"line_{line.id}_cost_basis": "1000.00",
                f"line_{line.id}_ask_price": "",
                f"line_{line.id}_source": "Show Dealer",
            },
        )

        line.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(line.imported_item)
        self.assertFalse(InventoryItem.objects.filter(cert_number="51076687").exists())
        self.assertEqual(batch.stage, "REVIEW")

    def test_inventory_master_list_filters_by_holder_and_status(self):
        self.client.force_login(self.user)
        InventoryItem.objects.create(internal_id="ID-FILTER-001", holder="PCGS", status="IN_STOCK")
        InventoryItem.objects.create(internal_id="ID-FILTER-002", holder="NGC", status="SOLD")

        response = self.client.get(reverse("inventory_master_list"), {"holder": "PCGS", "status": "IN_STOCK"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ID-FILTER-001")
        self.assertNotContains(response, "ID-FILTER-002")

    def test_active_submissions_page_lists_only_active_submissions(self):
        self.client.force_login(self.user)
        active = Submission.objects.create(internal_id="SUB-ACTIVE-LIST", service="PCGS", status="AT_GRADING")
        inactive = Submission.objects.create(internal_id="SUB-INACTIVE-LIST", service="NGC", status="RETURNED")
        item = InventoryItem.objects.create(internal_id="ID-ACTIVE-LIST")
        SubmissionItem.objects.create(submission=active, item=item)

        response = self.client.get(reverse("active_submissions"), {"view": "active"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "SUB-ACTIVE-LIST")
        self.assertContains(response, ">Open</a>", html=False)
        self.assertNotContains(response, inactive.internal_id)

    def test_submissions_page_defaults_to_all_statuses(self):
        self.client.force_login(self.user)
        received = Submission.objects.create(
            internal_id="SUB-RECEIVED-LIST",
            service="NGC",
            status="RECEIVED BY NGC",
        )

        response = self.client.get(reverse("active_submissions"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, received.internal_id)
        self.assertContains(response, "Create Submission")

    def test_submissions_page_creates_submission_without_admin(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("active_submissions"),
            {"service": "NGC", "notes": "Modern tier"},
        )

        submission = Submission.objects.get(service="NGC", notes="Modern tier")
        self.assertRedirects(
            response,
            reverse("submission_packet", kwargs={"submission_id": submission.id}),
            fetch_redirect_response=False,
        )

    def test_submission_details_can_be_updated_on_front_end(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-FRONT-EDIT", service="NGC")

        response = self.client.post(
            reverse("submission_update", kwargs={"submission_id": submission.id}),
            {
                "status": "RECEIVED BY NGC",
                "notes": "Received at grading company",
            },
        )

        self.assertRedirects(
            response,
            reverse("submission_packet", kwargs={"submission_id": submission.id}),
            fetch_redirect_response=False,
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, "RECEIVED BY NGC")
        self.assertEqual(submission.notes, "Received at grading company")

    def test_item_label_pdf_renders(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            denomination="$1",
            series="Morgan Dollar",
            date_mm="1881-S",
            holder="PCGS",
            grade_text="MS65",
            cert_number="51076687",
            ask_price="2450.00",
        )

        response = self.client.get(reverse("label_item_pdf", kwargs={"code": item.internal_id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertIn(b"/MediaBox [ 0 0 144 54 ]", response.content)
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn(LABEL_BUSINESS_NAME, text)
        self.assertEqual(LABEL_BUSINESS_NAME, "SuppliesCorp")
        self.assertIn("CERT 51076687", text)
        self.assertIn("ASK $2,450.00", text)

        rendered_text = []

        def collect_text(value, _cm, _tm, font, size):
            if value.strip():
                rendered_text.append((value.strip(), font.get("/BaseFont"), size))

        PdfReader(BytesIO(response.content)).pages[0].extract_text(visitor_text=collect_text)
        for expected in (item.internal_id, "1881-S | $1 | PCGS | MS65", "ASK $2,450.00", "SuppliesCorp | CERT 51076687"):
            value, font, size = next(row for row in rendered_text if row[0] == expected)
            self.assertEqual(font, "/Helvetica-Bold")
            self.assertGreaterEqual(size, 5.5 if value != item.internal_id else 7.0)

    def test_item_label_pdf_renders_auction_listing(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            date_mm="1881-S",
            denomination="$1",
            series="Morgan Dollar",
            listing_type="AUCTION",
            ask_price="100.00",
        )

        response = self.client.get(reverse("label_item_pdf", kwargs={"code": item.internal_id}))

        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn("AUCTION | START $100.00", text)

    def test_item_label_pdf_handles_long_internal_ids(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-76519140911",
            denomination="50C",
            date_mm="1939",
            holder="PCGS",
            grade_text="PR67+",
            ask_price="2500.00",
        )

        response = self.client.get(reverse("label_item_pdf", kwargs={"code": item.internal_id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_tube_label_pdf_renders(self):
        self.client.force_login(self.user)
        tube = Container.objects.create(
            internal_id="TUBE-1950",
            date_mm="1943-D",
            denomination="1c",
            quantity=50,
            ask_price="200.00",
        )

        response = self.client.get(reverse("label_tube_pdf", kwargs={"code": tube.internal_id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn("TUBE-1950", text)
        self.assertIn("1943-D 1c Lincoln Cent QTY 50", text)
        self.assertIn(LABEL_BUSINESS_NAME, text)
        self.assertIn("ASK $200.00", text)

    def test_long_id_barcode_stays_inside_printable_area(self):
        printable_width = LABEL_WIDTH - (2 * LABEL_MARGIN_X)
        barcode = _fit_code128("ID-76519140911", printable_width, 0.0078 * inch, 0.0045 * inch)

        self.assertLessEqual(barcode.width, printable_width)

    def test_sale_batch_accepts_generated_item_ids(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create()

        response = self.client.post(reverse("sale_add_scan"), {"code": item.internal_id})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["sale_batch"], [item.internal_id])

    def test_sale_batch_accepts_raw_numeric_item_and_tube_codes(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-281947")
        tube = Container.objects.create(internal_id="TUBE-864203", label_text="BU roll")

        item_response = self.client.post(reverse("sale_add_scan"), {"code": "281947"})
        tube_response = self.client.post(reverse("sale_add_scan"), {"code": "864203"})

        self.assertEqual(item_response.status_code, 302)
        self.assertEqual(tube_response.status_code, 302)
        self.assertEqual(self.client.session["sale_batch"], [item.internal_id, tube.internal_id])

    def test_sale_batch_warns_when_code_is_not_found(self):
        self.client.force_login(self.user)

        response = self.client.post(reverse("sale_add_scan"), {"code": "123456"}, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get("sale_batch", []), [])
        self.assertContains(response, "123456 was not found.")

    def test_sale_batch_prefills_backend_prices(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(ask_price="1250.00")
        tube = Container.objects.create(label_text="BU roll", ask_price="200.00")
        session = self.client.session
        session["sale_batch"] = [item.internal_id, tube.internal_id]
        session.save()

        response = self.client.get(reverse("sale_batch"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="1250.00"')
        self.assertContains(response, 'value="200.00"')
        self.assertContains(response, 'formaction="/sale/remove/"')

    def test_sale_batch_remove_deletes_one_code_from_session(self):
        self.client.force_login(self.user)
        first = InventoryItem.objects.create()
        second = InventoryItem.objects.create()
        session = self.client.session
        session["sale_batch"] = [first.internal_id, second.internal_id]
        session.save()

        response = self.client.post(reverse("sale_remove_scan"), {"code": first.internal_id})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["sale_batch"], [second.internal_id])

    def test_sale_batch_rejects_items_at_grading(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(status="AT_GRADING")

        response = self.client.post(reverse("sale_add_scan"), {"code": item.internal_id})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session.get("sale_batch", []), [])

    def test_sale_complete_records_items_tubes_and_generates_invoice(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            date_mm="1889",
            denomination="1c",
            series="Indian Head Cent",
            holder="PCGS",
            grade_text="PR66BN",
            cert_number="51076687",
        )
        tube = Container.objects.create(label_text="1943-D BU Qty 50", quantity=50)
        session = self.client.session
        session["sale_batch"] = [item.internal_id, tube.internal_id]
        session.save()

        response = self.client.post(
            reverse("sale_complete"),
            {
                "venue": "Show",
                f"price_{item.internal_id}": "1000",
                f"price_{tube.internal_id}": "200",
            },
        )

        sale = Sale.objects.get()
        self.assertRedirects(response, reverse("sale_invoice_pdf", kwargs={"sale_id": sale.pk}), fetch_redirect_response=False)
        item.refresh_from_db()
        self.assertEqual(item.status, "SOLD")
        self.assertEqual(sale.lines.get().sold_price, Decimal("1000"))
        self.assertEqual(SaleTube.objects.get().sold_price, Decimal("200"))

        invoice = self.client.get(reverse("sale_invoice_pdf", kwargs={"sale_id": sale.pk}))
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(invoice.content)).pages)

        self.assertEqual(invoice.status_code, 200)
        self.assertIn("TMC Marketplace, Inc.", text)
        self.assertIn("1 Chase Corporate Drive", text)
        self.assertIn("Suite 400", text)
        self.assertIn("Birmingham, AL 35244", text)
        self.assertIn("Cert Number", text)
        self.assertIn("51076687", text)
        self.assertIn("N/A", text)
        self.assertIn(item.internal_id, text)
        self.assertIn(tube.internal_id, text)
        self.assertIn("$1,200.00", text)

    def test_sale_complete_uses_backend_prices_when_post_prices_are_blank(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(ask_price="1250.00")
        tube = Container.objects.create(label_text="BU roll", ask_price="200.00")
        session = self.client.session
        session["sale_batch"] = [item.internal_id, tube.internal_id]
        session.save()

        self.client.post(
            reverse("sale_complete"),
            {
                f"price_{item.internal_id}": "",
                f"price_{tube.internal_id}": "",
            },
        )

        sale = Sale.objects.get()
        self.assertEqual(sale.lines.get().sold_price, Decimal("1250.00"))
        self.assertEqual(sale.tube_lines.get().sold_price, Decimal("200.00"))

    def test_submission_admin_pages_load(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create()
        submission = Submission.objects.create(service="PCGS")
        SubmissionItem.objects.create(submission=submission, item=item)

        submission_response = self.client.get(reverse("admin:portalapp_submission_changelist"))
        line_response = self.client.get(reverse("admin:portalapp_submissionitem_changelist"))

        self.assertEqual(submission_response.status_code, 200)
        self.assertEqual(line_response.status_code, 200)

    def test_submission_admin_changelists_use_stable_columns(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create()
        submission = Submission.objects.create(service="PCGS")
        SubmissionItem.objects.create(submission=submission, item=item)

        with CaptureQueriesContext(connection) as captured:
            self.client.get(reverse("admin:portalapp_submission_changelist"))
            self.client.get(reverse("admin:portalapp_submissionitem_changelist"))

        sql = "\n".join(query["sql"] for query in captured.captured_queries)
        self.assertNotIn("grading_submission_number", sql)
        self.assertNotIn("submission_method", sql)
        self.assertNotIn("tracking_number", sql)
        self.assertNotIn("show_name", sql)

    def test_submission_item_admin_add_page_uses_stable_columns(self):
        self.client.force_login(self.user)
        InventoryItem.objects.create()
        Submission.objects.create(service="PCGS")

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse("admin:portalapp_submissionitem_add"))

        self.assertEqual(response.status_code, 200)
        sql = "\n".join(query["sql"] for query in captured.captured_queries)
        self.assertNotIn("grading_submission_number", sql)
        self.assertNotIn("submission_method", sql)
        self.assertNotIn("tracking_number", sql)
        self.assertNotIn("show_name", sql)

    def test_submission_admin_add_page_uses_stable_fields(self):
        self.client.force_login(self.user)

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse("admin:portalapp_submission_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Internal id")
        self.assertContains(response, "Service")
        self.assertContains(response, "Status")
        self.assertContains(response, "Notes")
        self.assertNotContains(response, "Tracking number")

        sql = "\n".join(query["sql"] for query in captured.captured_queries)
        self.assertNotIn("grading_submission_number", sql)
        self.assertNotIn("submission_method", sql)
        self.assertNotIn("tracking_number", sql)
        self.assertNotIn("show_name", sql)

    def test_submission_admin_add_page_saves_stable_fields(self):
        self.client.force_login(self.user)
        url = reverse("admin:portalapp_submission_add")

        response = self.client.post(
            url,
            {
                "internal_id": "SUB-SHOW-001",
                "service": "PCGS",
                "status": "PREPARED",
                "notes": "January show submission",
                "_save": "Save",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        submission = Submission.objects.only("internal_id", "service", "status", "notes").get(
            internal_id="SUB-SHOW-001"
        )
        self.assertEqual(submission.service, "PCGS")
        self.assertEqual(submission.status, "PREPARED")
        self.assertEqual(submission.notes, "January show submission")

    def test_crackout_event_admin_add_page_uses_stable_submission_columns(self):
        self.client.force_login(self.user)
        InventoryItem.objects.create()
        Submission.objects.create(service="PCGS")

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse("admin:portalapp_crackoutevent_add"))

        self.assertEqual(response.status_code, 200)
        sql = "\n".join(query["sql"] for query in captured.captured_queries)
        self.assertNotIn("grading_submission_number", sql)
        self.assertNotIn("submission_method", sql)
        self.assertNotIn("tracking_number", sql)
        self.assertNotIn("show_name", sql)

    def test_crackout_event_admin_add_page_saves(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-CRACKOUT-001")
        submission = Submission.objects.create(service="PCGS")
        url = reverse("admin:portalapp_crackoutevent_add")

        response = self.client.post(
            url,
            {
                "item": item.id,
                "from_service": "CACG",
                "from_grade": "PR67+",
                "from_cert": "8991015409",
                "to_submission": submission.id,
                "reason": "Try for crossover",
                "outcome": "",
                "_save": "Save",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(CrackoutEvent.objects.filter(item=item, to_submission=submission).exists())

    def test_admin_batch_label_pdf_renders_selected_items(self):
        self.client.force_login(self.user)
        first = InventoryItem.objects.create(internal_id="ID-76519140911", cert_number="8991015409")
        second = InventoryItem.objects.create(internal_id="ID-76519140912")
        url = reverse("admin:portalapp_inventoryitem_print_labels")

        response = self.client.get(f"{url}?ids={first.id},{second.id}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn("CERT 8991015409", text)

    def test_admin_batch_label_pdf_renders_selected_tubes(self):
        self.client.force_login(self.user)
        first = Container.objects.create(internal_id="TUBE-1950", label_text="1943-D BU QTY 50")
        second = Container.objects.create(internal_id="TUBE-1951", label_text="Wheat cents")
        url = reverse("admin:portalapp_container_print_labels")

        response = self.client.get(f"{url}?ids={first.id},{second.id}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        reader = PdfReader(BytesIO(response.content))
        self.assertEqual(len(reader.pages), 2)

    def test_admin_batch_label_pdf_renders_selected_products(self):
        self.client.force_login(self.user)
        first = Product.objects.create(internal_id="PROD-100001", name="Storage Box", sku="BOX-1", quantity=10, unit_price="12.50")
        second = Product.objects.create(internal_id="PROD-100002", name="Coin Flip Pack", sku="FLIP-100", quantity=5, unit_price="8.00")
        url = reverse("admin:portalapp_product_print_labels")

        response = self.client.get(f"{url}?ids={first.id},{second.id}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        reader = PdfReader(BytesIO(response.content))
        self.assertEqual(len(reader.pages), 2)
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        self.assertIn("PROD-100001", text)
        self.assertIn("ASK $12.50", text)

    def test_submission_packet_page_and_exports_render(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-PACKET-001",
            date_mm="1881-S",
            denomination="$1",
            series="Morgan Dollar",
            holder="PCGS",
            grade_text="MS65",
            cert_number="12345678",
            ask_price="250.00",
        )
        submission = Submission.objects.create(internal_id="SUB-PACKET-001", service="PCGS")
        SubmissionItem.objects.create(submission=submission, item=item, declared_value="250.00")

        page = self.client.get(reverse("submission_packet", kwargs={"submission_id": submission.id}))
        csv_response = self.client.get(reverse("submission_packet_csv", kwargs={"submission_id": submission.id}))
        pdf_response = self.client.get(reverse("submission_packet_pdf", kwargs={"submission_id": submission.id}))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "SUB-PACKET-001")
        self.assertContains(page, "ID-PACKET-001")
        self.assertEqual(csv_response.status_code, 200)
        self.assertIn("ID-PACKET-001", csv_response.content.decode())
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response["Content-Type"], "application/pdf")
        self.assertTrue(pdf_response.content.startswith(b"%PDF"))

    def test_submission_pcgs_pdf_fills_template_fields(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-PCGS-001",
            date_mm="1881-S",
            denomination="$1",
            series="Morgan Dollar",
            holder="PCGS",
            grade_text="MS65",
            cert_number="12345678",
            ask_price="250.00",
        )
        submission = Submission.objects.create(
            internal_id="SUB-PCGS-001",
            service="PCGS",
        )
        SubmissionItem.objects.create(submission=submission, item=item, declared_value="250.00")

        response = self.client.get(reverse("submission_pcgs_pdf", kwargs={"submission_id": submission.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        fields = pdf_annotation_values(response)
        self.assertEqual(fields["SubmissionNumber"], _pcgs_submission_number(submission))
        self.assertEqual(fields["QTY1"], "1")
        self.assertEqual(fields.get("COIN NUMBER1", ""), "")
        self.assertEqual(fields["DATEMINT MARK1"], "1881-S")
        self.assertEqual(fields["DENOM1"], "$1")
        self.assertEqual(fields.get("COIN DESCRIPTIONVARIETY1", ""), "")
        self.assertEqual(fields.get("GRADEM_1", ""), "")
        self.assertEqual(fields.get("CERTIFICATION NUMBERM_1", ""), "")
        self.assertEqual(fields["DECLARED VALUE REQUIREDM_1"], "250.00")
        rendered_text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn(_pcgs_submission_number(submission), rendered_text)

    def test_submission_pcgs_pdf_generates_seven_digit_submission_number(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-PCGS-RANDOM")
        submission = Submission.objects.create(internal_id="SUB-PCGS-RANDOM", service="PCGS")
        SubmissionItem.objects.create(submission=submission, item=item)

        response = self.client.get(reverse("submission_pcgs_pdf", kwargs={"submission_id": submission.id}))

        self.assertEqual(response.status_code, 200)
        fields = pdf_annotation_values(response)
        self.assertRegex(fields["SubmissionNumber"], r"^\d{7}$")
        self.assertEqual(fields["SubmissionNumber"], _pcgs_submission_number(submission))

    def test_submission_ngc_pdf_fills_template_fields(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-NGC-001",
            date_mm="1939",
            denomination="50c",
            series="Walking Liberty Half Dollar",
            holder="NGC",
            grade_text="MS64",
            cert_number="8991015409",
            ask_price="2500.00",
        )
        submission = Submission.objects.create(internal_id="SUB-NGC-001", service="NGC")
        SubmissionItem.objects.create(submission=submission, item=item, declared_value="2500.00")

        response = self.client.get(reverse("submission_ngc_pdf", kwargs={"submission_id": submission.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        fields = PdfReader(BytesIO(response.content)).get_fields()
        self.assertEqual(fields["Invoice Number from NGC Submission"]["/V"], _submission_form_number(submission, "NGC"))
        self.assertEqual(fields["CustomerNumber"]["/V"], NGC_CUSTOMER_NUMBER)
        self.assertEqual(NGC_CUSTOMER_NUMBER, "CS463118")
        self.assertEqual(fields["Qty 1"]["/V"], "1")
        self.assertEqual(fields["Country 1"]["/V"], "USA")
        self.assertEqual(fields["Coin Date 1"]["/V"], "1939")
        self.assertEqual(fields["Denomination1"]["/V"], "50c")
        self.assertEqual(fields["Declare Value1"]["/V"], "2500.00")
        self.assertEqual(fields["TotalCoins"]["/V"], "1")
        self.assertEqual(fields["TotalDeclaredValue"]["/V"], "2500.00")

    def test_cac_and_cacg_submission_pdfs_fill_fields(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(
            internal_id="ID-CAC-001",
            date_mm="1889",
            denomination="1c",
            series="Indian Head Cent",
            holder="PCGS",
            grade_text="PR66BN",
            cert_number="51076687",
            ask_price="1000.00",
        )
        for service, route_name in (("CAC", "submission_cac_pdf"), ("CACG", "submission_cacg_pdf")):
            submission = Submission.objects.create(internal_id=f"SUB-{service}-001", service=service)
            SubmissionItem.objects.create(submission=submission, item=item, declared_value="1000.00")

            response = self.client.get(reverse(route_name, kwargs={"submission_id": submission.id}))

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/pdf")
            self.assertTrue(response.content.startswith(b"%PDF"))
            fields = PdfReader(BytesIO(response.content)).get_fields()
            if service == "CAC":
                self.assertEqual(fields["shipment_this_submission_number"]["/V"], "1")
                self.assertEqual(fields["shipment_total_submissions"]["/V"], "1")
                self.assertEqual(fields["coin_01_date"]["/V"], "1889")
                self.assertEqual(fields["coin_01_denom"]["/V"], "1c")
                self.assertEqual(fields["coin_01_grade"]["/V"], "PR66BN")
                self.assertEqual(fields["coin_01_service"]["/V"], "PCGS")
                self.assertEqual(fields["coin_01_variety"].get("/V", ""), "")
                self.assertEqual(fields["coin_01_cert_number"].get("/V", ""), "")
                self.assertEqual(fields["coin_01_declared_value"]["/V"], "1000.00")
            else:
                self.assertEqual(fields["coin_01_date"]["/V"], "1889")
                self.assertEqual(fields["coin_01_denom"]["/V"], "1c")
                self.assertEqual(fields["coin_01_description"].get("/V", ""), "")
                self.assertEqual(fields["coin_01_current_grade"]["/V"], "PR66BN")
                self.assertEqual(fields["coin_01_cert_number"].get("/V", ""), "")
                self.assertEqual(fields["coin_01_declared_value"]["/V"], "1000.00")

    def test_submission_packet_add_scan_adds_items(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-SCAN-001", service="PCGS")
        first = InventoryItem.objects.create(internal_id="ID-SCAN-001", ask_price="125.00")
        second = InventoryItem.objects.create(internal_id="ID-SCAN-002", cost_basis="80.00")

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
            {"codes": f"{first.internal_id}\n{second.internal_id}"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(SubmissionItem.objects.filter(submission=submission).count(), 2)
        self.assertEqual(
            str(SubmissionItem.objects.get(submission=submission, item=first).declared_value),
            "125.00",
        )
        self.assertEqual(
            str(SubmissionItem.objects.get(submission=submission, item=second).declared_value),
            "80.00",
        )
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, "AT_GRADING")
        self.assertEqual(second.status, "AT_GRADING")

    def test_submission_packet_add_scan_adds_tubes(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-TUBE-001", service="NGC")
        tube = Container.objects.create(internal_id="TUBE-864218", label_text="1943 cents", quantity=50)

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
            {"codes": tube.internal_id},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(SubmissionTube.objects.filter(submission=submission, tube=tube).exists())
        self.assertContains(response, tube.internal_id)
        self.assertNotContains(response, f"Not found: {tube.internal_id}")

    def test_inventory_bulk_move_adds_coins_and_tubes_to_submission(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-BULK-MOVE", service="PCGS")
        item = InventoryItem.objects.create(internal_id="ID-BULK-MOVE")
        tube = Container.objects.create(internal_id="TUBE-864219", quantity=20)

        response = self.client.post(
            reverse("inventory_bulk_move"),
            {
                "bulk_action": "submission",
                "submission_id": submission.id,
                "selected_records": [f"item:{item.internal_id}", f"tube:{tube.internal_id}"],
            },
        )

        self.assertRedirects(
            response,
            reverse("submission_packet", kwargs={"submission_id": submission.id}),
            fetch_redirect_response=False,
        )
        self.assertTrue(SubmissionItem.objects.filter(submission=submission, item=item).exists())
        self.assertTrue(SubmissionTube.objects.filter(submission=submission, tube=tube).exists())

    def test_inventory_bulk_move_adds_selection_to_sale_batch(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-BULK-SALE", status="IN_STOCK")
        tube = Container.objects.create(internal_id="TUBE-864220", quantity=10)

        response = self.client.post(
            reverse("inventory_bulk_move"),
            {
                "bulk_action": "sale",
                "selected_records": [f"item:{item.internal_id}", f"tube:{tube.internal_id}"],
            },
        )

        self.assertRedirects(response, reverse("sale_batch"), fetch_redirect_response=False)
        self.assertEqual(self.client.session["sale_batch"], [item.internal_id, tube.internal_id])

    def test_submission_bulk_move_sends_selection_to_sale_batch(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-TO-SALE", service="NGC")
        item = InventoryItem.objects.create(internal_id="ID-TO-SALE", status="AT_GRADING")
        tube = Container.objects.create(internal_id="TUBE-864221", quantity=10)
        item_line = SubmissionItem.objects.create(submission=submission, item=item)
        tube_line = SubmissionTube.objects.create(submission=submission, tube=tube)

        response = self.client.post(
            reverse("submission_bulk_move", kwargs={"submission_id": submission.id}),
            {
                "bulk_action": "sale",
                "selected_lines": [f"item:{item_line.id}", f"tube:{tube_line.id}"],
            },
        )

        self.assertRedirects(response, reverse("sale_batch"), fetch_redirect_response=False)
        self.assertEqual(self.client.session["sale_batch"], [item.internal_id, tube.internal_id])
        self.assertFalse(SubmissionItem.objects.filter(id=item_line.id).exists())
        self.assertFalse(SubmissionTube.objects.filter(id=tube_line.id).exists())
        item.refresh_from_db()
        self.assertEqual(item.status, "IN_STOCK")

    def test_submission_packet_add_scan_extracts_ids_from_pasted_links(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-SCAN-LINKS", service="PCGS")
        first = InventoryItem.objects.create(internal_id="ID-547721")
        second = InventoryItem.objects.create(internal_id="ID-547722")

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
            {
                "codes": (
                    "I am trying to add [**ID-547721**](https://example.com/item/11/change/) "
                    "**and** [**ID-547722**](https://example.com/item/12/change/)"
                )
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(SubmissionItem.objects.filter(submission=submission, item=first).exists())
        self.assertTrue(SubmissionItem.objects.filter(submission=submission, item=second).exists())

    def test_submission_packet_add_scan_skips_duplicates(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-SCAN-002", service="NGC")
        item = InventoryItem.objects.create(internal_id="ID-SCAN-DUPE")
        SubmissionItem.objects.create(submission=submission, item=item)

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
            {"codes": f"{item.internal_id}\n{item.internal_id}"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(SubmissionItem.objects.filter(submission=submission, item=item).count(), 1)

    def test_submission_packet_add_scan_handles_existing_duplicate_lines(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-SCAN-DUPE-LINES", service="PCGS")
        item = InventoryItem.objects.create(internal_id="ID-547721")
        SubmissionItem.objects.create(submission=submission, item=item)
        SubmissionItem.objects.create(submission=submission, item=item)

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
            {"codes": item.internal_id},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(SubmissionItem.objects.filter(submission=submission, item=item).count(), 2)
        self.assertContains(response, "already in this submission")

    def test_submission_packet_add_scan_handles_unexpected_item_error(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-SCAN-ERROR", service="PCGS")
        item = InventoryItem.objects.create(internal_id="ID-547722")

        with patch("portalapp.views._submission_rejection_reason", side_effect=RuntimeError("boom")):
            response = self.client.post(
                reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
                {"codes": item.internal_id},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(SubmissionItem.objects.filter(submission=submission, item=item).exists())
        self.assertContains(response, "ID-547722 could not be added")

    def test_submission_packet_add_scan_falls_back_when_normal_insert_fails(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-SCAN-FALLBACK", service="PCGS")
        item = InventoryItem.objects.create(internal_id="ID-547723")

        with patch("portalapp.views.SubmissionItem.objects.create", side_effect=DatabaseError("forced failure")):
            response = self.client.post(
                reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
                {"codes": item.internal_id},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(SubmissionItem.objects.filter(submission=submission, item=item).exists())
        self.assertContains(response, "Added 1 coin")

    def test_submission_packet_add_scan_rejects_item_on_another_active_submission(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-SCAN-ACTIVE")
        first = Submission.objects.create(internal_id="SUB-ACTIVE-001", service="PCGS", status="AT_GRADING")
        second = Submission.objects.create(internal_id="SUB-ACTIVE-002", service="NGC")
        SubmissionItem.objects.create(submission=first, item=item)

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": second.id}),
            {"codes": item.internal_id},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(SubmissionItem.objects.filter(item=item).count(), 1)
        self.assertContains(response, "already on active submission SUB-ACTIVE-001")

    def test_submission_packet_add_scan_active_lookup_uses_stable_submission_columns(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-SCAN-STABLE")
        first = Submission.objects.create(internal_id="SUB-STABLE-001", service="PCGS", status="AT_GRADING")
        second = Submission.objects.create(internal_id="SUB-STABLE-002", service="NGC")
        SubmissionItem.objects.create(submission=first, item=item)

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(
                reverse("submission_add_scan", kwargs={"submission_id": second.id}),
                {"codes": item.internal_id},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        sql = "\n".join(query["sql"] for query in captured.captured_queries)
        self.assertNotRegex(sql, r'SELECT .*"portalapp_submission"\."grading_submission_number"')
        self.assertNotRegex(sql, r'SELECT .*"portalapp_submission"\."submission_method"')
        self.assertNotRegex(sql, r'SELECT .*"portalapp_submission"\."tracking_number"')
        self.assertNotRegex(sql, r'SELECT .*"portalapp_submission"\."show_name"')

    def test_submission_packet_add_scan_moves_item_from_another_prepared_submission(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-547721")
        old_submission = Submission.objects.create(internal_id="SUB-PREPARED-OLD", service="PCGS", status="PREPARED")
        new_submission = Submission.objects.create(internal_id="SUB-PREPARED-NEW", service="PCGS", status="PREPARED")
        SubmissionItem.objects.create(submission=old_submission, item=item)

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": new_submission.id}),
            {"codes": item.internal_id},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(SubmissionItem.objects.filter(submission=old_submission, item=item).exists())
        self.assertTrue(SubmissionItem.objects.filter(submission=new_submission, item=item).exists())
        self.assertContains(response, "Added 1 coin")

    def test_submission_packet_add_scan_allows_item_from_inactive_submission(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-SCAN-INACTIVE")
        old_submission = Submission.objects.create(internal_id="SUB-INACTIVE-001", service="PCGS", status="RETURNED")
        new_submission = Submission.objects.create(internal_id="SUB-INACTIVE-002", service="NGC")
        SubmissionItem.objects.create(submission=old_submission, item=item)

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": new_submission.id}),
            {"codes": item.internal_id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(SubmissionItem.objects.filter(submission=new_submission, item=item).exists())

    def test_submission_packet_add_scan_rejects_raw_coin_for_cac(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-CAC-RAW", service="CAC")
        item = InventoryItem.objects.create(internal_id="ID-CAC-RAW", holder="RAW")

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
            {"codes": item.internal_id},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(SubmissionItem.objects.filter(submission=submission, item=item).exists())
        self.assertContains(response, "cannot be added to CAC")

    def test_submission_packet_add_scan_allows_pcgs_or_ngc_coin_for_cac(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-CAC-PCGS", service="CAC")
        item = InventoryItem.objects.create(internal_id="ID-CAC-PCGS", holder="PCGS")

        response = self.client.post(
            reverse("submission_add_scan", kwargs={"submission_id": submission.id}),
            {"codes": item.internal_id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(SubmissionItem.objects.filter(submission=submission, item=item).exists())

    def test_submission_packet_remove_item_removes_line_and_restores_status(self):
        self.client.force_login(self.user)
        submission = Submission.objects.create(internal_id="SUB-REMOVE-001", service="PCGS")
        item = InventoryItem.objects.create(internal_id="ID-REMOVE-001", status="AT_GRADING")
        line = SubmissionItem.objects.create(submission=submission, item=item)

        response = self.client.post(
            reverse("submission_remove_item", kwargs={"submission_id": submission.id, "line_id": line.id})
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(SubmissionItem.objects.filter(pk=line.id).exists())
        item.refresh_from_db()
        self.assertEqual(item.status, "IN_STOCK")

    def test_submission_packet_remove_item_keeps_status_if_item_is_on_another_submission(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-REMOVE-002", status="AT_GRADING")
        first = Submission.objects.create(internal_id="SUB-REMOVE-002", service="PCGS", status="RETURNED")
        second = Submission.objects.create(internal_id="SUB-REMOVE-003", service="NGC", status="RETURNED")
        line = SubmissionItem.objects.create(submission=first, item=item)
        SubmissionItem.objects.create(submission=second, item=item)

        response = self.client.post(
            reverse("submission_remove_item", kwargs={"submission_id": first.id, "line_id": line.id})
        )

        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, "AT_GRADING")

    def test_submission_admin_delete_removes_submission_and_restores_item_status(self):
        self.client.force_login(self.user)
        item = InventoryItem.objects.create(internal_id="ID-DELETE-SUB", status="AT_GRADING")
        submission = Submission.objects.create(internal_id="SUB-DELETE-001", service="PCGS")
        SubmissionItem.objects.create(submission=submission, item=item)
        delete_url = reverse("admin:portalapp_submission_delete", kwargs={"object_id": submission.id})

        confirmation = self.client.get(delete_url)
        response = self.client.post(delete_url, {"post": "yes"}, follow=False)

        self.assertEqual(confirmation.status_code, 200)
        self.assertContains(confirmation, "Are you sure you want to delete submission")
        self.assertContains(confirmation, "SUB-DELETE-001")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Submission.objects.filter(id=submission.id).exists())
        self.assertFalse(SubmissionItem.objects.filter(submission_id=submission.id).exists())
        item.refresh_from_db()
        self.assertEqual(item.status, "IN_STOCK")

    def test_submission_admin_bulk_delete_removes_lines_and_restores_item_status(self):
        self.client.force_login(self.user)
        first_item = InventoryItem.objects.create(internal_id="ID-BULK-SUB-1", status="AT_GRADING")
        second_item = InventoryItem.objects.create(internal_id="ID-BULK-SUB-2", status="AT_GRADING")
        first_submission = Submission.objects.create(internal_id="SUB-BULK-001", service="PCGS")
        second_submission = Submission.objects.create(internal_id="SUB-BULK-002", service="NGC")
        SubmissionItem.objects.create(submission=first_submission, item=first_item)
        SubmissionItem.objects.create(submission=second_submission, item=second_item)

        delete_selected_url = reverse("admin:portalapp_submission_delete_selected")
        selected_ids = f"{first_submission.id},{second_submission.id}"
        confirmation = self.client.get(delete_selected_url, {"ids": selected_ids})
        response = self.client.post(delete_selected_url, {"ids": selected_ids, "post": "yes"}, follow=False)

        self.assertEqual(confirmation.status_code, 200)
        self.assertContains(confirmation, "Are you sure you want to delete these")
        self.assertContains(confirmation, "SUB-BULK-001")
        self.assertContains(confirmation, "SUB-BULK-002")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Submission.objects.filter(id__in=[first_submission.id, second_submission.id]).exists())
        self.assertFalse(SubmissionItem.objects.filter(submission_id__in=[first_submission.id, second_submission.id]).exists())
        first_item.refresh_from_db()
        second_item.refresh_from_db()
        self.assertEqual(first_item.status, "IN_STOCK")
        self.assertEqual(second_item.status, "IN_STOCK")
