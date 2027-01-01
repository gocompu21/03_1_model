"""다른 방에 보내기"""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from . import gemini, outbound, router, usage
from .models import Message, Outbound, Room, Setting

KEY = "unit-test-key"
OWNER = "대표님방"


@override_settings(ANBUJANG_KEY=KEY, ANBUJANG_MODEL="fake-model", ANBUJANG_ROUTER_MODEL="fake-lite")
class OutboundTests(TestCase):
    def setUp(self):
        self.owner = Room.objects.create(name=OWNER, reply_allowed=True)
        self.moim = Room.objects.create(name="나무 모임방", is_group=True, reply_allowed=True)
        Setting.objects.update_or_create(pk=1, defaults={"owner_room": self.owner})
        for name in ("router.decide", "gemini.ask", "memory.threading.Timer"):
            patcher = patch(f"anbujang.{name}")
            setattr(self, name.split(".")[1], patcher.start())
            self.addCleanup(patcher.stop)
        self.ask.return_value = gemini.Answer("네, 그렇습니다.", 10, 5)
        self.n = 0

    def post(self, path, body):
        return self.client.post(f"/api/anbujang/{path}/", json.dumps(body), content_type="application/json",
                                headers={"X-Anbujang-Key": KEY})

    def say(self, text, calls=None, room=OWNER, sender=None, is_group=False, n=None, sent_at=None):
        if n is None:
            self.n += 1
            n = self.n
        self.decide.return_value = router.Decision(calls, 1, 5, 2) if calls else None
        Message.objects.update(started_at=timezone.now() - timedelta(minutes=2))  # 1분 10건에 걸리지 않게
        sent_at = sent_at or timezone.now() + timedelta(seconds=1)
        r = self.post("messages", {"client_id": f"m{n}", "room": room, "sender": sender or room, "text": text,
                                   "sent_at": int(sent_at.timestamp() * 1000), "is_group": is_group})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def order(self, text="모임방에 내일 2시에 모여요 라고 보내 줘", **args):
        args = args or {"rooms": ["모임방"], "exact": "내일 2시에 모여요"}
        return self.say(text, {"send_message": args})["reply"]

    def sent(self, key, ok=True, reason=None):
        return self.post("sent", {"id": key, "ok": ok, "reason": reason})

    def test_shows_then_sends_exactly_what_was_shown(self):
        reply = self.order()
        self.assertTrue(reply.startswith("[나무 모임방] 단톡방에 이렇게 보낼까요?\n\n내일 2시에 모여요\n\n"))
        self.assertEqual(Outbound.objects.get().status, "draft")
        self.decide.reset_mock()
        r = self.say("응 보내 줘")
        self.decide.assert_not_called()
        row = Outbound.objects.get()
        self.assertEqual((r["reply"], r["skip"]), ("", True))
        self.assertEqual({k: v for k, v in r["send"].items() if k != "expires_at"},
                         {"id": row.key, "room": "나무 모임방", "is_group": True, "text": "내일 2시에 모여요"})
        self.assertEqual(r["send"]["expires_at"], int((row.confirmed_at + timedelta(minutes=2)).timestamp() * 1000))
        # 응답을 놓쳐 다시 물어도 같은 것 하나뿐이다
        self.assertEqual(self.say("응 보내 줘", n=2)["send"], r["send"])
        self.assertEqual(Outbound.objects.count(), 1)
        done = self.sent(row.key).json()
        self.assertEqual(done, {"ok": True, "reply": "'나무 모임방'에 보내도록 카톡에 넘겼습니다."})
        self.assertNotIn("send", self.say("응 보내 줘", n=2))
        # 다시 알려 오거나 다른 결과가 와도 처음 것 그대로다
        self.assertEqual(self.sent(row.key, False, "failed").json(), done)
        self.assertEqual(Message.objects.get(client_id="m2").reply, done["reply"])
        self.assertEqual(usage.used_today().count(), 1)  # 승낙은 세지 않는다
        self.assertNotIn("send", self.say("응", {"talk": {}}))  # 한 번 더 "응"이라고 해도 나가지 않는다

    def test_only_the_owner_room_can_order(self):
        Room.objects.create(name="친구", reply_allowed=True)
        for kw in ({"room": "친구"}, {"room": "나무 모임방", "sender": OWNER, "is_group": True}):
            r = self.say("안부장 대표님방에 보내 줘", {"send_message": {"rooms": ["친구"], "draft": "안녕"}}, **kw)
            self.assertNotIn("send", r)
            self.assertFalse(self.decide.call_args.kwargs["is_owner"])
        self.assertEqual(Outbound.objects.count(), 0)
        # 다른 방에서 "응"이라고 해도 대표님 방의 글은 나가지 않는다
        self.order()
        self.assertNotIn("send", self.say("응", {"confirm_send": {}}, room="친구"))
        self.assertEqual(Outbound.objects.get().status, "draft")

    def test_unclear_answers_do_not_send(self):
        for text, calls in (("보낼까 말까?", {"confirm_send": {}}), ("응 근데 시간 고쳐", {"confirm_send": {}}),
                            ("ㅎㅎ", {"confirm_send": {}}), ("응 내일 보내", {"confirm_send": {}}), ("글쎄", None)):
            with self.subTest(text):
                self.order()
                r = self.say(text, calls)
                self.assertNotIn("send", r)
                self.assertIn("보내지 않았습니다", r["reply"])
                self.assertEqual(Outbound.objects.order_by("-pk")[0].status, "draft")  # 계속 기다린다
        self.assertIn("send", self.say("그렇게 부탁해, 보내", {"confirm_send": {}}))

    def test_cancel_other_talk_and_time(self):
        self.order()
        self.assertEqual(self.say("아니 보내지 마")["reply"], outbound.CANCELLED)
        self.order()
        r = self.say("오늘 며칠이지", {"talk": {}})
        self.assertEqual(r["reply"], "('나무 모임방'에 보내려던 글은 보내지 않았습니다.)\n\n네, 그렇습니다.")
        self.assertNotIn("send", self.say("응", {"talk": {}}))
        self.order()
        Outbound.objects.update(created_at=timezone.now() - timedelta(minutes=10, seconds=1))
        self.assertNotIn("send", self.say("보내", {"send_message": {}}))
        self.assertFalse(Outbound.objects.filter(status="handed").exists())

    def test_yes_written_before_the_question_is_asked_again(self):
        self.order()
        r = self.say("응", sent_at=timezone.now() - timedelta(seconds=30))
        self.assertNotIn("send", r)
        self.assertIn("이렇게 보낼까요?", r["reply"])
        self.assertIn("send", self.say("응"))

    def test_edit(self):
        self.order()
        r = self.say("3시로 바꿔", {"edit_send": {"draft": "내일 3시에 모여요"}})
        self.assertIn("단톡방에 이렇게 보낼까요?\n\n내일 3시에 모여요", r["reply"])
        self.assertEqual(self.say("보내")["send"]["text"], "내일 3시에 모여요")
        # 고치다 되묻게 되면 앞의 글이 나가지 않는다
        self.order()
        self.assertIn("찾지 못했습니다", self.say("없는곳으로", {"edit_send": {"rooms": ["없는곳"]}})["reply"])
        self.assertNotIn("send", self.say("응", {"talk": {}}))

    def test_exact_words_are_never_rewritten(self):
        said = "모임방에 “낼 2시에  모여욬ㅋ\n늦지마세요” 그대로 보내 줘"
        self.order(said, rooms=["모임방"], exact="낼 2시에 모여욬ㅋ 늦지마세요")
        self.assertEqual(Outbound.objects.get().text, "낼 2시에  모여욬ㅋ\n늦지마세요")
        self.assertIn(outbound.NOT_EXACT, self.order(said, rooms=["모임방"], exact="내일 2시에 모여요"))
        self.order("모임방에 전해 줘", rooms=["모임방"], draft="가\u200b나\x00다\r\n라")
        self.assertEqual(Outbound.objects.order_by("-pk")[0].text, "가나다\n라")

    def test_rooms_are_found_by_the_server(self):
        Room.objects.create(name="시즌9 나무의사반", is_group=True, reply_allowed=True)
        Room.objects.create(name="시즌9 수다방", is_group=True, reply_allowed=True)
        Room.objects.create(name="조용한방", is_group=True, log_only=True)
        Room.objects.create(name="김철수")
        Room.objects.create(name="숨긴방", reply_allowed=True, deleted_at=timezone.now())
        for name, words in (("조용한방", "기록만 하는"), ("김철수", "꺼져 있는"), ("숨긴방", "찾지 못했습니다"),
                            ("없는방", "찾지 못했습니다"), (OWNER, "저와 이야기하시는 방")):
            with self.subTest(name):
                self.assertIn(words, self.order(rooms=[name], draft="안녕"))
        self.assertEqual(self.order(rooms=["모임방", "김철수"], draft="안녕"), outbound.ONE_ROOM)
        self.assertEqual(self.order(rooms=["모임방"], draft="안녕", later=True), outbound.LATER)
        self.assertEqual(self.order(rooms=[], draft="안녕"), outbound.WHICH)
        self.assertIn("뭐라고 보낼까요?", self.order(rooms=["모임방"]))
        self.assertEqual(self.order(rooms=["모임방"], draft="가" * 1001), outbound.TOO_LONG)
        self.assertEqual(Outbound.objects.count(), 0)

        reply = self.order(rooms=["시즌9"], draft="안녕하세요")
        self.assertIn("1. [시즌9 나무의사반] 단톡방\n2. [시즌9 수다방] 단톡방", reply)
        self.assertNotIn("send", self.say("응", {"talk": {}}))  # 방을 고르기 전에는 나가지 않는다
        self.order(rooms=["시즌9"], draft="안녕하세요")
        self.assertIn("[시즌9 수다방] 단톡방에 이렇게 보낼까요?\n\n안녕하세요", self.say("2번")["reply"])
        self.assertEqual(self.say("네")["send"]["room"], "시즌9 수다방")

    def test_room_changed_after_showing(self):
        self.order()
        Room.objects.filter(pk=self.moim.pk).update(reply_allowed=False, log_only=True)
        r = self.say("응")
        self.assertNotIn("send", r)
        self.assertIn("기록만 하는 방이라 보내지 않습니다", r["reply"])
        Room.objects.filter(pk=self.moim.pk).update(reply_allowed=True, log_only=False)
        self.order()
        Room.objects.filter(pk=self.moim.pk).update(name="바뀐 모임방")
        self.assertIn("[바뀐 모임방] 단톡방에 이렇게 보낼까요?", self.say("응")["reply"])
        self.assertEqual(self.say("응")["send"]["room"], "바뀐 모임방")

    def test_results(self):
        for reason, words in (("no_room", "새 글이 올라온 뒤에"), ("expired", "2분이 지나"),
                              ("failed", "넘기지 못했습니다"), ("unknown", "알 수 없습니다")):
            with self.subTest(reason):
                self.order()
                key = self.say("응")["send"]["id"]
                self.assertIn(words, self.sent(key, False, reason).json()["reply"])

    def test_silence_is_told_once_and_never_resent(self):
        self.order()
        key = self.say("응")["send"]["id"]
        Outbound.objects.update(confirmed_at=timezone.now() - timedelta(minutes=4))
        self.assertNotIn("send", self.say("응", n=2))  # 늦게 다시 물으면 주지 않는다
        self.assertIn("알 수 없습니다", self.say("안녕", {"talk": {}})["reply"])
        self.assertEqual(self.say("안녕", {"talk": {}})["reply"], "네, 그렇습니다.")
        # 늦게라도 결과가 오면 바로잡는다
        self.assertIn("카톡에 넘겼습니다", self.sent(key).json()["reply"])
        self.assertEqual(Outbound.objects.get().status, "sent")

    def test_bad_reports(self):
        self.order()
        draft = Outbound.objects.get()
        for body, status, code in (
            ({"id": "x", "ok": True}, 404, "unknown_send"), ({"id": draft.key, "ok": True}, 404, "unknown_send"),
            ({"id": 3, "ok": True}, 400, "invalid_id"), ({"id": "x", "ok": 1}, 400, "invalid_ok"),
            ({"id": "x", "ok": False, "reason": "?"}, 400, "invalid_reason"),
            ({"id": "x", "ok": False, "reason": []}, 400, "invalid_reason"),
        ):
            r = self.post("sent", body)
            self.assertEqual((r.status_code, r.json()["error"]), (status, code))
        r = self.client.post("/api/anbujang/sent/", "{}", content_type="application/json")
        self.assertEqual(r.status_code, 401)

    def test_retry_after_handing_over_does_not_send_twice(self):
        self.order()
        first = self.say("응")["send"]
        Message.objects.filter(client_id="m2").update(status="failed")  # 넘긴 뒤 저장하다 끊긴 것
        self.assertEqual(self.say("응", n=2)["send"], first)
        self.assertEqual(Outbound.objects.count(), 1)

    def test_limit_does_not_block_yes(self):
        self.order()
        Setting.objects.update(daily_limit=1)
        self.assertIn("send", self.say("응"))

    def test_failure_never_claims_sending(self):
        self.assertEqual(self.say("모임방에 내일 쉰다고 보내 줘")["reply"], outbound.FAILED)
        self.ask.assert_not_called()

    def test_answers_know_the_record(self):
        self.order()
        self.sent(self.say("응")["send"]["id"])
        self.say("아까 보냈어?", {"talk": {}})
        given = self.ask.call_args.kwargs["memory"]
        self.assertIn("'나무 모임방': 카톡에 넘김. 내일 2시에 모여요", given)
        self.say("안부장 몇 시라고?", {"talk": {}}, room="나무 모임방", sender="박철수", is_group=True)
        given = self.ask.call_args.kwargs["memory"]
        self.assertIn("<당신이 이 방에 먼저 보낸 글>", given)
        self.assertNotIn("다른 방에 보낸 기록", given)

    def test_router_offers_sending_only_to_the_owner(self):
        def names(**kw):
            with patch("google.genai.models.Models.generate_content") as call:
                call.return_value.function_calls = []
                with self.assertRaises(ValueError):
                    router._call("안녕", (), False, None, False, **kw)
            config = call.call_args.kwargs["config"]
            return {f.name for f in config.tools[0].function_declarations}, config.system_instruction

        every = {"send_message", "confirm_send", "edit_send", "cancel_send"}
        self.order()
        draft = outbound.waiting(self.owner)
        with override_settings(GEMINI_API_KEY="k"):
            self.assertFalse(names(is_group=False)[0] & every)
            self.assertFalse(names(is_group=True, is_owner=True, draft=draft)[0] & every)
            self.assertEqual(names(is_group=False, is_owner=True)[0] & every, {"send_message"})
            tools, system = names(is_group=False, is_owner=True, draft=draft)
        self.assertTrue(every <= tools)
        self.assertIn("내일 2시에 모여요", system)

    def test_panel(self):
        self.order()
        self.client.force_login(get_user_model().objects.create_user("boss", password="x", is_staff=True))
        url = "/dashboard/anbujang/settings/sent/"
        self.assertNotContains(self.client.get(url), "내일 2시에 모여요")
        self.sent(self.say("응")["send"]["id"])
        r = self.client.get(url)
        self.assertContains(r, "내일 2시에 모여요")
        self.assertContains(r, "카톡에 넘김")

    def test_plain_words(self):
        draft = Outbound(status="draft")
        for text in ("응", "네", "응 보내", "그래 보내줘", "보내!", "ㅇㅇ", "ok", "네네", "좋아요 보내주세요", "그대로 보내"):
            self.assertTrue(outbound.reads_as_yes(draft, text), text)
        for text in ("응?", "어", "보내지 마", "아니", "응 아니", "보내면 어때", "네 시에", "응 근데", "안 보내", "좋아하는 꽃", "내일 보내"):
            self.assertFalse(outbound.reads_as_yes(draft, text), text)
        for text in ("아니", "취소", "아니야 보내지 마", "보내지 마세요"):
            self.assertTrue(outbound.reads_as_no(text), text)
