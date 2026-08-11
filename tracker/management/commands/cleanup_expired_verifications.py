from django.core.management.base import BaseCommand

from tracker.verification import cleanup_expired_email_verifications


class Command(BaseCommand):
    help = "24시간이 지난 이메일 인증 토큰을 삭제합니다."

    def handle(self, *args, **options):
        deleted_count = cleanup_expired_email_verifications()
        self.stdout.write(
            self.style.SUCCESS(f"만료된 이메일 인증 토큰 {deleted_count}개를 삭제했습니다.")
        )
