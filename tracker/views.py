import json
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.core.mail import send_mail
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, JsonResponse
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from pywebpush import WebPushException

from .forms import (
    AssignmentForm,
    ClassGroupForm,
    JoinGroupForm,
    ProgressForm,
    AccountDeleteForm,
    ResendVerificationForm,
    SignupForm,
)
from .activity import create_site_notification, record_assignment_history
from .models import (
    Assignment,
    AssignmentBroadcast,
    AssignmentHistory,
    AssignmentProgress,
    ClassGroup,
    GroupMembership,
    EmailVerification,
    PeerReminder,
    PushSubscription,
    SiteNotification,
    create_verification_token,
)
from .messages import (
    assignment_broadcast_incomplete_message,
    assignment_broadcast_message,
    assignment_broadcast_observer_message,
    assignment_overdue_notice_message,
    korean_object_particle,
    peer_reminder_message,
)
from .services import calculate_risk, remaining_text
from .push import is_safe_push_endpoint, safe_webpush


logger = logging.getLogger(__name__)


def landing(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    return render(request, "tracker/landing.html")


def health_check(request):
    return JsonResponse({"status": "ok"})


def send_verification_email(request, user, token):
    verification_path = reverse("verify_email", args=[token])
    verification_url = (
        f"{settings.SITE_URL}{verification_path}"
        if settings.SITE_URL
        else request.build_absolute_uri(verification_path)
    )
    send_mail(
        "[우선콕] 이메일을 인증해 주세요",
        f"아래 링크를 열어 이메일 인증을 완료하세요.\n\n{verification_url}",
        None,
        [user.email],
    )


def signup(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = SignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                user = form.save(commit=False)
                user.is_active = False
                user.save()
                verification = EmailVerification.objects.create(user=user)
                send_verification_email(request, user, verification.token)
        except IntegrityError:
            form.add_error("email", "이미 사용 중인 이메일입니다.")
        except Exception:
            logger.exception("Signup verification email failed")
            form.add_error(
                None,
                "인증 메일을 보내지 못했습니다. 잠시 후 다시 시도해 주세요.",
            )
        else:
            return render(
                request,
                "registration/verification_sent.html",
                {"email": user.email},
            )
    return render(request, "registration/signup.html", {"form": form})


def resend_verification(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    form = ResendVerificationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = User.objects.filter(
            email__iexact=form.cleaned_data["email"], is_active=False
        ).first()
        if user is not None:
            try:
                with transaction.atomic():
                    verification, _ = EmailVerification.objects.get_or_create(user=user)
                    verification.token = create_verification_token()
                    verification.created_at = timezone.now()
                    verification.save(update_fields=["token", "created_at"])
                    send_verification_email(request, user, verification.token)
            except Exception:
                logger.exception("Verification email resend failed for user %s", user.pk)
                form.add_error(
                    None,
                    "인증 메일을 보내지 못했습니다. 잠시 후 다시 시도해 주세요.",
                )
                return render(
                    request,
                    "registration/resend_verification.html",
                    {"form": form},
                )
        return render(request, "registration/resend_verification_done.html")

    return render(
        request,
        "registration/resend_verification.html",
        {"form": form},
    )


def verify_email(request, token):
    verification = EmailVerification.objects.select_related("user").filter(
        token=token
    ).first()
    if verification is None:
        messages.error(
            request,
            "유효하지 않거나 만료된 인증 링크입니다. 인증 메일을 다시 요청해 주세요.",
        )
        return redirect("resend_verification")
    expires_at = verification.created_at + timedelta(
        seconds=settings.EMAIL_VERIFICATION_MAX_AGE_SECONDS
    )
    if timezone.now() > expires_at:
        verification.delete()
        messages.error(
            request,
            "인증 링크가 만료되었습니다. 인증 메일을 다시 요청해 주세요.",
        )
        return redirect("resend_verification")

    with transaction.atomic():
        user = verification.user
        user.is_active = True
        user.save(update_fields=["is_active"])
        verification.delete()
    messages.success(request, "이메일 인증이 완료되었습니다. 로그인해 주세요.")
    return redirect("login")


def assignment_rows(assignments, user):
    progress_by_assignment = {
        progress.assignment_id: progress
        for progress in AssignmentProgress.objects.filter(
            user=user, assignment__in=assignments
        )
    }
    rows = []
    for assignment in assignments:
        progress = progress_by_assignment.get(assignment.id)
        status = progress.status if progress else AssignmentProgress.Status.TODO
        rows.append(
            {
                "assignment": assignment,
                "status": status,
                "status_label": AssignmentProgress.Status(status).label,
                "risk": calculate_risk(assignment.due_at, status),
                "remaining": remaining_text(assignment.due_at),
            }
        )
    return rows


def require_group_owner(group, user):
    if not GroupMembership.objects.filter(
        group=group, user=user, role=GroupMembership.Role.OWNER
    ).exists():
        raise PermissionDenied("그룹 관리자만 사용할 수 있습니다.")


@login_required
def dashboard(request):
    membership_count = GroupMembership.objects.filter(user=request.user).count()
    assignments = list(
        Assignment.objects.filter(group__memberships__user=request.user)
        .select_related("group", "created_by")
        .distinct()
    )
    rows = assignment_rows(assignments, request.user)
    completed_count = sum(
        row["status"] == AssignmentProgress.Status.DONE for row in rows
    )
    rows = [
        row
        for row in rows
        if row["status"] != AssignmentProgress.Status.DONE
    ]
    rows.sort(key=lambda row: (row["risk"].rank, row["assignment"].due_at))
    summary = {
        level: sum(row["risk"].level == level for row in rows)
        for level in ("overdue", "danger", "warning", "safe")
    }
    return render(
        request,
        "tracker/dashboard.html",
        {
            "membership_count": membership_count,
            "assignment_rows": rows,
            "summary": summary,
            "completed_count": completed_count,
            "vapid_public_key": settings.WEBPUSH_VAPID_PUBLIC_KEY,
        },
    )


@login_required
def courses(request):
    memberships = GroupMembership.objects.filter(user=request.user).select_related(
        "group"
    )
    return render(
        request,
        "tracker/courses.html",
        {"memberships": memberships},
    )


@login_required
def guide(request):
    return render(request, "tracker/guide.html")


@login_required
def my_page(request):
    return render(
        request,
        "tracker/my_page.html",
        {
            "course_count": GroupMembership.objects.filter(user=request.user).count(),
            "active_assignment_count": Assignment.objects.filter(
                group__memberships__user=request.user
            )
            .exclude(
                progress_records__in=AssignmentProgress.objects.filter(
                    user=request.user,
                    status=AssignmentProgress.Status.DONE,
                )
            )
            .distinct()
            .count(),
            "push_count": request.user.push_subscriptions.count(),
            "vapid_public_key": settings.WEBPUSH_VAPID_PUBLIC_KEY,
        },
    )


@login_required
def notification_list(request):
    notifications = request.user.site_notifications.select_related(
        "assignment", "assignment__group"
    )[:100]
    return render(
        request,
        "tracker/notification_list.html",
        {"notifications": notifications},
    )


@login_required
def open_notification(request, notification_id):
    notification = get_object_or_404(
        SiteNotification,
        id=notification_id,
        user=request.user,
    )
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at"])
    safe_url = (
        notification.url
        if notification.url.startswith("/") and not notification.url.startswith("//")
        else reverse("notification_list")
    )
    return redirect(safe_url)


@login_required
@require_POST
def mark_all_notifications_read(request):
    updated = request.user.site_notifications.filter(read_at__isnull=True).update(
        read_at=timezone.now()
    )
    if updated:
        messages.success(request, f"알림 {updated}개를 모두 읽음 처리했습니다.")
    return redirect("notification_list")


@login_required
def delete_account(request):
    form = AccountDeleteForm(request.POST or None)
    sole_owner_groups = GroupMembership.objects.filter(
        user=request.user, role=GroupMembership.Role.OWNER
    ).annotate(
        owner_count=Count(
            "group__memberships",
            filter=Q(group__memberships__role=GroupMembership.Role.OWNER),
        )
    ).filter(owner_count=1)

    if request.method == "POST" and form.is_valid():
        if not request.user.check_password(form.cleaned_data["password"]):
            form.add_error("password", "비밀번호가 올바르지 않습니다.")
        else:
            user = request.user
            account_deleted = False
            with transaction.atomic():
                user = User.objects.select_for_update().get(pk=user.pk)
                list(
                    ClassGroup.objects.select_for_update()
                    .filter(
                        memberships__user=user,
                        memberships__role=GroupMembership.Role.OWNER,
                    )
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                if sole_owner_groups.exists():
                    form.add_error(
                        None,
                        "단독 관리자인 그룹이 있습니다. 다른 관리자를 지정하거나 그룹을 삭제한 뒤 다시 시도해 주세요.",
                    )
                else:
                    user.class_memberships.all().delete()
                    user.assignment_progress.all().delete()
                    user.push_subscriptions.all().delete()
                    EmailVerification.objects.filter(user=user).delete()
                    user.username = f"deleted-user-{user.id}"
                    user.email = ""
                    user.first_name = ""
                    user.last_name = ""
                    user.is_active = False
                    user.set_unusable_password()
                    user.save()
                    account_deleted = True
            if account_deleted:
                logout(request)
                messages.success(request, "회원 탈퇴가 완료되었습니다.")
                return redirect("landing")

    return render(
        request,
        "tracker/account_delete.html",
        {"form": form, "sole_owner_groups": sole_owner_groups},
    )


def service_worker(request):
    response = FileResponse(
        open(settings.BASE_DIR / "static" / "tracker" / "sw.js", "rb"),
        content_type="application/javascript",
    )
    response["Service-Worker-Allowed"] = "/"
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


WEBPUSH_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


def valid_push_subscription_values(endpoint, p256dh, auth):
    if not all(isinstance(value, str) for value in (endpoint, p256dh, auth)):
        return False
    if not (1 <= len(endpoint) <= 2048):
        return False
    if not (80 <= len(p256dh) <= 120 and 16 <= len(auth) <= 64):
        return False
    if not WEBPUSH_KEY_PATTERN.fullmatch(p256dh) or not WEBPUSH_KEY_PATTERN.fullmatch(auth):
        return False
    return is_safe_push_endpoint(endpoint)


@login_required
@require_POST
def save_push_subscription(request):
    try:
        payload = json.loads(request.body)
        endpoint = payload["endpoint"]
        keys = payload["keys"]
        p256dh = keys["p256dh"]
        auth = keys["auth"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "올바르지 않은 구독 정보입니다."}, status=400)

    if not valid_push_subscription_values(endpoint, p256dh, auth):
        return JsonResponse({"error": "올바르지 않은 구독 정보입니다."}, status=400)

    with transaction.atomic():
        User.objects.select_for_update().get(pk=request.user.pk)
        existing = PushSubscription.objects.select_for_update().filter(
            endpoint=endpoint
        ).first()
        if existing is not None and existing.user_id != request.user.id:
            return JsonResponse(
                {"error": "다른 계정에 등록된 알림 구독입니다."},
                status=409,
            )
        if existing is None:
            if request.user.push_subscriptions.count() >= settings.MAX_PUSH_SUBSCRIPTIONS_PER_USER:
                return JsonResponse(
                    {
                        "error": (
                            "등록 가능한 알림 기기 수를 초과했습니다. "
                            "사용하지 않는 기기의 알림을 먼저 해제해 주세요."
                        )
                    },
                    status=400,
                )
            PushSubscription.objects.create(
                endpoint=endpoint,
                user=request.user,
                p256dh=p256dh,
                auth=auth,
            )
        else:
            existing.p256dh = p256dh
            existing.auth = auth
            existing.save(update_fields=["p256dh", "auth", "updated_at"])
    return JsonResponse({"ok": True})


@login_required
@require_POST
def delete_push_subscription(request):
    try:
        endpoint = json.loads(request.body)["endpoint"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "올바르지 않은 구독 정보입니다."}, status=400)
    request.user.push_subscriptions.filter(endpoint=endpoint).delete()
    return JsonResponse({"ok": True})


@login_required
@require_POST
def send_test_push(request):
    if not settings.WEBPUSH_VAPID_PRIVATE_KEY or not settings.WEBPUSH_VAPID_PUBLIC_KEY:
        return JsonResponse(
            {"error": "서버에 VAPID 키가 설정되지 않았습니다."}, status=503
        )

    payload = json.dumps(
        {
            "title": "우선콕 알림",
            "body": "푸시 알림이 정상적으로 연결되었습니다.",
            "url": "/dashboard/",
        },
        ensure_ascii=False,
    )
    sent = 0
    failed = 0
    for subscription in request.user.push_subscriptions.all():
        try:
            safe_webpush(
                subscription_info=subscription.as_webpush_info(),
                data=payload,
                vapid_private_key=settings.WEBPUSH_VAPID_PRIVATE_KEY,
                vapid_claims={"sub": settings.WEBPUSH_VAPID_SUBJECT},
            )
            sent += 1
        except WebPushException as exc:
            if exc.response is not None and exc.response.status_code in {404, 410}:
                subscription.delete()
            else:
                failed += 1
                logger.warning(
                    "Test push failed for user %s with status %s",
                    request.user.pk,
                    exc.response.status_code if exc.response is not None else "unknown",
                )

    if not sent:
        if failed:
            return JsonResponse(
                {
                    "error": (
                        "기존 알림 구독으로 발송하지 못했습니다. "
                        "알림을 껐다가 다시 켜 주세요."
                    )
                },
                status=502,
            )
        return JsonResponse({"error": "등록된 브라우저가 없습니다."}, status=400)
    return JsonResponse({"ok": True, "sent": sent})


@login_required
def create_group(request):
    form = ClassGroupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            group = form.save(commit=False)
            group.created_by = request.user
            group.save()
            GroupMembership.objects.create(
                group=group, user=request.user, role=GroupMembership.Role.OWNER
            )
        messages.success(request, "그룹을 만들었습니다.")
        return redirect("group_detail", group_id=group.id)
    return render(request, "tracker/group_form.html", {"form": form})


@login_required
def join_group(request):
    form = JoinGroupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        code = form.cleaned_data["invite_code"]
        group = ClassGroup.objects.filter(invite_code=code).first()
        if group is None:
            form.add_error("invite_code", "해당 초대 코드의 그룹을 찾지 못했습니다.")
        else:
            _, created = GroupMembership.objects.get_or_create(
                group=group, user=request.user
            )
            if created:
                messages.success(request, f"{group.name} 그룹에 참여했습니다.")
            else:
                messages.info(request, "이미 참여 중인 그룹입니다.")
            return redirect("group_detail", group_id=group.id)
    return render(request, "tracker/join_group.html", {"form": form})


@login_required
def group_detail(request, group_id):
    group = get_object_or_404(
        ClassGroup.objects.prefetch_related("memberships__user"),
        id=group_id,
        memberships__user=request.user,
    )
    assignments = list(
        group.assignments.select_related("created_by").prefetch_related(
            "broadcasts__sender"
        )
    )
    membership = GroupMembership.objects.get(group=group, user=request.user)
    rows = assignment_rows(assignments, request.user)
    for row in rows:
        row["due_at_ms"] = int(row["assignment"].due_at.timestamp() * 1000)
        row["broadcasts"] = list(row["assignment"].broadcasts.all())
        row["manual_broadcast"] = next(
            (
                broadcast
                for broadcast in row["broadcasts"]
                if broadcast.source == AssignmentBroadcast.Source.MANUAL
            ),
            None,
        )
        row["automatic_broadcast"] = next(
            (
                broadcast
                for broadcast in row["broadcasts"]
                if broadcast.source == AssignmentBroadcast.Source.AUTOMATIC
            ),
            None,
        )
        row["visible_broadcasts"] = []
        row["show_broadcast"] = False
    if group.show_member_progress:
        now = timezone.now()
        reminder_cooldown = timedelta(minutes=30)
        memberships = list(group.memberships.all())
        progress_by_pair = {
            (progress.assignment_id, progress.user_id): progress.status
            for progress in AssignmentProgress.objects.filter(
                assignment__in=assignments,
                user_id__in=[item.user_id for item in memberships],
            )
        }
        recent_reminders = {}
        for reminder in PeerReminder.objects.filter(
            assignment__in=assignments,
            sender=request.user,
            sent_at__gte=now - reminder_cooldown,
        ).order_by("-sent_at"):
            recent_reminders.setdefault(
                (reminder.assignment_id, reminder.recipient_id), reminder
            )
        for row in rows:
            row["poke_window_open"] = (
                row["assignment"].due_at - now <= timedelta(days=3)
            )
            row["member_progress"] = []
            for member in memberships:
                reminder = recent_reminders.get(
                    (row["assignment"].id, member.user_id)
                )
                reminder_available_at = (
                    reminder.sent_at + reminder_cooldown if reminder else None
                )
                reminder_seconds = max(
                    0,
                    int((reminder_available_at - now).total_seconds())
                    if reminder_available_at
                    else 0,
                )
                status = progress_by_pair.get(
                    (row["assignment"].id, member.user_id),
                    AssignmentProgress.Status.TODO,
                )
                row["member_progress"].append(
                    {
                        "membership": member,
                        "status": status,
                        "status_label": AssignmentProgress.Status(status).label,
                        "can_remind": (
                            member.user_id != request.user.id
                            and status != AssignmentProgress.Status.DONE
                            and reminder is None
                        ),
                        "recently_reminded": reminder is not None,
                        "reminder_available_at_ms": (
                            int(reminder_available_at.timestamp() * 1000)
                            if reminder_available_at
                            else None
                        ),
                        "reminder_minutes": max(1, (reminder_seconds + 59) // 60),
                    }
                )
            row["incomplete_members"] = [
                item
                for item in row["member_progress"]
                if item["status"] != AssignmentProgress.Status.DONE
            ]
            row["current_incomplete_usernames"] = [
                item["membership"].user.username
                for item in row["incomplete_members"]
            ]
            visible_broadcast = (
                row["automatic_broadcast"] or row["manual_broadcast"]
            )
            row["visible_broadcasts"] = (
                [visible_broadcast]
                if row["incomplete_members"] and visible_broadcast
                else []
            )
            row["show_broadcast"] = bool(row["visible_broadcasts"])
            for broadcast in row["visible_broadcasts"]:
                if broadcast.source == AssignmentBroadcast.Source.AUTOMATIC:
                    broadcast.display_message = assignment_overdue_notice_message(
                        row["assignment"].title,
                        row["current_incomplete_usernames"],
                    )
                else:
                    broadcast.display_message = assignment_broadcast_message(
                        row["assignment"].title,
                        row["current_incomplete_usernames"],
                    )
            remaining = row["assignment"].due_at - now
            row["broadcast_window_open"] = (
                timedelta(0) < remaining <= timedelta(hours=3)
            )
            row["can_broadcast"] = (
                row["broadcast_window_open"]
                and bool(row["incomplete_members"])
                and row["manual_broadcast"] is None
            )

    return render(
        request,
        "tracker/group_detail.html",
        {
            "group": group,
            "assignment_rows": rows,
            "status_choices": AssignmentProgress.Status.choices,
            "is_owner": membership.role == GroupMembership.Role.OWNER,
        },
    )


@login_required
def group_live_state(request, group_id):
    group = get_object_or_404(
        ClassGroup,
        id=group_id,
        memberships__user=request.user,
    )
    assignments = list(group.assignments.prefetch_related("broadcasts"))
    memberships = list(group.memberships.select_related("user"))
    progress_by_pair = {
        (progress.assignment_id, progress.user_id): progress.status
        for progress in AssignmentProgress.objects.filter(
            assignment__in=assignments,
            user_id__in=[membership.user_id for membership in memberships],
        )
    }
    assignment_states = []

    for assignment in assignments:
        own_status = progress_by_pair.get(
            (assignment.id, request.user.id),
            AssignmentProgress.Status.TODO,
        )
        risk = calculate_risk(assignment.due_at, own_status)
        members = []
        incomplete_usernames = []
        for membership in memberships:
            status = progress_by_pair.get(
                (assignment.id, membership.user_id),
                AssignmentProgress.Status.TODO,
            )
            members.append(
                {
                    "user_id": membership.user_id,
                    "status": status,
                    "status_label": AssignmentProgress.Status(status).label,
                }
            )
            if status != AssignmentProgress.Status.DONE:
                incomplete_usernames.append(membership.user.username)

        broadcasts = list(assignment.broadcasts.all())
        visible_broadcast = next(
            (
                broadcast
                for broadcast in broadcasts
                if broadcast.source == AssignmentBroadcast.Source.AUTOMATIC
            ),
            None,
        ) or next(
            (
                broadcast
                for broadcast in broadcasts
                if broadcast.source == AssignmentBroadcast.Source.MANUAL
            ),
            None,
        )
        notices = []
        if visible_broadcast:
            broadcast = visible_broadcast
            if broadcast.source == AssignmentBroadcast.Source.AUTOMATIC:
                notice_message = assignment_overdue_notice_message(
                    assignment.title,
                    incomplete_usernames,
                )
            else:
                notice_message = assignment_broadcast_message(
                    assignment.title,
                    incomplete_usernames,
                )
            local_created_at = timezone.localtime(broadcast.created_at)
            notices.append(
                {
                    "id": broadcast.id,
                    "source": broadcast.source,
                    "message": notice_message,
                    "created_at": local_created_at.isoformat(),
                    "created_at_label": (
                        f"{local_created_at.month}월 {local_created_at.day}일 "
                        f"{local_created_at:%H:%M}"
                    ),
                }
            )

        assignment_states.append(
            {
                "id": assignment.id,
                "title": assignment.title,
                "own_status": own_status,
                "risk": {"level": risk.level, "label": risk.label},
                "remaining": remaining_text(assignment.due_at),
                "members": members if group.show_member_progress else [],
                "incomplete_count": len(incomplete_usernames),
                "poke_allowed": assignment.due_at - timezone.now() <= timedelta(days=3),
                "notices": notices if incomplete_usernames else [],
            }
        )

    response = JsonResponse({"assignments": assignment_states})
    response["Cache-Control"] = "no-store"
    return response


@login_required
@require_POST
def send_peer_reminder(request, assignment_id, recipient_id):
    assignment = get_object_or_404(
        Assignment.objects.select_related("group"),
        id=assignment_id,
        group__memberships__user=request.user,
    )
    group = assignment.group
    if not group.show_member_progress:
        raise PermissionDenied("구성원 진행 상태 공개를 켠 그룹에서만 사용할 수 있습니다.")

    if assignment.due_at - timezone.now() > timedelta(days=3):
        messages.info(request, "안전 범위의 과제는 아직 찌를 수 없습니다.")
        return redirect("group_detail", group_id=group.id)

    recipient_membership = get_object_or_404(
        GroupMembership.objects.select_related("user"),
        group=group,
        user_id=recipient_id,
    )
    recipient = recipient_membership.user
    if recipient.id == request.user.id:
        messages.error(request, "자신은 찌를 수 없습니다.")
        return redirect("group_detail", group_id=group.id)

    status = (
        AssignmentProgress.objects.filter(assignment=assignment, user=recipient)
        .values_list("status", flat=True)
        .first()
        or AssignmentProgress.Status.TODO
    )
    if status == AssignmentProgress.Status.DONE:
        messages.info(request, "이미 완료한 구성원은 찌를 수 없습니다.")
        return redirect("group_detail", group_id=group.id)

    cutoff = timezone.now() - timedelta(minutes=30)
    if PeerReminder.objects.filter(
        assignment=assignment,
        sender=request.user,
        recipient=recipient,
        sent_at__gte=cutoff,
    ).exists():
        messages.info(request, "같은 구성원은 30분에 한 번만 찌를 수 있습니다.")
        return redirect("group_detail", group_id=group.id)

    reminder_body = peer_reminder_message(
        request.user.username,
        assignment.title,
    )
    reminder = PeerReminder.objects.create(
        assignment=assignment,
        sender=request.user,
        recipient=recipient,
        delivered_count=0,
    )
    create_site_notification(
        user=recipient,
        assignment=assignment,
        kind=SiteNotification.Kind.POKE,
        title="우선콕 찌르기 알림",
        body=reminder_body,
        url=reverse("group_detail", args=[group.id]),
        dedupe_key=f"peer-reminder:{reminder.id}",
    )
    payload = json.dumps(
        {
            "title": "우선콕 찌르기 알림",
            "body": reminder_body,
            "url": reverse("group_detail", args=[group.id]),
        },
        ensure_ascii=False,
    )
    delivered_count = 0
    failed_count = 0
    subscriptions = (
        recipient.push_subscriptions.all()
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
            delivered_count += 1
        except WebPushException as exc:
            if exc.response is not None and exc.response.status_code in {404, 410}:
                subscription.delete()
            else:
                failed_count += 1
                logger.warning(
                    "Peer reminder push failed for recipient %s with status %s",
                    recipient.pk,
                    exc.response.status_code if exc.response is not None else "unknown",
                )

    reminder.delivered_count = delivered_count
    reminder.save(update_fields=["delivered_count"])
    if delivered_count:
        messages.success(request, "찌르기를 알림함과 브라우저로 보냈습니다.")
    elif failed_count:
        messages.info(
            request,
            "찌르기는 알림함에 남겼습니다. 상대방의 브라우저 푸시는 현재 받을 수 없습니다.",
        )
    else:
        messages.info(
            request,
            "찌르기는 알림함에 남겼습니다. 상대방은 브라우저 알림을 켜지 않았습니다.",
        )
    return redirect("group_detail", group_id=group.id)


@login_required
@require_POST
def send_assignment_broadcast(request, assignment_id):
    assignment = get_object_or_404(
        Assignment.objects.select_related("group"),
        id=assignment_id,
        group__memberships__user=request.user,
    )
    group = assignment.group
    if not group.show_member_progress:
        raise PermissionDenied("구성원 진행 상태 공개를 켠 그룹에서만 사용할 수 있습니다.")

    remaining = assignment.due_at - timezone.now()
    if not timedelta(0) < remaining <= timedelta(hours=3):
        messages.error(request, "전체 공지는 마감 3시간 전부터 한 번만 보낼 수 있습니다.")
        return redirect("group_detail", group_id=group.id)

    memberships = list(
        GroupMembership.objects.filter(group=group, user__is_active=True)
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
        messages.info(request, "모든 구성원이 완료해 전체 공지를 보낼 필요가 없습니다.")
        return redirect("group_detail", group_id=group.id)

    with transaction.atomic():
        Assignment.objects.select_for_update().get(pk=assignment.pk)
        if AssignmentBroadcast.objects.filter(
            assignment=assignment,
            source=AssignmentBroadcast.Source.MANUAL,
        ).exists():
            messages.info(request, "이 할 일의 전체 공지는 이미 발송했습니다.")
            return redirect("group_detail", group_id=group.id)
        broadcast = AssignmentBroadcast.objects.create(
            assignment=assignment,
            sender=request.user,
            source=AssignmentBroadcast.Source.MANUAL,
            incomplete_usernames=[
                membership.user.username for membership in incomplete_members
            ],
            recipient_count=len(memberships),
        )

    names = broadcast.incomplete_usernames
    visible_names = ", ".join(names[:5])
    if len(names) > 5:
        visible_names += f" 외 {len(names) - 5}명"
    incomplete_user_ids = {
        membership.user_id for membership in incomplete_members
    }
    delivered_user_count = 0
    for membership in memberships:
        delivered_to_user = False
        if membership.user_id in incomplete_user_ids:
            body = assignment_broadcast_incomplete_message(assignment.title)
        else:
            body = assignment_broadcast_observer_message(
                assignment.title, [visible_names]
            )
        payload = json.dumps(
            {
                "title": "우선콕 전체 공지",
                "body": body,
                "url": reverse("group_detail", args=[group.id]),
                "tag": f"assignment-broadcast-{assignment.id}",
            },
            ensure_ascii=False,
        )
        create_site_notification(
            user=membership.user,
            assignment=assignment,
            kind=SiteNotification.Kind.BROADCAST,
            title="우선콕 전체 공지",
            body=body,
            url=reverse("group_detail", args=[group.id]),
            dedupe_key=f"manual-broadcast:{broadcast.id}",
        )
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
            except WebPushException as exc:
                if exc.response is not None and exc.response.status_code in {404, 410}:
                    subscription.delete()
                else:
                    logger.warning(
                        "Assignment broadcast push failed for user %s with status %s",
                        membership.user_id,
                        exc.response.status_code if exc.response is not None else "unknown",
                    )
        if delivered_to_user:
            delivered_user_count += 1

    broadcast.delivered_user_count = delivered_user_count
    broadcast.save(update_fields=["delivered_user_count"])
    if delivered_user_count:
        messages.success(
            request,
            f"전체 공지를 알림함에 등록하고 {delivered_user_count}명에게 브라우저 알림을 보냈습니다.",
        )
    else:
        messages.success(
            request,
            "전체 공지를 모든 구성원의 알림함에 등록했습니다.",
        )
    return redirect("group_detail", group_id=group.id)


@login_required
def group_manage(request, group_id):
    group = get_object_or_404(
        ClassGroup.objects.prefetch_related("memberships__user"), id=group_id
    )
    require_group_owner(group, request.user)
    assignment_history = group.assignment_history.select_related("actor")[:20]
    return render(
        request,
        "tracker/group_manage.html",
        {"group": group, "assignment_history": assignment_history},
    )


@login_required
@require_POST
def leave_group(request, group_id):
    with transaction.atomic():
        group = get_object_or_404(
            ClassGroup.objects.select_for_update(),
            id=group_id,
        )
        membership = get_object_or_404(
            GroupMembership.objects.select_for_update(),
            group=group,
            user=request.user,
        )
        if membership.role == GroupMembership.Role.OWNER:
            owner_count = group.memberships.filter(
                role=GroupMembership.Role.OWNER
            ).count()
            if owner_count <= 1:
                messages.error(
                    request,
                    "단독 관리자는 그룹을 나갈 수 없습니다. 다른 관리자를 지정하거나 그룹을 삭제해 주세요.",
                )
                return redirect("group_detail", group_id=group_id)
        group_name = group.name
        membership.delete()
    messages.success(request, f"{group_name} 그룹에서 나왔습니다.")
    return redirect("courses")


@login_required
def edit_group(request, group_id):
    group = get_object_or_404(ClassGroup, id=group_id)
    require_group_owner(group, request.user)
    form = ClassGroupForm(request.POST or None, instance=group)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "그룹 정보를 수정했습니다.")
        return redirect("group_manage", group_id=group.id)
    return render(
        request,
        "tracker/group_form.html",
        {"form": form, "group": group, "editing": True},
    )


@login_required
def create_assignment(request, group_id):
    group = get_object_or_404(
        ClassGroup, id=group_id, memberships__user=request.user
    )
    form = AssignmentForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            assignment = form.save(commit=False)
            assignment.group = group
            assignment.created_by = request.user
            assignment.save()
            record_assignment_history(
                assignment=assignment,
                actor=request.user,
                action=AssignmentHistory.Action.CREATED,
            )
        messages.success(request, "그룹에 과제를 등록했습니다.")
        return redirect("group_detail", group_id=group.id)
    return render(
        request, "tracker/assignment_form.html", {"form": form, "group": group}
    )


@login_required
def edit_assignment(request, assignment_id):
    assignment = get_object_or_404(
        Assignment.objects.select_related("group"), id=assignment_id
    )
    membership = GroupMembership.objects.filter(
        group=assignment.group, user=request.user
    ).first()
    if membership is None or (
        membership.role != GroupMembership.Role.OWNER
        and assignment.created_by_id != request.user.id
    ):
        raise PermissionDenied("과제 등록자 또는 그룹 관리자만 수정할 수 있습니다.")
    original_values = {
        "title": assignment.title,
        "description": assignment.description,
        "due_at": assignment.due_at,
    }
    form = AssignmentForm(request.POST or None, instance=assignment)
    if request.method == "POST" and form.is_valid():
        submitted_due_at = form.cleaned_data["due_at"]
        due_at_changed = original_values["due_at"].replace(
            second=0, microsecond=0
        ) != submitted_due_at.replace(second=0, microsecond=0)
        changes = {}
        field_labels = {
            "title": "과제명",
            "description": "설명",
            "due_at": "마감 시간",
        }
        for field_name, old_value in original_values.items():
            new_value = form.cleaned_data[field_name]
            if field_name == "due_at":
                old_value = old_value.replace(second=0, microsecond=0)
                new_value = new_value.replace(second=0, microsecond=0)
            if old_value == new_value:
                continue
            if field_name == "due_at":
                old_display = timezone.localtime(old_value).strftime("%Y-%m-%d %H:%M")
                new_display = timezone.localtime(new_value).strftime("%Y-%m-%d %H:%M")
            else:
                old_display = old_value or "없음"
                new_display = new_value or "없음"
            changes[field_name] = {
                "label": field_labels[field_name],
                "before": old_display,
                "after": new_display,
            }
        with transaction.atomic():
            Assignment.objects.select_for_update().get(pk=assignment.pk)
            assignment = form.save()
            if changes:
                record_assignment_history(
                    assignment=assignment,
                    actor=request.user,
                    action=AssignmentHistory.Action.UPDATED,
                    changes=changes,
                )
            if due_at_changed:
                assignment.broadcasts.all().delete()
                assignment.notification_records.all().delete()
                assignment.site_notifications.filter(
                    kind__in=[
                        SiteNotification.Kind.DEADLINE,
                        SiteNotification.Kind.BROADCAST,
                    ]
                ).delete()
        if due_at_changed:
            messages.success(
                request,
                "마감 시간을 수정하고 기존 전체 공지와 알림 기록을 초기화했습니다.",
            )
        else:
            messages.success(request, "과제 정보를 수정했습니다.")
        return redirect("group_detail", group_id=assignment.group_id)
    return render(
        request,
        "tracker/assignment_form.html",
        {"form": form, "group": assignment.group, "assignment": assignment},
    )


@login_required
@require_POST
def delete_assignment(request, assignment_id):
    assignment = get_object_or_404(
        Assignment.objects.select_related("group"), id=assignment_id
    )
    membership = GroupMembership.objects.filter(
        group=assignment.group, user=request.user
    ).first()
    if membership is None or (
        membership.role != GroupMembership.Role.OWNER
        and assignment.created_by_id != request.user.id
    ):
        raise PermissionDenied("과제 등록자 또는 그룹 관리자만 삭제할 수 있습니다.")
    group_id = assignment.group_id
    with transaction.atomic():
        record_assignment_history(
            assignment=assignment,
            actor=request.user,
            action=AssignmentHistory.Action.DELETED,
        )
        assignment.delete()
    messages.success(request, "과제를 삭제했습니다.")
    return redirect("group_detail", group_id=group_id)


@login_required
@require_POST
def manage_member(request, membership_id):
    membership = get_object_or_404(
        GroupMembership.objects.select_related("group", "user"), id=membership_id
    )
    group_id = membership.group_id
    with transaction.atomic():
        group = get_object_or_404(
            ClassGroup.objects.select_for_update(),
            pk=group_id,
        )
        membership = get_object_or_404(
            GroupMembership.objects.select_for_update().select_related("user"),
            id=membership_id,
            group=group,
        )
        require_group_owner(group, request.user)
        action = request.POST.get("action")
        owner_count = group.memberships.filter(
            role=GroupMembership.Role.OWNER
        ).count()
        self_demoted = False

        if action in {"remove", "make_member"} and (
            membership.role == GroupMembership.Role.OWNER and owner_count <= 1
        ):
            messages.error(request, "그룹에는 최소 한 명의 관리자가 필요합니다.")
        elif action == "remove":
            membership.delete()
            messages.success(request, "구성원을 그룹에서 내보냈습니다.")
        elif action == "make_owner":
            membership.role = GroupMembership.Role.OWNER
            membership.save(update_fields=["role"])
            messages.success(request, "구성원을 관리자로 지정했습니다.")
        elif action == "make_member":
            membership.role = GroupMembership.Role.MEMBER
            membership.save(update_fields=["role"])
            self_demoted = membership.user_id == request.user.id
            messages.success(request, "관리자 권한을 해제했습니다.")
        else:
            messages.error(request, "올바르지 않은 관리 요청입니다.")
    if self_demoted:
        return redirect("group_detail", group_id=group_id)
    return redirect("group_manage", group_id=group_id)


@login_required
@require_POST
def delete_group(request, group_id):
    with transaction.atomic():
        group = get_object_or_404(
            ClassGroup.objects.select_for_update(),
            id=group_id,
        )
        require_group_owner(group, request.user)
        if request.POST.get("confirmation") != group.name:
            messages.error(request, "그룹 이름이 일치하지 않아 그룹을 삭제하지 않았습니다.")
            return redirect("group_manage", group_id=group.id)
        group_name = group.name
        group.delete()
    messages.success(request, f"{group_name} 그룹을 삭제했습니다.")
    return redirect("courses")


@login_required
@require_POST
def update_progress(request, assignment_id):
    assignment = get_object_or_404(
        Assignment, id=assignment_id, group__memberships__user=request.user
    )
    progress, _ = AssignmentProgress.objects.get_or_create(
        assignment=assignment, user=request.user
    )
    form = ProgressForm(request.POST, instance=progress)
    if form.is_valid():
        form.save()
        messages.success(request, "내 진행 상태를 변경했습니다.")
    else:
        messages.error(request, "진행 상태를 변경하지 못했습니다.")
    next_url = request.POST.get("next")
    if next_url == "dashboard":
        return redirect("dashboard")
    return redirect("group_detail", group_id=assignment.group_id)
