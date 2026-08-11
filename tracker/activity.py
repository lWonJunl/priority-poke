from .models import AssignmentHistory, SiteNotification


def create_site_notification(
    *, user, kind, title, body, url, dedupe_key, assignment=None
):
    notification, _ = SiteNotification.objects.get_or_create(
        user=user,
        dedupe_key=dedupe_key,
        defaults={
            "assignment": assignment,
            "kind": kind,
            "title": title,
            "body": body,
            "url": url,
        },
    )
    return notification


def record_assignment_history(*, assignment, actor, action, changes=None):
    return AssignmentHistory.objects.create(
        group=assignment.group,
        assignment=assignment,
        actor=actor,
        action=action,
        assignment_title=assignment.title,
        changes=changes or {},
    )
