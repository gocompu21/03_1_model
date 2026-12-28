from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from .models import SignupApproval

DEACTIVATED = "자격반에 가입하지 않아 계정이 비활성화되었습니다. 가입을 원하시면 관리자에게 문의해 주세요."
PENDING = "가입 승인 대기 중입니다."
REJECTED = "사용할 수 없는 계정입니다."


class MemberDeactivationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("boss", password="pw-boss-1", is_staff=True)
        self.member = User.objects.create_user("hong", password="pw-hong-1", first_name="홍길동")
        self.login_url = reverse("accounts:user_login")
        self.url = reverse("accounts:member_list")

    def _login(self, username="hong", password="pw-hong-1", client=None):
        return (client or Client()).post(
            self.login_url, {"username": username, "password": password}
        )

    def _change(self, user, action, by="boss", password="pw-boss-1", **extra):
        client = Client()
        client.login(username=by, password=password)
        response = client.post(self.url, {"id": user.id, "action": action, **extra})
        user.refresh_from_db()
        return response

    def _approval(self, status):
        SignupApproval.objects.create(
            user=self.member, token=SignupApproval.new_token(), status=status
        )

    def _set_inactive(self):
        User.objects.filter(id=self.member.id).update(is_active=False)

    def test_deactivate_then_notice_then_reactivate(self):
        self._change(self.member, "deactivate")
        self.assertFalse(self.member.is_active)
        self.assertContains(self._login(), DEACTIVATED)

        self._change(self.member, "activate")
        self.assertTrue(self.member.is_active)
        self.assertRedirects(self._login(), "/", fetch_redirect_response=False)

    def test_approved_member_gets_notice(self):
        self._approval("approved")
        self._set_inactive()
        self.assertContains(self._login(), DEACTIVATED)

    def test_wrong_password_does_not_reveal_account(self):
        self._set_inactive()
        wrong = self._login(password="nope")
        unknown = self._login(username="nobody", password="nope")
        self.assertNotContains(wrong, DEACTIVATED)
        self.assertEqual(wrong.context["error"], unknown.context["error"])

    def test_pending_and_rejected_keep_their_messages(self):
        self._approval("pending")
        self._set_inactive()
        response = self._login()
        self.assertContains(response, PENDING)
        self.assertNotContains(response, DEACTIVATED)

        SignupApproval.objects.update(status="rejected")
        response = self._login()
        self.assertContains(response, REJECTED)
        self.assertNotContains(response, DEACTIVATED)

    def test_applicants_cannot_be_activated_here(self):
        self._set_inactive()
        self._approval("pending")
        for status in ("pending", "rejected"):
            SignupApproval.objects.update(status=status)
            self._change(self.member, "activate")
            self.assertFalse(self.member.is_active)

    def test_non_staff_and_anonymous_are_refused(self):
        other = User.objects.create_user("lee", password="pw-lee-1")
        self._change(self.member, "deactivate", by="lee", password="pw-lee-1")
        self.assertTrue(self.member.is_active)
        client = Client()
        self.assertEqual(client.get(self.url).status_code, 302)
        client.force_login(other)
        self.assertEqual(client.get(self.url).status_code, 302)

    def test_self_staff_and_superuser_cannot_be_deactivated(self):
        staff = User.objects.create_user("staff2", password="x", is_staff=True)
        root = User.objects.create_user("root", password="x", is_superuser=True)
        for user in (self.admin, staff, root):
            self._change(user, "deactivate")
            self.assertTrue(user.is_active)

    def test_get_does_not_change_and_csrf_is_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        client.get(self.url, {"id": self.member.id, "action": "deactivate"})
        # CSRF 실패는 config.csrf_views 가 처리한다. 뷰까지 가지 않아 상태가 그대로여야 한다
        client.post(self.url, {"id": self.member.id, "action": "deactivate"})
        self.member.refresh_from_db()
        self.assertTrue(self.member.is_active)

    def test_search_and_bad_id(self):
        client = Client()
        client.force_login(self.admin)
        for q in ("길동", "hon"):
            response = client.get(self.url, {"q": q})
            self.assertEqual(list(response.context["members"]), [self.member])
        response = client.post(self.url, {"id": "abc", "action": "deactivate", "q": "길동"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("?q=", response["Location"])

    def test_open_session_and_jwt_are_blocked(self):
        client = Client()
        self._login(client=client)
        heartbeat = reverse("accounts:session_heartbeat")
        self.assertEqual(client.get(heartbeat).status_code, 200)
        creds = {"username": "hong", "password": "pw-hong-1"}
        tokens = client.post(reverse("token_obtain_pair"), creds).json()

        self._change(self.member, "deactivate")

        self.assertEqual(client.get(heartbeat).status_code, 302)
        self.assertEqual(client.post(reverse("token_obtain_pair"), creds).status_code, 401)
        # 갱신 토큰으로 새 접근 토큰을 얻더라도 인증 단계에서 거절된다
        from rest_framework.exceptions import AuthenticationFailed
        from rest_framework.test import APIRequestFactory
        from rest_framework_simplejwt.authentication import JWTAuthentication

        refreshed = client.post(reverse("token_refresh"), {"refresh": tokens["refresh"]})
        access = [tokens["access"]]
        if refreshed.status_code == 200:
            access.append(refreshed.json()["access"])
        for token in access:
            request = APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {token}")
            with self.assertRaises(AuthenticationFailed):
                JWTAuthentication().authenticate(request)
