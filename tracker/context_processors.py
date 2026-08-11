from .models import SiteNotification


def unread_notifications(request):
    if not request.user.is_authenticated:
        return {"unread_notification_count": 0}
    return {
        "unread_notification_count": SiteNotification.objects.filter(
            user=request.user,
            read_at__isnull=True,
        ).count()
    }
