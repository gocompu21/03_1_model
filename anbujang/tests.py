import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from . import gemini
from .models import Message, Room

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
