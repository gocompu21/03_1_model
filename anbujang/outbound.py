"""대표님이 시키신 글을 다른 방에 보낸다.

대표님 방의 글만 여기로 온다(views). 제미나이는 방 이름과 보낼 글을 고를 뿐이고, 방은 서버가
답하기인 방에서 찾는다. 보낼 글은 확인을 받기 전에 저장해 그대로 보여 드리고, 뚜렷이 그렇다고
하시면 저장한 그 글을 한 번만 앱에 넘긴다. 보냈다는 말은 앱이 결과를 알려 온 뒤에만 한다.
"""

import difflib
import re
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from . import emoji, memory
from .models import Outbound, Room

WAIT = timedelta(minutes=10)  # 확인을 기다리는 시간
SEND_WITHIN = timedelta(minutes=2)  # 확인한 때부터 앱이 카톡에 넘길 수 있는 시간
REPORT_WITHIN = timedelta(minutes=3)  # 이때까지 결과가 없으면 모르는 것으로 본다
MAX_TEXT = 1000
MAX_CHOICES = 5

Status = Outbound.Status
REASONS = {"no_room", "expired", "failed", "unknown"}

# 이 말만 있을 때 곧바로 보낸다. 덧붙인 말이 있으면 제미나이가 뜻을 본다
YES = re.compile(
    r"(?:(?:응|네|넵|예|그래|그래요|좋아|좋아요|좋습니다|맞아|맞아요|오케이|ok|okay|ㅇㅇ|ㅇㅋ|"
    r"(?:그렇게|이대로|그대로|바로|얼른)?보내(?:줘|줘요|주세요|라|요|세요)?)[\s.,!~^]*)+", re.I)
NO = re.compile(r"(?:(?:아니|아니야|아니요|아뇨|취소|취소해|취소해줘|관둬|됐어|보내지마|보내지마요|보내지마세요)[\s.,!~]*)+")
# 제미나이가 승낙으로 보아도 이런 말이 있거나 보내라는 말이 없으면 한 번 더 여쭌다
AGREE = re.compile(r"보내|응|네|예|그래|좋|맞|ok|오케이|ㅇㅇ|ㅇㅋ", re.I)
DOUBT = re.compile(r"\?|말고|말아|말라|지\s*마|안\s|않|아니|바꾸|바꿔|고쳐|고치|빼|넣|추가|잠깐|나중|내일|이따|있다가|기다|예약|\d\s*시|분\s*뒤|까\b")
ORDER = re.compile(r"(?:방|에|에게|한테|께|님)\s.*(?:보내\s*(?:줘|라|주|봐)|전해\s*(?:줘|라|주)|전달해)")

PICK = re.compile(r"\s*(\d)\s*(?:번(?:\s*방)?)?(?:이?[요야]|에|으로)?[\s.!]*")  # 여러 방 가운데 고르는 번호

ROOM_WORD = re.compile(r"(?:단체방|단톡방|대화방|채팅방|카톡방|톡방|단톡|방|님|씨)$")  # 방 이름 뒤에 붙여 부르는 말

GUIDE = "보내시려면 '보내', 고치시려면 고칠 곳을, 그만두시려면 '아니'라고 해 주세요."
AGAIN = "아직 보내지 않았습니다. " + GUIDE
CANCELLED = "네, 보내지 않겠습니다."
DROPPED = "('{room}'에 보내려던 글은 보내지 않았습니다.)"
FAILED = "지금은 말씀을 제대로 알아듣지 못해 보내지 않았습니다. 잠시 뒤에 다시 말씀해 주세요."
LATER = "정해 둔 때에 보내는 것은 아직 할 수 없습니다. 지금 보낼 글이면 다시 말씀해 주세요."
ONE_ROOM = "한 번에 한 방에만 보낼 수 있습니다. 어느 방부터 보낼까요?"
WHICH = "어느 방에 보낼까요? 방 이름을 말씀해 주세요."
WHAT = "'{room}'에 뭐라고 보낼까요?"
TOO_LONG = f"한 번에 {MAX_TEXT}자까지만 보낼 수 있습니다. 조금 줄여서 다시 말씀해 주세요."
NOT_EXACT = "말씀하신 글과 조금 다를 수 있으니 잘 살펴봐 주세요."
NO_PHOTO = "사진은 보내지 못하고 글만 보냅니다."
OWN_ROOM = "이 방은 지금 저와 이야기하시는 방입니다. 다른 방 이름을 말씀해 주세요."

RESULTS = {
    "sent": "'{room}'에 보내도록 카톡에 넘겼습니다.",
    "no_room": "'{room}'에 보내지 못했습니다. 안부장 폰이 켜진 뒤로 그 방에 새 글이 온 적이 없어 보낼 길이 없습니다. 그 방에 새 글이 올라온 뒤에 다시 시켜 주세요.",
    "expired": "'{room}'에 보내지 못했습니다. 확인하신 뒤 2분이 지나 보내지 않고 멈췄습니다. 보내시려면 다시 말씀해 주세요.",
    "failed": "'{room}'에 보내지 못했습니다. 안부장 폰이 카톡에 글을 넘기지 못했습니다. 보내시려면 다시 말씀해 주세요.",
    "unknown": "'{room}'에 글이 나갔는지 알 수 없습니다. 카톡에서 직접 확인해 주세요. 두 번 나가지 않게 다시 보내지는 않았습니다.",
}


def clean(text):
    """보여 드릴 글과 나갈 글이 똑같게, 눈에 보이지 않는 글자를 먼저 없앤다."""
    if not isinstance(text, str):
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    # 가족 그림 글자를 잇는 U+200D 는 남긴다
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u00ad\u200b\u200c\u200e\u200f\u2028-\u202e\u2060-\u2069\ufeff]", "", text)
    return text.encode("utf-8", "ignore").decode().strip()


def waiting(room):
    """확인이나 방 고르기를 기다리는 글. 10분이 지나면 없던 일이 된다."""
    return Outbound.objects.select_related("target").filter(
        owner_room=room, status__in=[Status.CHOOSING, Status.DRAFT], created_at__gt=timezone.now() - WAIT
    ).first()


def reads_as_yes(draft, text):
    return draft.status == Status.DRAFT and reads_as_yes_word(text)


def reads_as_yes_word(text):
    return YES.fullmatch(re.sub(r"(?<=\S) +(?=\S)", "", text.strip())) is not None


def reads_as_no(text):
    return NO.fullmatch(re.sub(r"(?<=\S) +(?=\S)", "", text.strip())) is not None


def shortcut(draft, text):
    """제미나이 없이 알 수 있는 말: 'yes', 'no', 고른 방. 아니면 None."""
    if reads_as_no(text):
        return "no"
    if draft.status == Status.DRAFT:
        return "yes" if reads_as_yes(draft, text) else None
    rooms = list(Room.objects.filter(pk__in=draft.choices))
    rooms.sort(key=lambda r: draft.choices.index(r.pk))
    number = PICK.fullmatch(text)
    if number:
        return rooms[int(number[1]) - 1] if 0 < int(number[1]) <= len(rooms) else None
    same = [r for r in rooms if _plain(r.name) == _plain(text)]
    return same[0] if len(same) == 1 else None


def choose(draft, room):
    """여러 방 가운데 고르신 방으로 정하고 확인을 여쭌다."""
    problem = _closed(room)
    if problem:
        drop(draft)
        return problem
    draft.target, draft.target_name = room, room.name
    draft.status, draft.created_at = Status.DRAFT, timezone.now()
    draft.save(update_fields=["target", "target_name", "status", "created_at"])
    return show(draft)


def order(message, args, has_photo=False, draft=None, turns=()):
    """시키신 대로 보낼 글을 적어 두고 확인을 여쭐 말을 돌려준다. draft: 고치는 중인 글."""
    names = args.get("rooms")
    names = [n for n in names if isinstance(n, str) and n.strip()] if isinstance(names, list) else []
    if draft:
        drop(draft)  # 되묻는 사이에 "응"이라고 하셔도 앞의 글이 나가지 않게
    if args.get("later") is True:
        return LATER
    if len(names) > 1:
        return ONE_ROOM
    text, note = _text(message, args, turns, draft)
    if not text and draft:
        text = draft.text
    if len(text) > MAX_TEXT:
        return TOO_LONG
    if names:
        found, problem = find(names[0], message.room)
        if problem:
            return problem
    elif draft and draft.target:
        found = [draft.target]
    else:
        return WHICH
    if not text:
        return WHAT.format(room=found[0].name) if len(found) == 1 else "뭐라고 보낼까요?"
    Outbound.objects.filter(owner_room=message.room, status__in=[Status.CHOOSING, Status.DRAFT]).update(
        status=Status.CANCELLED)
    new = Outbound.objects.create(
        owner_room=message.room, ordered_by=message, text=text,
        target=found[0] if len(found) == 1 else None,
        target_name=found[0].name if len(found) == 1 else "",
        choices=[r.pk for r in found] if len(found) > 1 else [],
        status=Status.DRAFT if len(found) == 1 else Status.CHOOSING,
    )
    if new.status == Status.CHOOSING:
        labels = [_label(r) for r in found]
        lines = "\n".join(
            f"{n}. {label}" + (f" (마지막 알림 {memory.when(r.last_seen_at)})" if labels.count(label) > 1 and r.last_seen_at else "")
            for n, (r, label) in enumerate(zip(found, labels), 1)
        )
        return f"어느 방에 보낼까요? 번호로 말씀해 주세요.\n\n{lines}"
    return show(new, [note, NO_PHOTO if has_photo else ""])


def show(draft, notes=()):
    notes = [note for note in notes if note]
    return "\n\n".join([f"{_label(draft.target)}에 이렇게 보낼까요?", draft.text, *notes, GUIDE])


def confirm(draft, message):
    """승낙을 받은 글을 앱에 넘긴다. 넘겼으면 빈 글, 아니면 드릴 말."""
    if message.sent_at < draft.created_at:
        return show(draft)  # 보여 드리기 전에 쓰신 글이다
    problem = _closed(draft.target)
    if problem:
        drop(draft)
        return problem
    if draft.target.name != draft.target_name:
        return choose(draft, draft.target)  # 그사이 방 이름이 바뀌었다
    now = timezone.now()
    taken = Outbound.objects.filter(
        pk=draft.pk, status=Status.DRAFT, created_at=draft.created_at
    ).update(status=Status.HANDED, confirmed_by=message, confirmed_at=now)
    return "" if taken else "이미 처리한 글이라 다시 보내지 않았습니다."


def drop(draft):
    """기다리던 글을 없던 일로 한다. 이미 처리한 글이면 0."""
    return Outbound.objects.filter(pk=draft.pk, status__in=[Status.CHOOSING, Status.DRAFT]).update(status=Status.CANCELLED)


def handed(message):
    """이 글로 승낙을 받아 앱에 넘긴 것. 없으면 None."""
    return Outbound.objects.select_related("target").filter(confirmed_by=message).first()


def payload(row):
    """앱에 줄 것. 결과를 이미 들었거나 시간이 지났으면 None."""
    until = row.confirmed_at + SEND_WITHIN
    if row.status != Status.HANDED or timezone.now() >= until:
        return None
    return {
        "id": row.key, "room": row.target_name, "is_group": row.target.is_group, "text": row.text,
        **({"room_id": row.target.phone_id} if row.target.phone_id else {}),
        "expires_at": int(until.timestamp() * 1000),
    }


def report(row, ok, reason):
    """앱이 알려 온 결과를 적고 대표님께 드릴 말을 돌려준다. 처음 들은 결과를 바꾸지 않는다."""
    status = Status.SENT if ok else Status.UNKNOWN if reason == "unknown" else Status.FAILED
    now = timezone.now()
    first = Outbound.objects.filter(pk=row.pk, reported_at=None, status__in=[Status.HANDED, Status.UNKNOWN])
    if first.update(status=status, reason="" if ok else reason, reported_at=now):
        row.refresh_from_db()
        # 나중의 대화에서 안부장이 결과를 알고 이야기하게 한다
        type(row.confirmed_by).objects.filter(pk=row.confirmed_by_id).update(reply=result(row), replied_at=now)
    return result(row)


def result(row):
    key = "sent" if row.status == Status.SENT else row.reason or "unknown"
    return RESULTS[key].format(room=row.target_name)


def take_unknown(room):
    """끝내 결과가 오지 않은 글을 모르는 것으로 적고, 한 번만 말씀드릴 글을 돌려준다."""
    lines = []
    for row in Outbound.objects.filter(
        owner_room=room, status=Status.HANDED, confirmed_at__lt=timezone.now() - REPORT_WITHIN
    ):
        if Outbound.objects.filter(pk=row.pk, status=Status.HANDED).update(status=Status.UNKNOWN):
            row.status = Status.UNKNOWN
            lines.append(result(row))
            type(row.confirmed_by).objects.filter(pk=row.confirmed_by_id).update(reply=result(row))
    return "\n".join(lines)


def records(room, is_owner):
    """답을 만들 때 함께 넘길 글. 대표님 방이면 보낸 기록, 다른 방이면 그 방에 보낸 글."""
    if is_owner:
        rows = Outbound.objects.filter(owner_room=room).exclude(confirmed_at=None).order_by("-pk")[:5]
        lines = [
            f"- {memory.when(r.confirmed_at)} '{r.target_name}': {r.get_status_display()}. {memory.hide(r.text)[:100]}"
            for r in rows
        ]
        return (
            "<다른 방에 보낸 기록>\n" + ("\n".join(lines) or "없음") + "\n</다른 방에 보낸 기록>\n"
            "다른 방에 글을 보내는 일은 서버가 확인을 받고 따로 합니다. 이 답에서는 보냈다거나 보내겠다고 하지 않습니다. "
            "보냈는지 물으시면 이 기록대로만 말합니다."
        )
    rows = Outbound.objects.filter(target=room, status=Status.SENT, confirmed_at__gt=timezone.now() - timedelta(days=1))
    if room.context_from:
        rows = rows.filter(confirmed_at__gte=room.context_from)
    lines = [f"- {memory.when(r.confirmed_at)}: {memory.hide(r.text)[:300]}" for r in rows.order_by("-pk")[:3]]
    return "<당신이 이 방에 먼저 보낸 글>\n" + "\n".join(lines[::-1]) + "\n</당신이 이 방에 먼저 보낸 글>" if lines else ""


def match(name, rooms, near=False):
    """그 이름의 방들. 지금 이름, 옛 이름, 이름의 일부 차례로 찾는다. near: 한두 글자 다른 이름."""
    rooms = list(rooms.order_by("name", "pk").prefetch_related("old_names"))
    plain = {r.pk: [_plain(n) for n in (r.name, *(old.name for old in r.old_names.all()))] for r in rooms}
    word = _plain(name)
    words = [w for w in dict.fromkeys((word, ROOM_WORD.sub("", word))) if w]
    ways = [
        lambda r, w: plain[r.pk][0] == w,
        lambda r, w: w in plain[r.pk][1:],
        lambda r, w: len(w) >= 2 and any(w in n for n in plain[r.pk]),
        lambda r, w: any(len(n) >= 2 and n in w for n in plain[r.pk]),
    ]
    if near:
        ways = [lambda r, w: len(w) >= 3 and bool(difflib.get_close_matches(w, plain[r.pk], n=1, cutoff=0.75))]
    for same in ways:
        for w in words:
            found = [r for r in rooms if same(r, w)]
            if found:
                return found
    return []


def find(name, owner_room):
    """(보낼 수 있는 방들, 못 보내는 까닭). 방이 여럿이면 여쭤야 한다."""
    rooms = list(Room.objects.active().filter(is_new=False).order_by("name", "pk"))
    found = match(name, Room.objects.active()) or match(name, Room.objects.active(), near=True)
    if found == [owner_room]:
        return [], OWN_ROOM
    found = [r for r in found if r != owner_room]
    able = [r for r in found if r.reply_allowed]
    if able:
        if len(able) > MAX_CHOICES:
            return [], f"'{name}'에 맞는 방이 {len(able)}개나 됩니다. 방 이름을 조금 더 길게 말씀해 주세요."
        return able, ""
    if found:
        return [], _closed(found[0]) if len(found) == 1 else (
            "보낼 수 있는 방이 아닙니다. 답하기로 켜 두신 방에만 보냅니다.\n\n"
            + "\n".join(f"- {_label(r)}: {MODES[r.mode]}" for r in found[:MAX_CHOICES])
        )
    able = [r for r in rooms if r.reply_allowed and r != owner_room]
    near = difflib.get_close_matches(_plain(name), [_plain(r.name) for r in able], n=MAX_CHOICES, cutoff=0.4)
    near = [r for r in able if _plain(r.name) in near] or able[:MAX_CHOICES]
    if not near:
        return [], "답하기로 켜 두신 다른 방이 없어 보낼 곳이 없습니다. 관리 화면에서 방을 켜 주세요."
    return [], f"'{name}' 방을 찾지 못했습니다. 보낼 수 있는 방은 이런 방입니다.\n\n" + "\n".join(f"- {_label(r)}" for r in near)


MODES = {"answer": "답하기", "log": "기록만", "off": "꺼짐"}


def _closed(room):
    """보낼 수 없는 방이면 그 까닭."""
    room.refresh_from_db()
    if room.deleted_at:
        return f"'{room.name}' 방은 숨겨져 있어 보내지 않습니다."
    if not room.reply_allowed:
        state = "기록만 하는" if room.log_only else "꺼져 있는"
        return f"'{room.name}' 방은 {state} 방이라 보내지 않습니다. 보내시려면 관리 화면에서 답하기로 켜 주세요."
    return ""


def _label(room):
    return f"[{room.name}]{' 단톡방' if room.is_group else ''}"


def _plain(text):
    plain = re.sub(r"[\W_]", "", text.casefold()) or re.sub(r"\s", "", text)
    return re.sub("에이[전젼]트", "agent", plain)


def _text(message, args, turns, draft=None):
    """(보낼 글, 덧붙일 말). 그대로 전하라고 하신 말은 원래 글에서 그대로 떼어 온다."""
    exact = clean(args.get("exact"))
    # 대표님이 쓰지 않으신 이모지는 보내지 않는다
    own = "\n".join([message.text, *(turn.text for turn in turns), draft.text if draft else ""])
    if not exact:
        return emoji.only_from(clean(args.get("draft")), own), ""
    words = re.escape(re.sub(r"\s+", " ", exact)).replace(r"\ ", r"\s+")
    for source in (message.text, *(t for turn in reversed(turns) for t in (turn.text, turn.reply))):
        same = re.search(words, source)
        if same:
            return clean(same[0]), ""
    return emoji.only_from(exact, own), NOT_EXACT
