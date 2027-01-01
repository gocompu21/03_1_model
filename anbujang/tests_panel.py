"""관리 화면의 구역·주소·되돌아가기·남은 건수. 방을 켜고 고치는 규칙은 tests.PanelTests 에 있다."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import usage
from .models import Message, Room, Setting

PANEL = "/dashboard/anbujang/"
PAGES = ["", "log/", "settings/", "settings/usage/", "settings/names/", "settings/rules/", "settings/memory/",
         "help/", "help/call/", "help/pause/", "help/check/", "help/privacy/", "help/mistake/", "quota/"]


class PanelPageTests(TestCase):
    def setUp(self):
        self.room = Room.objects.create(name="솔숲지기", reply_allowed=True)
        self.group = Room.objects.create(name="나무 모임", is_group=True, reply_allowed=True)
        User = get_user_model()
        self.client.force_login(User.objects.create_user("staff", password="x", is_staff=True))
        self.plain = Client()
        self.plain.force_login(User.objects.create_user("plain", password="x"))
        self.count = 0

    def add(self, text="질문", status="done", room=None, **kw):
        self.count += 1
        now = timezone.now()
        return Message.objects.create(**{
            "room": room or self.room, "client_id": f"p{self.count}", "sender": "나루", "text": text,
            "sent_at": now, "started_at": now, "status": status, "model_name": "fake", **kw,
        })

    def test_every_page_is_staff_only(self):
        m = self.add("비밀 글")
        pages = PAGES + [f"room/{self.room.pk}/", f"log/{m.pk}/"]
        for page in pages:
            with self.subTest(page):
                r = self.client.get(PANEL + page)
                self.assertEqual(r.status_code, 200)
                self.assertIn("no-store", r["Cache-Control"])
                for c in (Client(), self.plain):
                    r = c.get(PANEL + page)
                    self.assertEqual(r.status_code, 302)
                    self.assertIn("login", r.url)
        for page in ("settings/zzz/", "help/zzz/", "room/999/", "log/999/"):
            self.assertEqual(self.client.get(PANEL + page).status_code, 404)

    def test_back_to_where_it_was(self):
        for next_, to in (
            (f"{PANEL}room/{self.group.pk}/?show=all&page=2", None),
            ("", f"{PANEL}room/{self.room.pk}/"),
            ("https://evil.example/", f"{PANEL}room/{self.room.pk}/"),
            ("//evil.example/dashboard/anbujang/", f"{PANEL}room/{self.room.pk}/"),
        ):
            with self.subTest(next_):
                r = self.client.post(f"{PANEL}rooms/{self.room.pk}/", {"on": "0", "next": next_})
                self.assertRedirects(r, to or next_, fetch_redirect_response=False)

    def test_first_room_is_owner(self):
        self.assertEqual(self.client.get(PANEL).context["room"], self.group)  # 이름 차례로 첫 방
        Setting.objects.update_or_create(pk=1, defaults={"owner_room": self.room})
        self.assertEqual(self.client.get(PANEL).context["room"], self.room)
        Room.objects.all().delete()
        self.assertContains(self.client.get(PANEL), "아직 방이 없습니다")

    def found(self, query):
        return [m.text for m in self.client.get(f"{PANEL}log/{query}").context["page"]]

    def test_log_search(self):
        self.add("솔나방 겨울나기", reply="애벌레로 납니다")
        self.add("진딧물", "failed")
        self.add("응애 차이", room=self.group)
        self.assertEqual(len(self.found("")), 3)
        self.assertEqual(self.found("?q=솔나방"), ["솔나방 겨울나기"])
        self.assertEqual(self.found("?q=애벌레"), ["솔나방 겨울나기"])
        self.assertEqual(self.found("?q=나무 모임"), ["응애 차이"])
        self.assertEqual(self.found(f"?room={self.group.pk}"), ["응애 차이"])
        self.assertEqual(self.found(f"?room={self.group.pk}&q=솔나방"), [])
        self.assertEqual(self.found("?status=failed"), ["진딧물"])
        for odd in ("?room=x&status=zzz&page=zzz", "?q=%00"):
            self.assertEqual(len(self.found(odd)), 3)

    def test_quiet_messages_are_light(self):
        """답하지 않고 적어만 둔 글은 처음에는 감추고 '모든 글'에서 한 줄로 보인다."""
        self.add("답한 글")
        quiet = self.add("오늘 산에 가요", "noted")
        self.assertEqual(self.found(""), ["답한 글"])
        self.assertEqual(self.found("?status=all"), ["오늘 산에 가요", "답한 글"])
        self.assertContains(self.client.get(f"{PANEL}log/?status=all"), "item light")
        self.assertContains(self.client.get(f"{PANEL}log/{quiet.pk}/"), "<b>noted</b>")
        url = f"{PANEL}room/{self.room.pk}/"
        self.assertNotContains(self.client.get(url), "오늘 산에 가요")
        self.assertContains(self.client.get(url + "?show=all"), "오늘 산에 가요")

    def test_pages_keep_search_and_stay_small(self):
        for i in range(70):
            self.add(f"글{i}", "noted" if i % 2 else "done")
        r = self.client.get(f"{PANEL}log/?q=글&status=all&page=2")
        self.assertEqual(len(r.context["page"]), 20)
        self.assertContains(r, "status=all&amp;page=3")
        url = f"{PANEL}room/{self.room.pk}/"
        for query, size in (("", 30), ("?page=2", 5), ("?show=all", 30), ("?show=all&page=3", 10)):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(len(self.client.get(url + query).context["talks"]), size)
            self.assertLess(len(queries), 25)

    def quota(self):
        return self.client.get(f"{PANEL}quota/").json()

    def test_quota(self):
        Setting.objects.update_or_create(pk=1, defaults={"daily_limit": 10})
        for _ in range(7):
            self.add()
        self.add(status="limited")  # 상한 안내는 세지 않는다
        self.add(started_at=usage.today_start() - timedelta(minutes=1))
        now = self.quota()
        self.assertEqual((now["used"], now["left"], now["percent"], now["note"]), (7, 3, 70, ""))
        r = self.client.get(f"{PANEL}settings/")
        self.assertContains(r, 'data-quota="left">3<')
        self.add(status="failed")
        self.assertIn("얼마 안 남음", self.quota()["note"])
        self.assertContains(self.client.get(f"{PANEL}help/"), "얼마 안 남음: 오늘 8건 써서 2건 남았습니다")
        for _ in range(4):
            self.add()
        now = self.quota()
        self.assertEqual((now["left"], now["percent"]), (0, 100))
        self.assertIn("오늘은 더 답하지 않습니다", now["note"])
        self.assertIn("자정", now["note"])

    def test_quota_is_the_same_number_as_the_limit(self):
        """화면의 수와 서버가 상한을 보는 수가 갈라지지 않는다."""
        with patch("anbujang.usage.used_today") as used:
            used.return_value.count.return_value = 42
            self.assertEqual(self.quota()["used"], 42)

    def test_room_list_has_everything(self):
        Room.objects.create(name="새 모임", is_group=True, is_new=True, auto_added=True)
        hidden = Room.objects.create(name="숨긴 모임", deleted_at=timezone.now())
        r = self.client.get(PANEL)
        for text in ("새로 발견된 방 1개", "답하기 2", "숨긴 방 보기 (1)", 'data-room="새 모임"', f"rooms/{hidden.pk}/restore/"):
            self.assertContains(r, text)
        with patch("anbujang.views.MAX_AUTO_ROOMS", 1):
            self.assertContains(self.client.get(PANEL), "자동 등록 1개가 다 차서")
        self.add("이건 뭐죠", "pending")
        self.assertContains(self.client.get(f"{PANEL}log/"), "아직 답을 만드는 중입니다")

    def switch(self, room, on, told=""):
        self.client.post(PANEL + f"rooms/{room.pk}/", {"on": on, "told": told})
        room.refresh_from_db()
        return room.mode

    def test_three_modes_ask_before_answering(self):
        room = Room.objects.create(name="열린 방", is_group=True, is_new=True, auto_added=True)
        self.assertEqual(self.switch(room, "1"), "off")  # 안내를 확인하지 않음
        self.assertTrue(room.is_new)
        self.assertEqual(self.switch(room, "log"), "log")
        self.assertFalse(room.is_new)
        self.assertEqual(self.switch(room, "1"), "log")  # 기록만에서 답하기로 가면 다시 묻는다
        self.assertEqual(self.switch(room, "1", "1"), "answer")
        self.assertEqual(self.switch(room, "log"), "log")  # 답을 멈추는 쪽은 묻지 않는다
        self.assertEqual(self.switch(room, "zzz"), "log")
        self.assertEqual(self.switch(room, "0"), "off")

    def test_edit_form_mode(self):
        url = PANEL + f"rooms/{self.group.pk}/edit/"
        data = {"name": self.group.name, "is_group": "1", "mode": "log"}
        self.client.post(url, data)
        self.group.refresh_from_db()
        self.assertEqual(self.group.mode, "log")
        self.client.post(url, {**data, "mode": "answer"})
        self.group.refresh_from_db()
        self.assertEqual(self.group.mode, "log")

    def test_rooms_are_grouped_by_mode(self):
        self.group.mode = "log"
        self.group.save()
        off = Room.objects.create(name="쉬는 방")
        groups = {key: rooms for key, _, rooms in self.client.get(PANEL).context["groups"]}
        self.assertEqual(groups, {"answer": [self.room], "log": [self.group], "off": [off]})
        self.assertContains(self.client.get(PANEL + "settings/rules/"), "기록만 하는 방")

    def test_log_only_room_opens_with_all_talk_oldest_first(self):
        self.group.mode = "log"
        self.group.save()
        for i in range(55):
            self.add(f"글{i}", "logged", room=self.group)
        url = PANEL + f"room/{self.group.pk}/"
        r = self.client.get(url)
        texts = [row["m"].text for row in r.context["rows"]]
        self.assertEqual((texts[0], texts[-1], len(texts)), ("글25", "글54", 30))
        self.assertContains(r, "이 방에는 아무 글도 보내지 않고")
        texts = [row["m"].text for row in self.client.get(url + "?page=2").context["rows"]]
        self.assertEqual(texts, [f"글{i}" for i in range(25)])
        self.assertEqual(self.client.get(url + "?show=answered").context["rows"], [])

    def chat(self, room, query="?show=all"):
        rows = self.client.get(PANEL + f"room/{room.pk}/{query}").context["rows"]
        return [(row["side"], row["who"], row["first"]) for row in rows]

    def test_chat_sides(self):
        """1:1 은 상대가 오른쪽. 단톡방은 대표님 방과 이름이 같은 사람만 오른쪽."""
        self.add(reply="답", sender="솔숲지기")
        self.assertEqual(self.chat(self.room), [("right", "솔숲지기", True), ("left", "안부장", True)])
        self.add("하나", "logged", room=self.group)
        self.add("둘", "logged", room=self.group)
        self.add("셋", reply="답", room=self.group, sender="솔숲지기 ")
        self.add("넷", "logged", room=self.group, sender="안부장")  # 이름이 같은 다른 사람
        two = [("left", "나루", True), ("left", "나루", False)]
        rest = [("left", "안부장", True), ("left", "안부장", True)]
        self.assertEqual(self.chat(self.group), two + [("left", "솔숲지기 ", True)] + rest)  # 대표님 방이 없으면 왼쪽
        Setting.objects.update_or_create(pk=1, defaults={"owner_room": self.room})
        self.assertEqual(self.chat(self.group), two + [("right", "솔숲지기 ", True)] + rest)

    def test_chat_marks(self):
        """답이 없는 까닭과 하루가 바뀐 줄, 눌러야 보이는 기록"""
        old = self.add("어제 글", reply="답", source_note="근거: 기본서", input_tokens=1234, output_tokens=5)
        Message.objects.filter(pk=old.pk).update(received_at=timezone.now() - timedelta(days=1))
        self.add("못 받음", "failed")
        self.add("기다림", "pending")
        self.add("안 부름", "skipped")
        r = self.client.get(PANEL + f"room/{self.room.pk}/?show=all")
        for text in ("근거: 기본서", "답을 가져오지 못했습니다", "아직 답을 만드는 중입니다", "<b>부른 것이 아니라 답 안 함</b>"):
            self.assertContains(r, text)
        self.assertEqual(sum(row["new_day"] for row in r.context["rows"]), 2)
        self.assertNotContains(r, "1,234")
        self.assertContains(self.client.get(PANEL + f"log/{old.pk}/"), "보낸 것 1,234, 받은 것 5")
