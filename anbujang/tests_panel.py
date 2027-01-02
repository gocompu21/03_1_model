"""관리 화면의 구역·주소·되돌아가기·남은 건수. 방을 켜고 고치는 규칙은 tests.PanelTests 에 있다."""

import re
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from html import unescape
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.html import strip_tags

from . import pretty, usage, videos
from .models import Message, Outbound, Photo, Room, Setting
from .rooms import rename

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
        """답하지 않고 적어만 둔 글은 대화 기록에서는 처음에 감추고, 방에서는 처음부터 보인다."""
        self.add("답한 글")
        quiet = self.add("오늘 산에 가요", "noted")
        self.assertEqual(self.found(""), ["답한 글"])
        self.assertEqual(self.found("?status=all"), ["오늘 산에 가요", "답한 글"])
        self.assertContains(self.client.get(f"{PANEL}log/?status=all"), "item light")
        self.assertContains(self.client.get(f"{PANEL}log/{quiet.pk}/"), "<b>noted</b>")
        url = f"{PANEL}room/{self.room.pk}/"
        self.assertContains(self.client.get(url), "오늘 산에 가요")
        self.assertNotContains(self.client.get(url + "?show=answered"), "오늘 산에 가요")

    def test_pages_keep_search_and_stay_small(self):
        for i in range(70):
            self.add(f"글{i}", "noted" if i % 2 else "done")
        r = self.client.get(f"{PANEL}log/?q=글&status=all&page=2")
        self.assertEqual(len(r.context["page"]), 20)
        self.assertContains(r, "status=all&amp;page=3")
        url = f"{PANEL}room/{self.room.pk}/"
        pks = list(Message.objects.order_by("pk").values_list("pk", flat=True))
        for query, size in (
            ("", 30), (f"?before={pks[10]}", 10), (f"?after={pks[9]}", 30), (f"?after={pks[-1]}", 0), (f"?day={timezone.localdate()}", 30),
            ("?show=answered", 30), (f"?show=answered&before={pks[10]}", 5), ("?day=zzz", 30), ("?day=0001-01-01", 30), ("?day=9999-12-31", 30),
        ):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(len(self.client.get(url + query).context["talks"]), size)
            self.assertLess(len(queries), 25)

    def test_older_talks_join_on_scroll(self):
        """화면이 지난 쪽을 이어 붙일 때 쓰는 표시. 글마다 겹치지 않는 번호, 지난 쪽이 있을 때만 단추."""
        m = self.add("물음")
        for i in range(30):
            self.add(f"글{i}")
        url = f"{PANEL}room/{self.room.pk}/"
        self.assertContains(self.client.get(url), '<p class="more" data-older')
        last = self.client.get(url + f"?before={self.client.get(url).context['talks'][0].pk}")
        self.assertNotContains(last, '<p class="more" data-older')
        self.assertContains(last, f'data-row="{m.pk}"')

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
        with patch("anbujang.usage.count_today") as used:
            used.return_value = 42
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
        texts = [row["m"].text for row in self.client.get(url + f"?before={r.context['talks'][0].pk}").context["rows"]]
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

    def test_owner_is_known_by_old_names(self):
        """대표님이 카톡 이름을 바꾸셔도 옛 이름으로 쓰신 글은 오른쪽에 남는다."""
        Setting.objects.update_or_create(pk=1, defaults={"owner_room": self.room})
        self.group.old_names.create(name="한울", until=timezone.now())  # 다른 방의 옛 이름은 상관없다
        for name in ("솔숲지기", "나루", "한울"):
            self.add("글", "logged", room=self.group, sender=name)
        rename(self.room, "새 이름", timezone.now())
        self.room.save()
        self.add("글", "logged", room=self.group, sender="새 이름")
        self.assertEqual([side for side, *_ in self.chat(self.group)], ["right", "left", "left", "right"])

    def move(self, m, **minutes):
        now = timezone.now()
        Message.objects.filter(pk=m.pk).update(**{k: now + timedelta(minutes=v) for k, v in minutes.items()})

    def test_time_and_order_are_when_it_came_to_kakao(self):
        """폰이 늦게 올린 글도 카톡에 온 때의 자리에 놓인다."""
        logged = {"status": "logged", "room": self.group}
        late, same, first, future, empty = (self.add(t, **logged) for t in ("늦게 올린 글", "같은 때", "먼저 온 글", "미래", "빈 시각"))
        self.move(late, sent_at=-94, received_at=-1)
        self.move(same, sent_at=-94, received_at=-50)
        Message.objects.filter(pk=same.pk).update(sent_at=Message.objects.get(pk=late.pk).sent_at)
        self.move(first, sent_at=-100, received_at=-90)
        self.move(future, sent_at=60 * 24 * 9, received_at=-20)
        self.move(empty, received_at=-10)
        Message.objects.filter(pk=empty.pk).update(sent_at=datetime(1970, 1, 1, tzinfo=dt_timezone.utc))
        order = ["먼저 온 글", "늦게 올린 글", "같은 때", "미래", "빈 시각"]
        rows = self.client.get(PANEL + f"room/{self.group.pk}/?show=all").context["rows"]
        self.assertEqual([row["m"].text for row in rows], order)
        got = {m.text: m for m in Message.objects.all()}
        want = [got[t].sent_at for t in order[:3]] + [got[t].received_at for t in order[3:]]
        self.assertEqual([row["at"] for row in rows], want)
        self.assertEqual(self.found("?status=all"), order[::-1])
        with patch("anbujang.panel.ROOM_TALKS", 2):  # 이어 가져올 때도 같은 차례
            self.assertEqual(self.walk(self.group, "before"), order)
            self.assertEqual(self.walk(self.group, "after", f"?after={first.pk}"), order[1:])

    def walk(self, room, side, query="", each=lambda: None):
        """한쪽 끝까지 이어 가져온 글. each: 한 번 가져올 때마다 할 일"""
        got, more = [], {"before": "older", "after": "newer"}[side]
        while True:
            page = self.client.get(PANEL + f"room/{room.pk}/{query}").context
            texts = [m.text for m in page["talks"]]
            got = texts + got if side == "before" else got + texts
            if not page[more]:
                return got
            query = f"?{side}={page['talks'][0 if side == 'before' else -1].pk}"
            each()

    def days_ago(self, text, days, **kw):
        """한국 시각으로 며칠 전 낮 12시의 글"""
        noon = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=days)
        m = self.add(text, **kw)
        Message.objects.filter(pk=m.pk).update(sent_at=noon, received_at=noon)
        return m

    def test_day_opens_there_and_goes_both_ways_without_a_gap(self):
        """고른 날 둘레만 읽고, 보는 도중 새 글이 와도 빠지거나 겹치지 않는다."""
        for i in range(90):
            self.days_ago(f"글{i}", 100 - i // 5, status="logged")
        day = (timezone.localdate() - timedelta(days=92)).isoformat()
        r = self.client.get(PANEL + f"room/{self.room.pk}/?day={day}")
        self.assertEqual([m.text for m in r.context["talks"]], [f"글{i}" for i in range(40, 70)])
        self.assertContains(r, f'data-start="{day}"')
        new = iter(range(90, 200))
        down = self.walk(self.room, "after", f"?day={day}", each=lambda: self.add(f"글{next(new)}", "logged"))
        up = self.walk(self.room, "before", f"?before={r.context['talks'][0].pk}", each=lambda: self.add(f"글{next(new)}", "logged"))
        self.assertEqual(up + down, [f"글{i}" for i in range(len(up + down))])
        self.assertGreater(len(up + down), 90)
        empty = (timezone.localdate() - timedelta(days=200)).isoformat()  # 글이 없는 날이면 그 뒤 첫 글부터
        self.assertEqual(self.client.get(PANEL + f"room/{self.room.pk}/?day={empty}").context["talks"][0].text, "글0")
        for query in ("before=0", "after=x", "before=", "after=" + "9" * 40, "before=%00"):
            self.assertEqual(self.client.get(PANEL + f"room/{self.room.pk}/?{query}").status_code, 404, query)

    def test_days_with_talk(self):
        url = f"{PANEL}room/{self.room.pk}/days/"
        today = timezone.localdate()
        self.assertEqual(self.client.get(url).json(), {"days": [], "today": today.isoformat()})
        for text, moment in (("밤 11시 59분", datetime(2026, 11, 3, 14, 59)), ("자정", datetime(2026, 11, 3, 15, 0))):  # UTC
            m = self.add(text, "logged")
            Message.objects.filter(pk=m.pk).update(sent_at=moment.replace(tzinfo=dt_timezone.utc), received_at=timezone.now())
        self.days_ago("답한 글", 3)
        self.days_ago("다른 방", 5, room=self.group)
        answered = (today - timedelta(days=3)).isoformat()
        self.assertEqual(self.client.get(url).json()["days"], ["2026-11-03", "2026-11-04", answered])
        self.assertEqual(self.client.get(url + "?show=answered").json()["days"], [answered])
        self.assertEqual(self.client.get(PANEL + f"room/{self.room.pk}/?day=2026-11-04").context["talks"][0].text, "자정")
        self.assertEqual(self.client.get(f"{PANEL}room/999/days/").status_code, 404)
        for c in (Client(), self.plain):
            r = c.get(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn("login", r.url)

    def test_name_and_tail_come_back_each_minute(self):
        """같은 사람이 이어 써도 분이 바뀌면 이름·꼬리가 다시 나오고, 시각은 그 분의 마지막 글에만."""
        start = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=1)
        for seconds in (5, 50, 65, 130):
            m = self.add(f"{seconds}", "logged", room=self.group)
            Message.objects.filter(pk=m.pk).update(sent_at=start + timedelta(seconds=seconds))
        rows = self.client.get(PANEL + f"room/{self.group.pk}/").context["rows"]
        self.assertEqual([(row["first"], row["clock"]) for row in rows], [(True, False), (False, True), (True, True), (True, True)])

    def test_reply_stands_when_it_was_made(self):
        late = self.add("늦게 온 물음", reply="답", room=self.group)
        self.move(late, sent_at=-94, received_at=-1, replied_at=0)
        self.move(self.add("그 사이 글", "logged", room=self.group), sent_at=-60, received_at=-60)
        rows = self.client.get(PANEL + f"room/{self.group.pk}/?show=all").context["rows"]
        self.assertEqual([(row["m"].text, row["is_reply"]) for row in rows],
                         [("늦게 온 물음", False), ("그 사이 글", False), ("늦게 온 물음", True)])

    def test_every_photo_of_a_message_shows(self):
        def photo(name, room=self.room, **kw):
            return Photo.objects.create(room=room, client_id=name, file=f"{name}.jpg", **kw)

        first = photo("a", message_client_id="p1")
        m = self.add("사진 셋", "logged", photo=first)
        more = [photo(n, message_client_id=m.client_id) for n in "bc"]
        other = photo("d", room=self.group, message_client_id=m.client_id)
        for page in (f"room/{self.room.pk}/?show=all", f"log/{m.pk}/"):
            r = self.client.get(PANEL + page)
            self.assertEqual(r.context["rows"][0]["photos"], [first, *more])
            self.assertContains(r, f"photos/{more[1].pk}/small/")
            self.assertNotContains(r, f"photos/{other.pk}/")

    def test_photo_and_its_words_are_apart(self):
        """카톡처럼 사진은 따로, 함께 쓴 글은 그 아래 꼬리 없는 말풍선에. 사진만 온 글은 사진만."""
        for i, text in enumerate(("안부장 이게 뭐야?", "사진을 보냈습니다.", "사진 3장을 보냈습니다")):
            photo = Photo.objects.create(room=self.room, client_id=f"s{i}", file=f"s{i}.jpg")
            self.add(text, "logged", photo=photo)
        rows = self.client.get(PANEL + f"room/{self.room.pk}/").context["rows"]
        self.assertEqual([row["part"] for row in rows], ["p", "", "p", "p"])
        self.assertEqual([row["first"] for row in rows], [True, False, False, False])

    def test_youtube_card(self):
        """유튜브 주소가 든 글 아래에 첫 영상의 카드 하나. 글은 남이 쓴 것이라 태그가 되지 않는다."""
        good = [
            "https://www.youtube.com/watch?v=vid00000001&t=3", "https://youtu.be/vid00000001?si=x", "보세요 (https://m.youtube.com/watch?v=vid00000001).",
            "https://www.youtube.com/shorts/vid00000001", "https://a.kr https://youtu.be/vid00000001\nhttps://youtu.be/vid00000002",
            '<img src=x onerror=alert(1)> https://youtu.be/vid00000001?a="><script>alert(1)</script>', "https://youtu.be/vid00000001?a='onclick='x",
        ]
        bad = ["주소 없음", "https://youtu.be/short", "https://evil.kr/watch?v=vid00000001", "https://www.youtube.com/@who", "javascript:https",
               "https://youtube.com.evil.kr/watch?v=vid00000001", 'https://youtu.be/vid0000"001']
        for text in good + bad:
            m = self.add(text, "logged", room=self.group)
            r = self.client.get(PANEL + f"room/{self.group.pk}/")
            html = r.content.decode().split('class="chat"')[1].split("<dialog")[0]
            with self.subTest(text):
                self.assertEqual([row["part"] for row in r.context["rows"]], [""] if text in bad else ["v"] if text in good[:2] + good[3:4] else ["", "v"])
                self.assertEqual(html.count("https://i.ytimg.com/vi/vid00000001/mqdefault.jpg"), int(text in good))
                self.assertNotIn("vid00000002/mqdefault", html)
                self.assertNotIn("<script>alert", html)
                self.assertNotIn("<img src=x", html)
                for tag in re.findall(r'<a class="bubble pic card"[^>]*>', html):
                    self.assertRegex(tag, r'^<a class="bubble pic card" href="https://[^"<>\']+" target="_blank" rel="noopener noreferrer">$')
                self.assertNotContains(self.client.get(PANEL + f"log/{m.pk}/"), "ytimg")
            m.delete()
        self.add("https://youtu.be/vid00000001", "limited", room=self.group)
        [row] = self.client.get(PANEL + f"room/{self.group.pk}/").context["rows"]
        self.assertEqual((row["first"], row["clock"], row["kind"], row["note"]), (True, True, "", Message.objects.latest("pk").status_text))
        self.add("영상 추천해 줘", reply="1. 전정\nhttps://youtu.be/vid00000001")
        rows = self.client.get(PANEL + f"room/{self.room.pk}/").context["rows"]
        self.assertEqual([(row["part"], row["first"], row["clock"]) for row in rows], [("", True, True), ("a", True, False), ("av", False, True)])

    def test_answer_sent_in_pieces(self):
        """영상마다 나눠 보낸 답은 말풍선도 나뉘고 저마다 카드가 붙는다. 꼬리는 처음, 시각과 근거는 끝에만."""
        picks = [(videos.Video(f"vid0000000{n}", f"영상 {n}", "채널"), "까닭") for n in (1, 2)]
        parts = videos.written("전정", picks)
        m = self.add("찾아 줘", reply="\n\n".join(parts), source_note="근거: 유튜브", timings={"videos": {"sizes": [len(p) for p in parts]}})
        r = self.client.get(PANEL + f"room/{self.room.pk}/")
        rows = r.context["rows"][1:]
        self.assertEqual([row["part"] for row in rows], ["a", "av", "a1", "a1v"])
        self.assertEqual([row["card"] and row["card"]["id"] for row in rows], [None, "vid00000001", None, "vid00000002"])
        self.assertEqual([row["first"] for row in rows], [True, False, False, False])
        self.assertEqual([row["clock"] for row in rows], [False, False, False, True])
        self.assertContains(r, "근거: 유튜브", 1)
        self.assertContains(r, f'data-row="{m.pk}a1v"')
        Message.objects.filter(pk=m.pk).update(timings={})
        rows = self.client.get(PANEL + f"room/{self.room.pk}/").context["rows"]
        self.assertEqual([row["part"] for row in rows], ["", "a", "av"])

    def test_video_title(self):
        cache.clear()
        self.addCleanup(cache.clear)
        url = f"{PANEL}video/vid00000001/"
        with patch("anbujang.videos._check", return_value=videos.Video("vid00000001", "전정 <b>방법</b>", "채널")) as asked:
            for c in (Client(), self.plain):
                self.assertEqual(c.get(url).status_code, 302)
            for odd in ("short", "vid0000000001", "vid0000000%27"):
                self.assertEqual(self.client.get(f"{PANEL}video/{odd}/").status_code, 404)
            asked.assert_not_called()
            for _ in range(2):
                self.assertEqual(self.client.get(url).json(), {"title": "전정 <b>방법</b>"})
            asked.assert_called_once()
            self.add("https://youtu.be/vid00000001", "logged")
            r = self.client.get(PANEL + f"room/{self.room.pk}/")
            self.assertContains(r, "<strong>전정 &lt;b&gt;방법&lt;/b&gt;</strong>")
            asked.assert_called_once()  # 대화창을 여는 동안에는 유튜브에 묻지 않는다
        with patch("anbujang.videos._check", return_value=None) as asked:
            for _ in range(2):
                self.assertEqual(self.client.get(f"{PANEL}video/vid00000009/").json(), {"title": ""})
            asked.assert_called_once()

    def send(self, text="모임은 세 시입니다", status="sent", room=None, at=None, **kw):
        """대표님 지시로 방에 보낸 글. 시키신 방은 그 글을 보낸 방과 다르다."""
        desk, _ = Room.objects.get_or_create(name="시키는 방")
        m = self.add("보내 줘", room=desk)
        return Outbound.objects.create(**{
            "owner_room": desk, "ordered_by": m, "confirmed_by": m, "target": room or self.room, "target_name": "방",
            "text": text, "status": status, "confirmed_at": at or timezone.now(), **kw,
        })

    def test_room_with_only_sent_talk(self):
        """받은 글이 없어도 보낸 글이 보인다. 승낙하지 않으신 글은 보이지 않는다."""
        for room in (self.room, self.group):
            url = f"{PANEL}room/{room.pk}/"
            for status in ("choosing", "draft", "cancelled"):
                self.send("보이면 안 되는 글", status, room, confirmed_at=None, confirmed_by=None)
            self.assertContains(self.client.get(url), "아직 대화가 없습니다")
            self.assertEqual(self.client.get(url + "days/").json()["days"], [])
            row = self.send("처음 <b>뵙겠습니다</b>", room=room)
            for query in ("", "?show=all", "?show=answered", f"?day={timezone.localdate()}"):
                r = self.client.get(url + query)
                with self.subTest(room=room, query=query):
                    self.assertEqual([(x["side"], x["who"], x["first"], x["clock"], x["note"]) for x in r.context["rows"]],
                                     [("left", "안부장", True, True, "대표님 지시")])
                    self.assertContains(r, "처음 &lt;b&gt;뵙겠습니다&lt;/b&gt;", 1)
                    self.assertContains(r, f'class="line left first bot" data-row="o{row.pk}a"')
                    for text in ("아직 대화가 없습니다", "보이면 안 되는 글", '<div class="bubble wait', '<p class="more"'):
                        self.assertNotContains(r, text)
            for show in ("all", "answered"):
                self.assertEqual(self.client.get(f"{url}days/?show={show}").json()["days"], [timezone.localdate().isoformat()])

    def test_unsent_talk_never_looks_sent(self):
        now, url = timezone.now(), f"{PANEL}room/{self.room.pk}/"
        for status, ago, want in (
            ("failed", 0, "<strong>보내지 못함</strong>"), ("unknown", 0, "<strong>나갔는지 모름</strong>"), ("handed", 0, "보내는 중"),
            ("handed", 10, "<strong>나갔는지 모름</strong>"),  # 결과가 끝내 오지 않은 글
        ):
            row = self.send("이것 보세요 https://youtu.be/vid00000001", status, at=now - timedelta(minutes=ago))
            r = self.client.get(url)
            with self.subTest(status, ago=ago):
                self.assertContains(r, '<div class="bubble wait">')
                self.assertContains(r, f'<span class="source">{want}</span>')
                self.assertNotContains(r, "ytimg")  # 카드까지 있으면 나간 글처럼 보인다
            row.delete()
        self.send("이것 보세요 https://youtu.be/vid00000001")
        self.send("https://youtu.be/vid00000002", at=now + timedelta(minutes=1))
        r = self.client.get(url)
        self.assertEqual([(x["part"], x["note"]) for x in r.context["rows"]], [("a", "대표님 지시"), ("av", ""), ("av", "대표님 지시")])
        keys = re.findall(r'data-row="(o[^"]+)"', r.content.decode())
        self.assertEqual(len(set(keys)), 3)  # 겹치면 이어 붙일 때 빠진다
        self.assertNotContains(r, '<div class="bubble wait')

    def test_sent_talk_stands_in_time(self):
        """받은 글, 답, 보낸 글이 시각 차례로. 같은 분의 안부장 글은 한 묶음이다."""
        start = timezone.now().replace(second=0, microsecond=0) - timedelta(hours=1)
        for room in (self.room, self.group):
            first, last = self.add("물음", reply="답", room=room), self.add("고맙습니다", "logged", room=room)
            Message.objects.filter(pk=first.pk).update(sent_at=start, received_at=start, replied_at=start + timedelta(seconds=5))
            Message.objects.filter(pk=last.pk).update(sent_at=start + timedelta(minutes=5))
            self.send("알림", room=room, at=start + timedelta(seconds=30))
            self.send("다른 방 글", room=Room.objects.create(name=f"{room} 옆방"), at=start)
            rows = self.client.get(f"{PANEL}room/{room.pk}/").context["rows"]
            self.assertEqual([x["key"] for x in rows], [f"{first.pk}", f"{first.pk}a", f"o{Outbound.objects.get(text='알림', target=room).pk}a", f"{last.pk}"])
            self.assertEqual([(x["first"], x["clock"]) for x in rows], [(True, True), (True, False), (False, True), (True, True)])

    def test_sent_talk_is_never_lost_or_doubled(self):
        """이어 가져올 때 보낸 글이 어느 경계에 걸려도, 같은 때의 글이 여럿이어도 한 번씩만 나온다."""
        noon = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=5)
        for room in (self.room, self.group):
            want = []
            for i, kind in enumerate("oommmoomoomo"):  # 셋씩 같은 때. 같은 때면 받은 글이 먼저다
                at = noon + timedelta(days=i // 3)
                if kind == "o":
                    m = self.send(f"{i}", room=room, at=at)
                else:
                    m = self.add(f"{i}", "logged" if i == 3 else "done", room=room)
                    Message.objects.filter(pk=m.pk).update(sent_at=at, received_at=at)
                want.append((i // 3, kind == "o", f"{i}"))
            want = [text for *_, text in sorted(want, key=lambda x: (x[0], x[1], int(x[2])))]
            for size in (1, 2, 4, 5, 11, 12):
                with self.subTest(room=room, size=size), patch("anbujang.panel.ROOM_TALKS", size):
                    for show, texts in (("all", want), ("answered", [t for t in want if t != "3"])):
                        self.assertEqual(self.scroll(room, "older", f"?show={show}"), texts)
                        self.assertEqual(self.scroll(room, "newer", f"?show={show}&day=2020-01-01"), texts)
                        day = (noon + timedelta(days=1)).date().isoformat()
                        after = self.scroll(room, "newer", f"?show={show}&day={day}")
                        self.assertEqual(after, [t for t in texts if int(t) > 2])
                        page = self.client.get(f"{PANEL}room/{room.pk}/?show={show}&day={day}").context
                        self.assertTrue(page["older"])
                        self.assertEqual(self.scroll(room, "older", f"?show={show}&before={page['first']}") + after, texts)
            days = self.client.get(f"{PANEL}room/{room.pk}/days/").json()["days"]
            self.assertEqual(days, [(noon + timedelta(days=n)).date().isoformat() for n in range(4)])
        draft = self.send("초안", "draft", confirmed_at=None, confirmed_by=None)
        for query in ("before=o0", "after=o", "before=oo1", "after=o" + "9" * 40, f"before=o{draft.pk}"):
            self.assertEqual(self.client.get(f"{PANEL}room/{self.room.pk}/?{query}").status_code, 404, query)

    def scroll(self, room, side, query):
        """화면처럼 단추의 주소를 따라 한쪽 끝까지 가져온 글"""
        got = []
        while True:
            r = self.client.get(f"{PANEL}room/{room.pk}/{query}")
            texts = [m.text for m in r.context["talks"]]
            got = texts + got if side == "older" else got + texts
            more = re.search(rf'data-{side} role="status"><a class="b" href="[^"]*(\?[^"]*)"', r.content.decode())
            self.assertEqual(bool(more), r.context[side])
            if not more:
                return got
            query = unescape(more[1])

    def test_photo_list_is_in_settings(self):
        r = self.client.get(f"{PANEL}photos/")
        self.assertContains(r, "아직 받은 사진이 없습니다")
        self.assertContains(r, 'aria-current="true"><strong>받은 사진</strong>')

    def test_chat_marks(self):
        """답이 없는 까닭과 하루가 바뀐 줄, 눌러야 보이는 기록"""
        old = self.add("어제 글", reply="답", source_note="근거: 기본서", input_tokens=1234, output_tokens=5)
        self.move(old, sent_at=-24 * 60, received_at=-24 * 60)
        self.add("못 받음", "failed")
        self.add("기다림", "pending")
        self.add("안 부름", "skipped")
        r = self.client.get(PANEL + f"room/{self.room.pk}/?show=all")
        for text in ("근거: 기본서", "답을 가져오지 못했습니다", "아직 답을 만드는 중입니다", "<b>부른 것이 아니라 답 안 함</b>"):
            self.assertContains(r, text)
        self.assertEqual(sum(row["new_day"] for row in r.context["rows"]), 2)
        self.assertNotContains(r, "1,234")
        self.assertContains(self.client.get(PANEL + f"log/{old.pk}/"), "보낸 것 1,234, 받은 것 5")


class PrettyTests(SimpleTestCase):
    """받은 글을 꾸민 HTML. 글자는 그대로이고, 글 속의 태그는 태그가 되지 않는다."""

    def plain(self, html):
        """화면에 보이는 글자"""
        return unescape(strip_tags(html.replace("</div><div", "</div>\n<div").replace("\n</div>", "</div>")))

    def test_keeps_every_letter(self):
        for text in (
            "1. 솔나방\n- 먹는 나무: 소나무\n\n방제: 1월 5일(화) 오후 3시까지, 3만 5천원\n① 하나\n  - 안쪽",
            "a < b && c > d \"따옴표\" '하나' &amp;", "https://a.kr/?x=1&y=2), 끝", "", "  앞 빈칸", "끝 줄\n",
        ):
            for answer in (False, True):
                with self.subTest(text, answer=answer):
                    self.assertEqual(self.plain(pretty.dress(text, answer)), text)

    def test_text_never_becomes_a_tag(self):
        bad = [
            "<script>alert(1)</script>", '"><img src=x onerror=alert(1)>', "javascript:alert(1)", "JAVASCRIPT://a.kr/%0aalert(1)",
            'https://a.kr/"onmouseover="alert(1)', "https://a.kr/'onclick='x", "https://a.kr/<script>x</script>",
            "1. <b>제목</b>\n내용", "- <i>목록</i>: 값", "<u>라벨</u>: 값", "data:text/html,<script>1</script>", "1월 5일<svg onload=x>까지",
            "https://a.kr/&quot;onclick=x", "[<script>x</script>]",
        ]
        allowed = re.compile(
            r'</?(?:div|span|b|a)>|<div class="(?:gap|head|li)">|<span class="item2">|<b class="(?:label|key|hot)">'
            r'|<a href="https?://[^"<>\']+" target="_blank" rel="noopener noreferrer">'
        )
        for text in bad:
            for answer in (False, True):
                with self.subTest(text, answer=answer):
                    html = pretty.dress(text, answer)
                    self.assertNotRegex(allowed.sub("", html), r"[<>\"']")
                    self.assertEqual(self.plain(html), text)

    def test_links(self):
        html = pretty.dress("보기 (https://a.kr/b?c=1&d=2). http://가.한국/나 ftp://x.kr www.b.kr")
        self.assertIn('<a href="https://a.kr/b?c=1&amp;d=2" target="_blank" rel="noopener noreferrer">', html)
        self.assertEqual(html.count("<a "), 2)

    def test_marks(self):
        def marks(text):
            return re.findall(r'<b class="(key|hot)">(.*?)</b>', pretty.dress(text))

        self.assertEqual(marks("1월 5일(화) 오후 3시에 봬요"), [("key", "1월 5일(화) 오후 3시")])
        self.assertEqual(marks("신청은 금요일까지, 참가비 3만 원"), [("hot", "신청"), ("hot", "금요일까지"), ("key", "3만 원")])
        self.assertEqual(marks("1월 11일~1월 22일 오후 6시까지"), [("hot", "1월 11일~1월 22일 오후 6시까지")])
        self.assertEqual(marks("14:00~16:00"), [("key", "14:00~16:00")])
        self.assertEqual(marks("10,000원 / 2만5천원"), [("key", "10,000원"), ("key", "2만5천원")])
        for text in ("인공지능 3시간 강의", "3월 중순에서 4월 초", "원인 2원소", "5시기 100시도", "네 좋습니다", "저 신청할게요", "공지 봤어요"):
            self.assertEqual(marks(text), [], text)
        self.assertEqual(len(marks(" ".join(f"1월 {d}일" for d in range(1, 29)))), pretty.MAX_MARKS)

    def test_answer_shape(self):
        html = pretty.dress("1. 솔나방\n- 먹는 나무: 소나무\n방제:\n물을 줍니다.\n\n1. 물 주기\n2. 가지치기", answer=True)
        self.assertEqual(re.findall(r'class="head">(.*?)<', html), ["1. 솔나방", "방제:"])
        self.assertEqual(html.count('class="li"'), 3)
        self.assertIn('<b class="label">먹는 나무:</b>', html)
        self.assertNotIn("head", pretty.dress("1. 솔나방\n내용"))
        self.assertIn('<b class="label">장소:</b>', pretty.dress("장소: 수목원"))
        self.assertNotIn("label", pretty.dress("철수: 안녕"))

    def test_kinds(self):
        for text, want in (
            ("[공지] 1월 모임", "공지"), ("필독 부탁드려요", "공지"), ("정기 모임 안내\n일시: 1월 5일 3시", "공지"), ("모임을 안내드립니다", "공지"),
            ("신청은 금요일까지 받습니다", "신청·마감"), ("1월 9일 오후 2시 수목원", "일정"), ("교재입니다 https://a.kr", "자료"), ("정리본.pdf", "자료"),
            ("공지 봤어?", ""), ("공지 봤어요", ""), ("인공지능 배워요", ""), ("내일 봬요", ""), ("신청 언제까지예요?", ""), ("안내 데스크 앞이에요", ""), ("ㅋㅋ", ""), ("", ""),
        ):
            self.assertEqual(pretty.kind(text), want, text)

    def test_long_text_is_quick(self):
        for piece in ("1", "1,", "가", " ", "- ", "1월 ", "https://", "가 안내", ":", "가:", "(", "오후 ", "<", "\n", "1.\n", "공지"):
            text = piece * (30000 // len(piece))
            start = time.perf_counter()
            pretty.dress(text, answer=True)
            pretty.kind(text)
            self.assertLess(time.perf_counter() - start, 2, piece)
