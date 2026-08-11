import hashlib
import threading
import time
from datetime import timedelta

from django.db import IntegrityError
from django.db.models import F
from django.utils import timezone

from .models import RateLimitCounter


_cleanup_lock = threading.Lock()
_last_cleanup = 0.0


def _cleanup_expired_counters(now):
    global _last_cleanup
    current = time.monotonic()
    if current - _last_cleanup < 300:
        return
    with _cleanup_lock:
        if current - _last_cleanup < 300:
            return
        RateLimitCounter.objects.filter(expires_at__lte=now).delete()
        _last_cleanup = current


def increment_rate_limit(key, window_seconds):
    """Atomically increment a shared database counter for one fixed window."""
    key = hashlib.sha256(key.encode()).hexdigest()
    now = timezone.now()
    expires_at = now + timedelta(seconds=window_seconds + 1)
    _cleanup_expired_counters(now)

    while True:
        updated = RateLimitCounter.objects.filter(
            key=key,
            expires_at__gt=now,
        ).update(count=F("count") + 1)
        if updated:
            return RateLimitCounter.objects.values_list("count", flat=True).get(
                key=key
            )

        reset = RateLimitCounter.objects.filter(
            key=key,
            expires_at__lte=now,
        ).update(count=1, expires_at=expires_at)
        if reset:
            return 1

        try:
            RateLimitCounter.objects.create(
                key=key,
                count=1,
                expires_at=expires_at,
            )
            return 1
        except IntegrityError:
            # Another worker inserted the same window between our checks.
            continue
