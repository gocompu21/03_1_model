"""방 번호: 이름이 바뀌어도 같은 방으로, 이름만 같으면 다른 방으로"""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone

from . import gemini, outbound, router, rooms
from .models import Memory, Message, Outbound, Photo, Room, RoomName, Setting

KEY = "unit-test-key"
OWNER = "대표님방"
A, B, C = "a" * 64, "b" * 64, "c" * 64
PANEL = "/dashboard/anbujang/"


@override_settings(ANBUJANG_KEY=KEY, ANBUJANG_MODEL="fake-model", ANBUJANG_ROUTER_MODEL="fake-lite")
class RoomNumberTests(TestCase):
    def setUp(self):
        self.owner = Room.objects.create(name=OWNER, reply_allowed=True)
        self.group = Room.objects.create(name="옛이름", is_group=True, reply_allowed=True)
        Setting.objects.update_or_create(pk=1, defaults={"owner_room": self.owner, "notify_room": self.owner})
        for name in ("router.decide", "gemini.ask", "memory.threading.Timer"):
            patcher = patch(f"anbujang.{name}")
            setattr(self, name.split(".")[1], patcher.start())
            self.addCleanup(patcher.stop)
        self.ask.return_value = gemini.Answer("네, 그렇습니다.", 10, 5)
        self.decide.return_value = router.Decision({"talk": {}}, 1, 5, 2)
        self.start = timezone.now() - timedelta(hours=1)
        self.n = 0

    def ms(self, minutes):
        return int((self.start + timedelta(minutes=minutes)).timestamp() * 1000)

    def post(self, path, body):
        return self.client.post(f"/api/anbujang/{path}/", json.dumps(body), content_type="application/json",
                                headers={"X-Anbujang-Key": KEY})

    def item(self, name, number=None, minutes=0, group=True, sender="박철수", text="안부장 안녕"):
        self.n += 1
        return {"client_id": f"m{self.n}", "room": name, "sender": sender if group else name, "text": text,
                "sent_at": self.ms(minutes), "is_group": group, **({"room_id": number} if number else {})}

    def say(self, *args, **kw):
        Message.objects.update(started_at=self.start)  # 1분 10건에 걸리지 않게
        return self.post("messages", self.item(*args, **kw))

    def seen(self, *items):
        r = self.post("rooms/seen", {"rooms": [
            {"name": n, "is_group": g, "room_id": i, "seen_at": self.ms(m)} for n, g, i, m in items
        ]})
        self.assertEqual(r.status_code, 200)
        return r.json()

    def boss(self):
        self.client.force_login(get_user_model().objects.create_user("boss", password="x", is_staff=True))

    def test_renamed_room_is_the_same_room(self):
        Memory.objects.create(room=self.group, text="기억")
        self.assertEqual(self.say("옛이름", A).status_code, 200)
        self.assertEqual(self.say("새이름", A, 10).status_code, 200)
        self.group.refresh_from_db()
        self.assertEqual((self.group.name, self.group.phone_id, self.group.mode), ("새이름", A, "answer"))
        self.assertEqual((self.group.messages.count(), self.group.memories.count(), Room.objects.count()), (2, 1, 2))
        old = RoomName.objects.get()
        self.assertEqual((old.name, int(old.until.timestamp() * 1000)), ("옛이름", self.ms(10)))
        listed = self.client.get("/api/anbujang/rooms/", headers={"X-Anbujang-Key": KEY}).json()["rooms"]
        self.assertIn({"name": "새이름", "is_group": True, "room_id": A, "enabled": True, "log_only": False}, listed)
        self.assertIn({"name": OWNER, "is_group": False, "enabled": True, "log_only": False}, listed)
        self.boss()
        r = self.client.get(f"{PANEL}room/{self.group.pk}/")
        self.assertContains(r, "까지의 이름: 옛이름")

    def test_state_survives_in_every_mode_and_address(self):
        for mode in ("answer", "log", "off"):
            with self.subTest(mode):
                Room.objects.filter(pk=self.group.pk).update(
                    name="옛이름", phone_id=A, name_at=None, reply_allowed=mode == "answer", log_only=mode == "log")
                # 꺼진 방의 글은 받지 않아도 이름은 따라간다
                self.assertEqual(self.say("새이름", A, 5).status_code, 200 if mode == "answer" else 403)
                r = self.seen(("더새이름", True, A, 20))
                self.assertEqual(r["added"], [])
                self.group.refresh_from_db()
                self.assertEqual((self.group.name, self.group.mode), ("더새이름", mode))
        self.assertEqual(Room.objects.count(), 2)

    def test_late_old_messages_do_not_bring_the_old_name_back(self):
        self.say("옛이름", A)
        batch = [self.item("옛이름", A, 1), self.item("새이름", A, 10), self.item("옛이름", A, 2), self.item("옛이름", A, 9)]
        r = self.post("log", {"messages": batch}).json()
        self.assertEqual((r["saved"], r["rejected"]), (4, []))
        self.assertEqual(Room.objects.get(phone_id=A).name, "새이름")
        self.post("log", {"messages": [self.item("옛이름", A, 5)]})
        self.seen(("옛이름", True, A, 6))
        self.post("rooms/seen", {"rooms": [{"name": "옛이름", "is_group": True, "room_id": A}]})  # seen_at 없음
        self.assertEqual(Room.objects.get(phone_id=A).name, "새이름")
        self.assertEqual(RoomName.objects.count(), 1)
        # 이름을 되돌렸으면 그 뒤에 늦게 온 중간 이름을 따르지 않는다
        self.post("log", {"messages": [self.item("옛이름", A, 11), self.item("옛이름", A, 30), self.item("새이름", A, 20)]})
        self.assertEqual(Room.objects.get(phone_id=A).name, "옛이름")
        # 앞날로 적힌 시각이 그 뒤의 이름을 막지 않는다
        self.say("앞날", A, 60 * 24 * 30)
        Room.objects.update(name_at=timezone.now() - timedelta(seconds=1))
        self.say("지금", A, 61)
        self.assertEqual(Room.objects.get(phone_id=A).name, "지금")

    def test_same_name_with_another_number_is_another_room(self):
        self.say("옛이름", A)
        self.assertEqual(self.say("옛이름", B).status_code, 403)
        self.assertEqual(self.post("log", {"messages": [self.item("옛이름", B)]}).json()["saved"], 0)
        r = self.seen(("옛이름", True, B, 1))
        self.assertEqual(r["added"], [{"name": "옛이름", "is_group": True, "room_id": B}])
        self.assertEqual(self.seen(("옛이름", True, B, 1))["added"], r["added"])
        other = Room.objects.get(phone_id=B)
        self.assertEqual((other.mode, other.is_new), ("off", True))
        self.assertEqual(self.say("옛이름", B).status_code, 403)
        self.assertEqual(self.say("옛이름", A).status_code, 200)
        # 번호를 모르는 글은 둘 중 어느 방인지 고르지 않고, 새로 만들지도 않는다
        self.assertEqual(self.say("옛이름").status_code, 403)
        self.seen(("옛이름", True, None, 1))
        self.assertEqual(Room.objects.filter(name="옛이름").count(), 2)

    def test_nobody_becomes_the_owner_by_name(self):
        self.assertEqual(self.say(OWNER, A, group=False).status_code, 200)
        friend = Room.objects.create(name="친구", reply_allowed=True, phone_id=B)
        send = router.Decision({"send_message": {"rooms": ["옛이름"], "draft": "안녕"}}, 1, 5, 2)
        self.decide.return_value = send
        for number, status in ((B, 200), (C, 403), (None, 403)):  # 이름을 바꾼 친구, 모르는 사람, 번호 없음
            with self.subTest(number):
                self.decide.reset_mock()
                self.assertEqual(self.say(OWNER, number, 5, group=False).status_code, status)
                if status == 200:
                    self.assertFalse(self.decide.call_args.kwargs["is_owner"])
                    self.assertEqual(self.ask.call_args.kwargs["name"], OWNER)
        friend.refresh_from_db()
        self.assertEqual(friend.name, OWNER)
        self.assertEqual((Outbound.objects.count(), Setting.load().owner_room_id), (0, self.owner.pk))
        # 대표님이 이름을 바꾸셔도 대표님 방이다
        self.say("새대표", A, 6, group=False)
        self.assertTrue(self.decide.call_args.kwargs["is_owner"])
        setting = Setting.load()
        self.assertEqual((setting.owner_room.name, setting.notify_now.name), ("새대표", "새대표"))

    def test_kind_must_match_too(self):
        self.say(OWNER, A, group=False)
        self.assertEqual(self.say(OWNER, A, 5, sender=OWNER).status_code, 403)
        self.assertEqual(self.seen(("딴이름", True, A, 9))["added"], [])
        self.owner.refresh_from_db()
        self.assertEqual((self.owner.name, self.owner.is_group, Room.objects.count()), (OWNER, False, 2))

    def test_direct_room_from_someone_else_changes_nothing(self):
        r = self.post("messages", {**self.item(OWNER, A, group=False), "sender": "딴사람"})
        self.assertEqual(r.status_code, 403)
        self.owner.refresh_from_db()
        self.assertIsNone(self.owner.phone_id)

    def test_old_app_keeps_working(self):
        self.assertEqual(self.say("옛이름").status_code, 200)
        self.say("옛이름", A)
        self.assertEqual(self.say("옛이름").status_code, 200)
        self.assertEqual(self.say("새이름").status_code, 403)
        self.assertEqual(self.seen(("새이름", True, None, 0))["added"], [{"name": "새이름", "is_group": True}])

    def test_number_sticks_once(self):
        self.say("옛이름", A)
        self.say("옛이름", B)
        self.assertEqual(Room.objects.get(pk=self.group.pk).phone_id, A)
        # 번호가 있는 방이 번호 없는 방의 이름으로 바뀌어도 둘은 그대로다
        plain = Room.objects.create(name="빈방", is_group=True)
        self.say("빈방", A, 5)
        self.assertEqual(set(Room.objects.filter(name="빈방").values_list("pk", "phone_id")), {(plain.pk, None), (self.group.pk, A)})
        with self.assertRaises(IntegrityError):
            Room.objects.create(name="빈방", is_group=True)

    def test_hidden_room_stays_hidden(self):
        Room.objects.filter(pk=self.group.pk).update(reply_allowed=False, deleted_at=timezone.now(), phone_id=A, auto_added=True)
        self.assertEqual(self.seen(("새이름", True, A, 1))["added"], [])
        self.group.refresh_from_db()
        self.assertEqual((self.group.name, bool(self.group.deleted_at)), ("새이름", True))

    def test_bad_numbers(self):
        for bad in ("", "A" * 64, "a" * 63, "a" * 64 + "\n", 3, [], "123456789_123456789012345"):
            with self.subTest(bad=bad):
                for path in ("messages", "photos"):
                    r = self.post(path, {**self.item("옛이름"), "room_id": bad})
                    self.assertEqual((r.status_code, r.json()["error"]), (400, "invalid_room_id"))
                item = {**self.item("옛이름"), "room_id": bad}
                self.assertEqual(self.post("log", {"messages": [item]}).json()["rejected"], [item["client_id"]])
                self.post("rooms/seen", {"rooms": [{"name": "이상한방", "is_group": True, "room_id": bad}]})
        for at in ("x", True, -(10 ** 30), 10 ** 30):
            self.post("rooms/seen", {"rooms": [{"name": "방", "is_group": True, "room_id": C, "seen_at": at}]})
        self.assertFalse(Room.objects.filter(name="이상한방").exists())
        self.assertIsNone(Room.objects.get(phone_id=C).name_at)

    def test_photo_follows_the_number(self):
        Room.objects.filter(pk=self.group.pk).update(phone_id=A)
        with patch("anbujang.views._photo_bytes", return_value=b"x"), patch("anbujang.photos.store") as store:
            store.return_value = Photo.objects.create(room=self.group, client_id="p")
            r = self.post("photos", {**self.item("새이름", A, 3), "image": {"client_id": "p1", "mime": "image/jpeg", "data": "x"}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(store.call_args.args[0].pk, self.group.pk)
        self.group.refresh_from_db()
        self.assertEqual(self.group.name, "새이름")

    def test_sending_carries_the_number(self):
        self.say("옛이름", A)
        Room.objects.create(name="옛이름", is_group=True, phone_id=B, is_new=True)
        self.decide.return_value = router.Decision({"send_message": {"rooms": ["옛이름"], "draft": "안녕"}}, 1, 5, 2)
        self.say(OWNER, C, 50, group=False)
        outbound_row = Outbound.objects.get()
        self.assertEqual(outbound_row.target_id, self.group.pk)
        # 확인하시기 전에 이름이 바뀌면 바뀐 이름으로 다시 여쭌다
        self.say("새이름", A, 51)
        r = self.say(OWNER, C, 120, group=False, text="응").json()
        self.assertIn("[새이름] 단톡방에 이렇게 보낼까요?", r["reply"])
        send = self.say(OWNER, C, 120, group=False, text="응").json()["send"]
        self.assertEqual((send["room"], send["room_id"]), ("새이름", A))

    def test_same_names_are_told_apart_when_choosing(self):
        for number, hours in ((A, 1), (B, 30)):
            Room.objects.create(name="쌍둥이", is_group=True, reply_allowed=True, phone_id=number,
                                last_seen_at=timezone.now() - timedelta(hours=hours))
        self.decide.return_value = router.Decision({"send_message": {"rooms": ["쌍둥이"], "draft": "안녕"}}, 1, 5, 2)
        reply = self.say(OWNER, group=False).json()["reply"]
        self.assertEqual(reply.count("(마지막 알림"), 2)
        self.assertEqual(Outbound.objects.get().status, outbound.Status.CHOOSING)

    def new_phone(self):
        self.say("옛이름", A)
        self.say(OWNER, B, group=False)
        self.seen(("옛이름", True, "d" * 64, 20), (OWNER, False, "e" * 64, 20), ("처음", True, "f" * 64, 20))
        self.boss()
        return Room.objects.get(phone_id="d" * 64), Room.objects.get(phone_id="e" * 64)

    def test_join_after_a_new_phone(self):
        group, owner = self.new_phone()
        r = self.client.get(PANEL + "settings/moved/")
        self.assertEqual([(a.pk, b.pk) for a, b in r.context["same_rooms"]], [(group.pk, self.group.pk)])  # 대표님 방은 뺀다
        self.assertContains(self.client.get(f"{PANEL}room/{group.pk}/"), "이름이 같은 방이 또 있습니다")
        self.assertEqual(self.say("옛이름", "d" * 64, 21).status_code, 403)
        self.client.post(PANEL + "rooms/join/", {"pair": [f"{group.pk}-{self.group.pk}"]})
        self.client.post(PANEL + "rooms/join/", {"new": owner.pk, "old": self.owner.pk})
        self.assertEqual(self.say("옛이름", "d" * 64, 22).status_code, 200)
        self.assertEqual(self.say("옛이름", A, 22).status_code, 403)
        self.say(OWNER, "e" * 64, 22, group=False)
        self.assertTrue(self.decide.call_args.kwargs["is_owner"])
        self.assertEqual((Room.objects.count(), self.group.messages.count()), (3, 2))

    def test_join_a_renamed_room(self):
        self.new_phone()
        new = Room.objects.get(phone_id="f" * 64)
        self.client.post(PANEL + "rooms/join/", {"new": new.pk, "old": self.group.pk})
        self.group.refresh_from_db()
        self.assertEqual((self.group.name, self.group.phone_id, self.group.mode), ("처음", "f" * 64, "answer"))
        self.assertEqual(self.group.old_names.get().name, "옛이름")

    def test_join_refuses(self):
        group, owner = self.new_phone()
        talked = Room.objects.create(name="말한방", is_group=True, is_new=True, phone_id="9" * 64)
        Message.objects.create(room=talked, client_id="t", sender="a", text="b", sent_at=self.start, started_at=self.start)
        before = list(Room.objects.order_by("pk").values())
        for new, old in ((group.pk, self.owner.pk), (self.group.pk, group.pk), (group.pk, group.pk), (group.pk, 99999),
                         (talked.pk, self.group.pk), (group.pk, Room.objects.get(phone_id="f" * 64).pk), ("x", "y"), ("", "")):
            with self.subTest(new=new, old=old):
                r = self.client.post(PANEL + "rooms/join/", {"new": new, "old": old}, follow=True)
                self.assertContains(r, "잇지 않은 방이 있습니다")
        self.assertEqual(list(Room.objects.order_by("pk").values()), before)
        self.assertEqual(self.client.get(PANEL + "rooms/join/").status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post(PANEL + "rooms/join/", {"new": group.pk, "old": self.group.pk}).status_code, 302)
        self.assertIsNone(Room.objects.filter(pk=self.group.pk, phone_id="d" * 64).first())

    def test_mode_can_be_edited_while_another_room_has_the_name(self):
        group, _ = self.new_phone()
        url = f"{PANEL}rooms/{self.group.pk}/edit/"
        self.client.post(url, {"name": "옛이름", "is_group": "1", "mode": "log"})
        self.group.refresh_from_db()
        self.assertEqual(self.group.mode, "log")
        self.client.post(url, {"name": "처음", "is_group": "1", "mode": "log"})
        self.group.refresh_from_db()
        self.assertEqual(self.group.name, "옛이름")
        self.client.post(url, {"name": "손으로고침", "is_group": "1", "mode": "log"})
        self.assertEqual(self.group.old_names.get().name, "옛이름")

    def test_two_requests_claiming_at_once(self):
        real = Room.objects.filter(phone_id=None).named("옛이름", True)
        Room.objects.create(name="먼저", is_group=True, phone_id=B)
        with patch.object(type(Room.objects.all()), "named", return_value=real):
            self.assertEqual(rooms._claim("옛이름", True, B).name, "먼저")
        self.assertIsNone(Room.objects.get(pk=self.group.pk).phone_id)
