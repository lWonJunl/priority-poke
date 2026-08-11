import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("tracker", "0008_assignmentbroadcast"),
    ]

    operations = [
        migrations.AddField(
            model_name="assignmentbroadcast",
            name="source",
            field=models.CharField(
                choices=[
                    ("manual", "구성원 발송"),
                    ("automatic", "마감 후 자동"),
                ],
                default="manual",
                max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name="assignmentbroadcast",
            name="sender",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="assignment_broadcasts",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
