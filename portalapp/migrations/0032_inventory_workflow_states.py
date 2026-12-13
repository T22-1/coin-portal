from django.db import migrations, models


WORKFLOW_CHOICES = [
    ("IN_STOCK", "In Stock"),
    ("PREP_GRADING", "Preparation for Grading"),
    ("AT_GRADING", "At Grading"),
    ("RETURN_PENDING", "Return to Seller"),
    ("LISTED", "Listed"),
    ("SOLD", "Sold"),
    ("REJECT_BULK", "Reject/Bulk"),
]


def mark_existing_sold_tubes(apps, schema_editor):
    Container = apps.get_model("portalapp", "Container")
    SaleTube = apps.get_model("portalapp", "SaleTube")
    Container.objects.filter(pk__in=SaleTube.objects.values("tube_id")).update(status="SOLD")


class Migration(migrations.Migration):
    dependencies = [("portalapp", "0031_tubephoto")]

    operations = [
        migrations.AlterField(
            model_name="inventoryitem",
            name="status",
            field=models.CharField(choices=WORKFLOW_CHOICES, default="IN_STOCK", max_length=20),
        ),
        migrations.AddField(
            model_name="container",
            name="status",
            field=models.CharField(choices=WORKFLOW_CHOICES, db_index=True, default="IN_STOCK", max_length=20),
        ),
        migrations.RunPython(mark_existing_sold_tubes, migrations.RunPython.noop),
    ]
