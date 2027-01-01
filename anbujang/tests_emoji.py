"""답에 넣는 이모지: 줄 맨 앞의 정해 둔 것만 남긴다."""

import json
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import emoji, gemini, outbound, pretty, router
from .models import Message, Room, Setting

LONG = "솔나방은 이렇게 봅니다.\n\n1. 🐛 애벌레\n2. 🔍 살필 점\n\n📅 시기: 4월\n🧴 약: 나무주사"


class TidyTests(SimpleTestCase):
    def test_good_one_is_kept(self):
        self.assertEqual(emoji.tidy(LONG), LONG)
        self.assertEqual(emoji.tidy("🌿 안녕하세요."), "🌿 안녕하세요.")

    def test_plain_is_not_touched(self):
        text = "암컷(♀)과 수컷(♂) ★ ✓ ① ② 25℃ → 3개\n\n\n  들여 쓴 줄 1. 2)"
        self.assertEqual(emoji.tidy(text), text)
        self.assertEqual(emoji.strip("암컷(♀) ① 🌿"), "암컷(♀) ①")

    def test_place(self):
        for text, want in (
            ("좋은 아침입니다 🌿 잘 지내시지요", "좋은 아침입니다 잘 지내시지요"),
            ("알겠습니다. ✅", "알겠습니다."),
            ("🐛 1. 솔나방", "1. 🐛 솔나방"),
            ("1.🐛솔나방", "1. 🐛 솔나방"),
            ("1️⃣ 솔나방", "1. 솔나방"),
            ("· 📅 내일", "· 📅 내일"),
            ("⚠ 조심하세요", "⚠️ 조심하세요"),
            ("🌿🌳 나무", "🌿 나무"),
            ("✂ 자르기", "✂️ 자르기"),
            ("🌿\n안녕하세요", "안녕하세요"),
        ):
            self.assertEqual(emoji.tidy(text), want)

    def test_others_are_dropped(self):
        for sign in "😀 ❤️ ✨ 👍🏻 👨‍👩‍👧 🇰🇷 ⭐ 🎉 ❤".split():
            self.assertEqual(emoji.tidy(f"{sign} 안녕하세요 {sign}"), "안녕하세요", sign)

    def test_same_one_only_once(self):
        self.assertEqual(emoji.tidy("1. 🐛 가\n2. 🐛 나\n3. 🌳 다\n4. 라"), "1. 🐛 가\n2. 나\n3. 🌳 다\n4. 라")

    def test_how_many(self):
        signs = list(emoji.MEANINGS)[:12]
        text = emoji.tidy("\n".join(f"{n}. {sign} 이름" for n, sign in enumerate(signs, 1)))
        self.assertEqual(len(emoji.ONE.findall(text)), emoji.MOST)
        self.assertEqual(emoji.tidy("🌿 안녕하세요.\n\n🌳 나무입니다."), "🌿 안녕하세요.\n\n나무입니다.")

    def test_every_sign_on_the_list_works(self):
        for sign in emoji.MEANINGS:
            self.assertEqual(emoji.tidy(f"{sign} 이름"), f"{sign} 이름")
            self.assertEqual(emoji.ONE.fullmatch(sign)[0], sign)

    def test_not_for_sad_talk(self):
        for asked in ("아버지가 입원하셨어", "요즘 너무 힘들어", "허리가 아파", "머리 아프다", "어제 장례식에 다녀왔어", "잠이 안 와서 불안해"):
            self.assertEqual(emoji.tidy(LONG, asked=asked), emoji.strip(LONG), asked)
        self.assertEqual(emoji.tidy("📌 죄송합니다. 잘못 알았습니다."), "죄송합니다. 잘못 알았습니다.")
        for asked in ("소나무가 아픈 것 같아", "배나무 병", "가지가 위로 자라", "저녁 뭐 먹지"):
            self.assertEqual(emoji.tidy(LONG, asked=asked), LONG, asked)

    def test_asked_about_or_quoted(self):
        self.assertEqual(emoji.tidy("❤️ 는 사랑입니다. 👍 는 좋다입니다.", asked="❤️ 이 이모지 무슨 뜻이야?"), "는 사랑입니다. 는 좋다입니다.")
        self.assertEqual(emoji.tidy("빨간 ❤️ 는 사랑입니다.", asked="❤️ 이 이모지 무슨 뜻이야?"), "빨간 ❤️ 는 사랑입니다.")
        self.assertEqual(emoji.tidy("· 들꽃: 축하해요 🎉 👍", quoted="들꽃: 축하해요 🎉"), "· 들꽃: 축하해요 🎉")

    def test_long_text_is_quick(self):
        emoji.tidy(("🌿 " * 300 + "가 " * 300 + "\n") * 20)

    def test_prompt(self):
        self.assertIn("🐛", gemini.COMMON_PROMPT)
        self.assertIn("🐛", gemini.READ_PROMPT)
        self.assertNotIn("{emoji}", gemini.COMMON_PROMPT + gemini.READ_PROMPT)

    def test_shown_in_the_panel(self):
        made = pretty.dress("💬 [가짜모임] 단톡방\n📅 12월 30일 글 3건\n\n🧴 방제\n약을 칩니다.\n\n📅 시기: 5월\n1. 🐛 솔나방\n애벌레입니다.\n\n🌿 안녕하세요\n반갑습니다.", answer=True)
        self.assertIn('<div class="head">💬 [가짜모임] 단톡방</div>', made)
        self.assertIn('<div class="head">🧴 방제</div>', made)
        self.assertIn('<b class="label">📅 시기:</b>', made)
        self.assertIn('<div class="head">1. 🐛 솔나방</div>', made)
        self.assertNotIn('<div class="head">🌿', made)
        self.assertNotIn('<div class="head">📅', made)


@override_settings(ANBUJANG_KEY="k", GEMINI_API_KEY="fake", ANBUJANG_MODEL="fake-model", ANBUJANG_ROUTER_MODEL="fake-lite")
class AnswerTests(TestCase):
    def setUp(self):
        self.owner = Room.objects.create(name="홍길동", reply_allowed=True, phone_id="a" * 64)
        self.friend = Room.objects.create(name="가짜친구", reply_allowed=True, phone_id="b" * 64)
        Setting.objects.update_or_create(pk=1, defaults={"owner_room": self.owner, "daily_limit": 100})
        for name in ("router.decide", "gemini._generate", "memory.threading.Timer"):
            p = patch(f"anbujang.{name}")
            setattr(self, name.split(".")[-1], p.start())
            self.addCleanup(p.stop)

    def say(self, text, answer="", calls=None):
        self.decide.return_value = router.Decision(calls or {"talk": {}}, 1, 1, 1)
        self._generate.side_effect = lambda *a, **k: gemini.Answer(answer, 1, 1)
        r = self.client.post("/api/anbujang/messages/", json.dumps({
            "client_id": uuid.uuid4().hex, "room": "홍길동", "sender": "홍길동", "text": text, "is_group": False,
            "room_id": self.owner.phone_id, "sent_at": int(timezone.now().timestamp() * 1000),
        }), content_type="application/json", headers={"X-Anbujang-Key": "k"})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["reply"]

    def test_answer(self):
        self.assertEqual(self.say("솔나방 알려 줘", LONG + " 😀"), LONG)
        self.assertEqual(self.say("어제 입원했어", LONG), emoji.strip(LONG))
        self.assertEqual(self.say("어떻게 해야 해?", LONG), emoji.strip(LONG))  # 이어지는 말

    def test_earlier_answers_go_without_them(self):
        self.say("솔나방 알려 줘", LONG)
        self.say("또", "네.")
        self.assertEqual(self.decide.call_args.args[1][0][1], emoji.strip(LONG))

    def test_call_at_the_start_is_still_dropped(self):
        self.assertEqual(self.say("안녕", "🌿 대표님, 안녕하세요."), "🌿 대표님, 안녕하세요.")
        self.assertEqual(self.say("안녕", "🌿 대표님, 반갑습니다."), "🌿 반갑습니다.")

    def test_not_added_to_what_the_owner_sends(self):
        def send(text, **args):
            self.say(text, calls={"send_message": {"rooms": ["가짜친구"], **args}})
            return outbound.waiting(self.owner).text

        self.assertEqual(send("가짜친구에게 내일 보자고 보내", draft="📅 내일 봅시다 😀"), "내일 봅시다")
        self.assertEqual(send("가짜친구에게 축하해 🎉 라고 보내", exact="축하해 🎉"), "축하해 🎉")
        self.say("솔나방 알려 줘", LONG)
        self.assertEqual(send("방금 답을 가짜친구에게 보내", exact=emoji.strip(LONG)), emoji.strip(LONG))
        self.assertTrue(Message.objects.filter(reply__endswith=LONG).exists())
