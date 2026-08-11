from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import EmailVerification


def cleanup_expired_email_verifications(now=None):
    """Delete expired tokens while keeping inactive users eligible for resend."""
    now = now or timezone.now()
    cutoff = now - timedelta(
        seconds=settings.EMAIL_VERIFICATION_MAX_AGE_SECONDS
    )
    deleted_count, _ = EmailVerification.objects.filter(
        created_at__lte=cutoff
    ).delete()
    return deleted_count
