import core.fields
import core.utils
import datetime
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("location", "0032_zone"),
    ]

    operations = [
        migrations.CreateModel(
            name="MicroCatchmentCatchment",
            fields=[
                ("validity_from", core.fields.DateTimeField(db_column="ValidityFrom", default=datetime.datetime.now)),
                ("validity_to", core.fields.DateTimeField(blank=True, db_column="ValidityTo", null=True)),
                ("legacy_id", models.IntegerField(blank=True, db_column="LegacyID", null=True)),
                ("id", models.AutoField(db_column="MicroCatchmentCatchmentId", primary_key=True, serialize=False)),
                ("audit_user_id", models.IntegerField(db_column="AuditUserID")),
                ("catchment", models.ForeignKey(db_column="CatchmentId", on_delete=django.db.models.deletion.CASCADE, related_name="micro_catchment_links", to="location.catchment")),
                ("micro_catchment", models.ForeignKey(db_column="MicroCatchmentId", on_delete=django.db.models.deletion.CASCADE, related_name="catchment_links", to="location.microcatchment")),
            ],
            options={
                "db_table": "tblMicroCatchmentCatchments",
                "managed": True,
            },
            bases=(core.utils.CachedModelMixin, models.Model),
        ),
        migrations.AddConstraint(
            model_name="microcatchmentcatchment",
            constraint=models.UniqueConstraint(condition=models.Q(("validity_to__isnull", True)), fields=("micro_catchment", "catchment"), name="location_unique_active_micro_catchment_catchment"),
        ),
    ]
