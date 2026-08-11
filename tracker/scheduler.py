import logging
import threading
import time

from django.conf import settings
from django.db import close_old_connections

from .notifications import (
    send_assignment_notifications,
    send_overdue_assignment_broadcasts,
)
from .verification import cleanup_expired_email_verifications


logger = logging.getLogger(__name__)
_start_lock = threading.Lock()
_started = False


def _notification_loop():
    interval = settings.NOTIFICATION_SCHEDULER_INTERVAL_SECONDS
    while True:
        started_at = time.monotonic()
        close_old_connections()
        try:
            deleted_tokens = cleanup_expired_email_verifications()
            if deleted_tokens:
                logger.info(
                    "Expired email verification cleanup completed: %s",
                    deleted_tokens,
                )
        except Exception:
            logger.exception("Expired email verification cleanup failed")
        try:
            broadcast_summary = send_overdue_assignment_broadcasts()
            logger.info(
                "Automatic overdue broadcast run completed: %s",
                broadcast_summary,
            )
        except Exception:
            logger.exception("Automatic overdue broadcast run failed")
        try:
            summary = send_assignment_notifications()
            logger.info("Automatic push notification run completed: %s", summary)
        except Exception:
            logger.exception("Automatic push notification run failed")
        finally:
            close_old_connections()

        elapsed = time.monotonic() - started_at
        time.sleep(max(1, interval - elapsed))


def start_notification_scheduler():
    """Start one scheduler thread in the current WSGI worker process."""
    global _started

    if not settings.RUN_NOTIFICATION_SCHEDULER:
        return
    with _start_lock:
        if _started:
            return
        _started = True
        thread = threading.Thread(
            target=_notification_loop,
            name="priority-poke-notification-scheduler",
            daemon=True,
        )
        thread.start()
        logger.info(
            "Automatic push scheduler started with a %s-second interval",
            settings.NOTIFICATION_SCHEDULER_INTERVAL_SECONDS,
        )
