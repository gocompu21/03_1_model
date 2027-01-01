"""대표님 1:1 방에서 물으시면 다른 방에 저장된 글을 읽고 정리해 드린다.

대표님 방의 글만 여기로 온다(views). 제미나이는 방 이름과 기간만 고르고, 방은 서버가 답하기나
기록만인 방에서 찾는다. 읽어 온 글은 할 일을 고르는 곳(router)에 넘기지 않는다. 정리하는 쪽에는
도구가 없어, 글 속에 무엇을 시키는 말이 있어도 보내기나 기억하기로 이어지지 않는다.
"""

import difflib
import re
from collections import Counter
from datetime import datetime, time, timedelta

from django.db.models import Count
from django.utils import timezone

from . import digest, gemini, memory, outbound
from .models import Message, Photo, Room
from .photos import ONLY_PHOTO

MAX_ROWS, MAX_INPUT = 400, 24000  # 한 번에 읽는 글 수와 글자. 폰이 30초까지만 기다린다
RECENT = 200  # 기간 말씀이 없을 때 읽는 글 수
EACH, REPLY_EACH = 500, 200
MAX_REPLY = 1000
MAX_CHOICES = 5
MAX_LIST = 15
ASKING = timedelta(minutes=30)  # 어느 방인지 여쭌 뒤 번호로 답하실 수 있는 동안

# 뜻 판단이 안 될 때만 쓴다. 읽지 않고 읽은 것처럼 답하지 않게
ASKED = re.compile(r"방\S*\s.*(?:추려|정리|요약|뭐라|무슨|내용|얘기|이야기|말했)")

ONE_ROOM = "한 번에 한 방씩 볼 수 있습니다. 어느 방부터 볼까요?"
FAILED = "지금은 다른 방의 글을 읽지 못했습니다. 잠시 뒤에 다시 말씀해 주세요."
OWN_ROOM = "그 방은 지금 저와 이야기하시는 이 방입니다. 다른 방 이름을 말씀해 주세요."
LATER_SEND = "글을 보내는 일은 아직 하지 않았습니다. 보낼 글과 방을 따로 말씀해 주세요."


def start(message, args, earlier):
    """(읽을 것, 드릴 말). 읽을 것이 있으면 answer 로 이어진다."""
    names = args.get("rooms")
    names = [n.strip() for n in names if isinstance(n, str) and n.strip()] if isinstance(names, list) else []
    days = sorted(d for d in (memory._day(args.get("from_date")), memory._day(args.get("to_date"))) if d)
    days = [d.isoformat() for d in days]
    if len(set(names)) > 1:
        return None, ONE_ROOM
    if not names:
        return None, "어느 방의 글을 볼까요?\n\n" + _listed(message.room)
    found, problem = find(names[0], message.room)
    if problem:
        return None, problem
    if len(found) > 1:
        # 바로 앞에서 고르신 방이 그 안에 있으면 그 방이다
        last = mark(earlier[-1]) if earlier and earlier[-1].received_at > timezone.now() - ASKING else {}
        found = [r for r in found if r.pk == last.get("room")] or found
    if len(found) > 1:
        message.timings["read"] = {"choices": [r.pk for r in found], "days": days}
        return None, _which(found)
    return {"room": found[0].pk, "days": days}, ""


def mark(message):
    """읽은 방이나 여쭌 방을 적어 둔 것. 글 내용은 적지 않는다."""
    found = (message.timings or {}).get("read")
    return found if isinstance(found, dict) else {}


def picked(room, text):
    """바로 앞에서 어느 방인지 여쭈었고 번호나 이름으로 고르셨으면 (읽을 것, 그때 물으신 말)."""
    last = Message.objects.filter(room=room, status=Message.Status.DONE).order_by("-pk").first()
    choices = mark(last).get("choices") if last else None
    if not choices or last.received_at < timezone.now() - ASKING:
        return None
    number = outbound.PICK.fullmatch(text)
    if number:
        n = int(number[1])
        pk = choices[n - 1] if 0 < n <= len(choices) else None
    else:
        same = [r.pk for r in Room.objects.filter(pk__in=choices) if outbound._plain(r.name) == outbound._plain(text)]
        pk = same[0] if len(same) == 1 else None
    return ({"room": pk, "days": mark(last)["days"]}, last.text) if pk else None


def stub(message):
    """할 일을 고르는 쪽에 앞 대화로 넘길 말. 읽어 온 글은 한 글자도 넣지 않는다."""
    found = mark(message)
    room = Room.objects.filter(pk=found.get("room")).first()
    if room is None:
        return "(다른 방의 글을 보려고 어느 방인지 여쭈었음)"
    return f"('{digest._flat(room.name, 100)}' 방의 글을 읽고 답해 드렸음{', ' + '부터 '.join(found['days']) if found.get('days') else ''})"


def answer(message, todo, asked, history, timeout):
    """그 방의 글을 읽고 답을 만든다. (답, 쓴 토큰). 읽을 글이 없으면 제미나이를 부르지 않는다."""
    room = Room.objects.get(pk=todo["room"])
    problem = _closed(room)
    if problem:
        return problem, None
    message.timings["read"] = todo
    days = [memory._day(d) for d in todo["days"]]
    got = gather(room, days[0] if days else None, days[-1] if days else None)
    title = f"[{room.name.strip()}]{' 단톡방' if room.is_group else ''}"
    if not got["total"]:
        last = digest.timed(Message.objects.filter(room=room)).order_by("-talk_at").first()
        when = f"{_span(*days) if len(days) > 1 else _date(days[0])}에 " if days else ""
        return f"{title}에는 {when}저장된 글이 없습니다." + (
            f" 마지막으로 저장된 글은 {memory.when(last.talk_at)}에 온 것입니다." if last
            else " 답하기나 기록만으로 켜 두신 뒤에 온 글부터 저장됩니다."
        ), None
    notes = []
    if got["cut"]:
        notes.append(f"글이 많아 {'그 기간의 ' if days else ''}최근 {got['read']}건만 읽었습니다. 그 앞의 {got['cut']}건은 읽지 못했습니다.")
    if got["secret"]:
        notes.append(f"비밀번호나 번호 같은 것이 든 {got['secret']}건은 뺐습니다.")
    if not got["lines"]:
        return "\n\n".join([title, *notes]), None
    head = f"{title}\n{_span(got['first'], got['last'])} 글 {got['read']}건"
    frame = "\n\n".join([head, "", *(["\n".join(notes)] if notes else [])])
    made = gemini.read_room(asked, history, "\n".join(got["lines"]), room.is_group, got["cut"] > 0, MAX_REPLY - len(frame) - 2, timeout)
    return "\n\n".join([head, made.text, *(["\n".join(notes)] if notes else [])]), made


def gather(room, start=None, end=None):
    """그 기간에 온 글을 새것부터 담고 시간 차례로 돌려준다. 기간이 없으면 최근 글."""
    rows = digest.timed(Message.objects.filter(room=room))
    if start:
        rows = rows.filter(talk_at__gte=digest._at(start, time(0)), talk_at__lt=digest._at(end + timedelta(days=1), time(0)))
    total = rows.count()
    picked_rows = list(rows.order_by("-talk_at", "-pk").only(
        "sender", "text", "reply", "status", "sent_at", "received_at", "photo_id", "client_id", "replied_at"
    )[: MAX_ROWS if start else RECENT])
    shots = Counter(dict(Photo.objects.filter(
        room=room, message_client_id__in=[m.client_id for m in picked_rows]
    ).order_by().values_list("message_client_id").annotate(Count("pk"))))
    lines, used, secret, read, first, last = [], 0, 0, 0, None, None
    for m in picked_rows:
        line = _line(room, m, shots[m.client_id] or (1 if m.photo_id else 0))
        if line and used + len(line) > MAX_INPUT:
            break
        read += 1
        first, last = timezone.localtime(m.talk_at), last or timezone.localtime(m.talk_at)
        if line:
            used += len(line)
            lines.append(line)
        else:
            secret += 1
    return {"lines": lines[::-1], "total": total, "read": read, "cut": total - read, "secret": secret, "first": first, "last": last}


def _line(room, m, shots):
    """한 줄로. 비밀번호 같은 것이 들었으면 빈 글."""
    if memory.hide(m.text) != m.text:
        return ""
    text = digest._flat(m.text, EACH)
    only = ONLY_PHOTO.fullmatch(m.text.strip())
    if only or shots:
        told = re.search(r"\d+", m.text) if only else None
        count = f"(사진 {max(shots, int(told[0]) if told else 1)}장)"
        text = count if only else f"{text} {count}"
    at = timezone.localtime(m.talk_at)
    who = digest._flat(m.sender, 30) or "이름 없음"
    line = f"{at:%Y-%m-%d} {gemini._clock(at)} {who}: {text}"
    if m.reply and m.status == Message.Status.DONE and memory.hide(m.reply) == m.reply:
        line += f"\n{at:%Y-%m-%d} 안부장이 {who}에게 답함: {digest._flat(m.reply, REPLY_EACH)}"
    return line


def _date(moment):
    year = "" if moment.year == timezone.localdate().year else f"{moment.year}년 "
    return f"{year}{moment.month}월 {moment.day}일"


def _span(first, last):
    """'12월 30일 ~ 1월 1일'. 하루면 그날만."""
    days = [d.date() if isinstance(d, datetime) else d for d in (first, last)]
    return _date(first) if days[0] == days[1] else f"{_date(first)} ~ {_date(last)}"


def _names(room):
    return [room.name, *(old.name for old in room.old_names.all())]


def _plain(text):
    return outbound._plain(text).replace("에이전트", "agent").replace("에이젼트", "agent")


def find(name, owner_room):
    """(볼 수 있는 방들, 못 보는 까닭). 지금 이름, 옛 이름, 이름의 일부, 비슷한 이름 차례로 찾는다."""
    word = _plain(name)
    short = re.sub(r"(?:단체방|단톡방|대화방|채팅방|카톡방|톡방|단톡|방|님|씨)$", "", word)
    words = list(dict.fromkeys(w for w in (word, short) if w))
    shown, hidden = (
        list(rooms.order_by("name", "pk").prefetch_related("old_names")) for rooms in (Room.objects.active(), Room.objects.hidden())
    )
    plain = {r.pk: [_plain(n) for n in _names(r)] for r in (*shown, *hidden)}
    exact = [
        lambda r, w: plain[r.pk][0] == w,
        lambda r, w: w in plain[r.pk][1:],
        lambda r, w: len(w) >= 2 and any(w in n for n in plain[r.pk]),
        lambda r, w: any(len(n) >= 2 and n in w for n in plain[r.pk]),
    ]
    near = [lambda r, w: len(w) >= 3 and bool(difflib.get_close_matches(w, plain[r.pk], n=1, cutoff=0.75))]
    found = []
    for rooms, ways in ((shown, exact), (hidden, exact), (shown, near), (hidden, near)):
        for same in ways:
            for w in words:
                found = found or [r for r in rooms if same(r, w)]
    if not found:
        return [], f"'{name}' 방을 찾지 못했습니다.\n\n{_listed(owner_room)}"
    others = [r for r in found if r != owner_room]
    if not others:
        return [], OWN_ROOM
    able = [r for r in others if not _closed(r)]
    if not able:
        return [], "\n".join(_closed(r) for r in others[:MAX_CHOICES])
    if len(able) > MAX_CHOICES:
        return [], f"'{name}'에 맞는 방이 {len(able)}개나 됩니다. 방 이름을 조금 더 길게 말씀해 주세요."
    return able, ""


def _closed(room):
    """볼 수 없는 방이면 그 까닭. 예전에 저장된 글이 있어도 읽지 않는다."""
    if room.mode == "off" or room.deleted_at:
        state = "숨겨져 있어" if room.deleted_at else "꺼져 있어"
        return f"'{room.name.strip()}' 방은 {state} 읽지 않습니다. 보시려면 관리 화면에서 답하기나 기록만으로 켜 주세요."
    return ""


def _listed(owner_room):
    """볼 수 있는 방 이름. 최근에 글이 온 방부터."""
    rooms = [r for r in Room.objects.active().exclude(pk=owner_room.pk) if not _closed(r)]
    if not rooms:
        return "지금 볼 수 있는 방이 없습니다. 관리 화면에서 답하기나 기록만으로 켜신 방만 볼 수 있습니다."
    rooms.sort(key=lambda r: r.last_seen_at.timestamp() if r.last_seen_at else 0, reverse=True)
    more = f"\n그 밖에 {len(rooms) - MAX_LIST}개가 더 있습니다." if len(rooms) > MAX_LIST else ""
    return "볼 수 있는 방은 이런 방입니다.\n" + "\n".join(f"- {outbound._label(r)}" for r in rooms[:MAX_LIST]) + more


def _which(found):
    """어느 방인지 여쭙는 말. 이름이 같으면 마지막 글이 온 때로 가려 드린다."""
    labels = [outbound._label(r) for r in found]
    lines = [
        f"{n}. {label}" + (f" (마지막 알림 {memory.when(r.last_seen_at)})" if labels.count(label) > 1 and r.last_seen_at else "")
        for n, (r, label) in enumerate(zip(found, labels), 1)
    ]
    return "어느 방의 글을 볼까요? 번호로 말씀해 주세요.\n\n" + "\n".join(lines)
