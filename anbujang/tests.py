import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from . import gemini, usage
from .models import Message, Room, Setting

URL = "/api/anbujang/messages/"
KEY = "unit-test-key"
FRIEND = "홍길동"


@override_settings(ANBUJANG_KEY=KEY, ANBUJANG_MODEL="fake-model")
class MessagesApiTests(TestCase):
    def setUp(self):
        self.room = Room.objects.create(name=FRIEND, reply_allowed=True)
        self.client = Client(enforce_csrf_checks=True)
        patcher = patch("anbujang.gemini.ask", return_value=gemini.Answer("네, 대표님.", 12, 5))
        self.ask = patcher.start()
        self.addCleanup(patcher.stop)

    def body(self, **kw):
        return {
            "client_id": "c1", "room": FRIEND, "sender": FRIEND, "text": "안녕",
            "sent_at": 1798727000123, "is_group": False, **kw,
        }

    def post(self, raw=None, key=KEY, **kw):
        headers = {"X-Anbujang-Key": key} if key is not None else {}
        data = json.dumps(self.body(**kw)) if raw is None else raw
        return self.client.post(URL, data, content_type="application/json", headers=headers)

    def assertError(self, response, status, code):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json(), {"ok": False, "error": code})

    def assertNothingSaved(self):
        self.assertEqual(Message.objects.count(), 0)
        self.ask.assert_not_called()

    def add(self, n, status="done", **kw):
        return Message.objects.create(**{
            "room": self.room, "client_id": f"old-{n}", "sender": FRIEND,
            "text": f"질문{n}", "reply": f"답{n}" if status == "done" else "",
            "sent_at": timezone.now(), "started_at": timezone.now(), "status": status, **kw,
        })

    def test_key(self):
        self.assertError(self.post(key=None), 401, "unauthorized")
        self.assertError(self.post(key="wrong"), 401, "unauthorized")
        self.assertError(self.post(key="한글"), 401, "unauthorized")
        with override_settings(ANBUJANG_KEY=""):
            self.assertError(self.post(key=""), 401, "unauthorized")
            self.assertError(self.post(), 401, "unauthorized")
        self.assertNothingSaved()

    def test_post_only(self):
        self.assertEqual(self.client.get(URL).status_code, 405)

    def test_refuses_other_rooms_without_saving(self):
        Room.objects.create(name="꺼진방", reply_allowed=False)
        for kw in (
            {"room": "다른방", "sender": "다른방"},
            {"sender": "다른사람"},
            {"room": "다른방"},
            {"is_group": True},
            {"room": "꺼진방", "sender": "꺼진방"},
        ):
            with self.subTest(kw):
                self.assertError(self.post(**kw), 403, "room_not_allowed")
        self.assertNothingSaved()
        self.assertEqual(Room.objects.count(), 2)

    def test_success(self):
        depth = len(connection.savepoint_ids)

        def fake(text, history):
            # 답을 만들 때 이미 저장되어 있고, 트랜잭션을 잡고 있지 않다
            self.assertEqual(Message.objects.get().status, "pending")
            self.assertEqual(len(connection.savepoint_ids), depth)
            return gemini.Answer("네, 대표님.", 12, 5)

        self.ask.side_effect = fake
        r = self.post()
        m = Message.objects.get()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ok": True, "reply": "네, 대표님.", "message_id": m.pk})
        self.assertEqual((m.status, m.model_name, m.input_tokens, m.output_tokens),
                         ("done", "fake-model", 12, 5))
        self.assertEqual(m.sent_at.microsecond, 123000)
        self.assertIsNotNone(m.replied_at)
        self.assertIsNotNone(m.elapsed_ms)

    def test_same_client_id_returns_saved_reply(self):
        first = self.post().json()
        self.ask.return_value = gemini.Answer("다른 답")
        self.assertEqual(self.post().json(), first)
        self.assertEqual(self.ask.call_count, 1)

    def test_in_progress_then_stale(self):
        m = self.add(1, "pending", client_id="c1")
        self.assertError(self.post(), 409, "in_progress")
        Message.objects.filter(pk=m.pk).update(started_at=timezone.now() - timedelta(minutes=2))
        self.assertEqual(self.post().json()["message_id"], m.pk)

    def test_gemini_failure_hides_detail_and_can_retry(self):
        for error, code in (
            (gemini.GeminiError("gemini_http_503"), "gemini_http_503"),
            (RuntimeError("secret detail"), "internal"),
        ):
            self.ask.side_effect = error
            with self.assertLogs("anbujang.views", "WARNING") as logs:
                r = self.post()
            self.assertError(r, 502, "ai_failed")
            self.assertNotIn("secret", "".join(logs.output))
            m = Message.objects.get()
            self.assertEqual((m.status, m.error_code), ("failed", code))
        self.ask.side_effect = None
        self.assertEqual(self.post().status_code, 200)
        m = Message.objects.get()
        self.assertEqual((m.status, m.error_code, m.attempts), ("done", "", 3))

    def test_retry_stops_after_three(self):
        self.add(1, "failed", client_id="c1", attempts=3)
        self.assertError(self.post(), 502, "ai_failed")
        self.ask.assert_not_called()

    def test_rate_limit(self):
        for i in range(10):
            self.assertEqual(self.post(client_id=f"n{i}").status_code, 200)
        self.assertError(self.post(client_id="n10"), 429, "rate_limited")
        self.assertEqual(Message.objects.count(), 10)
        self.assertEqual(self.post(client_id="n0").status_code, 200)  # 저장된 답은 준다
        Message.objects.update(started_at=timezone.now() - timedelta(seconds=61))
        self.assertEqual(self.post(client_id="n10").status_code, 200)

    def test_keeps_a_worker_free(self):
        self.add(1, "pending")
        self.add(2, "pending")
        self.assertError(self.post(), 429, "busy")

    def test_daily_limit(self):
        Setting.objects.create(pk=1, daily_limit=2)
        yesterday = usage.today_start() - timedelta(seconds=1)
        self.add(0, started_at=yesterday)
        self.add(1, "failed", started_at=usage.today_start())
        self.assertEqual(self.post(client_id="a").json()["reply"], "네, 대표님.")
        self.ask.reset_mock()
        r = self.post(client_id="b")
        m = Message.objects.get(client_id="b")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {
            "ok": True, "message_id": m.pk,
            "reply": "오늘 답할 수 있는 양을 다 썼습니다. 내일 다시 불러 주세요.",
        })
        self.assertEqual(m.status, "limited")
        self.assertEqual(self.post(client_id="b").json(), r.json())
        self.ask.assert_not_called()
        self.assertEqual(usage.used_today().count(), 2)  # 안내는 세지 않는다
        # 상한을 올리면 바로 답하고, 안내는 앞 대화로 넘기지 않는다
        Setting.objects.update(daily_limit=3)
        self.assertEqual(self.post(client_id="c").json()["reply"], "네, 대표님.")
        self.assertNotIn(m.reply, str(self.ask.call_args))

    def test_day_starts_at_korean_midnight(self):
        from datetime import datetime, timezone as tz
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 31, 15, 30, tzinfo=tz.utc)):
            self.assertEqual(usage.today_start(), datetime(2026, 12, 31, 15, tzinfo=tz.utc))
            self.assertEqual(usage.month_start(), datetime(2026, 12, 31, 15, tzinfo=tz.utc))

    def test_bad_requests(self):
        for raw in ("{", "[]", b"\xff\xfe", ""):
            with self.subTest(raw=raw):
                self.assertError(self.post(raw), 400, "invalid_json")
        self.assertError(self.post("x" * 33000), 400, "too_large")
        for field, values in {
            "client_id": [None, "", 1, "a" * 101],
            "room": [None, "", "a" * 101],
            "sender": [None, " "],
            "text": [None, " ", "가" * 2001, "a\x00b", "\ud800"],
            "sent_at": [None, "1", True, 1.5, 10**30],
            "is_group": [None, "false", 0],
        }.items():
            for v in values:
                with self.subTest(field=field, value=ascii(v)[:20]):
                    self.assertError(self.post(**{field: v}), 400, f"invalid_{field}")
        self.assertNothingSaved()
        self.assertEqual(self.post(text="가" * 2000).status_code, 200)

    def test_history_is_last_six_answered(self):
        for i in range(8):
            self.add(i)
        self.add(8, "failed")
        self.post()
        self.assertEqual(self.ask.call_args.args,
                         ("안녕", [(f"질문{i}", f"답{i}") for i in range(2, 8)]))

    def test_unexpected_error_is_plain(self):
        with patch("anbujang.views._receive", side_effect=RuntimeError("secret")):
            with self.assertLogs("anbujang.views", "ERROR") as logs:
                self.assertError(self.post(), 500, "server_error")
        self.assertNotIn("secret", "".join(logs.output))

    def test_admin_is_view_only_for_staff(self):
        m = self.add(1)
        User = get_user_model()
        c = Client()
        c.force_login(User.objects.create_user("plain", password="x"))
        self.assertEqual(c.get("/admin/anbujang/message/").status_code, 302)
        c.force_login(User.objects.create_superuser("boss", password="x"))
        self.assertContains(c.get("/admin/anbujang/message/"), "질문1")
        self.assertEqual(c.get("/admin/anbujang/room/").status_code, 200)
        self.assertEqual(c.get(f"/admin/anbujang/message/{m.pk}/change/").status_code, 200)
        self.assertEqual(c.get("/admin/anbujang/message/add/").status_code, 403)
        self.assertEqual(c.post(f"/admin/anbujang/message/{m.pk}/delete/").status_code, 403)


PANEL = "/dashboard/anbujang/"


class PanelTests(TestCase):
    def setUp(self):
        self.room = Room.objects.create(name=FRIEND, reply_allowed=True)
        User = get_user_model()
        self.staff = User.objects.create_user("staff", password="x", is_staff=True)
        self.plain = User.objects.create_user("plain", password="x")
        self.client.force_login(self.staff)

    def add(self, n, status="done", **kw):
        now = timezone.now()
        return Message.objects.create(**{
            "room": self.room, "client_id": f"m{n}", "sender": FRIEND, "text": f"질문{n}",
            "sent_at": now, "started_at": now, "status": status, **kw,
        })

    def test_only_staff(self):
        self.add(1, text="비밀 글")
        urls = [PANEL, f"{PANEL}limit/", f"{PANEL}rooms/{self.room.pk}/"]
        plain = Client()
        plain.force_login(self.plain)
        for who, c in (("비로그인", Client()), ("일반 회원", plain)):
            for url in urls:
                for call in (c.get, c.post):
                    with self.subTest(who=who, url=url, method=call.__name__):
                        r = call(url, {"daily_limit": 7, "on": "0"})
                        self.assertEqual(r.status_code, 302)
                        self.assertIn("login", r.url)
                        self.assertNotIn("비밀 글", r.content.decode())
        self.room.refresh_from_db()
        self.assertTrue(self.room.reply_allowed)
        self.assertEqual(Setting.load().daily_limit, 100)

    def test_changes_need_post_and_csrf(self):
        self.assertEqual(self.client.get(f"{PANEL}limit/").status_code, 405)
        self.assertEqual(self.client.get(f"{PANEL}rooms/{self.room.pk}/").status_code, 405)
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.staff)
        # 이 사이트는 CSRF 실패를 403 이 아니라 되돌리기로 처리한다(config/csrf_views.py)
        c.post(f"{PANEL}limit/", {"daily_limit": 7})
        c.post(f"{PANEL}rooms/{self.room.pk}/", {"on": "0"})
        self.room.refresh_from_db()
        self.assertTrue(self.room.reply_allowed)
        self.assertEqual(Setting.load().daily_limit, 100)

    def test_limit(self):
        for value, saved in (("1", 1), ("1000", 1000), ("0", 1000), ("1001", 1000),
                             ("-5", 1000), ("abc", 1000), ("", 1000), ("250", 250)):
            with self.subTest(value):
                r = self.client.post(f"{PANEL}limit/", {"daily_limit": value}, follow=True)
                self.assertEqual(Setting.load().daily_limit, saved)
                self.assertContains(r, f"하루 상한 {saved}건")
                self.assertContains(r, "바꿨습니다" if value == str(saved) else "바꾸지 않았습니다")

    def test_room_switch(self):
        url = f"{PANEL}rooms/{self.room.pk}/"
        for on, expected in (("0", False), ("x", False), ("1", True), ("1", True)):
            self.client.post(url, {"on": on})
            self.room.refresh_from_db()
            self.assertEqual(self.room.reply_allowed, expected)
        self.assertEqual(self.client.post(f"{PANEL}rooms/999/", {"on": "1"}).status_code, 404)

    def test_page(self):
        r = self.client.get(PANEL)
        self.assertContains(r, "아직 대화가 없습니다")
        self.assertContains(r, "하루 상한 100건 · 오늘 0건 사용")
        self.assertIn("no-store", r["Cache-Control"])
        self.add(1, text="<script>x</script>", reply="답이에요", input_tokens=1200, output_tokens=34, elapsed_ms=3454)
        self.add(2, "failed", error_code="gemini_timeout")
        self.add(3, "limited", reply="안내")
        self.add(4, started_at=usage.month_start() - timedelta(days=1), input_tokens=9)
        r = self.client.get(PANEL)
        self.assertContains(r, "오늘 2건 사용")
        self.assertContains(r, "98건 남음")
        self.assertContains(r, "1,200")
        self.assertContains(r, "3.5초")
        self.assertNotContains(r, "<script>x")
        r = self.client.get(PANEL + "?failed=1")
        self.assertEqual([m.client_id for m in r.context["page"]], ["m2"])
        for i in range(10, 35):
            self.add(i)
        self.assertEqual(len(self.client.get(PANEL + "?page=2").context["page"]), 9)
        self.assertEqual(self.client.get(PANEL + "?page=zzz").status_code, 200)

    def test_menu_link(self):
        self.assertContains(self.client.get("/dashboard/"), f'href="{PANEL}"', count=2)


@override_settings(GEMINI_API_KEY="fake", ANBUJANG_MODEL="fake-model", ANBUJANG_TIMEOUT=20)
class GeminiTests(TestCase):
    def test_clean_reply(self):
        self.assertEqual(gemini.clean_reply("## 제목\n- **굵게** `코드`\n* 둘"), "제목\n굵게 코드\n둘")
        self.assertEqual(gemini.clean_reply("3*4=12, 5-2"), "3*4=12, 5-2")
        self.assertEqual(gemini.clean_reply(None), "")
        long = gemini.clean_reply("열 글자 문장이에요. " * 100)
        self.assertLessEqual(len(long), 500)
        self.assertTrue(long.endswith("."))
        self.assertEqual(len(gemini.clean_reply("가" * 900)), 500)

    def test_sdk_errors_become_codes(self):
        import httpx
        from google.genai import errors

        for error, code in (
            (errors.ServerError(503, {"error": {"message": "secret"}}), "gemini_http_503"),
            (httpx.ReadTimeout("secret"), "gemini_timeout"),
            (ValueError("secret"), "gemini_error"),
        ):
            with patch("google.genai.models.Models.generate_content", side_effect=error):
                with self.assertRaises(gemini.GeminiError) as cm:
                    gemini.ask("안녕", [("앞", "답")])
            self.assertEqual(cm.exception.code, code)
