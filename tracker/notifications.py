import json
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pywebpush import WebPushException

from .activity import create_site_notification
from .models import (
    Assignment,
    AssignmentBroadcast,
    AssignmentNotification,
    AssignmentProgress,
    GroupMembership,
    SiteNotification,
)
from .messages import (
    assignment_overdue_push_message,
)
from .push import safe_webpush


PRE_DUE_HOURS = (72, 24, 12, 6, 3, 2, 1, 0.5)
OVERDUE_INTERVAL = timedelta(hours=6)
AUTOMATIC_BROADCAST_DELAY = timedelta(0)


@dataclass(frozen=True)
class NotificationSlot:
    kind: str
    scheduled_for: object
    label: str


def current_notification_slot(due_at, now=None):
    """Return only the latest crossed slot so a late job never sends a burst."""
    now = now or timezone.now()

    if now >= due_at:
        period = int((now - due_at) // OVERDUE_INTERVAL)
        scheduled_for = due_at + (OVERDUE_INTERVAL * period)
        label = "마감 초과" if period == 0 else f"마감 {period * 6}시간 초과"
        return NotificationSlot(
            AssignmentNotification.Kind.OVERDUE, scheduled_for, label
        )

    crossed = []
    for hours in PRE_DUE_HOURS:
        scheduled_for = due_at - timedelta(hours=hours)
        if now >= scheduled_for:
            label = "30분" if hours == 0.5 else f"{int(hours)}시간"
            crossed.append(
                NotificationSlot(
                    AssignmentNotification.Kind.BEFORE_DUE,
                    scheduled_for,
                    label,
                )
            )
    return max(crossed, key=lambda slot: slot.scheduled_for) if crossed else None


def _notification_payload(assignment, slot):
    if slot.kind == AssignmentNotification.Kind.OVERDUE:
        body = (
            f"{assignment.group.name} · {assignment.title} 과제가 "
            f"{slot.label} 상태입니다. 제출 여부를 확인하세요."
        )
    else:
        body = (
            f"{assignment.group.name} · {assignment.title} 과제 마감까지 "
            f"{slot.label} 남았습니다."
        )
    return json.dumps(
        {
            "title": "우선콕 마감 알림",
            "body": body,
            "url": f"/groups/{assignment.group_id}/",
            "tag": f"assignment-{assignment.id}",
        },
        ensure_ascii=False,
    )


def send_overdue_assignment_broadcasts(now=None):
    """Create one overdue notice and push it to every current group member."""
    now = now or timezone.now()
    assignments = list(
        Assignment.objects.filter(
            due_at__lte=now - AUTOMATIC_BROADCAST_DELAY,
            group__show_member_progress=True,
        )
        .exclude(
            broadcasts__source=AssignmentBroadcast.Source.AUTOMATIC,
        )
        .select_related("group")
        .order_by("due_at")
    )
    summary = {
        "created": 0,
        "sent_users": 0,
        "sent_devices": 0,
        "in_app": 0,
        "failed": 0,
    }

    for assignment in assignments:
        memberships = list(
            GroupMembership.objects.filter(
                group_id=assignment.group_id,
                user__is_active=True,
            )
            .select_related("user")
            .prefetch_related("user__push_subscriptions")
        )
        statuses = {
            row["user_id"]: row["status"]
            for row in AssignmentProgress.objects.filter(
                assignment=assignment,
                user_id__in=[membership.user_id for membership in memberships],
            ).values("user_id", "status")
        }
        incomplete_members = [
            membership
            for membership in memberships
            if statuses.get(membership.user_id, AssignmentProgress.Status.TODO)
            != AssignmentProgress.Status.DONE
        ]
        if not incomplete_members:
            continue

        incomplete_usernames = [
            membership.user.username for membership in incomplete_members
        ]
        with transaction.atomic():
            Assignment.objects.select_for_update().get(pk=assignment.pk)
            if AssignmentBroadcast.objects.filter(
                assignment=assignment,
                source=AssignmentBroadcast.Source.AUTOMATIC,
            ).exists():
                continue
            broadcast = AssignmentBroadcast.objects.create(
                assignment=assignment,
                sender=None,
                source=AssignmentBroadcast.Source.AUTOMATIC,
                incomplete_usernames=incomplete_usernames,
                recipient_count=len(memberships),
            )
        summary["created"] += 1

        visible_names = ", ".join(incomplete_usernames[:5])
        if len(incomplete_usernames) > 5:
            visible_names += f" 외 {len(incomplete_usernames) - 5}명"
        delivered_user_count = 0

        for membership in memberships:
            notification_body = assignment_overdue_push_message(
                assignment.title, [visible_names]
            )
            create_site_notification(
                user=membership.user,
                assignment=assignment,
                kind=SiteNotification.Kind.BROADCAST,
                title="우선콕 마감 전체 공지",
                body=notification_body,
                url=f"/groups/{assignment.group_id}/",
                dedupe_key=f"automatic-broadcast:{broadcast.id}",
            )
            summary["in_app"] += 1
            payload = json.dumps(
                {
                    "title": "우선콕 마감 전체 공지",
                    "body": notification_body,
                    "url": f"/groups/{assignment.group_id}/",
                    "tag": f"assignment-broadcast-{assignment.id}",
                    "event": "overdue-broadcast",
                    "broadcastId": broadcast.id,
                    "assignmentTitle": assignment.title,
                },
                ensure_ascii=False,
            )
            delivered_to_user = False
            subscriptions = (
                membership.user.push_subscriptions.all()
                if settings.WEBPUSH_VAPID_PRIVATE_KEY
                and settings.WEBPUSH_VAPID_PUBLIC_KEY
                else []
            )
            for subscription in subscriptions:
                try:
                    safe_webpush(
                        subscription_info=subscription.as_webpush_info(),
                        data=payload,
                        vapid_private_key=settings.WEBPUSH_VAPID_PRIVATE_KEY,
                        vapid_claims={"sub": settings.WEBPUSH_VAPID_SUBJECT},
                    )
                    delivered_to_user = True
                    summary["sent_devices"] += 1
                except WebPushException as exc:
                    if exc.response is not None and exc.response.status_code in {404, 410}:
                        subscription.delete()
                    else:
                        summary["failed"] += 1
            if delivered_to_user:
                delivered_user_count += 1
                summary["sent_users"] += 1

        broadcast.delivered_user_count = delivered_user_count
        broadcast.save(update_fields=["delivered_user_count"])

    return summary


def send_assignment_notifications(now=None):
    """Store the current due alert and push it when a browser is subscribed."""
    now = now or timezone.now()
    assignments = list(
        Assignment.objects.filter(due_at__lte=now + timedelta(hours=72))
        .select_related("group")
        .order_by("due_at")
    )
    assignment_ids = [assignment.id for assignment in assignments]
    statuses = {
        (row["assignment_id"], row["user_id"]): row["status"]
        for row in AssignmentProgress.objects.filter(
            assignment_id__in=assignment_ids
        ).values("assignment_id", "user_id", "status")
    }

    summary = {
        "sent_users": 0,
        "sent_devices": 0,
        "in_app": 0,
        "skipped": 0,
        "failed": 0,
    }
    for assignment in assignments:
        slot = current_notification_slot(assignment.due_at, now)
        if slot is None:
            continue
        memberships = GroupMembership.objects.filter(
            group_id=assignment.group_id, user__is_active=True
        ).select_related("user")
        for membership in memberships:
            status = statuses.get(
                (assignment.id, membership.user_id), AssignmentProgress.Status.TODO
            )
            if status == AssignmentProgress.Status.DONE:
                summary["skipped"] += 1
                continue

            with transaction.atomic():
                record, _ = AssignmentNotification.objects.select_for_update().get_or_create(
                    assignment=assignment,
                    user=membership.user,
                    scheduled_for=slot.scheduled_for,
                    defaults={"kind": slot.kind},
                )
                if record.sent_at:
                    summary["skipped"] += 1
                    continue

                sent_devices = 0
                errors = []
                payload = _notification_payload(assignment, slot)
                payload_data = json.loads(payload)
                create_site_notification(
                    user=membership.user,
                    assignment=assignment,
                    kind=SiteNotification.Kind.DEADLINE,
                    title=payload_data["title"],
                    body=payload_data["body"],
                    url=payload_data["url"],
                    dedupe_key=(
                        f"deadline:{assignment.id}:"
                        f"{slot.scheduled_for.isoformat()}"
                    ),
                )
                summary["in_app"] += 1
                subscriptions = (
                    list(membership.user.push_subscriptions.all())
                    if settings.WEBPUSH_VAPID_PRIVATE_KEY
                    and settings.WEBPUSH_VAPID_PUBLIC_KEY
                    else []
                )
                for subscription in subscriptions:
                    try:
                        safe_webpush(
                            subscription_info=subscription.as_webpush_info(),
                            data=payload,
                            vapid_private_key=settings.WEBPUSH_VAPID_PRIVATE_KEY,
                            vapid_claims={"sub": settings.WEBPUSH_VAPID_SUBJECT},
                        )
                        sent_devices += 1
                    except WebPushException as exc:
                        if exc.response is not None and exc.response.status_code in {404, 410}:
                            subscription.delete()
                        else:
                            errors.append(str(exc))

                record.attempt_count += 1
                record.last_error = "\n".join(errors)[:2000]
                record.sent_at = now
                if sent_devices:
                    summary["sent_users"] += 1
                    summary["sent_devices"] += sent_devices
                elif subscriptions:
                    summary["failed"] += 1
                record.save(
                    update_fields=["attempt_count", "last_error", "sent_at"]
                )

    return summary
