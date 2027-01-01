"""아침 정리: 어제 방마다 오간 글을 정리해 대표님 1:1 방에만 보낸다.

상주 프로그램 없이, 폰 앱이 정한 시각 뒤에 물으러 오면(views.digest) 만들기 시작하고
다 되면 다시 물을 때 준다. 20초 넘게 걸리기도 해서 답을 돌려준 뒤 따로 만든다(memory.summarize_later 처럼).
여러 방의 이야기가 한 글에 모이므로 Digest 줄은 답을 만드는 어느 곳에서도 읽지 않는다.
누가 한 말인지는 제미나이가 적지 않는다. 제미나이는 글 번호를 대고, 이름과 방은 서버가 붙인다.
"""

import logging
import threading
from datetime import datetime, time, timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Case, F, Q, When
from django.utils import timezone

from . import emoji, gemini, memory, outbound, title, usage
from .models import Digest, Message, Outbound, Room, Setting, link_token

logger = logging.getLogger(__name__)

Status = Digest.Status
UNTIL = time(12)  # 이때까지 못 보내면 관리 화면에만 남긴다
MAX_CALLS = 3  # 하루치를 만들려고 제미나이를 부르는 횟수
MAX_SENDS = 5
SEND_WITHIN = timedelta(minutes=10)  # 이 동안은 다시 물어도 같은 것을 준다
STALE_AFTER = timedelta(seconds=150)  # 이보다 오래 만드는 중이면 끊긴 것으로 본다
WAIT = 20  # 초. 만드는 동안 다시 물을 때까지
RETRY_AFTER = timedelta(minutes=2)
MAX_KAKAO = 1000
MAX_INPUT, EACH, REPLY_EACH = 40000, 400, 100  # 제미나이에 넘기는 글자
MAX_TODO, MAX_LINES, LINE = 10, 3, 120
ACK = "네. 아침 정리에 대한 말씀이면 따로 한 일은 없습니다. 시키실 일이 있으면 말씀해 주세요."


def owner_now(setting):
    """정리를 받을 방. 대표님 방이 정해져 켜져 있고, 어느 방인지 헷갈리지 않을 때만."""
    room = setting.owner_room
    if not room or room.is_group or room.deleted_at or not room.reply_allowed:
        return None
    if not room.phone_id and room.twins():
        return None
    return room


def _at(day, moment):
    return timezone.make_aware(datetime.combine(day, moment))


def _slot(setting, today):
    return _at(today, time(setting.digest_minute // 60, setting.digest_minute % 60))


def _over(row):
    """그날 것은 더 할 일이 없다."""
    return row is not None and (
        row.status in (Status.SENT, Status.UNKNOWN, Status.EMPTY, Status.HANDED)
        or (row.status == Status.READY and row.sends >= MAX_SENDS)
        or (row.status == Status.FAILED and row.calls >= MAX_CALLS)
    )


def next_at(setting=None, row=None):
    """폰이 물으러 올 시각. 꺼져 있거나 받을 방이 없으면 None."""
    setting = setting or Setting.load()
    if not setting.digest_on or owner_now(setting) is None:
        return None
    now = timezone.localtime()
    today = now.date()
    row = row or Digest.objects.filter(day=today - timedelta(days=1)).first()
    if now >= _at(today, UNTIL) or _over(row):
        today += timedelta(days=1)
    return _slot(setting, today)


def _settle():
    """건넨 뒤 결과를 못 들은 것은 모름으로 둔다. 다시 보내지 않는다."""
    Digest.objects.filter(status=Status.HANDED, handed_at__lte=timezone.now() - SEND_WITHIN).update(status=Status.UNKNOWN)


def ask(ready):
    """폰이 물으러 왔을 때의 (보낼 것, 다시 물을 초, 다음에 물을 시각). ready: 대표님 방에 보낼 통로가 있는지."""
    _settle()
    setting = Setting.load()
    now = timezone.localtime()
    at = next_at(setting)
    day = now.date() - timedelta(days=1)
    row = Digest.objects.filter(day=day).first()
    if row and row.status == Status.HANDED and at:  # 응답을 놓쳐 다시 물었다
        return (_payload(row, setting) if ready else None), None, at
    if at is None or now < at:
        return None, None, at
    if row is None or row.status in (Status.MAKING, Status.FAILED):
        return None, make(day), next_at(setting)
    if _over(row) or not ready:
        return None, None, next_at(setting, row)
    room = owner_now(setting)
    if _talking(room):
        return None, 120, next_at(setting, row)
    mine = Digest.objects.filter(pk=row.pk, status=Status.READY, sends=row.sends).update(
        status=Status.HANDED, key=link_token(), past_keys=[*row.past_keys, row.key], room=room,
        handed_at=timezone.now(), sends=row.sends + 1, reason="",
    )
    if not mine:
        return None, 30, next_at(setting)
    row.refresh_from_db()
    return _payload(row, setting), None, next_at(setting, row)


def _talking(room):
    """대표님 방에서 답을 만들거나 확인을 기다리는 중. 정리를 보시고 하신 '응'이 다른 일로 이어지지 않게 기다린다."""
    now = timezone.now()
    return bool(
        outbound.waiting(room)
        or Outbound.objects.filter(
            owner_room=room, status=Outbound.Status.HANDED, confirmed_at__gt=now - outbound.SEND_WITHIN
        ).exists()
        or Message.objects.filter(room=room, status=Message.Status.PENDING, started_at__gt=now - timedelta(minutes=1)).exists()
    )


def _payload(row, setting):
    """앱에 줄 것. 그사이 대표님 방이 바뀌었거나 꺼졌으면 주지 않는다."""
    room = owner_now(setting)
    if room is None or row.room_id != room.pk:
        return None
    return {
        "id": row.key, "kind": "digest", "room": room.name, "is_group": False, "text": row.kakao,
        **({"room_id": room.phone_id} if room.phone_id else {}),
        "expires_at": int((row.handed_at + SEND_WITHIN).timestamp() * 1000),
    }


def report(key, ok, reason):
    """앱이 알려 온 결과. 정리의 것이 아니면 False."""
    row = Digest.objects.filter(key=key).exclude(handed_at=None).first()
    if row is None:
        return any(key in keys for keys in Digest.objects.order_by("-day").values_list("past_keys", flat=True)[:7])
    status = Status.SENT if ok else Status.UNKNOWN if reason == "unknown" else Status.READY
    Digest.objects.filter(pk=row.pk, key=key, status__in=[Status.HANDED, Status.UNKNOWN], reported_at=None).update(
        status=status, reason="" if ok else reason, reported_at=None if status == Status.READY else timezone.now()
    )
    return True


def is_ack(message):
    """정리를 받으신 바로 다음의 '응', '아니' 같은 말. 그 앞에 하던 이야기의 대답으로 읽지 않는다."""
    if not (outbound.reads_as_yes_word(message.text) or outbound.reads_as_no(message.text)):
        return False
    row = Digest.objects.filter(
        room=message.room, status__in=[Status.HANDED, Status.SENT, Status.UNKNOWN],
        handed_at__gt=timezone.now() - timedelta(hours=12), handed_at__lt=message.sent_at,
    ).order_by("-handed_at").first()
    return row is not None and not Message.objects.filter(
        room=message.room, sent_at__gt=row.handed_at, pk__lt=message.pk
    ).exists()


def make(day, again=False):
    """그날 것을 만들기 시작한다. 몇 초 뒤에 다시 볼지 돌려주고, 더 할 일이 없으면 None.

    again: 관리 화면에서 사람이 다시 시켰다.
    """
    with transaction.atomic():
        Setting.load()
        setting = Setting.objects.select_for_update().get(pk=1)
        now = timezone.now()
        row = Digest.objects.get_or_create(day=day)[0]
        if row.status not in (Status.MAKING, Status.FAILED):
            return None
        if Digest.objects.filter(status=Status.MAKING, started_at__gt=now - STALE_AFTER).exists():
            return WAIT
        if row.calls >= MAX_CALLS and not again:
            Digest.objects.filter(pk=row.pk).update(status=Status.FAILED)
            return None
        if usage.count_today() >= setting.daily_limit:
            Digest.objects.filter(pk=row.pk).update(status=Status.FAILED, reason="limit")
            return 1800
        if row.status == Status.FAILED and row.calls and not again and row.started_at > now - RETRY_AFTER:
            return int(RETRY_AFTER.total_seconds())
        row.status, row.started_at, row.reason = Status.MAKING, now, ""
        row.model_name = settings.ANBUJANG_MODEL
        row.save()
    _start(day, now)
    return WAIT


def _start(day, started):
    threading.Thread(target=_run, args=[day, started], daemon=True).start()


def _run(day, started):
    try:
        _build(day, started)
    finally:
        connection.close()


def _build(day, started):
    mine = Digest.objects.filter(day=day, status=Status.MAKING, started_at=started)
    try:
        setting = Setting.load()
        rooms = gather(day, setting)
        made, answer = {}, None
        if any(r["lines"] for r in rooms):
            if not mine.update(calls=F("calls") + 1):
                return
            made, answer = gemini.digest(written(rooms), day)
        done = compose(day, rooms, made, title.Title(title.names_of(setting.owner_room), title.TO_OWNER))
        mine.update(
            status=Status.READY if done["kakao"] else Status.EMPTY, **done,
            input_tokens=F("input_tokens") + ((answer and answer.input_tokens) or 0),
            output_tokens=F("output_tokens") + ((answer and answer.output_tokens) or 0),
        )
    except Exception as e:
        # 원문에는 글 내용이 섞일 수 있어 종류만 남긴다
        code = e.code if isinstance(e, gemini.GeminiError) else "internal"
        logger.warning("anbujang: 아침 정리 실패 (%s %s)", type(e).__name__, code)
        mine.update(status=Status.FAILED, reason=code[:50])


def timed(rows):
    """글마다 카톡에 온 때(talk_at). 관리 화면의 대화창(panel._messages)과 같은 때를 쓴다."""
    wrong = Q(sent_at__gt=F("received_at")) | Q(sent_at__lt=datetime(2010, 1, 1, tzinfo=dt_timezone.utc))
    return rows.annotate(talk_at=Case(When(wrong, then=F("received_at")), default=F("sent_at")))


def gather(day, setting):
    """그날 카톡에 온 글을 방마다. 넘길 글이 너무 많으면 글이 많은 방의 앞쪽 글부터 뺀다."""
    start, end = _at(day, time(0)), _at(day + timedelta(days=1), time(0))
    called = title.Title(title.names_of(setting.owner_room), title.TO_OWNER)
    rooms = []
    for room in Room.objects.active().filter(Q(reply_allowed=True) | Q(log_only=True)):
        is_owner = setting.is_owner(room)
        if room.log_only and not is_owner and not setting.digest_logged:
            continue
        rows = timed(Message.objects.filter(room=room, received_at__gte=start)).filter(talk_at__gte=start, talk_at__lt=end).order_by("talk_at", "pk")
        if room.context_from:
            rows = rows.filter(received_at__gte=room.context_from)
        lines, total, secret = [], 0, 0
        for m in rows.only("sender", "text", "reply", "status", "sent_at", "received_at", "photo_id"):
            total += 1
            text = _flat(called.call(m.text), EACH)
            if memory.hide(m.text) != m.text:
                secret += 1
                continue
            sender = called.label(m.sender)
            who = called.to if is_owner else _flat(sender, 30) if room.is_group else "상대"
            line = f"{gemini._clock(timezone.localtime(m.talk_at))} {who}: {text}" + (" (사진을 함께 보냄)" if m.photo_id else "")
            if m.reply and m.status == Message.Status.DONE:
                line += f" (안부장이 답함: {_flat(called.own(emoji.strip(memory.hide(m.reply))), REPLY_EACH)})"
            elif m.status == Message.Status.FAILED:
                line += " (안부장이 답하지 못함)"
            lines.append((line, _name(sender)))
        if total:
            rooms.append({"room": room, "is_owner": is_owner, "lines": lines, "total": total, "secret": secret, "cut": 0})
    left = MAX_INPUT
    for n, r in enumerate(sorted(rooms, key=lambda r: sum(len(line) for line, _ in r["lines"]))):
        share, used, kept = left // (len(rooms) - n), 0, []
        for line in reversed(r["lines"]):
            used += len(line[0])
            if used > share:
                break
            kept.append(line)
        r["cut"] = len(r["lines"]) - len(kept)
        r["lines"] = kept[::-1]
        left -= sum(len(line) for line, _ in kept)
    rooms.sort(key=lambda r: (r["is_owner"], -r["total"], r["room"].pk))
    return rooms


def _flat(text, limit):
    """한 줄로. 글 속의 글이 다른 사람의 줄이나 구역 표시로 읽히지 않게 한다."""
    return outbound.clean(" ".join(text.split())).replace("<", "(").replace(">", ")").replace("[", "(").replace("]", ")")[:limit]


def _name(text):
    return " ".join(gemini.WEBSITE.sub("", outbound.clean(" ".join(text.split()))).split())[:20] or "이름 없음"


def written(rooms):
    """제미나이에 넘길 글. 방 이름과 1:1 상대의 이름은 넘기지 않는다."""
    parts, number = [], 0
    for n, r in enumerate(rooms, 1):
        kind = f"{title.TO_OWNER}과 안부장의 대화" if r["is_owner"] else f"방 {n}, {'단톡방' if r['room'].is_group else '1:1'}"
        lines = []
        for line, _ in r["lines"]:
            number += 1
            lines.append(f"[{number}] {line}")
        if lines:
            parts.append(f"<{kind}>\n" + "\n".join(lines) + f"\n</{kind}>")
    return "\n\n".join(parts)


def compose(day, rooms, made, called=title.NOBODY):
    """제미나이가 고른 줄에 방과 이름을 붙여 카톡에 보낼 글과 전체 글을 만든다."""
    source, lines_of = {}, {n: [] for n in range(len(rooms))}
    for n, r in enumerate(rooms):
        for _, sender in r["lines"]:
            source[len(source) + 1] = (n, sender)

    def said(item, room=None):
        """(방, '누구: 무엇'). 번호가 없거나 여러 방의 글을 섞은 줄은 버린다."""
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not isinstance(item.get("refs"), list):
            return None
        found = [source.get(ref) if type(ref) is int else None for ref in item["refs"]]
        if not found or None in found or len({n for n, _ in found}) != 1:
            return None
        n = found[0][0]
        text = " ".join(called.call(gemini.clean_reply(outbound.clean(item["text"]))).split())
        if not text or memory.hide(text) != text:
            return None
        text = text if len(text) <= LINE else text[: LINE - 1].rstrip() + "…"
        who = list(dict.fromkeys(sender for _, sender in found)) if rooms[n]["room"].is_group else []
        names = ", ".join(who[:3]) + (f" 외 {len(who) - 3}명" if len(who) > 3 else "")
        return n, f"{names}: {text}" if who else text

    def items(name):
        return made.get(name) if isinstance(made.get(name), list) else []

    todo, left = [], []
    for n, line in filter(None, map(said, items("todo"))):
        (left if rooms[n]["is_owner"] else todo).append((n, line))
    for n, line in filter(None, map(said, items("rooms"))):
        if not rooms[n]["is_owner"] and len(lines_of[n]) < MAX_LINES and line not in lines_of[n]:
            lines_of[n].append(line)
    others = [(n, r) for n, r in enumerate(rooms) if not r["is_owner"]]
    counts = {
        "total": sum(r["total"] for _, r in others), "room_count": len(others),
        "left_out": sum(r["cut"] + r["secret"] for r in rooms),
    }
    if not others and not left:
        return {"kakao": "", "full": "", **counts}

    def room_title(n):
        return f"[{_name(rooms[n]['room'].name)}]"

    blocks = [[f"📅 아침 정리, {day.month}월 {day.day}일 {gemini.WEEKDAYS[day.weekday()]}요일 하루"
               + (f"\n방 {len(others)}곳에 글 {counts['total']}건이 왔습니다." if others else "")]]
    if todo:
        blocks.append(["✅ 답하시거나 하실 일", *(f"- {room_title(n)} {line}" for n, line in dict.fromkeys(todo[:MAX_TODO]))])
    elif others:
        blocks.append(["✅ 답하시거나 하실 일로 보이는 글은 없었습니다."])
    if left:
        blocks.append(["📌 시키신 일 가운데 남은 것", *(f"- {line}" for _, line in dict.fromkeys(left[:MAX_TODO]))])
    first = list(dict.fromkeys(n for n, _ in todo))
    for n, r in sorted(others, key=lambda o: (first.index(o[0]) if o[0] in first else len(first), not lines_of[o[0]])):
        blocks.append([f"💬 {room_title(n)} 글 {r['total']}건", *(f"- {line}" for line in lines_of[n])])
    notes = []
    cut, secret = sum(r["cut"] for r in rooms), sum(r["secret"] for r in rooms)
    if cut:
        notes.append(f"글이 많아 앞쪽 {cut}건은 빼고 정리했습니다.")
    if secret:
        notes.append(f"비밀번호나 번호 같은 것이 든 {secret}건은 뺐습니다.")
    return {"kakao": _fit(blocks, notes), "full": "\n\n".join("\n".join(b) for b in [*blocks, *([notes] if notes else [])]), **counts}


def _fit(blocks, notes):
    """앞에서부터 1,000자 안에 드는 줄까지. 못 넣은 줄 수를 적는다."""
    whole = "\n\n".join("\n".join(b) for b in [*blocks, *([notes] if notes else [])])
    if len(whole) <= MAX_KAKAO:
        return whole
    more = "길어서 {n}줄은 관리 화면의 '아침 정리'에 두었습니다."
    room = MAX_KAKAO - sum(len(note) + 1 for note in notes) - len(more) - 6
    out, lost = "", 0
    for block in blocks:
        for i, line in enumerate(block):
            gap = "" if not out else "\n" if i else "\n\n"
            # 제목만 덩그러니 남지 않게 첫 줄까지 함께 들어갈 때만 넣는다
            need = len(gap + line) + (len(block[1]) + 1 if i == 0 and len(block) > 1 else 0)
            if lost or len(out) + need > room:
                lost += 1
            else:
                out += gap + line
    return "\n".join([out + "\n", *notes, more.format(n=lost)])


def days(count=7):
    """관리 화면에서 만들 수 있는 지난날: 글이 있는데 아직 정리가 없는 날."""
    today = timezone.localdate()
    made = set(Digest.objects.filter(day__gte=today - timedelta(days=count)).exclude(
        status__in=[Status.MAKING, Status.FAILED]).values_list("day", flat=True))
    return [d for d in (today - timedelta(days=n) for n in range(1, count + 1)) if d not in made]
