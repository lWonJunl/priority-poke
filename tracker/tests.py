import json
import socket
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from py_vapid import Vapid, b64urldecode

from .models import (
    Assignment,
    AssignmentBroadcast,
    AssignmentHistory,
    AssignmentNotification,
    AssignmentProgress,
    ClassGroup,
    EmailVerification,
    GroupMembership,
    LoginAttempt,
    PeerReminder,
    PushSubscription,
    SiteNotification,
)
from .services import calculate_risk
from .notifications import (
    current_notification_slot,
    send_assignment_notifications,
    send_overdue_assignment_broadcasts,
)
from .verification import cleanup_expired_email_verifications
from .push import NoRedirectSession, is_safe_push_endpoint, safe_webpush


class DeploymentCommandTests(TestCase):
    def test_generate_vapid_keys_outputs_environment_values(self):
        stdout = StringIO()
        stderr = StringIO()

        call_command("generate_vapid_keys", stdout=stdout, stderr=stderr)

        values = dict(
            line.split("=", 1)
            for line in stdout.getvalue().splitlines()
            if "=" in line
        )
        private_key = values["WEBPUSH_VAPID_PRIVATE_KEY"]
        public_key = values["WEBPUSH_VAPID_PUBLIC_KEY"]
        self.assertEqual(len(b64urldecode(public_key.encode())), 65)
        self.assertIsNotNone(Vapid.from_string(private_key).private_key)
        self.assertIn("GitHub에 올리지 마세요", stderr.getvalue())


class PushSecurityTests(TestCase):
    public_dns_answer = [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("93.184.216.34", 443),
        )
    ]

    @patch("tracker.push.socket.getaddrinfo")
    def test_default_browser_push_providers_are_allowed(self, mocked_dns):
        cache.clear()
        mocked_dns.return_value = self.public_dns_answer
        endpoints = [
            "https://fcm.googleapis.com/fcm/send/example",
            "https://updates.push.services.mozilla.com/wpush/v2/example",
            "https://web.push.apple.com/example",
            "https://wns2-by3p.notify.windows.com/example",
        ]
        for endpoint in endpoints:
            with self.subTest(endpoint=endpoint):
                self.assertTrue(is_safe_push_endpoint(endpoint))
        self.assertFalse(
            is_safe_push_endpoint("https://fcm.googleapis.com.attacker.example/push")
        )
        self.assertFalse(
            is_safe_push_endpoint("https://user@fcm.googleapis.com/push")
        )
        self.assertFalse(
            is_safe_push_endpoint("https://fcm.googleapis.com:8443/push")
        )

    @override_settings(WEBPUSH_ALLOWED_HOSTS=("push.example.test",))
    @patch("tracker.push.socket.getaddrinfo")
    def test_endpoint_requires_an_allowed_host_with_public_dns(self, mocked_dns):
        cache.clear()
        mocked_dns.return_value = self.public_dns_answer
        self.assertTrue(
            is_safe_push_endpoint("https://push.example.test/subscription")
        )
        self.assertFalse(
            is_safe_push_endpoint("https://attacker.example.test/subscription")
        )
        self.assertFalse(is_safe_push_endpoint("https://127.0.0.1/internal"))
        self.assertFalse(is_safe_push_endpoint("https://localhost/internal"))
        self.assertFalse(
            is_safe_push_endpoint("https://169.254.169.254/latest/meta-data")
        )

        cache.clear()
        mocked_dns.return_value = [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("10.0.0.4", 443),
            )
        ]
        self.assertFalse(
            is_safe_push_endpoint("https://push.example.test/subscription")
        )

    @override_settings(
        WEBPUSH_ALLOWED_HOSTS=("push.example.test",),
        WEBPUSH_TIMEOUT_SECONDS=7,
    )
    @patch("tracker.push.socket.getaddrinfo")
    @patch("tracker.push.webpush")
    def test_safe_webpush_forces_timeout_and_no_redirect_session(
        self, mocked_webpush, mocked_dns
    ):
        cache.clear()
        mocked_dns.return_value = self.public_dns_answer
        subscription = {
            "endpoint": "https://push.example.test/subscription",
            "keys": {"p256dh": "B" * 87, "auth": "A" * 22},
        }

        safe_webpush(
            subscription_info=subscription,
            data="payload",
            vapid_private_key="test-private-key",
            vapid_claims={"sub": "mailto:test@example.com"},
        )

        kwargs = mocked_webpush.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 7)
        self.assertIsInstance(kwargs["requests_session"], NoRedirectSession)

        with patch("requests.Session.request") as parent_request:
            session = NoRedirectSession()
            session.request(
                "POST",
                "https://push.example.test/subscription",
                allow_redirects=True,
            )
        self.assertFalse(parent_request.call_args.kwargs["allow_redirects"])


class RiskCalculationTests(TestCase):
    def test_todo_due_within_three_days_is_warning(self):
        risk = calculate_risk(
            timezone.now() + timedelta(days=2), AssignmentProgress.Status.TODO
        )
        self.assertEqual(risk.level, "warning")

    def test_due_within_24_hours_is_danger(self):
        risk = calculate_risk(
            timezone.now() + timedelta(hours=12), AssignmentProgress.Status.DOING
        )
        self.assertEqual(risk.level, "danger")

    def test_done_assignment_is_safe_even_after_deadline(self):
        risk = calculate_risk(
            timezone.now() - timedelta(days=1), AssignmentProgress.Status.DONE
        )
        self.assertEqual(risk.level, "safe")


class AssignmentNotificationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="notify-user", password="test-pass-123"
        )
        self.group = ClassGroup.objects.create(
            name="데이터베이스 스터디",
            description="데이터베이스 과제를 함께 관리합니다.",
            created_by=self.user,
        )
        GroupMembership.objects.create(
            group=self.group,
            user=self.user,
            role=GroupMembership.Role.OWNER,
        )
        PushSubscription.objects.create(
            user=self.user,
            endpoint="https://push.example.test/automatic",
            p256dh="test-p256dh",
            auth="test-auth",
        )

    def test_slot_uses_latest_crossed_pre_due_threshold(self):
        now = timezone.now()
        slot = current_notification_slot(now + timedelta(hours=20), now)

        self.assertEqual(slot.kind, AssignmentNotification.Kind.BEFORE_DUE)
        self.assertEqual(slot.label, "24시간")

    def test_overdue_slot_changes_every_six_hours(self):
        now = timezone.now()
        due_at = now - timedelta(hours=7)
        slot = current_notification_slot(due_at, now)

        self.assertEqual(slot.kind, AssignmentNotification.Kind.OVERDUE)
        self.assertEqual(slot.scheduled_for, due_at + timedelta(hours=6))
        self.assertEqual(slot.label, "마감 6시간 초과")

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.notifications.safe_webpush")
    def test_same_slot_is_sent_only_once(self, mocked_webpush):
        now = timezone.now()
        assignment = Assignment.objects.create(
            group=self.group,
            title="ERD 설계",
            due_at=now + timedelta(hours=20),
            created_by=self.user,
        )

        first = send_assignment_notifications(now)
        second = send_assignment_notifications(now + timedelta(minutes=5))

        self.assertEqual(first["sent_users"], 1)
        self.assertEqual(second["sent_users"], 0)
        self.assertEqual(mocked_webpush.call_count, 1)
        self.assertEqual(
            AssignmentNotification.objects.filter(
                assignment=assignment, user=self.user, sent_at__isnull=False
            ).count(),
            1,
        )
        self.assertEqual(
            SiteNotification.objects.filter(
                assignment=assignment,
                user=self.user,
                kind=SiteNotification.Kind.DEADLINE,
            ).count(),
            1,
        )

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="",
        WEBPUSH_VAPID_PUBLIC_KEY="",
    )
    @patch("tracker.notifications.safe_webpush")
    def test_deadline_alert_is_saved_without_browser_subscription(
        self, mocked_webpush
    ):
        self.user.push_subscriptions.all().delete()
        now = timezone.now()
        assignment = Assignment.objects.create(
            group=self.group,
            title="브라우저 없이 받는 과제",
            due_at=now + timedelta(hours=20),
            created_by=self.user,
        )

        result = send_assignment_notifications(now)

        self.assertEqual(result["in_app"], 1)
        mocked_webpush.assert_not_called()
        notification = SiteNotification.objects.get(user=self.user)
        self.assertEqual(notification.assignment, assignment)
        self.assertIn("24시간", notification.body)
        self.assertTrue(
            AssignmentNotification.objects.filter(
                assignment=assignment,
                user=self.user,
                sent_at__isnull=False,
            ).exists()
        )

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.notifications.safe_webpush")
    def test_done_assignment_does_not_send(self, mocked_webpush):
        now = timezone.now()
        assignment = Assignment.objects.create(
            group=self.group,
            title="완료한 과제",
            due_at=now + timedelta(hours=20),
            created_by=self.user,
        )
        AssignmentProgress.objects.create(
            assignment=assignment,
            user=self.user,
            status=AssignmentProgress.Status.DONE,
        )

        result = send_assignment_notifications(now)

        self.assertEqual(result["sent_users"], 0)
        mocked_webpush.assert_not_called()
        self.assertFalse(AssignmentNotification.objects.exists())

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.notifications.safe_webpush")
    def test_overdue_assignment_sends_again_in_next_six_hour_slot(
        self, mocked_webpush
    ):
        due_at = timezone.now() - timedelta(minutes=5)
        assignment = Assignment.objects.create(
            group=self.group,
            title="마감 초과 과제",
            due_at=due_at,
            created_by=self.user,
        )

        send_assignment_notifications(due_at + timedelta(minutes=5))
        send_assignment_notifications(due_at + timedelta(hours=6, minutes=5))

        self.assertEqual(mocked_webpush.call_count, 2)
        self.assertEqual(
            AssignmentNotification.objects.filter(assignment=assignment).count(), 2
        )

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.notifications.safe_webpush")
    def test_due_assignment_creates_notice_and_push_once(self, mocked_webpush):
        now = timezone.now()
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        assignment = Assignment.objects.create(
            group=self.group,
            title="마감 지난 보고서",
            due_at=now - timedelta(seconds=1),
            created_by=self.user,
        )

        first = send_overdue_assignment_broadcasts(now)
        second = send_overdue_assignment_broadcasts(now + timedelta(minutes=5))

        self.assertEqual(first["created"], 1)
        self.assertEqual(first["sent_users"], 1)
        self.assertEqual(second["created"], 0)
        self.assertEqual(mocked_webpush.call_count, 1)
        broadcast = AssignmentBroadcast.objects.get(
            assignment=assignment,
            source=AssignmentBroadcast.Source.AUTOMATIC,
        )
        self.assertIsNone(broadcast.sender)
        self.assertEqual(broadcast.incomplete_usernames, [self.user.username])
        payload = json.loads(mocked_webpush.call_args.kwargs["data"])
        self.assertEqual(payload["title"], "우선콕 마감 전체 공지")
        self.assertEqual(payload["event"], "overdue-broadcast")
        self.assertEqual(payload["broadcastId"], broadcast.id)
        self.assertEqual(payload["assignmentTitle"], assignment.title)
        self.assertEqual(
            payload["body"],
            "notify-user이 마감 지난 보고서의 마감 기한을 넘겼다는 소식입니다!!!",
        )
        self.assertTrue(
            SiteNotification.objects.filter(
                user=self.user,
                assignment=assignment,
                kind=SiteNotification.Kind.BROADCAST,
            ).exists()
        )

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.notifications.safe_webpush")
    def test_automatic_notice_is_separate_from_manual_notice(self, mocked_webpush):
        now = timezone.now()
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        assignment = Assignment.objects.create(
            group=self.group,
            title="분리된 전체 알림",
            due_at=now - timedelta(minutes=11),
            created_by=self.user,
        )
        AssignmentBroadcast.objects.create(
            assignment=assignment,
            sender=self.user,
            source=AssignmentBroadcast.Source.MANUAL,
            incomplete_usernames=[self.user.username],
            recipient_count=1,
            delivered_user_count=1,
        )

        result = send_overdue_assignment_broadcasts(now)

        self.assertEqual(result["created"], 1)
        self.assertEqual(
            AssignmentBroadcast.objects.filter(assignment=assignment).count(), 2
        )
        self.assertTrue(
            AssignmentBroadcast.objects.filter(
                assignment=assignment,
                source=AssignmentBroadcast.Source.AUTOMATIC,
            ).exists()
        )
        mocked_webpush.assert_called_once()

        self.client.force_login(self.user)
        page = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertContains(page, "전체 공지")
        self.assertNotContains(page, "</span> 전체 알림</strong>")
        self.assertNotContains(page, "마감 후 자동 공지")
        self.assertNotContains(page, "아직도 분리된 전체 알림을")
        self.assertContains(
            page,
            f'data-overdue-broadcast-id="{AssignmentBroadcast.objects.get(assignment=assignment, source=AssignmentBroadcast.Source.AUTOMATIC).id}"',
        )
        self.assertContains(page, 'id="overdue-celebration"')
        self.assertContains(
            page,
            "notify-user이 분리된 전체 알림 마감 기한을 넘겼답니다 !!!",
        )
        live_state = self.client.get(
            reverse("group_live_state", args=[self.group.id])
        ).json()["assignments"][0]
        self.assertEqual(len(live_state["notices"]), 1)
        self.assertEqual(
            live_state["notices"][0]["source"],
            AssignmentBroadcast.Source.AUTOMATIC,
        )

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.notifications.safe_webpush")
    def test_automatic_notice_waits_until_due_and_skips_completed(
        self, mocked_webpush
    ):
        now = timezone.now()
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        waiting = Assignment.objects.create(
            group=self.group,
            title="아직 마감 전",
            due_at=now + timedelta(minutes=1),
            created_by=self.user,
        )
        completed = Assignment.objects.create(
            group=self.group,
            title="완료한 마감 과제",
            due_at=now - timedelta(minutes=1),
            created_by=self.user,
        )
        AssignmentProgress.objects.create(
            assignment=completed,
            user=self.user,
            status=AssignmentProgress.Status.DONE,
        )

        result = send_overdue_assignment_broadcasts(now)

        self.assertEqual(result["created"], 0)
        self.assertFalse(
            AssignmentBroadcast.objects.filter(
                assignment__in=[waiting, completed]
            ).exists()
        )
        mocked_webpush.assert_not_called()


class CollaborationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            "owner", email="owner@example.com", password="test-pass-123"
        )
        self.friend = User.objects.create_user(
            "friend", email="friend@example.com", password="test-pass-123"
        )
        self.outsider = User.objects.create_user(
            "outsider", email="outsider@example.com", password="test-pass-123"
        )
        self.group = ClassGroup.objects.create(
            name="자료구조 스터디",
            description="자료구조 과제와 일정을 함께 관리합니다.",
            created_by=self.owner,
        )
        GroupMembership.objects.create(
            group=self.group, user=self.owner, role=GroupMembership.Role.OWNER
        )
        self.assignment = Assignment.objects.create(
            group=self.group,
            title="연결 리스트 구현",
            due_at=timezone.now() + timedelta(days=2),
            created_by=self.owner,
        )

    def test_health_check_is_public(self):
        response = self.client.get(reverse("health_check"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_security_headers_are_applied(self):
        response = self.client.get(reverse("landing"))

        self.assertIn("default-src 'self'", response["Content-Security-Policy"])
        self.assertIn("script-src 'self'", response["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertEqual(
            response["Permissions-Policy"],
            "camera=(), geolocation=(), microphone=()",
        )

    def test_notification_inbox_is_private_and_can_mark_all_read(self):
        own_notification = SiteNotification.objects.create(
            user=self.owner,
            assignment=self.assignment,
            kind=SiteNotification.Kind.DEADLINE,
            title="우선콕 마감 알림",
            body="연결 리스트 구현 마감이 가까워졌습니다.",
            url=reverse("group_detail", args=[self.group.id]),
            dedupe_key="test-owner-notification",
        )
        SiteNotification.objects.create(
            user=self.friend,
            kind=SiteNotification.Kind.POKE,
            title="다른 사용자의 알림",
            body="보이면 안 됩니다.",
            dedupe_key="test-friend-notification",
        )
        self.client.force_login(self.owner)

        page = self.client.get(reverse("notification_list"))

        self.assertContains(page, own_notification.body)
        self.assertNotContains(page, "다른 사용자의 알림")
        self.assertContains(page, "읽지 않은 알림 1개")

        response = self.client.post(reverse("mark_all_notifications_read"))

        self.assertRedirects(response, reverse("notification_list"))
        own_notification.refresh_from_db()
        self.assertIsNotNone(own_notification.read_at)

    def test_open_notification_marks_only_the_current_users_item_read(self):
        notification = SiteNotification.objects.create(
            user=self.owner,
            assignment=self.assignment,
            kind=SiteNotification.Kind.DEADLINE,
            title="확인할 알림",
            body="관련 그룹으로 이동합니다.",
            url=reverse("group_detail", args=[self.group.id]),
            dedupe_key="open-owner-notification",
        )
        other_notification = SiteNotification.objects.create(
            user=self.friend,
            kind=SiteNotification.Kind.POKE,
            title="친구 알림",
            body="소유자가 열 수 없습니다.",
            dedupe_key="open-friend-notification",
        )
        self.client.force_login(self.owner)

        response = self.client.get(reverse("open_notification", args=[notification.id]))

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        notification.refresh_from_db()
        self.assertIsNotNone(notification.read_at)
        forbidden = self.client.get(
            reverse("open_notification", args=[other_notification.id])
        )
        self.assertEqual(forbidden.status_code, 404)

    def test_assignment_create_edit_and_delete_are_recorded(self):
        self.client.force_login(self.owner)
        create_response = self.client.post(
            reverse("create_assignment", args=[self.group.id]),
            {
                "title": "변경 기록 과제",
                "description": "처음 설명",
                "due_at": (timezone.now() + timedelta(days=3)).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )
        self.assertEqual(create_response.status_code, 302)
        assignment = Assignment.objects.get(title="변경 기록 과제")

        edit_response = self.client.post(
            reverse("edit_assignment", args=[assignment.id]),
            {
                "title": "수정된 변경 기록 과제",
                "description": "바뀐 설명",
                "due_at": timezone.localtime(assignment.due_at).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )
        self.assertEqual(edit_response.status_code, 302)
        assignment.refresh_from_db()
        delete_response = self.client.post(
            reverse("delete_assignment", args=[assignment.id])
        )
        self.assertEqual(delete_response.status_code, 302)

        history = list(
            AssignmentHistory.objects.filter(group=self.group).order_by("created_at")
        )
        self.assertEqual(
            [entry.action for entry in history],
            [
                AssignmentHistory.Action.CREATED,
                AssignmentHistory.Action.UPDATED,
                AssignmentHistory.Action.DELETED,
            ],
        )
        self.assertEqual(history[1].changes["title"]["before"], "변경 기록 과제")
        self.assertEqual(
            history[1].changes["title"]["after"], "수정된 변경 기록 과제"
        )
        self.assertIsNone(history[2].assignment)

        group_page = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertNotContains(group_page, "최근 과제 변경 기록")
        self.assertNotContains(group_page, "수정된 변경 기록 과제")

        manage_page = self.client.get(reverse("group_manage", args=[self.group.id]))
        self.assertContains(manage_page, "최근 과제 변경 기록")
        self.assertContains(manage_page, "수정된 변경 기록 과제")

    def test_empty_group_page_offers_first_assignment_action(self):
        self.assignment.delete()
        self.client.force_login(self.owner)

        response = self.client.get(reverse("group_detail", args=[self.group.id]))

        self.assertContains(response, "등록된 과제가 없습니다.")
        self.assertContains(response, "첫 과제 등록")

    @override_settings(DEBUG=False)
    def test_missing_page_uses_helpful_error_screen(self):
        response = self.client.get("/page-that-does-not-exist/")

        self.assertEqual(response.status_code, 404)
        self.assertContains(
            response,
            "페이지를 찾을 수 없습니다.",
            status_code=404,
        )
        self.assertContains(response, "첫 화면으로 이동", status_code=404)

    @override_settings(
        REFRESH_RATE_LIMIT_REQUESTS=1,
        REFRESH_RATE_LIMIT_WINDOW_SECONDS=60,
        REFRESH_RATE_LIMIT_BLOCK_SECONDS=60,
    )
    def test_health_check_is_excluded_from_refresh_rate_limit(self):
        cache.clear()

        responses = [self.client.get(reverse("health_check")) for _ in range(3)]

        self.assertEqual([response.status_code for response in responses], [200, 200, 200])

    def test_friend_can_join_with_invite_code(self):
        self.client.force_login(self.friend)
        response = self.client.post(
            reverse("join_group"), {"invite_code": self.group.invite_code.lower()}
        )
        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertTrue(
            GroupMembership.objects.filter(group=self.group, user=self.friend).exists()
        )

    def test_group_required_fields_are_validated(self):
        self.client.force_login(self.owner)
        before_count = ClassGroup.objects.count()

        response = self.client.post(
            reverse("create_group"),
            {
                "name": "",
                "description": "설명만 입력",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(ClassGroup.objects.count(), before_count)
        form = response.context["form"]
        self.assertFormError(form, "name", "필수 항목입니다.")

    def test_group_form_renders_member_progress_as_a_toggle_option(self):
        self.client.force_login(self.owner)

        response = self.client.get(reverse("create_group"))

        self.assertContains(response, 'class="sharing-option')
        self.assertContains(response, 'class="toggle-switch"')
        self.assertContains(response, 'name="show_member_progress"')

    def test_landing_and_login_flow(self):
        landing_response = self.client.get(reverse("landing"))
        self.assertEqual(landing_response.status_code, 200)
        self.assertContains(landing_response, "무료로 시작하기")
        self.assertContains(landing_response, "상태 공유와 찌르기")
        self.assertContains(landing_response, "전체 공지와 마감 알림")
        self.assertContains(landing_response, "종이폭죽 팝업")
        self.assertNotContains(landing_response, 'id="mobile-menu-toggle"')

        login_response = self.client.post(
            reverse("login"),
            {"username": "owner@example.com", "password": "test-pass-123"},
        )
        self.assertRedirects(login_response, reverse("dashboard"))

        authenticated_landing = self.client.get(reverse("landing"))
        self.assertRedirects(authenticated_landing, reverse("dashboard"))

        logout_response = self.client.post(reverse("logout"))
        self.assertRedirects(logout_response, reverse("landing"))

    def test_auth_pages_render(self):
        login_response = self.client.get(reverse("login"))
        signup_response = self.client.get(reverse("signup"))

        self.assertContains(login_response, "내 과제 현황을")
        self.assertContains(login_response, "로그인", count=4)
        self.assertContains(signup_response, "친구와 마감을")
        self.assertContains(signup_response, "계정 만들기")

    @override_settings(
        REFRESH_RATE_LIMIT_REQUESTS=3,
        REFRESH_RATE_LIMIT_WINDOW_SECONDS=10,
        REFRESH_RATE_LIMIT_BLOCK_SECONDS=30,
    )
    def test_repeated_refresh_is_blocked_for_30_seconds(self):
        cache.clear()
        remote_address = "198.51.100.7"
        for _ in range(3):
            response = self.client.get(
                reverse("landing"), REMOTE_ADDR=remote_address
            )
            self.assertEqual(response.status_code, 200)

        blocked_response = self.client.get(
            reverse("landing"), REMOTE_ADDR=remote_address
        )
        self.assertEqual(blocked_response.status_code, 429)
        self.assertEqual(blocked_response["Retry-After"], "30")
        self.assertContains(
            blocked_response, "반복적인 새로고침이 감지", status_code=429
        )
        cache.clear()

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_signup_requires_email_verification(self):
        response = self.client.post(
            reverse("signup"),
            {
                "username": "new-user",
                "email": "new@example.com",
                "password1": "new-test-pass-123",
                "password2": "new-test-pass-123",
            },
        )
        user = User.objects.get(username="new-user")
        self.assertFalse(user.is_active)
        self.assertContains(response, "인증 메일을 보냈습니다")
        self.assertEqual(len(mail.outbox), 1)

        login_response = self.client.post(
            reverse("login"),
            {"username": "new@example.com", "password": "new-test-pass-123"},
        )
        self.assertContains(login_response, "이메일 인증이 필요합니다")

        verification = user.email_verification
        verify_response = self.client.get(
            reverse("verify_email", args=[verification.token])
        )
        self.assertRedirects(verify_response, reverse("login"))
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())

    def test_database_rejects_case_insensitive_duplicate_email(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    "duplicate-email-user",
                    email="OWNER@EXAMPLE.COM",
                    password="strong-test-pass-8472",
                )

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_inactive_user_can_request_a_new_verification_email(self):
        user = User.objects.create_user(
            "resend-user", email="resend@example.com", password="strong-pass-8472"
        )
        user.is_active = False
        user.save(update_fields=["is_active"])
        verification = EmailVerification.objects.create(user=user)
        old_token = verification.token

        response = self.client.post(
            reverse("resend_verification"), {"email": "RESEND@example.com"}
        )

        self.assertContains(response, "인증이 필요한 계정이라면")
        self.assertEqual(len(mail.outbox), 1)
        verification.refresh_from_db()
        self.assertNotEqual(verification.token, old_token)
        self.assertIn(verification.token, mail.outbox[0].body)
        self.assertFalse(EmailVerification.objects.filter(token=old_token).exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_resend_response_does_not_reveal_account_state(self):
        active_response = self.client.post(
            reverse("resend_verification"), {"email": self.owner.email}
        )
        missing_response = self.client.post(
            reverse("resend_verification"), {"email": "missing@example.com"}
        )

        self.assertContains(active_response, "인증이 필요한 계정이라면")
        self.assertContains(missing_response, "인증이 필요한 계정이라면")
        self.assertEqual(len(mail.outbox), 0)

    @patch("tracker.views.send_mail", side_effect=RuntimeError("SMTP unavailable"))
    def test_signup_email_failure_does_not_leave_an_inactive_account(
        self, mocked_send_mail
    ):
        response = self.client.post(
            reverse("signup"),
            {
                "username": "failed-signup",
                "email": "failed-signup@example.com",
                "password1": "strong-test-pass-8472",
                "password2": "strong-test-pass-8472",
            },
        )

        self.assertIn(
            "인증 메일을 보내지 못했습니다",
            response.context["form"].non_field_errors()[0],
        )
        self.assertFalse(User.objects.filter(username="failed-signup").exists())
        mocked_send_mail.assert_called_once()

    @patch("tracker.views.send_mail", side_effect=RuntimeError("SMTP unavailable"))
    def test_resend_failure_keeps_the_previous_verification_token(
        self, mocked_send_mail
    ):
        user = User.objects.create_user(
            "resend-failure",
            email="resend-failure@example.com",
            password="strong-pass-8472",
        )
        user.is_active = False
        user.save(update_fields=["is_active"])
        verification = EmailVerification.objects.create(user=user)
        old_token = verification.token

        response = self.client.post(
            reverse("resend_verification"), {"email": user.email}
        )

        self.assertContains(response, "인증 메일을 보내지 못했습니다")
        verification.refresh_from_db()
        self.assertEqual(verification.token, old_token)
        mocked_send_mail.assert_called_once()

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        SITE_URL="https://assignments.example.test",
        ALLOWED_HOSTS=["attacker.example"],
    )
    def test_signup_email_uses_configured_site_url(self):
        self.client.post(
            reverse("signup"),
            {
                "username": "site-url-user",
                "email": "site-url@example.com",
                "password1": "strong-test-pass-8472",
                "password2": "strong-test-pass-8472",
            },
            HTTP_HOST="attacker.example",
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("https://assignments.example.test/accounts/verify/", mail.outbox[0].body)
        self.assertNotIn("attacker.example", mail.outbox[0].body)

    @override_settings(EMAIL_VERIFICATION_MAX_AGE_SECONDS=60)
    def test_expired_email_verification_is_rejected(self):
        user = User.objects.create_user(
            "expired-user", email="expired@example.com", password="strong-pass-8472"
        )
        user.is_active = False
        user.save(update_fields=["is_active"])
        verification = EmailVerification.objects.create(user=user)
        EmailVerification.objects.filter(pk=verification.pk).update(
            created_at=timezone.now() - timedelta(minutes=2)
        )

        response = self.client.get(
            reverse("verify_email", args=[verification.token])
        )

        self.assertRedirects(response, reverse("resend_verification"))
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())

    @override_settings(EMAIL_VERIFICATION_MAX_AGE_SECONDS=60)
    def test_expired_verification_cleanup_keeps_inactive_user_for_resend(self):
        now = timezone.now()
        expired_user = User.objects.create_user(
            "cleanup-expired",
            email="cleanup-expired@example.com",
            password="strong-pass-8472",
            is_active=False,
        )
        fresh_user = User.objects.create_user(
            "cleanup-fresh",
            email="cleanup-fresh@example.com",
            password="strong-pass-8472",
            is_active=False,
        )
        expired = EmailVerification.objects.create(user=expired_user)
        fresh = EmailVerification.objects.create(user=fresh_user)
        EmailVerification.objects.filter(pk=expired.pk).update(
            created_at=now - timedelta(minutes=2)
        )

        deleted_count = cleanup_expired_email_verifications(now)

        self.assertEqual(deleted_count, 1)
        self.assertFalse(EmailVerification.objects.filter(pk=expired.pk).exists())
        self.assertTrue(EmailVerification.objects.filter(pk=fresh.pk).exists())
        self.assertTrue(User.objects.filter(pk=expired_user.pk, is_active=False).exists())

        expired_link_response = self.client.get(
            reverse("verify_email", args=[expired.token])
        )
        self.assertRedirects(expired_link_response, reverse("resend_verification"))

    @override_settings(
        SENSITIVE_POST_RATE_LIMIT_REQUESTS=1,
        SENSITIVE_POST_RATE_LIMIT_WINDOW_SECONDS=60,
    )
    def test_sensitive_post_requests_are_rate_limited(self):
        cache.clear()
        self.client.force_login(self.owner)
        first = self.client.post(reverse("join_group"), {"invite_code": "INVALID1"})
        cache.clear()
        second = self.client.post(reverse("join_group"), {"invite_code": "INVALID2"})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        cache.clear()

    @override_settings(
        SENSITIVE_POST_RATE_LIMIT_REQUESTS=1,
        SENSITIVE_POST_RATE_LIMIT_WINDOW_SECONDS=60,
    )
    def test_admin_login_and_test_push_are_rate_limited(self):
        cache.clear()
        first_admin = self.client.post(
            "/admin/login/",
            {"username": "nobody", "password": "wrong"},
        )
        second_admin = self.client.post(
            "/admin/login/",
            {"username": "nobody", "password": "wrong"},
        )
        self.assertNotEqual(first_admin.status_code, 429)
        self.assertEqual(second_admin.status_code, 429)

        cache.clear()
        self.client.force_login(self.owner)
        first_push = self.client.post(reverse("push_test"))
        second_push = self.client.post(reverse("push_test"))
        self.assertNotEqual(first_push.status_code, 429)
        self.assertEqual(second_push.status_code, 429)
        cache.clear()

    @override_settings(
        SENSITIVE_POST_RATE_LIMIT_REQUESTS=1,
        SENSITIVE_POST_RATE_LIMIT_WINDOW_SECONDS=60,
    )
    def test_password_change_and_account_delete_are_rate_limited(self):
        self.client.force_login(self.owner)
        password_change_data = {
            "old_password": "wrong-password",
            "new_password1": "changed-test-pass-456",
            "new_password2": "changed-test-pass-456",
        }
        first_change = self.client.post(reverse("password_change"), password_change_data)
        second_change = self.client.post(reverse("password_change"), password_change_data)
        self.assertNotEqual(first_change.status_code, 429)
        self.assertEqual(second_change.status_code, 429)

        first_delete = self.client.post(
            reverse("delete_account"), {"password": "wrong-password"}
        )
        second_delete = self.client.post(
            reverse("delete_account"), {"password": "wrong-password"}
        )
        self.assertNotEqual(first_delete.status_code, 429)
        self.assertEqual(second_delete.status_code, 429)

    def test_authenticated_user_can_change_password(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("password_change"),
            {
                "old_password": "test-pass-123",
                "new_password1": "changed-test-pass-456",
                "new_password2": "changed-test-pass-456",
            },
        )
        self.assertRedirects(response, reverse("password_change_done"))
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.check_password("changed-test-pass-456"))

    def test_login_is_locked_for_30_seconds_after_five_failures(self):
        for _ in range(4):
            response = self.client.post(
                reverse("login"),
                {"username": "owner@example.com", "password": "wrong-password"},
            )
            self.assertNotContains(response, "30초 후 다시 시도")

        response = self.client.post(
            reverse("login"),
            {"username": "owner@example.com", "password": "wrong-password"},
        )
        self.assertContains(response, "30초 후 다시 시도")

        locked_response = self.client.post(
            reverse("login"),
            {"username": "owner@example.com", "password": "test-pass-123"},
        )
        self.assertContains(locked_response, "30초 후 다시 시도")
        self.assertNotIn("_auth_user_id", self.client.session)

        attempt = LoginAttempt.objects.get(
            identifier="owner@example.com:127.0.0.1"
        )
        attempt.locked_until = timezone.now() - timedelta(seconds=1)
        attempt.save(update_fields=["locked_until"])
        unlocked_response = self.client.post(
            reverse("login"),
            {"username": "owner@example.com", "password": "test-pass-123"},
        )
        self.assertRedirects(unlocked_response, reverse("dashboard"))
        self.assertFalse(LoginAttempt.objects.filter(identifier=attempt.identifier).exists())

    def test_account_delete_is_blocked_for_sole_group_owner(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("delete_account"), {"password": "test-pass-123"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "단독 관리자인 그룹이 있습니다")
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_active)

    def test_account_can_be_anonymized_after_another_owner_is_assigned(self):
        GroupMembership.objects.create(
            group=self.group,
            user=self.friend,
            role=GroupMembership.Role.OWNER,
        )
        owner_id = self.owner.id
        assignment_id = self.assignment.id
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("delete_account"), {"password": "test-pass-123"}
        )

        self.assertRedirects(response, reverse("landing"))
        deleted_user = User.objects.get(id=owner_id)
        self.assertFalse(deleted_user.is_active)
        self.assertEqual(deleted_user.username, f"deleted-user-{owner_id}")
        self.assertEqual(deleted_user.email, "")
        self.assertFalse(
            GroupMembership.objects.filter(user_id=owner_id).exists()
        )
        self.assertTrue(Assignment.objects.filter(id=assignment_id).exists())

    @patch("tracker.views.is_safe_push_endpoint", return_value=True)
    def test_user_can_save_and_delete_push_subscription(self, _mocked_endpoint_check):
        self.client.force_login(self.owner)
        subscription = {
            "endpoint": "https://push.example.test/subscription-1",
            "keys": {"p256dh": "B" * 87, "auth": "A" * 22},
        }
        save_response = self.client.post(
            reverse("push_subscribe"),
            data=json.dumps(subscription),
            content_type="application/json",
        )
        self.assertEqual(save_response.status_code, 200)
        self.assertTrue(
            PushSubscription.objects.filter(
                user=self.owner, endpoint=subscription["endpoint"]
            ).exists()
        )

        delete_response = self.client.post(
            reverse("push_unsubscribe"),
            data=json.dumps({"endpoint": subscription["endpoint"]}),
            content_type="application/json",
        )
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(
            PushSubscription.objects.filter(endpoint=subscription["endpoint"]).exists()
        )

    @patch("tracker.views.is_safe_push_endpoint", return_value=True)
    def test_push_subscription_rejects_invalid_stolen_and_excess_entries(
        self, _mocked_endpoint_check
    ):
        endpoint = "https://push.example.test/friend-device"
        PushSubscription.objects.create(
            user=self.friend,
            endpoint=endpoint,
            p256dh="B" * 87,
            auth="A" * 22,
        )
        self.client.force_login(self.owner)

        invalid = self.client.post(
            reverse("push_subscribe"),
            data=json.dumps(
                {
                    "endpoint": "javascript:alert(1)",
                    "keys": {"p256dh": "short", "auth": "short"},
                }
            ),
            content_type="application/json",
        )
        stolen = self.client.post(
            reverse("push_subscribe"),
            data=json.dumps(
                {
                    "endpoint": endpoint,
                    "keys": {"p256dh": "C" * 87, "auth": "D" * 22},
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(stolen.status_code, 409)
        existing = PushSubscription.objects.get(endpoint=endpoint)
        self.assertEqual(existing.user, self.friend)
        self.assertEqual(existing.p256dh, "B" * 87)

        with self.settings(MAX_PUSH_SUBSCRIPTIONS_PER_USER=1):
            PushSubscription.objects.create(
                user=self.owner,
                endpoint="https://push.example.test/owner-device-1",
                p256dh="B" * 87,
                auth="A" * 22,
            )
            excess = self.client.post(
                reverse("push_subscribe"),
                data=json.dumps(
                    {
                        "endpoint": "https://push.example.test/owner-device-2",
                        "keys": {"p256dh": "B" * 87, "auth": "A" * 22},
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(excess.status_code, 400)

    def test_member_can_open_dashboard_and_group_page(self):
        self.assignment.description = "과제 설명 확인용"
        self.assignment.save(update_fields=["description"])
        self.client.force_login(self.owner)
        dashboard_response = self.client.get(reverse("dashboard"))
        group_response = self.client.get(reverse("group_detail", args=[self.group.id]))

        self.assertContains(dashboard_response, "연결 리스트 구현")
        self.assertContains(dashboard_response, "과제 설명 확인용")
        self.assertContains(group_response, self.group.invite_code)

    def test_member_can_open_guide(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("guide"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "위험도 기준")
        self.assertContains(response, "72시간")
        self.assertContains(response, "30분")
        self.assertContains(response, "전체 공지")
        self.assertContains(response, "약 10초 안에 반영")

    def test_member_can_open_my_page(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("my_page"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.owner.username)
        self.assertContains(response, "로그아웃")

    def test_my_page_active_count_uses_only_current_users_progress(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DONE,
        )
        self.client.force_login(self.owner)

        response = self.client.get(reverse("my_page"))
        self.assertEqual(response.context["active_assignment_count"], 1)

        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.owner,
            status=AssignmentProgress.Status.DONE,
        )
        response = self.client.get(reverse("my_page"))
        self.assertEqual(response.context["active_assignment_count"], 0)

    def test_member_can_open_courses_page(self):
        self.group.description = "전공 필수 과제를 함께 관리합니다."
        self.group.save(update_fields=["description"])
        self.client.force_login(self.owner)
        response = self.client.get(reverse("courses"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.group.name)
        self.assertContains(response, self.group.description)
        self.assertContains(response, "카드형")
        self.assertContains(response, "목록형")
        self.assertContains(response, "data-course-collection")
        self.assertContains(response, 'id="mobile-menu-toggle"')
        self.assertContains(response, 'id="site-navigation"')
        self.assertContains(response, "tracker/nav.js")

    def test_done_assignment_is_hidden_from_dashboard(self):
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.owner,
            status=AssignmentProgress.Status.DONE,
        )
        self.client.force_login(self.owner)

        dashboard_response = self.client.get(reverse("dashboard"))
        group_response = self.client.get(
            reverse("group_detail", args=[self.group.id])
        )

        self.assertNotContains(dashboard_response, self.assignment.title)
        self.assertContains(dashboard_response, "등록된 과제 1개를 모두 완료했습니다")
        self.assertContains(group_response, self.assignment.title)

    def test_outsider_cannot_open_group(self):
        self.client.force_login(self.outsider)
        response = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertEqual(response.status_code, 404)

    def test_progress_is_saved_for_each_user(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.owner,
            status=AssignmentProgress.Status.DONE,
        )

        self.client.force_login(self.friend)
        self.client.post(
            reverse("update_progress", args=[self.assignment.id]),
            {"status": AssignmentProgress.Status.DOING},
        )

        owner_progress = AssignmentProgress.objects.get(
            assignment=self.assignment, user=self.owner
        )
        friend_progress = AssignmentProgress.objects.get(
            assignment=self.assignment, user=self.friend
        )
        self.assertEqual(owner_progress.status, AssignmentProgress.Status.DONE)
        self.assertEqual(friend_progress.status, AssignmentProgress.Status.DOING)

    def test_group_live_state_returns_progress_risk_and_remaining_time(self):
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DOING,
        )
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("group_live_state", args=[self.group.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        state = response.json()["assignments"][0]
        self.assertEqual(state["id"], self.assignment.id)
        self.assertEqual(state["risk"]["level"], "warning")
        self.assertIn("남음", state["remaining"])
        progress_by_user = {
            item["user_id"]: item for item in state["members"]
        }
        self.assertEqual(
            progress_by_user[self.friend.id]["status"],
            AssignmentProgress.Status.DOING,
        )

    def test_outsider_cannot_read_group_live_state(self):
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("group_live_state", args=[self.group.id])
        )

        self.assertEqual(response.status_code, 404)

    @override_settings(
        REFRESH_RATE_LIMIT_REQUESTS=1,
        REFRESH_RATE_LIMIT_WINDOW_SECONDS=60,
        REFRESH_RATE_LIMIT_BLOCK_SECONDS=60,
    )
    @override_settings(
        LIVE_STATE_RATE_LIMIT_REQUESTS=2,
        LIVE_STATE_RATE_LIMIT_WINDOW_SECONDS=60,
    )
    def test_group_live_state_has_a_separate_rate_limit(self):
        cache.clear()
        self.client.force_login(self.owner)
        url = reverse("group_live_state", args=[self.group.id])

        responses = [self.client.get(url) for _ in range(3)]

        self.assertEqual([response.status_code for response in responses], [200, 200, 429])

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.views.safe_webpush")
    def test_shared_progress_and_peer_reminder(self, mocked_webpush):
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DOING,
        )
        PushSubscription.objects.create(
            user=self.friend,
            endpoint="https://push.example.test/friend",
            p256dh="friend-p256dh",
            auth="friend-auth",
        )
        self.client.force_login(self.owner)

        page = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertNotContains(page, "미완료 구성원 보기")
        self.assertContains(page, "구성원 현황")
        self.assertContains(page, '<details class="member-progress-panel">')
        self.assertContains(page, self.friend.username)
        self.assertContains(page, "진행 중")
        self.assertContains(page, "👉")
        self.assertContains(page, "찌르기")

        reminder_template = (
            "{sender} : 아직도 {assignment}{particle} 안했다니 충격적이다. "
            "빨리 해라ㅋ"
        )
        with patch(
            "tracker.messages.secrets.choice", return_value=reminder_template
        ) as mocked_choice:
            response = self.client.post(
                reverse(
                    "send_peer_reminder",
                    args=[self.assignment.id, self.friend.id],
                )
            )
        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertEqual(mocked_webpush.call_count, 1)
        mocked_choice.assert_called_once()
        payload = json.loads(mocked_webpush.call_args.kwargs["data"])
        self.assertEqual(
            payload["body"],
            "owner : 아직도 연결 리스트 구현을 안했다니 충격적이다. 빨리 해라ㅋ",
        )
        self.assertTrue(
            PeerReminder.objects.filter(
                assignment=self.assignment,
                sender=self.owner,
                recipient=self.friend,
                delivered_count=1,
            ).exists()
        )
        reminder_notification = SiteNotification.objects.get(
            user=self.friend,
            assignment=self.assignment,
            kind=SiteNotification.Kind.POKE,
        )
        self.assertEqual(reminder_notification.body, payload["body"])

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.views.safe_webpush")
    def test_peer_reminder_is_limited_to_once_per_30_minutes(self, mocked_webpush):
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        PeerReminder.objects.create(
            assignment=self.assignment,
            sender=self.owner,
            recipient=self.friend,
            delivered_count=1,
        )
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("send_peer_reminder", args=[self.assignment.id, self.friend.id])
        )

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertEqual(PeerReminder.objects.count(), 1)
        mocked_webpush.assert_not_called()

    def test_peer_reminder_cooldown_remaining_time_is_visible(self):
        now = timezone.now()
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        reminder = PeerReminder.objects.create(
            assignment=self.assignment,
            sender=self.owner,
            recipient=self.friend,
            delivered_count=1,
        )
        PeerReminder.objects.filter(pk=reminder.pk).update(
            sent_at=now - timedelta(minutes=10)
        )
        self.client.force_login(self.owner)

        with patch("tracker.views.timezone.now", return_value=now):
            response = self.client.get(reverse("group_detail", args=[self.group.id]))

        self.assertContains(response, "20분 후 가능")
        self.assertContains(response, "data-poke-available-at=")
        self.assertContains(response, "poke-cooldown")

    @patch("tracker.views.safe_webpush")
    def test_peer_reminder_is_hidden_and_rejected_in_safe_range(
        self, mocked_webpush
    ):
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        self.assignment.due_at = timezone.now() + timedelta(days=4)
        self.assignment.save(update_fields=["due_at"])
        self.client.force_login(self.owner)

        page = self.client.get(reverse("group_detail", args=[self.group.id]))
        response = self.client.post(
            reverse(
                "send_peer_reminder",
                args=[self.assignment.id, self.friend.id],
            )
        )

        self.assertContains(page, "data-member-poke-action hidden")
        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertFalse(PeerReminder.objects.exists())
        mocked_webpush.assert_not_called()

    def test_assignment_broadcast_is_available_only_within_three_hours(self):
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        self.client.force_login(self.owner)

        early_page = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertNotContains(early_page, 'class="broadcast-button"')

        self.assignment.due_at = timezone.now() + timedelta(hours=2)
        self.assignment.save(update_fields=["due_at"])
        urgent_page = self.client.get(reverse("group_detail", args=[self.group.id]))

        self.assertContains(urgent_page, 'class="broadcast-button"')
        self.assertContains(urgent_page, "data-broadcast-due-at=")
        self.assertContains(urgent_page, "미완료 2명")
        html = urgent_page.content.decode()
        self.assertLess(html.index("member-progress-panel"), html.index("broadcast-button"))
        self.assertLess(html.index("broadcast-button"), html.index("</details>"))

        self.assignment.due_at = timezone.now() - timedelta(seconds=1)
        self.assignment.save(update_fields=["due_at"])
        overdue_page = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertNotContains(overdue_page, 'class="broadcast-button"')

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.views.safe_webpush")
    def test_assignment_broadcast_notifies_everyone_and_is_saved_once(
        self, mocked_webpush
    ):
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        self.assignment.due_at = timezone.now() + timedelta(hours=2)
        self.assignment.save(update_fields=["due_at"])
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DONE,
        )
        PushSubscription.objects.create(
            user=self.owner,
            endpoint="https://push.example.test/broadcast-owner",
            p256dh="owner-p256dh",
            auth="owner-auth",
        )
        PushSubscription.objects.create(
            user=self.friend,
            endpoint="https://push.example.test/broadcast-friend",
            p256dh="friend-p256dh",
            auth="friend-auth",
        )
        self.client.force_login(self.owner)
        url = reverse("send_assignment_broadcast", args=[self.assignment.id])

        first_response = self.client.post(url)
        second_response = self.client.post(url)

        self.assertRedirects(
            first_response, reverse("group_detail", args=[self.group.id])
        )
        self.assertRedirects(
            second_response, reverse("group_detail", args=[self.group.id])
        )
        self.assertEqual(mocked_webpush.call_count, 2)
        payloads_by_endpoint = {
            call.kwargs["subscription_info"]["endpoint"]: json.loads(
                call.kwargs["data"]
            )
            for call in mocked_webpush.call_args_list
        }
        self.assertEqual(
            payloads_by_endpoint["https://push.example.test/broadcast-owner"]["body"],
            (
                "연결 리스트 구현을 아직 안했다는 사실이 다른 사람들에게 "
                "알려졌습니다. 빨리 하세요."
            ),
        )
        self.assertEqual(
            payloads_by_endpoint["https://push.example.test/broadcast-friend"]["body"],
            "owner이 아직도 연결 리스트 구현을 아직 안했다는 소식입니다!!!",
        )
        broadcast = AssignmentBroadcast.objects.get(assignment=self.assignment)
        self.assertEqual(broadcast.sender, self.owner)
        self.assertEqual(broadcast.incomplete_usernames, [self.owner.username])
        self.assertEqual(broadcast.recipient_count, 2)
        self.assertEqual(broadcast.delivered_user_count, 2)

        page = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertContains(page, "전체 공지")
        self.assertContains(
            page,
            "owner이 아직도 연결 리스트 구현을 하지 않았답니다!!",
        )
        self.assertNotContains(page, "현재 미완료:")
        self.assertNotContains(page, 'class="broadcast-button"')

        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.owner,
            status=AssignmentProgress.Status.DONE,
        )
        completed_page = self.client.get(
            reverse("group_detail", args=[self.group.id])
        )

        self.assertNotContains(completed_page, "전체 공지")
        self.assertNotContains(completed_page, 'class="broadcast-button"')
        self.assertTrue(
            AssignmentBroadcast.objects.filter(assignment=self.assignment).exists()
        )

    @override_settings(
        WEBPUSH_VAPID_PRIVATE_KEY="test-private-key",
        WEBPUSH_VAPID_PUBLIC_KEY="test-public-key",
        WEBPUSH_VAPID_SUBJECT="mailto:test@example.com",
    )
    @patch("tracker.views.safe_webpush")
    def test_assignment_broadcast_rejects_invalid_conditions(self, mocked_webpush):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        self.client.force_login(self.owner)
        url = reverse("send_assignment_broadcast", args=[self.assignment.id])

        hidden_progress_response = self.client.post(url)
        self.assertEqual(hidden_progress_response.status_code, 403)

        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        too_early_response = self.client.post(url)

        self.assertRedirects(
            too_early_response, reverse("group_detail", args=[self.group.id])
        )
        self.assertFalse(AssignmentBroadcast.objects.exists())
        mocked_webpush.assert_not_called()

        self.assignment.due_at = timezone.now() + timedelta(hours=2)
        self.assignment.save(update_fields=["due_at"])
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.owner,
            status=AssignmentProgress.Status.DONE,
        )
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DONE,
        )
        all_done_response = self.client.post(url)

        self.assertRedirects(
            all_done_response, reverse("group_detail", args=[self.group.id])
        )
        self.assertFalse(AssignmentBroadcast.objects.exists())
        mocked_webpush.assert_not_called()

    def test_peer_reminder_requires_shared_progress_option(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("send_peer_reminder", args=[self.assignment.id, self.friend.id])
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(PeerReminder.objects.exists())

    def test_completed_member_cannot_be_reminded(self):
        self.group.show_member_progress = True
        self.group.save(update_fields=["show_member_progress"])
        GroupMembership.objects.create(group=self.group, user=self.friend)
        AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DONE,
        )
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("send_peer_reminder", args=[self.assignment.id, self.friend.id])
        )

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertFalse(PeerReminder.objects.exists())

    def test_member_can_add_shared_assignment(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        self.client.force_login(self.friend)
        response = self.client.post(
            reverse("create_assignment", args=[self.group.id]),
            {
                "title": "스택 보고서",
                "description": "PDF로 제출",
                "due_at": (timezone.now() + timedelta(days=5)).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )
        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertTrue(
            Assignment.objects.filter(group=self.group, title="스택 보고서").exists()
        )

    def test_assignment_title_and_due_date_are_required(self):
        self.client.force_login(self.owner)
        before_count = Assignment.objects.count()
        response = self.client.post(
            reverse("create_assignment", args=[self.group.id]),
            {"title": "", "description": "선택 설명", "due_at": ""},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Assignment.objects.count(), before_count)
        form = response.context["form"]
        self.assertFormError(form, "title", "필수 항목입니다.")
        self.assertFormError(form, "due_at", "필수 항목입니다.")

    def test_owner_can_manage_member_role_and_remove_member(self):
        membership = GroupMembership.objects.create(
            group=self.group, user=self.friend
        )
        self.client.force_login(self.owner)

        promote_response = self.client.post(
            reverse("manage_member", args=[membership.id]),
            {"action": "make_owner"},
        )
        self.assertRedirects(
            promote_response, reverse("group_manage", args=[self.group.id])
        )
        membership.refresh_from_db()
        self.assertEqual(membership.role, GroupMembership.Role.OWNER)

        remove_response = self.client.post(
            reverse("manage_member", args=[membership.id]),
            {"action": "remove"},
        )
        self.assertRedirects(
            remove_response, reverse("group_manage", args=[self.group.id])
        )
        self.assertFalse(GroupMembership.objects.filter(id=membership.id).exists())

    def test_removed_member_can_rejoin_without_losing_personal_progress(self):
        membership = GroupMembership.objects.create(
            group=self.group, user=self.friend
        )
        progress = AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DOING,
        )
        self.client.force_login(self.owner)

        remove_response = self.client.post(
            reverse("manage_member", args=[membership.id]),
            {"action": "remove"},
        )

        self.assertRedirects(
            remove_response, reverse("group_manage", args=[self.group.id])
        )
        self.assertFalse(GroupMembership.objects.filter(id=membership.id).exists())
        self.assertTrue(AssignmentProgress.objects.filter(id=progress.id).exists())

        self.client.force_login(self.friend)
        rejoin_response = self.client.post(
            reverse("join_group"), {"invite_code": self.group.invite_code}
        )

        self.assertRedirects(
            rejoin_response, reverse("group_detail", args=[self.group.id])
        )
        progress.refresh_from_db()
        self.assertEqual(progress.status, AssignmentProgress.Status.DOING)

    def test_owner_can_edit_and_delete_assignment(self):
        self.client.force_login(self.owner)
        edit_response = self.client.post(
            reverse("edit_assignment", args=[self.assignment.id]),
            {
                "title": "수정된 과제",
                "description": "관리자가 수정함",
                "due_at": (timezone.now() + timedelta(days=4)).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )
        self.assertRedirects(
            edit_response, reverse("group_detail", args=[self.group.id])
        )
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.title, "수정된 과제")

        delete_response = self.client.post(
            reverse("delete_assignment", args=[self.assignment.id])
        )
        self.assertRedirects(
            delete_response, reverse("group_detail", args=[self.group.id])
        )
        self.assertFalse(Assignment.objects.filter(id=self.assignment.id).exists())

    def test_changing_due_at_clears_existing_broadcasts_and_notification_records(self):
        manual_broadcast = AssignmentBroadcast.objects.create(
            assignment=self.assignment,
            sender=self.owner,
            source=AssignmentBroadcast.Source.MANUAL,
            incomplete_usernames=[self.owner.username],
        )
        automatic_broadcast = AssignmentBroadcast.objects.create(
            assignment=self.assignment,
            sender=None,
            source=AssignmentBroadcast.Source.AUTOMATIC,
            incomplete_usernames=[self.owner.username],
        )
        notification = AssignmentNotification.objects.create(
            assignment=self.assignment,
            user=self.owner,
            kind=AssignmentNotification.Kind.BEFORE_DUE,
            scheduled_for=self.assignment.due_at - timedelta(hours=24),
            sent_at=timezone.now(),
        )
        site_notification = SiteNotification.objects.create(
            user=self.owner,
            assignment=self.assignment,
            kind=SiteNotification.Kind.DEADLINE,
            title="기존 마감 알림",
            body="수정 전 마감 시간 기준 알림입니다.",
            url=reverse("group_detail", args=[self.group.id]),
            dedupe_key="old-deadline-notification",
        )
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("edit_assignment", args=[self.assignment.id]),
            {
                "title": self.assignment.title,
                "description": self.assignment.description,
                "due_at": (timezone.now() + timedelta(days=5)).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertFalse(
            AssignmentBroadcast.objects.filter(
                id__in=[manual_broadcast.id, automatic_broadcast.id]
            ).exists()
        )
        self.assertFalse(
            AssignmentNotification.objects.filter(id=notification.id).exists()
        )
        self.assertFalse(
            SiteNotification.objects.filter(id=site_notification.id).exists()
        )

    def test_editing_only_assignment_content_preserves_broadcast(self):
        broadcast = AssignmentBroadcast.objects.create(
            assignment=self.assignment,
            sender=self.owner,
            source=AssignmentBroadcast.Source.MANUAL,
            incomplete_usernames=[self.owner.username],
        )
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("edit_assignment", args=[self.assignment.id]),
            {
                "title": "내용만 수정한 과제",
                "description": "마감 시간은 그대로 유지",
                "due_at": timezone.localtime(self.assignment.due_at).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertTrue(AssignmentBroadcast.objects.filter(id=broadcast.id).exists())

    def test_owner_can_edit_an_assignment_after_its_due_date(self):
        self.assignment.due_at = timezone.now() - timedelta(days=1)
        self.assignment.save(update_fields=["due_at"])
        corrected_due_at = timezone.now() - timedelta(hours=12)
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("edit_assignment", args=[self.assignment.id]),
            {
                "title": "지난 할 일 수정",
                "description": "마감 후 내용을 바로잡음",
                "due_at": corrected_due_at.strftime("%Y-%m-%dT%H:%M"),
            },
        )

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.title, "지난 할 일 수정")

    def test_new_assignment_can_use_a_past_due_date(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("create_assignment", args=[self.group.id]),
            {
                "title": "이미 지난 할 일",
                "description": "",
                "due_at": (timezone.now() - timedelta(hours=1)).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )

        self.assertRedirects(
            response,
            reverse("group_detail", args=[self.group.id]),
        )
        assignment = Assignment.objects.get(title="이미 지난 할 일")
        self.assertLess(assignment.due_at, timezone.now())
        page = self.client.get(reverse("group_detail", args=[self.group.id]))
        self.assertContains(page, "마감 초과")

    def test_member_cannot_use_owner_management_actions(self):
        membership = GroupMembership.objects.create(
            group=self.group, user=self.friend
        )
        self.client.force_login(self.friend)

        edit_response = self.client.get(
            reverse("edit_assignment", args=[self.assignment.id])
        )
        delete_response = self.client.post(
            reverse("delete_assignment", args=[self.assignment.id])
        )
        manage_response = self.client.post(
            reverse("manage_member", args=[membership.id]),
            {"action": "make_owner"},
        )

        self.assertEqual(edit_response.status_code, 403)
        self.assertEqual(delete_response.status_code, 403)
        self.assertEqual(manage_response.status_code, 403)
        self.assertTrue(Assignment.objects.filter(id=self.assignment.id).exists())

    def test_member_can_edit_and_delete_assignment_they_created(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        member_assignment = Assignment.objects.create(
            group=self.group,
            title="구성원이 등록한 과제",
            due_at=timezone.now() + timedelta(days=5),
            created_by=self.friend,
        )
        self.client.force_login(self.friend)

        edit_response = self.client.post(
            reverse("edit_assignment", args=[member_assignment.id]),
            {
                "title": "구성원이 수정한 과제",
                "description": "직접 수정",
                "due_at": (timezone.now() + timedelta(days=6)).strftime(
                    "%Y-%m-%dT%H:%M"
                ),
            },
        )
        self.assertRedirects(
            edit_response, reverse("group_detail", args=[self.group.id])
        )
        member_assignment.refresh_from_db()
        self.assertEqual(member_assignment.title, "구성원이 수정한 과제")

        delete_response = self.client.post(
            reverse("delete_assignment", args=[member_assignment.id])
        )
        self.assertRedirects(
            delete_response, reverse("group_detail", args=[self.group.id])
        )
        self.assertFalse(Assignment.objects.filter(id=member_assignment.id).exists())

    def test_owner_can_delete_assignment_created_by_member(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        member_assignment = Assignment.objects.create(
            group=self.group,
            title="구성원이 등록한 과제",
            due_at=timezone.now() + timedelta(days=5),
            created_by=self.friend,
        )
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("delete_assignment", args=[member_assignment.id])
        )

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        self.assertFalse(Assignment.objects.filter(id=member_assignment.id).exists())

    def test_last_owner_cannot_be_demoted(self):
        owner_membership = GroupMembership.objects.get(
            group=self.group, user=self.owner
        )
        self.client.force_login(self.owner)
        self.client.post(
            reverse("manage_member", args=[owner_membership.id]),
            {"action": "make_member"},
        )

        owner_membership.refresh_from_db()
        self.assertEqual(owner_membership.role, GroupMembership.Role.OWNER)

    def test_owner_can_demote_themselves_when_another_owner_exists(self):
        owner_membership = GroupMembership.objects.get(
            group=self.group, user=self.owner
        )
        GroupMembership.objects.create(
            group=self.group,
            user=self.friend,
            role=GroupMembership.Role.OWNER,
        )
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("manage_member", args=[owner_membership.id]),
            {"action": "make_member"},
        )

        self.assertRedirects(response, reverse("group_detail", args=[self.group.id]))
        owner_membership.refresh_from_db()
        self.assertEqual(owner_membership.role, GroupMembership.Role.MEMBER)

    def test_owner_can_delete_group_with_group_name_confirmation(self):
        group_id = self.group.id
        assignment_id = self.assignment.id
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("delete_group", args=[group_id]),
            {"confirmation": self.group.name},
        )

        self.assertRedirects(response, reverse("courses"))
        self.assertFalse(ClassGroup.objects.filter(id=group_id).exists())
        self.assertFalse(Assignment.objects.filter(id=assignment_id).exists())

    def test_member_cannot_delete_group(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        self.client.force_login(self.friend)

        response = self.client.post(
            reverse("delete_group", args=[self.group.id]),
            {"confirmation": self.group.name},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(ClassGroup.objects.filter(id=self.group.id).exists())

    def test_group_delete_requires_exact_group_name(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("delete_group", args=[self.group.id]),
            {"confirmation": "잘못된 그룹 이름"},
        )

        self.assertRedirects(
            response, reverse("group_manage", args=[self.group.id])
        )
        self.assertTrue(ClassGroup.objects.filter(id=self.group.id).exists())

    def test_group_management_page_is_owner_only(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)

        self.client.force_login(self.owner)
        owner_response = self.client.get(
            reverse("group_manage", args=[self.group.id])
        )
        self.assertEqual(owner_response.status_code, 200)
        self.assertContains(owner_response, "구성원 관리")
        self.assertContains(owner_response, "그룹 삭제")

        self.client.force_login(self.friend)
        member_response = self.client.get(
            reverse("group_manage", args=[self.group.id])
        )
        self.assertEqual(member_response.status_code, 403)

    def test_member_can_leave_and_rejoin_without_losing_personal_progress(self):
        membership = GroupMembership.objects.create(
            group=self.group, user=self.friend
        )
        progress = AssignmentProgress.objects.create(
            assignment=self.assignment,
            user=self.friend,
            status=AssignmentProgress.Status.DOING,
        )
        self.client.force_login(self.friend)

        response = self.client.post(
            reverse("leave_group", args=[self.group.id])
        )

        self.assertRedirects(response, reverse("courses"))
        self.assertFalse(
            GroupMembership.objects.filter(id=membership.id).exists()
        )
        self.assertTrue(
            AssignmentProgress.objects.filter(id=progress.id).exists()
        )

        rejoin_response = self.client.post(
            reverse("join_group"), {"invite_code": self.group.invite_code}
        )
        self.assertRedirects(
            rejoin_response, reverse("group_detail", args=[self.group.id])
        )
        self.assertTrue(
            GroupMembership.objects.filter(group=self.group, user=self.friend).exists()
        )
        progress.refresh_from_db()
        self.assertEqual(progress.status, AssignmentProgress.Status.DOING)

    def test_sole_owner_cannot_leave_group(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("leave_group", args=[self.group.id])
        )

        self.assertRedirects(
            response, reverse("group_detail", args=[self.group.id])
        )
        self.assertTrue(
            GroupMembership.objects.filter(
                group=self.group,
                user=self.owner,
                role=GroupMembership.Role.OWNER,
            ).exists()
        )

    def test_owner_can_edit_group_information_but_member_cannot(self):
        GroupMembership.objects.create(group=self.group, user=self.friend)
        invite_code = self.group.invite_code
        payload = {
            "name": "알고리즘 팀",
            "description": "알고리즘 과제와 팀 일정을 함께 관리합니다.",
        }

        self.client.force_login(self.owner)
        owner_response = self.client.post(
            reverse("edit_group", args=[self.group.id]), payload
        )
        self.assertRedirects(
            owner_response, reverse("group_manage", args=[self.group.id])
        )
        self.group.refresh_from_db()
        self.assertEqual(self.group.name, "알고리즘 팀")
        self.assertEqual(
            self.group.description,
            "알고리즘 과제와 팀 일정을 함께 관리합니다.",
        )
        self.assertEqual(self.group.invite_code, invite_code)

        self.client.force_login(self.friend)
        member_response = self.client.get(
            reverse("edit_group", args=[self.group.id])
        )
        self.assertEqual(member_response.status_code, 403)
