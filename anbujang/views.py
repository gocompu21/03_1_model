"""안부장 폰의 앱이 쓰는 주소.

POST /api/anbujang/messages/  카톡 글을 받아 답을 돌려준다
POST /api/anbujang/log/       답할 것이 아닌 글을 묶어 받아 저장만 한다
POST /api/anbujang/photos/    그 글의 사진을 받아 저장만 한다
POST /api/anbujang/sent/      다른 방에 보낸 결과를 받고 대표님께 드릴 말을 돌려준다
POST /api/anbujang/digest/    아침 정리를 물으러 온다. 보낼 것이 있으면 준다
GET  /api/anbujang/rooms/     방 목록을 준다
POST /api/anbujang/rooms/seen/  알림이 온 방을 알려 온다(꺼진 채로 등록)

다른 앱에 기대는 곳은 자료를 찾는 library.py 와 사진을 찾는 pictures.py 뿐이므로
나중에 서브도메인으로 떼어 낼 때 이 앱 폴더와 ANBUJANG_* 설정만 옮기면 된다.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from . import digest as digests, emoji, gemini, library, memory, outbound, photos, pictures, quiz, reading, rooms as known_rooms, router, title, usage, videos, watch
from .models import Memory, Message, Outbound, Photo, PhotoLink, QuizState, Room, Setting

try:
    import resource
except ImportError:  # 윈도
    resource = None

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1536 * 1024  # 1MB 사진을 base64 로 적은 길이와 글
MAX_SEEN_BODY_BYTES = 64 * 1024
MAX_SEEN_ROOMS = 50  # 한 번에 알려 오는 방
MAX_AUTO_ROOMS = 300  # 자동 등록하는 방 모두(숨긴 것 포함)
NEW_ROOM_FOR = timedelta(hours=1)  # 앱이 응답을 놓쳤을 때 다시 알려 주는 동안
MAX_TEXT_LENGTH = 2000
MAX_NAME_LENGTH = 100
MAX_LOG = 50  # 한 번에 저장하는 글
MAX_LOG_TEXT = 10000
RATE_LIMIT = 10  # 방마다 1분에 받는 건수
RATE_WINDOW = timedelta(minutes=1)
PHOTO_RATE_LIMIT = 30  # 방마다 1분에 새로 받는 사진. 하루 상한과 따로 센다
MAX_RUNNING = 2  # 워커 3개 중 하나는 늘 사이트 몫으로 남긴다
STALE_AFTER = timedelta(seconds=60)  # 이보다 오래된 '만드는 중'은 끊긴 것으로 본다
MAX_ATTEMPTS = 3  # 실패한 글 하나를 다시 물어보는 횟수
ANSWER_WITHIN = 28  # 초. 폰 앱은 30초까지 기다린다
GROUP_PHOTO_REPLY = "사진 링크는 1:1 방에서만 보내 드립니다."
SENDING = "카톡에 넘기는 중입니다."  # 대화 기록에만 남는다. 결과가 오면 바뀐다
GENERAL_NOTE = "studynamu 자료에는 없어 일반 지식으로 답한 것입니다."
MAX_SOURCES = 3
ASK_BACK = "기출문제를 드릴까요, 아니면 설명해 드릴까요?"
QUIZ_FAILED = "지금은 기출문제를 찾지 못했습니다. 잠시 뒤에 다시 말씀해 주세요."
LIMIT_REPLY = "오늘 답할 수 있는 양을 다 썼습니다. 내일 다시 불러 주세요."


class NotCalled(Exception):
    """단톡방에서 안부장에게 한 말이 아니거나, 그런지 판단하지 못한 글"""


class ApiError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def api(method):
    """앱이 부르는 주소. 방식과 키를 확인하고, 오류는 짧은 코드로만 돌려준다."""

    def decorator(view):
        @csrf_exempt
        @never_cache
        @wraps(view)
        def wrapper(request):
            try:
                if request.method != method:
                    raise ApiError(405, "method_not_allowed")
                _check_key(request)
                data = view(request)
            except ApiError as e:
                response = JsonResponse({"ok": False, "error": e.code}, status=e.status)
                if e.status == 405:
                    response["Allow"] = method
                return response
            except Exception as e:
                # 원문에는 글 내용이 섞일 수 있어 종류만 남긴다
                logger.error("anbujang: 처리 실패 (%s)", type(e).__name__)
                return JsonResponse({"ok": False, "error": "server_error"}, status=500)
            return JsonResponse(
                {"ok": True, **data}, json_dumps_params={"ensure_ascii": False}
            )

        return wrapper

    return decorator


@api("GET")
def rooms(request):
    return _room_list()


@api("POST")
def rooms_seen(request):
    items = _json_body(request, MAX_SEEN_BODY_BYTES).get("rooms")
    if not isinstance(items, list) or len(items) > MAX_SEEN_ROOMS:
        raise ApiError(400, "invalid_rooms")
    seen = []
    for item in items:
        if not isinstance(item, dict) or type(item.get("is_group")) is not bool:
            raise ApiError(400, "invalid_rooms")
        try:
            seen.append((_string(item, "name", MAX_NAME_LENGTH), item["is_group"], _room_id(item), _seen_at(item)))
        except ApiError:
            continue  # 이름 하나가 너무 길다고 나머지 방까지 버리지 않는다
    added = _remember(seen) if seen else []
    return {**_room_list(), "added": [_room_key(room) for room in added]}


def _remember(seen):
    """처음 보는 방은 꺼진 채로 넣고, 아는 방은 마지막 알림 시각만 바꾼다.

    알려 온 방 가운데 자동 등록된 지 1시간이 안 된 '새로 발견된 방'을 돌려준다.
    손으로 추가했다가 지운 방은 대화가 없었으면 새로 발견된 것으로 다시 올린다.
    앱이 응답을 못 받고 다시 물어도 빠지지 않는다. 두 번 알리지 않는 것은 앱이 맡는다.
    """
    with transaction.atomic():
        Setting.load()
        Setting.objects.select_for_update().get(pk=1)
        now = timezone.now()
        known, new = {}, {}
        for name, is_group, phone_id, at in sorted(seen, key=lambda item: item[3] or now):
            try:
                room = known_rooms.find(name, is_group, phone_id, at)
            except known_rooms.Unclear:
                continue
            if room:
                # 번호가 없는 방은 앱이 이름을 글자 그대로 비교하므로 온 그대로 둔다
                known[room.pk] = room.name if phone_id else name
            elif phone_id:
                new[phone_id] = (name, is_group, phone_id, at)
            else:
                new.setdefault((name.strip(), is_group), (name, is_group, None, None))
        Room.objects.filter(pk__in=known).update(last_seen_at=now)
        room_left = MAX_AUTO_ROOMS - Room.objects.filter(auto_added=True).count()
        for pk, name in known.items():
            if room_left <= 0:
                break
            room_left -= Room.objects.hidden().filter(
                pk=pk, auto_added=False, messages=None, photos=None
            ).update(
                name=name, deleted_at=None, reply_allowed=False, log_only=False, is_new=True, auto_added=True, created_at=now
            )
        Room.objects.bulk_create(
            [
                Room(
                    name=name,
                    is_group=is_group,
                    phone_id=phone_id,
                    name_at=min(at, now) if phone_id and at else None,
                    reply_allowed=False,
                    is_new=True,
                    auto_added=True,
                    last_seen_at=now,
                )
                for name, is_group, phone_id, at in list(new.values())[: max(room_left, 0)]
            ],
            ignore_conflicts=True,
        )
        fresh = Room.objects.active().filter(
            is_new=True, auto_added=True, created_at__gt=now - NEW_ROOM_FOR
        ).order_by("pk")
        names = {(name.strip(), is_group) for name, is_group, phone_id, _ in new.values() if not phone_id}
        return [
            room for room in fresh
            if room.pk in known or room.phone_id in new or (not room.phone_id and (room.name.strip(), room.is_group) in names)
        ]


def _millis(moment):
    return int(moment.timestamp() * 1000)


def _room_key(room):
    return {"name": room.name, "is_group": room.is_group, **({"room_id": room.phone_id} if room.phone_id else {})}


def _room_list():
    setting = Setting.load()
    notify, digest_at = setting.notify_now, digests.next_at(setting)
    return {
        "digest_at": digest_at and _millis(digest_at),
        "notify_room": _room_key(notify) if notify else None,
        "rooms": [
            {**_room_key(r), "enabled": r.reply_allowed, "log_only": r.log_only}
            for r in Room.objects.active().order_by("pk")
        ]
    }


@api("POST")
def messages(request):
    data = _parse(request)
    room = _allowed_room(data)
    jpeg = _photo_bytes(data["image"])
    photo = None
    if jpeg:
        # 답하기 전에 남긴다. 상한에 걸리거나 부른 글이 아니어도, 저장하지 못해도 할 일은 이어 간다
        try:
            photo = photos.store(room, data["image"]["client_id"], jpeg, data)
        except Exception as e:
            logger.error("anbujang: 사진 저장 실패 (%s)", type(e).__name__)
    message, needs_answer = _receive(room, data)
    photos.link(room, [message.client_id], photo)
    if needs_answer:
        _answer(message, jpeg)
        memory.summarize_later(message)
    send = outbound.handed(message)
    if send:
        # 결과는 앱이 알려 온 뒤 sent 가 말씀드린다. 응답을 놓쳐 다시 물어도 같은 id 다
        payload = outbound.payload(send)
        return {"reply": "", "skip": True, "message_id": message.pk, **({"send": payload} if payload else {})}
    if message.is_silent:
        return {"reply": "", "skip": True, "message_id": message.pk}
    # 영상이 여럿이면 나눠 보낼 글도 준다. 모르는 앱은 모두 합친 reply 를 보낸다
    parts = videos.replies(message)
    split = {"replies": parts} if parts and "\n\n".join(parts) == message.reply_text else {}
    return {"reply": message.reply_text, **split, "message_id": message.pk}


@api("POST")
def log(request):
    """답하기·기록만인 방의 글을 저장만 한다. 제미나이를 부르지 않고 상한에도 세지 않는다.

    하나가 잘못돼도 나머지는 저장한다. 저장하지 않은 글은 rejected 로 알려 앱이 다시 보내지 않게 한다.
    """
    items = _json_body(request, MAX_BODY_BYTES).get("messages")
    if not isinstance(items, list) or len(items) > MAX_LOG:
        raise ApiError(400, "invalid_messages")
    now = timezone.now()
    rows, rejected, rooms_known = {}, [], {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            client_id = _string(item, "client_id", 100)
        except ApiError:
            continue  # 무엇이라 돌려줄 이름이 없다
        try:
            data = _message_fields(item, MAX_LOG_TEXT)
            key = (data["room"], data["is_group"], data["sender"], data["room_id"])
            # 이름이 바뀌기 전과 뒤의 글이 섞여 온다. 같은 이름의 더 나중 글이면 그때까지 그 이름이었다
            room, until = rooms_known.get(key, (None, None))
            if room is None or (data["room_id"] and data["sent_at"] > until):
                room = _allowed_room(data, to_log=True)
                rooms_known[key] = room, data["sent_at"]
        except ApiError:
            rejected.append(client_id)
            continue
        rows.setdefault(client_id, Message(
            room=room, client_id=client_id, sender=data["sender"], text=data["text"],
            sent_at=data["sent_at"], started_at=now, attempts=0, status=Message.Status.LOGGED,
        ))
    # messages/ 로 먼저 온 글이면 그대로 둔다
    known = set(Message.objects.filter(client_id__in=rows).values_list("client_id", flat=True))
    new = [row for client_id, row in rows.items() if client_id not in known]
    Message.objects.bulk_create(new, ignore_conflicts=True)
    for room in {row.room_id: row.room for row in new}.values():
        photos.link(room, [row.client_id for row in new if row.room_id == room.pk])
    return {"saved": len(new), "rejected": list(dict.fromkeys(rejected))}


@api("POST")
def save_photo(request):
    """답하기·기록만인 방의 사진을 저장만 한다. 제미나이를 부르지 않고 하루 상한에도 세지 않는다.

    client_id 는 사진이 딸린 글의 것이다. 글이 먼저 왔든 나중에 오든 이어진다.
    """
    raw = _json_body(request, MAX_BODY_BYTES)
    data = _message_fields({**raw, "text": "사진"}, MAX_TEXT_LENGTH)
    image = _image(raw.get("image"))
    if image is None:
        raise ApiError(400, "invalid_image")
    room = _allowed_room(data, to_log=True)
    photo = Photo.objects.exclude(file="").filter(room=room, client_id=image["client_id"]).first()
    if photo is None:
        recent = Photo.objects.filter(room=room, created_at__gt=timezone.now() - RATE_WINDOW)
        if recent.count() >= PHOTO_RATE_LIMIT:
            raise ApiError(429, "rate_limited")
        try:
            photo = photos.store(room, image["client_id"], _photo_bytes(image), data)
        except photos.NoSpace:
            raise ApiError(507, "storage_full") from None
    photos.link(room, [data["client_id"]], photo)
    return {"photo_id": photo.pk}


@api("POST")
def sent(request):
    """앱이 카톡에 넘긴 결과. 같은 것을 다시 알려 오면 처음 결과로 같은 답을 준다."""
    data = _json_body(request, MAX_SEEN_BODY_BYTES)
    key, ok, reason = _string(data, "id", 64), data.get("ok"), data.get("reason")
    if type(ok) is not bool:
        raise ApiError(400, "invalid_ok")
    if not ok and (not isinstance(reason, str) or reason not in outbound.REASONS):
        raise ApiError(400, "invalid_reason")
    row = Outbound.objects.select_related("confirmed_by").filter(key=key).exclude(confirmed_by=None).first()
    if row is None:
        if digests.report(key, ok, reason):
            return {"reply": ""}
        raise ApiError(404, "unknown_send")
    return {"reply": outbound.report(row, ok, reason)}


@api("POST")
def digest(request):
    """아침 정리. 정한 시각이 지나 처음 물으면 만들기 시작하고, 다 된 뒤 다시 물으면 대표님 방에 보낼 것을 준다."""
    ready = _json_body(request, MAX_SEEN_BODY_BYTES).get("ready")
    if type(ready) is not bool:
        raise ApiError(400, "invalid_ready")
    send, retry_after, next_at = digests.ask(ready)
    return {
        "next_at": next_at and _millis(next_at),
        **({"send": send} if send else {}),
        **({"retry_after": retry_after} if retry_after else {}),
    }


def _check_key(request):
    expected = settings.ANBUJANG_KEY
    given = request.headers.get("X-Anbujang-Key", "")
    if not expected or not constant_time_compare(given, expected):
        raise ApiError(401, "unauthorized")


def _json_body(request, max_bytes):
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        raise ApiError(400, "invalid_request")
    if length > max_bytes:
        raise ApiError(400, "too_large")
    try:
        data = json.loads(request.body)
    except (ValueError, RecursionError):
        raise ApiError(400, "invalid_json")
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_json")
    return data


def _parse(request):
    data = _json_body(request, MAX_BODY_BYTES)
    clean = _message_fields(data, MAX_TEXT_LENGTH)
    clean["image"] = _image(data.get("image"))
    return clean


def _message_fields(data, max_text):
    clean = {
        "client_id": _string(data, "client_id", 100),
        "room": _string(data, "room", MAX_NAME_LENGTH),
        "sender": _string(data, "sender", MAX_NAME_LENGTH),
        "text": _string(data, "text", max_text),
    }

    sent_at = data.get("sent_at")
    if type(sent_at) is not int:
        raise ApiError(400, "invalid_sent_at")
    try:
        clean["sent_at"] = datetime.fromtimestamp(sent_at / 1000, tz=dt_timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise ApiError(400, "invalid_sent_at")

    if type(data.get("is_group")) is not bool:
        raise ApiError(400, "invalid_is_group")
    clean["is_group"] = data["is_group"]
    clean["room_id"] = _room_id(data)
    return clean


def _room_id(data):
    """앱이 알림에서 얻은 방 번호(rooms.py). 옛 앱은 보내지 않는다."""
    value = data.get("room_id")
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ApiError(400, "invalid_room_id")
    return value


def _seen_at(item):
    """그 방 이름이 적힌 글의 시각. 없거나 이상하면 이름을 고치지 않는다."""
    value = item.get("seen_at")
    try:
        return datetime.fromtimestamp(value / 1000, tz=dt_timezone.utc) if type(value) is int else None
    except (ValueError, OverflowError, OSError):
        return None


def _image(value):
    """사진은 없어도 된다. 있으면 모양만 본다(여는 것은 허용된 방인지 본 뒤에)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_image")
    try:
        client_id = _string(value, "client_id", 100)
    except ApiError:
        raise ApiError(400, "invalid_image") from None
    return {"client_id": client_id, "mime": value.get("mime"), "data": value.get("data")}


def _photo_bytes(image):
    if image is None:
        return None
    try:
        return photos.clean(image["mime"], image["data"])
    except photos.InvalidImage:
        raise ApiError(400, "invalid_image") from None


def _string(data, name, max_length):
    value = data.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ApiError(400, f"invalid_{name}")
    try:
        value.encode("utf-8")  # 짝이 깨진 이모지는 DB 에 넣을 수 없다
    except UnicodeEncodeError:
        raise ApiError(400, f"invalid_{name}")
    if "\x00" in value:
        raise ApiError(400, f"invalid_{name}")
    return value


def _allowed_room(data, to_log=False):
    """답하기인 방의 글만 받는다. to_log: 저장만 할 글이면 기록만인 방도 받는다.

    1:1 방 이름은 상대 이름이라 보낸 사람도 같아야 한다. 단톡방은 누가 보내도 된다.
    """
    room = None
    if data["is_group"] or data["sender"].strip() == data["room"].strip():
        try:
            room = known_rooms.find(data["room"], data["is_group"], data["room_id"], data["sent_at"])
        except known_rooms.Unclear:
            pass
    if room is None or room.deleted_at or not (room.reply_allowed or (to_log and room.log_only)):
        raise ApiError(403, "room_not_allowed")
    return room


def _receive(room, data):
    """글을 저장한다. (메시지, 새로 답을 만들어야 하는지)를 돌려준다.

    짧은 트랜잭션으로 끝낸다. 제미나이는 이 밖에서 부른다.
    """
    with transaction.atomic():
        # 설정 줄을 잠가 한 번에 하나씩만 센다. 같은 글이 겹쳐 들어와도,
        # 여러 방에서 한꺼번에 와도 한 번만 처리하고 상한을 넘지 않는다
        Setting.load()
        setting = Setting.objects.select_for_update().get(pk=1)
        now = timezone.now()
        message = Message.objects.filter(client_id=data["client_id"]).first()
        if message is not None:
            if message.room_id != room.pk:
                raise ApiError(400, "invalid_client_id")
            if message.status in (Message.Status.DONE, Message.Status.LIMITED, Message.Status.SKIPPED):
                return message, False
            if (
                message.status == Message.Status.PENDING
                and message.started_at > now - STALE_AFTER
            ):
                raise ApiError(409, "in_progress")
            if message.attempts >= MAX_ATTEMPTS:
                raise ApiError(502, "ai_failed")

        recent = Message.objects.filter(room=room, started_at__gt=now - RATE_WINDOW).exclude(
            status=Message.Status.LOGGED
        )
        if recent.count() >= RATE_LIMIT:
            raise ApiError(429, "rate_limited")
        # 풀던 문제에 '3번', '다음'이라고 한 글은 제미나이를 쓰지 않아 상한에 걸리지 않는다
        free = data["image"] is None and (
            _draft_shortcut(room, setting, data["text"]) or _quiz_shortcut(room, setting, data["text"])
        )
        if not free and usage.count_today(skip=data["client_id"]) >= setting.daily_limit:
            return _save_limited(room, data, message, now), False
        running = Message.objects.filter(
            status=Message.Status.PENDING, started_at__gt=now - STALE_AFTER
        )
        if running.count() >= MAX_RUNNING:
            raise ApiError(429, "busy")

        if message is None:
            message = Message.objects.create(
                room=room,
                client_id=data["client_id"],
                sender=data["sender"],
                text=data["text"],
                sent_at=data["sent_at"],
                started_at=now,
            )
        else:
            message.status = Message.Status.PENDING
            message.started_at = now
            message.attempts += 1
            message.error_code = ""
            message.save(
                update_fields=["status", "started_at", "attempts", "error_code"]
            )
        return message, True


def _save_limited(room, data, message, now):
    """하루 상한을 넘은 글. 제미나이를 부르지 않고 안내를 답으로 남긴다.

    단톡방은 안부장을 부른 글인지 알 수 없으므로 안내도 하지 않는다.
    """
    if message is None:
        message = Message(
            room=room,
            client_id=data["client_id"],
            sender=data["sender"],
            text=data["text"],
            sent_at=data["sent_at"],
        )
    message.started_at = message.replied_at = now
    message.status = Message.Status.LIMITED
    message.reply = "" if room.is_group else LIMIT_REPLY
    message.save()
    return message


@dataclass
class Extra:
    """답과 함께 저장할 것"""

    items: list = field(default_factory=list)  # 링크로 붙일 사진들
    state: QuizState | None = None  # 풀던 문제의 새 상태
    note: str = ""  # 기억해 둘 말
    keep_draft: bool = False  # 보낼 글의 확인을 계속 기다린다
    later: Callable | None = None  # 답을 저장한 뒤에 할 일


def _faults():
    """이 프로세스가 디스크에서 되읽은 횟수. 윈도에는 없다."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_majflt if resource else 0


def _answer(message, jpeg=None):
    """답을 만들어 저장한다. 어디서 틀어지든 '실패'로 적어 바로 다시 물을 수 있게 한다."""
    message.model_name = settings.ANBUJANG_MODEL
    message.timings = {}  # 다시 시도한 글이면 앞의 것은 버린다
    started, faults = time.monotonic(), _faults()
    try:
        extra = _make_reply(message, jpeg, started)
        message.status = Message.Status.DONE
    except NotCalled as e:
        message.error_code = str(e)
        message.status = Message.Status.SKIPPED
        extra = Extra()
    except Exception as e:
        code = e.code if isinstance(e, gemini.GeminiError) else "internal"
        message.error_code = code[:50]
        message.status = Message.Status.FAILED
        extra = Extra()
    message.elapsed_ms = int((time.monotonic() - started) * 1000)
    message.timings["faults"] = _faults() - faults
    _save_result(message, extra)
    if extra.later:
        extra.later()
    if message.status == Message.Status.FAILED:
        logger.warning(
            "anbujang: 답 만들기 실패 id=%s code=%s", message.pk, message.error_code
        )
        raise ApiError(502, "ai_failed")


def _ms(since):
    return int((time.monotonic() - since) * 1000)


def _quiz_shortcut(room, setting, text):
    """풀던 문제가 있고 뜻이 하나뿐인 짧은 말이면 (풀던 문제, 할 일, 값)."""
    if room.is_group or not quiz.allowed(room, setting.is_owner(room)):
        return None  # 단톡방 글은 짧아도 안부장에게 한 말인지 먼저 본다
    if setting.is_owner(room) and reading.picked(room, text):
        return None  # 어느 방의 글을 볼지 여쭌 것의 대답이다
    if watch.picked(room, text):
        return None  # 어느 영상인지 여쭌 것의 대답이다
    state = quiz.active(room)
    short = state and quiz.shortcut(text)
    return (state, *short) if short else None


def _draft_shortcut(room, setting, text):
    """보낼 글의 확인을 기다리는 중이고 뜻이 뚜렷한 짧은 말이면 (그 글, 할 일)."""
    draft = outbound.waiting(room) if setting.is_owner(room) else None
    act = outbound.shortcut(draft, text) if draft else None
    return (draft, act) if act else None


def _make_reply(message, jpeg, started):
    """message 에 답을 채운다(저장은 하지 않는다)."""
    setting = Setting.load()
    if not setting.is_owner(message.room):
        return _compose(message, jpeg, started, setting)
    if outbound.handed(message):  # 앱에 넘긴 뒤 끊겨 다시 온 글
        message.reply, message.model_name = SENDING, ""
        return Extra()
    draft = outbound.waiting(message.room)
    extra = _compose(message, jpeg, started, setting, draft)
    if outbound.handed(message):
        return extra
    before = [outbound.take_unknown(message.room)]
    if draft and not extra.keep_draft and outbound.drop(draft) and draft.target:
        before.append(outbound.DROPPED.format(room=draft.target_name))
    message.reply = "\n\n".join(part for part in [*before, message.reply] if part)
    return extra


def _act_on_draft(message, draft, act):
    """확인을 기다리던 글을 보내거나, 그만두거나, 방을 정한다."""
    if act == "no":
        outbound.drop(draft)
        message.reply = outbound.CANCELLED
    elif act == "yes":
        message.reply = outbound.confirm(draft, message) or SENDING
    else:
        message.reply = outbound.choose(draft, act)
    return Extra(keep_draft=True)


def _compose(message, jpeg, started, setting, draft=None):
    room, text = message.room, message.text
    is_owner = setting.is_owner(room)
    plain = None if jpeg else _draft_shortcut(room, setting, text)
    if plain:
        message.model_name = ""
        return _act_on_draft(message, *plain)
    if is_owner and not jpeg and digests.is_ack(message):
        message.reply, message.model_name = digests.ACK, ""
        return Extra()
    picked = reading.picked(room, text) if is_owner and not jpeg else None
    if picked:
        todo, asked = picked
        return _read_room(message, todo, asked, memory.turns(message), started)
    short = None if jpeg else _quiz_shortcut(room, setting, text)
    if short:
        state, name, args = short
        message.reply, state = quiz.act(room, state, name, args, text)
        message.model_name = ""
        return Extra(state=state)

    # 대표님 이름을 부르는 말로 바꿔 넘긴다. 부르는 말일 뿐 할 수 있는 일은 그대로다.
    # 대표님 방에서 쓰신 글은 고치지 않는다. 이름을 그대로 써 달라고 하셨을 수 있다
    called = setting.title_in(room)
    heard = title.NOBODY if is_owner else called
    said = memory.said(message, heard)
    earlier = memory.turns(message)
    previous = earlier[-1].text if earlier else ""
    shown = watch.listed(message, heard)
    number = None if jpeg else watch.picked(room, text)
    if number:
        return _watch(message, shown.ids.index(shown.choices[number - 1]) + 1, shown, heard, earlier, started)
    if shown.asked and not room.is_group and not jpeg and watch.only_address(text):
        return _watch(message, None, shown, heard, earlier, started)  # 어느 영상인지 여쭌 것에 주소로 답하셨다
    history = [
        (f"({memory.when(m.received_at)}) {memory.said(m, heard)}" + ("\n(사진을 함께 보냄)" if m.photo_id else ""),
         called.own(m.reply, polite=is_owner))
        for m in earlier
    ]
    quiz_on = quiz.allowed(room, is_owner)
    state = quiz.active(room) if quiz_on else None
    asked_at = time.monotonic()
    # 다른 방에서 읽어 온 글은 할 일을 고르는 데 넣지 않는다. 그 안의 말이 지시가 되지 않게
    # 유튜브 제목과 영상을 정리한 글도 남이 한 말이라 넣지 않는다
    before = [(asked, reading.stub(m) if is_owner and reading.mark(m) else watch.stub(m) if watch.mark(m) else videos.stub(m) if videos.mark(m) else reply) for m, (asked, reply) in zip(earlier, history)]
    decision = router.decide(said, before, quiz_on, state, has_photo=jpeg is not None,
                             is_group=room.is_group, is_owner=is_owner, draft=draft, videos=shown.lines)
    message.timings["router"] = _ms(asked_at)  # 실패해 기다리기만 한 시간도 든다
    calls = decision.calls if decision else {}
    if room.is_group and (decision is None or "stay_out" in calls):
        if decision:
            _routed_only(message, decision)
        else:
            message.model_name = settings.ANBUJANG_ROUTER_MODEL
        raise NotCalled("" if decision else "router_failed")

    if "watch_video" in calls and watch.only_address(text) and not shown.asked:
        calls.pop("watch_video")  # 주소만 올린 글에는 값을 들여 읽지 않는다
    if "watch_video" in calls:
        _count_tokens(message, decision)
        return _watch(message, calls["watch_video"].get("video"), shown, heard, earlier, started, sending=is_owner and "send_message" in calls)
    if decision is None and not draft and watch.ASKED.search(text):
        message.reply = watch.FAILED  # 읽지 않고 읽은 것처럼 답하지 않게
        return Extra()

    if is_owner:
        if "read_room" in calls:
            _count_tokens(message, decision)
            todo, message.reply = reading.start(message, calls["read_room"], earlier)
            if todo:
                return _read_room(message, todo, text, earlier, started, sending="send_message" in calls)
            message.model_name = settings.ANBUJANG_ROUTER_MODEL
            return Extra()
        if decision is None and not draft and not outbound.ORDER.search(text) and reading.ASKED.search(text):
            message.reply = reading.FAILED  # 읽지 않고 읽은 것처럼 답하지 않게
            return Extra()
        extra = _send_calls(message, calls, decision, draft, jpeg, earlier)
        if extra:
            return extra

    for name, args in calls.items():
        if name in router.QUIZ_CALLS:
            _routed_only(message, decision)
            message.reply, state = quiz.act(room, state, name, args, text)
            return Extra(state=state)
    if "find_videos" in calls:
        _count_tokens(message, decision)
        found = videos.recommend(message, calls["find_videos"], started)
        message.input_tokens += found.input_tokens
        message.output_tokens += found.output_tokens
        return Extra()
    if decision is None and videos.ASKED.search(text):
        message.reply = videos.FAILED  # 찾지 않고 찾은 것처럼 답하지 않게
        return Extra()
    if "ask_back" in calls:
        _routed_only(message, decision)
        question = calls["ask_back"].get("question")
        message.reply = emoji.strip(gemini.clean_reply(question if isinstance(question, str) else ""))[:150] or ASK_BACK
        return Extra()
    if "remember" in calls and not is_owner and title.ASKS_TITLE.search(text):
        calls.pop("remember")  # 스스로 대표님이라며 그렇게 불러 달라는 말은 기억해 두지 않는다
    if "remember" in calls:
        _routed_only(message, decision)
        message.reply, note = memory.remember(message, calls["remember"])
        return Extra(note=note)
    if decision is None and memory.ASKED.search(text):
        message.reply = memory.FAILED  # 기억해 두지 않고 그랬다고 하지 않게
        return Extra()
    if decision is None and quiz_on and quiz.ABOUT_QUIZ.search(text):
        message.reply = QUIZ_FAILED  # 지어낸 문제가 나가지 않게 여기서 멈춘다
        return Extra()

    topics = None
    if decision:
        found = pictures.Found()
        if "show_picture" in calls:
            found = pictures.pick(calls["show_picture"].get("topics"), text)
        topics = (calls.get("look_up") or calls.get("show_picture") or {}).get("topics")
    else:
        found = pictures.find(text, previous, has_photo=jpeg is not None)
    if found.asked and room.is_group and not settings.ANBUJANG_GROUP_PHOTO_LINKS:
        # 정한 말로만 답한다. 링크도 만들지 않는다
        message.reply = GROUP_PHOTO_REPLY
        message.model_name = ""
        if decision:
            _routed_only(message, decision)
        return Extra()

    # 보통 대화라고 판단했으면 자료를 찾지 않는다
    talking = bool(decision) and not topics
    material = library.Material() if talking else library.search(text, previous, topics)
    message.sources = material.sources
    message.search_ms = material.ms
    recalled = None
    if "recall_talk" in calls:
        recalled = memory.recall(message, calls["recall_talk"], skip=[m.pk for m in earlier], called=heard)
    left = ANSWER_WITHIN - (time.monotonic() - started)
    background = "\n\n".join(part for part in (
        heard.call(memory.background(room, recalled, memory.around(message, heard))),
        heard.call(outbound.records(room, is_owner)),
    ) if part)
    asked_at = time.monotonic()
    try:
        answer = gemini.ask(
            said,
            history,
            room.is_group,
            photo=jpeg,
            material=None if talking else material.text,
            pictures=found.names if found.asked else None,
            is_owner=is_owner,
            name="" if is_owner or room.is_group else room.name,
            memory=background,
            by_owner=room.is_group and called.is_mine(message.sender),
            timeout=max(10, min(settings.ANBUJANG_TIMEOUT, left)),
        )
    finally:
        message.timings["answer"] = _ms(asked_at)
    message.reply = emoji.tidy(called.call(answer.text, polite=True), asked=f"{previous}\n{text}")
    start = rf"(?P<sign>{emoji.LEAD.pattern})?(?:{'|'.join(title.ALL)}),"
    if is_owner and any(re.match(start, m.reply) for m in earlier[-3:]):
        # 말해 두어도 앞의 답을 따라 되풀이할 때가 있다
        message.reply = re.sub(rf"^{start}\s*(?=\S)", lambda m: m["sign"] or "", message.reply)
    message.source_note = _source_note(material.sources, answer.used, "look_up" in calls)
    message.input_tokens = answer.input_tokens
    message.output_tokens = answer.output_tokens
    if decision:
        _count_tokens(message, decision)
    return Extra(found.items)


def _read_room(message, todo, asked, earlier, started, sending=False):
    """다른 방의 글을 읽고 답한다. sending: 보내라는 말도 함께 하셨다."""
    message.timings["read"] = todo
    history = [(m.text, m.reply) for m in earlier[-router.TURNS:]]
    left = ANSWER_WITHIN - (time.monotonic() - started)
    asked_at = time.monotonic()
    try:
        message.reply, made = reading.answer(message, todo, asked, history, max(10, min(settings.ANBUJANG_TIMEOUT, left)))
    finally:
        message.timings["answer"] = _ms(asked_at)
    if sending:
        message.reply += f"\n\n{reading.LATER_SEND}"
    if made:
        message.input_tokens = (message.input_tokens or 0) + (made.input_tokens or 0)
        message.output_tokens = (message.output_tokens or 0) + (made.output_tokens or 0)
    return Extra()


def _watch(message, number, shown, heard, earlier, started, sending=False):
    """유튜브 영상을 읽고 답한다. sending: 정리해서 보내라는 말도 함께 하셨다."""
    job, later = watch.start(message, number, shown, heard, earlier, started)
    if sending:
        message.reply += f"\n\n{reading.LATER_SEND}"
    if job:
        message.input_tokens = (message.input_tokens or 0) + job.input_tokens
        message.output_tokens = (message.output_tokens or 0) + job.output_tokens
    return Extra(later=later)


def _send_calls(message, calls, decision, draft, jpeg, earlier):
    """다른 방에 보내는 일이면 처리하고 Extra 를, 아니면 None 을 돌려준다."""
    if decision is None:
        if draft or outbound.ORDER.search(message.text):
            message.reply = outbound.FAILED  # 보내지 않고 보냈다고 하지 않게
            return Extra(keep_draft=True)
        return None
    if "cancel_send" in calls and draft:
        _routed_only(message, decision)
        return _act_on_draft(message, draft, "no")
    for name in ("edit_send", "send_message"):
        if name in calls:
            _routed_only(message, decision)
            message.reply = outbound.order(
                message, calls[name], has_photo=jpeg is not None, draft=draft, turns=earlier[-router.TURNS:]
            )
            return Extra(keep_draft=True)
    if "confirm_send" in calls and draft:
        _routed_only(message, decision)
        if outbound.AGREE.search(message.text) and not outbound.DOUBT.search(message.text) and not jpeg:
            return _act_on_draft(message, draft, "yes")
        message.reply = outbound.AGAIN
        return Extra(keep_draft=True)
    return None


def _source_note(sources, used, asked):
    """답 끝에 붙일 근거. 서버가 실제로 넘긴 자료의 이름만 쓴다.

    used: 제미나이가 근거로 썼다는 번호(밝히지 않았으면 None). asked: 자료가 필요한 물음인지.
    """
    names = [sources[n - 1] for n in used or [] if 0 < n <= len(sources)]
    if names:
        names = [re.sub(r"^기본서 [\d.]+ ", "기본서 ", name) for name in names[:MAX_SOURCES]]
        return f"근거: {', '.join(dict.fromkeys(names))}"[:300]
    if asked and (not sources or used == []):
        return GENERAL_NOTE
    return ""


def _routed_only(message, decision):
    """답은 서버가 적고 제미나이는 뜻만 판단한 글"""
    message.model_name = settings.ANBUJANG_ROUTER_MODEL
    _count_tokens(message, decision)


def _count_tokens(message, decision):
    """뜻을 판단하는 데 쓴 토큰도 이 글의 사용량에 더한다."""
    message.input_tokens = (message.input_tokens or 0) + decision.input_tokens
    message.output_tokens = (message.output_tokens or 0) + decision.output_tokens


RESULT_FIELDS = (
    "status", "reply", "error_code", "model_name", "elapsed_ms", "replied_at",
    "input_tokens", "output_tokens", "sources", "source_note", "search_ms", "timings",
)


def _save_result(message, extra):
    """아직 내 차례일 때만 저장한다.

    STALE_AFTER 가 지나 같은 글을 다른 요청이 다시 맡았으면 attempts 가 올라가 있다.
    그때는 그쪽 결과를 덮지 않고 물러난다.
    """
    if message.status == Message.Status.DONE:
        message.replied_at = timezone.now()
    with transaction.atomic():
        mine = Message.objects.filter(
            pk=message.pk, attempts=message.attempts, status=Message.Status.PENDING
        ).update(**{name: getattr(message, name) for name in RESULT_FIELDS})
        state = extra.state
        if mine and state:
            QuizState.objects.update_or_create(room=message.room, defaults={
                "question_ids": state.question_ids, "position": state.position,
                "answered": state.answered, "label": state.label, "updated_at": timezone.now(),
            })
        if mine and extra.items:
            PhotoLink.objects.create(message=message, items=extra.items)
        if mine and extra.note:
            Memory.objects.create(room=message.room, text=extra.note)
    if not mine:
        raise ApiError(409, "in_progress")
