import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracker", "0009_assignmentbroadcast_source_and_nullable_sender"),
    ]

    operations = [
        migrations.AlterField(
            model_name="assignmentbroadcast",
            name="assignment",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="broadcasts",
                to="tracker.assignment",
            ),
        ),
        migrations.AddConstraint(
            model_name="assignmentbroadcast",
            constraint=models.UniqueConstraint(
                fields=("assignment", "source"),
                name="unique_assignment_broadcast_source",
            ),
        ),
    ]
