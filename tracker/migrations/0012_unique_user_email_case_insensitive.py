from django.db import migrations
from django.db.models import Count
from django.db.models.functions import Lower


def reject_existing_duplicate_emails(apps, schema_editor):
    user_model = apps.get_model("auth", "User")
    duplicates = (
        user_model.objects.exclude(email="")
        .annotate(normalized_email=Lower("email"))
        .values("normalized_email")
        .annotate(total=Count("id"))
        .filter(total__gt=1)
    )
    if duplicates.exists():
        raise RuntimeError(
            "중복된 사용자 이메일이 있어 고유 제약을 적용할 수 없습니다. "
            "배포 전에 대소문자를 무시한 중복 이메일을 정리해 주세요."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("tracker", "0011_assignmenthistory_sitenotification"),
    ]

    operations = [
        migrations.RunPython(
            reject_existing_duplicate_emails,
            migrations.RunPython.noop,
        ),
        migrations.RunSQL(
            sql=(
                "CREATE UNIQUE INDEX auth_user_email_ci_unique "
                "ON auth_user (LOWER(email)) WHERE email <> ''"
            ),
            reverse_sql="DROP INDEX IF EXISTS auth_user_email_ci_unique",
        ),
    ]
