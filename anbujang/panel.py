"""관리 화면 /dashboard/anbujang/ (관리자 전용).

왼쪽 메뉴, 가운데 목록, 오른쪽 자세히. 고른 것마다 주소가 따로 있어 새로 고침해도
그대로이고, 폰에서는 목록과 자세히가 한 번에 하나씩 보인다(opened).
"""

import re
from datetime import date, datetime, timezone as dt_timezone
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Sum, When
from django.db.models.functions import TruncDate
from django.http import FileResponse, Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import digest, gemini, library, memory, outbound, photos, pretty, rooms as known_rooms, title, usage, videos, views, watch
from .models import LINK_DAYS, Digest, Memory, Message, Outbound, Photo, Room, Setting, Summary

PAGE_SIZE = 20
PHOTO_PAGE_SIZE = 24
NEARLY_FULL = 80  # 하루 상한의 몇 %부터 얼마 안 남았다고 알릴지
ROOM_TALKS = 30  # 방의 대화창에 한 번에 가져올 글

LINK = re.compile(r"https://[^\s<>\"'`]{1,2000}", re.I)
TITLE_KEPT, NO_TITLE_KEPT = 6 * 3600, 600  # 초. 유튜브에서 받은 제목, 받지 못했다는 것을 기억하는 동안

# 방의 상태 셋
REPLY, LOG, OFF = "answer", "log", "off"
MODES = {REPLY: "답하기", LOG: "기록만", OFF: "꺼짐"}

# 답한 글(답하려던 글도). 그 밖의 상태는 답하지 않고 적어만 둔 글이라, 대화 기록에서는 처음에
# 감추고 '모든 글'에서 한 줄로 가볍게 보인다. 방을 열면 처음부터 모두 보인다
ANSWERED = [Message.Status.DONE, Message.Status.PENDING, Message.Status.FAILED, Message.Status.LIMITED]

SETTING_PARTS = {
    "usage": "하루 상한과 사용량",
    "names": "대표님 방과 알림",
    "rules": "지금 규칙",
    "memory": "기억하는 것",
    "sent": "대표님 지시로 보낸 글",
    "moved": "옛 방에 잇기",
    "digest": "아침 정리",
}
HELP_PARTS = {
    "call": "부르는 법",
    "pause": "잠깐 멈추는 법",
    "check": "답이 안 올 때 차례로 볼 것",
    "privacy": "저장되는 것과 구글로 가는 것",
    "mistake": "답이 틀릴 수도 있습니다",
}


class LimitForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["daily_limit"]


class DigestForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["digest_on", "digest_minute", "digest_logged"]


class NotifyForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["notify_room"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notify_room"].queryset = notify_choices()


def notify_choices():
    return Room.objects.active().filter(is_group=False, reply_allowed=True)


class OwnerForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["owner_room"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner_room"].queryset = owner_choices()


def owner_choices():
    """'답하는 방' 목록의 1:1 방. 꺼 둔 방도 고를 수 있다."""
    return Room.objects.active().filter(is_group=False, is_new=False)


class RoomForm(forms.Form):
    name = forms.CharField(max_length=100)
    is_group = forms.TypedChoiceField(
        choices=[("0", "1:1"), ("1", "단톡방")], coerce=lambda v: v == "1"
    )
    mode = forms.ChoiceField(choices=list(MODES.items()))


def _quota(setting):
    """오늘 쓴 건수. 폰의 글을 받을 때 상한을 보는 것과 같은 수를 쓴다."""
    limit, used = setting.daily_limit, usage.count_today()
    if used >= limit:
        note = f"하루 상한 {limit}건을 다 써서 오늘은 더 답하지 않습니다."
    elif used * 100 >= limit * NEARLY_FULL:
        note = f"얼마 안 남음: 오늘 {used}건 써서 {limit - used}건 남았습니다."
    else:
        note = ""
    return {
        "limit": limit,
        "used": used,
        "left": max(limit - used, 0),
        "percent": min(used * 100 // limit, 100),
        "note": note and f"{note} 밤 12시(자정)에 다시 0건부터 셉니다.",
    }


@login_required
@staff_member_required
@never_cache
def quota(request):
    """열어 둔 화면이 오늘 쓴 건수만 새로 고칠 때 부른다."""
    return JsonResponse(_quota(Setting.load()))


def _frame(section, **more):
    """모든 구역이 함께 쓰는 값: 옆 메뉴의 새 방 수와 오늘 쓴 건수, 켜기 안내."""
    setting = Setting.load()
    return {
        "section": section,
        "setting": setting,
        "owner_room": setting.owner_room,
        "quota": _quota(setting),
        "found_count": Room.objects.active().filter(is_new=True).count(),
        **more,
    }


def _needs_told(room, mode, is_group):
    """안내를 확인해야 하나: 답하지 않던 방에서 답하게 하거나, 답하는 방의 종류를 바꿀 때."""
    already_on = room is not None and room.mode == REPLY and room.is_group == is_group
    return mode == REPLY and not already_on


def _light(page):
    """그 쪽의 글마다 한 줄로 보일지 정한다."""
    for message in page:
        message.is_light = message.status not in ANSWERED
    return page


def _chat(talks, owner_room, single=False):
    """대화창의 말풍선들. talks 는 한 쪽의 글(대표님 지시로 보낸 글도)이고, 오래된 것부터 늘어놓는다.

    답은 답한 때의 자리에 놓인다. 늦게 온 글에 한 답이 그 뒤에 쓴 글보다 아래에 있을 수 있다.

    쓴 글은 오른쪽, 안부장 답은 왼쪽. 단톡방에서는 대표님 방의 이름(옛 이름도)으로 온 글만
    오른쪽이고, 대표님 방을 정하지 않았거나 이름이 다르면 왼쪽에 이름과 함께 둔다.
    """
    owner = title.Title(title.names_of(owner_room))
    shots = _photos_of([m for m in talks if isinstance(m, Message)])
    rows = []

    def add(m, side, who, at, part="", note="", text=None, last=True, unsent=""):
        # part: 받은 글 "", 함께 온 사진 "p", 안부장 답 "a"(나눠 보냈으면 "a", "a1", "a2"…), 그 글의 영상 카드는 뒤에 "v"
        # unsent: 대표님 지시로 보냈지만 카톡에 나갔다고 확인하지 못한 글의 상태
        is_reply, ordered = part.startswith("a"), isinstance(m, Outbound)
        text = m.text if text is None else text
        rows.append({
            "m": m, "key": f"{_cursor(m)}{part}", "ordered": ordered, "unsent": unsent,
            "side": side, "who": who, "at": timezone.localtime(at), "part": part, "is_reply": is_reply, "note": note,
            "html": pretty.dress(text, answer=is_reply), "last": last, "card": None,
            "kind": pretty.kind(m.text) if not part and m.room.is_group else "",
            "photos": shots[m.pk] if part == "p" else [],
            "shape": photos.shape(shots[m.pk][0]) if part == "p" and len(shots[m.pk]) == 1 else None,
            "under_photo": not part and bool(shots[m.pk]),
        })
        card = None if single or part == "p" or unsent else _card(text)
        if card:
            # 카톡처럼 글 아래에 따로. 글 하나에 카드 하나이고, 주소만 온 글이면 글 없이 카드만
            only = (ordered or not is_reply) and text.strip() == card["url"]
            words = rows.pop() if only else rows[-1]
            rows.append({**words, "key": words["key"] + "v", "part": part + "v", "card": card, "kind": "", "note": note if only else "", "under_photo": False})

    for m in sorted(talks, key=_place):
        if isinstance(m, Outbound):
            add(m, "left", "안부장", m.talk_at, part="a", note="대표님 지시", unsent=_unsent(m))
            continue
        mine = not m.room.is_group or owner.is_mine(m.sender)
        quiet = m.is_silent or (single and m.status not in ANSWERED)
        side, note = "right" if mine else "left", m.status_text if quiet else ""
        # 카톡처럼 사진은 말풍선 없이 따로, 함께 쓴 글은 그 아래 말풍선에
        alone = bool(shots[m.pk]) and bool(photos.ONLY_PHOTO.fullmatch(m.text.strip()))
        if shots[m.pk]:
            add(m, side, m.sender, m.talk_at, part="p", note=note if alone else "")
        if not alone:
            add(m, side, m.sender, m.talk_at, note=note)
        if m.reply or m.status in (Message.Status.PENDING, Message.Status.FAILED):
            note = m.status_text if m.status == Message.Status.LIMITED else ""
            pieces = videos.replies(m) or [m.reply]  # 카톡에 영상마다 나눠 보낸 답
            for n, piece in enumerate(pieces):
                add(
                    m, "left", "안부장", max(m.replied_at or m.talk_at, m.talk_at), part=f"a{n or ''}",
                    note=note if n == len(pieces) - 1 else "", text=piece, last=n == len(pieces) - 1,
                )
    rows.sort(key=lambda row: row["at"])
    before = None
    for row in rows:
        # 카톡처럼 같은 사람이 같은 분에 이어 쓴 글은 첫 글에만 이름·꼬리를, 마지막 글에만 시각을 단다.
        # 이어 붙인 대화는 rooms.html 의 tidy 가 같은 규칙으로 다시 맞춘다
        row["minute"] = row["at"].replace(second=0, microsecond=0)
        row["new_day"] = before is None or before["at"].date() != row["at"].date()
        row["first"] = before is None or any(before[k] != row[k] for k in ("minute", "side", "who", "is_reply"))
        row["clock"] = True
        if not row["first"]:
            before["clock"] = False
        before = row
    return rows


def _unsent(row):
    """대표님 지시로 보낸 글이 카톡에 나갔다고 확인하지 못했으면 그 상태. 나갔으면 빈 글자."""
    status = row.status
    if status == Outbound.Status.HANDED and row.confirmed_at < timezone.now() - outbound.REPORT_WITHIN:
        status = Outbound.Status.UNKNOWN  # 기록은 대표님이 다음 글을 쓰실 때 고쳐진다(outbound.take_unknown)
    return {Outbound.Status.SENT: "", Outbound.Status.HANDED: "보내는 중"}.get(status, Outbound.Status(status).label)


def _card(text):
    """글에 든 첫 유튜브 영상의 카드. 제목은 이미 아는 것만 넣고, 나머지는 화면이 video 로 따로 가져온다."""
    for found in LINK.finditer(text):
        url = found[0].rstrip(".,;:!?)]}」』…")
        number = videos.video_id(url)
        if number:
            return {"id": number, "url": url, "title": cache.get(f"anbujang:video:{number}") or ""}
    return None


@login_required
@staff_member_required
@never_cache
def video(request, number):
    """카드에 적을 영상 제목. 유튜브가 늦어도 대화창이 기다리지 않게 화면이 따로 부른다."""
    if not videos.VIDEO_ID.fullmatch(number):
        raise Http404
    key = f"anbujang:video:{number}"
    name = cache.get(key)
    if name is None:
        found = videos._check(videos._web(), f"https://www.youtube.com/watch?v={number}")
        name = found.title if found else ""
        cache.set(key, name, TITLE_KEPT if name else NO_TITLE_KEPT)
    return JsonResponse({"title": name})


def _photos_of(talks):
    """글마다 함께 온 사진 모두. 글에는 첫 장만 적혀 있고 나머지는 글의 앱 고유값으로 찾는다."""
    found = {m.pk: [m.photo] if m.photo else [] for m in talks}
    of = {(m.room_id, m.client_id): m for m in talks}
    for photo in Photo.objects.filter(
        room__in={m.room_id for m in talks}, message_client_id__in=[m.client_id for m in talks]
    ).exclude(file="").order_by("pk"):
        m = of.get((photo.room_id, photo.message_client_id))
        if m and photo.pk != m.photo_id:
            found[m.pk].append(photo)
    return found


def _messages():
    """카톡에 온 때(talk_at) 차례로, 새것부터.

    폰이 글을 늦게 올리기도 해서 서버가 받은 때와 다르다. 폰이 알린 시각이 비었거나(0)
    받은 때보다 뒤면 받은 때를 쓴다.
    """
    wrong = Q(sent_at__gt=F("received_at")) | Q(sent_at__lt=datetime(2010, 1, 1, tzinfo=dt_timezone.utc))
    return Message.objects.select_related("room", "photo", "photo_link").annotate(
        talk_at=Case(When(wrong, then=F("received_at")), default=F("sent_at"))
    ).order_by("-talk_at", "-pk")


def _ordered():
    """대표님 지시로 보낸 글. 승낙하신 것만이고, 자리는 바뀌지 않게 승낙하신 때로 정한다."""
    return Outbound.objects.exclude(confirmed_at=None).annotate(talk_at=F("confirmed_at")).order_by("-talk_at", "-pk")


def _cursor(m):
    """대화창에서 글을 가리키는 이름. 받은 글은 pk, 대표님 지시로 보낸 글은 앞에 o 를 붙인다."""
    return f"o{m.pk}" if isinstance(m, Outbound) else str(m.pk)


def _place(m):
    """대화창의 차례. 같은 때면 받은 글이 먼저다."""
    return m.talk_at, isinstance(m, Outbound), m.pk


def _past(rows, here, way):
    """rows 가운데 here 보다 앞선(lt)·뒤의(gt) 글. 차례는 _place 와 같다."""
    here_sent, rows_sent = isinstance(here, Outbound), rows.model is Outbound
    found = Q(**{f"talk_at__{way}": here.talk_at})
    if here_sent == rows_sent:
        found |= Q(talk_at=here.talk_at, **{f"pk__{way}": here.pk})
    elif here_sent == (way == "lt"):
        found |= Q(talk_at=here.talk_at)
    return rows.filter(found)


def _window(talks, params):
    """대화창에 보일 글 한 묶음과 그 앞뒤에 글이 더 있는지. talks: _room_talks 가 준 두 갈래의 글.

    before·after: 이 글(_cursor)보다 앞선·뒤의 글. day: 그날 첫 글부터. 없으면 맨 끝의 글.
    쪽 번호는 새 글이 오면 밀리므로 글을 기준으로 잇는다. 그사이 글은 읽지 않는다.
    """
    def one_more(parts, upward=False):
        # 갈래마다 한 묶음씩 읽어 차례대로 섞으면 그 앞의 한 묶음은 빠짐이 없다
        rows = [m for part in parts for m in (part.reverse() if upward else part)[:ROOM_TALKS + 1]]
        rows.sort(key=_place, reverse=not upward)
        return rows[:ROOM_TALKS], len(rows) > ROOM_TALKS

    for side in ("before", "after"):
        if side not in params:
            continue
        # 답한 글만 보더라도 기준 글은 그사이 상태가 바뀌었을 수 있어 모든 글에서 찾는다
        pk = params[side]
        rows, pk = (_ordered(), pk[1:]) if pk.startswith("o") else (_messages(), pk)
        here = rows.filter(pk=pk).first() if pk.isdecimal() and len(pk) < 19 else None
        if here is None:
            raise Http404
        if side == "before":
            rows, more = one_more([_past(part, here, "lt") for part in talks])
            return {"talks": rows[::-1], "older": more, "newer": True}
        rows, more = one_more([_past(part, here, "gt") for part in talks], upward=True)
        return {"talks": rows, "older": True, "newer": more}
    try:
        day = date.fromisoformat(params.get("day", ""))
        start = timezone.make_aware(datetime(day.year, day.month, day.day))
        rows, more = one_more([part.filter(talk_at__gte=start) for part in talks], upward=True)
        if rows:
            older = any(part.filter(talk_at__lt=start).exists() for part in talks)
            return {"talks": rows, "older": older, "newer": more, "day": day}
    except (ValueError, OverflowError):
        pass
    rows, more = one_more(talks)
    return {"talks": rows[::-1], "older": more, "newer": False}


def _room_talks(request, room):
    """그 방의 글 두 갈래: 받은 글(고른 것이 '답한 글'이면 답한 글만), 대표님 지시로 그 방에 보낸 글."""
    talks = _messages().filter(room=room)
    show_all = request.GET.get("show") != "answered"
    return [talks if show_all else talks.filter(status__in=ANSWERED), _ordered().filter(target=room)], show_all


@login_required
@staff_member_required
@never_cache
def days(request, pk):
    """달력을 열 때 부른다. 대화가 있는 날(한국 날짜)과 오늘."""
    talks, _ = _room_talks(request, get_object_or_404(Room, pk=pk))
    found = {
        d for part in talks
        for d in part.order_by().annotate(day=TruncDate("talk_at")).values_list("day", flat=True).distinct()
    }
    return JsonResponse({"days": sorted(d.isoformat() for d in found), "today": timezone.localdate().isoformat()})


def _back(request, name, *args):
    """바꾼 뒤 보던 자리로. 이 관리 화면 밖의 주소는 따르지 않는다."""
    url = request.POST.get("next", "")
    if url.startswith(reverse("anbujang_panel:index")) and url_has_allowed_host_and_scheme(url, None):
        return HttpResponseRedirect(url)
    return redirect(f"anbujang_panel:{name}", *args)


@login_required
@staff_member_required
@never_cache
def index(request, pk=None):
    """방. pk 가 없으면 넓은 화면의 오른쪽에 대표님 방(없으면 첫 방)을 보인다."""
    frame = _frame("rooms", opened=pk is not None)
    setting = frame["setting"]
    rooms = Room.objects.active().filter(is_new=False)
    if pk is not None:
        room = get_object_or_404(Room, pk=pk)
    else:
        room = min(rooms, key=lambda r: (r.pk != setting.owner_room_id, not r.reply_allowed), default=None)
    mode = room.mode if room else OFF
    talks, show_all = _room_talks(request, room)
    window = _window(talks, request.GET) if room else {"talks": []}
    if window["talks"]:
        window.update(first=_cursor(window["talks"][0]), last=_cursor(window["talks"][-1]))
    return render(request, "anbujang/rooms.html", {
        **frame,
        "room": room,
        **window,
        "mode": mode,
        "rows": _chat(window["talks"], setting.owner_room),
        "show_all": show_all,
        "notes": room.memories.all() if room else [],
        "summary": Summary.objects.filter(room=room).exclude(text="").first() if room else None,
        "rooms": rooms,
        "groups": [(key, name, [r for r in rooms if r.mode == key]) for key, name in MODES.items()],
        "found": Room.objects.active().filter(is_new=True).order_by("-last_seen_at", "name"),
        "hidden": Room.objects.hidden().order_by("-deleted_at"),
        "auto_count": Room.objects.filter(auto_added=True).count(),
        "auto_max": views.MAX_AUTO_ROOMS,
        "notify_room": setting.notify_room,
        "notify_now": setting.notify_now,
    })


@login_required
@staff_member_required
@never_cache
def log(request, pk=None):
    """대화 기록. 찾기와 쪽 나누기는 서버에서 하고 한 쪽만 읽는다."""
    rows = _messages()
    query = {}
    word = request.GET.get("q", "").replace("\0", "").strip()[:100]
    if word:
        query["q"] = word
        rows = rows.filter(
            Q(text__icontains=word) | Q(reply__icontains=word)
            | Q(sender__icontains=word) | Q(room__name__icontains=word)
        )
    talked = Room.objects.filter(Exists(Message.objects.filter(room=OuterRef("pk"))))
    room = next((r for r in talked if str(r.pk) == request.GET.get("room")), None)
    if room:
        query["room"] = room.pk
        rows = rows.filter(room=room)
    status = request.GET.get("status")
    if status == "all":
        query["status"] = status
    elif status in Message.Status.values:
        query["status"] = status
        rows = rows.filter(status=status)
    else:
        rows = rows.filter(status__in=ANSWERED)
    page = _light(Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page")))
    chosen = get_object_or_404(_messages(), pk=pk) if pk is not None else next(iter(page), None)
    frame = _frame("log", opened=pk is not None)
    return render(request, "anbujang/log.html", {
        **frame,
        "rows": _chat([chosen], frame["owner_room"], single=True) if chosen else [],
        "page": page,
        "m": chosen,
        "word": word,
        "chosen_room": room,
        "talked": talked,
        "status": query.get("status"),
        "statuses": Message.Status.choices,
        "query": urlencode(query),
        "here_query": urlencode({**query, **({"page": page.number} if page.number > 1 else {})}),
    })


@login_required
@staff_member_required
@never_cache
def settings_page(request, part=None):
    if part is not None and part not in SETTING_PARTS:
        raise Http404
    frame = _frame("settings", opened=part is not None, part=part or "usage", parts=SETTING_PARTS)
    setting, part = frame["setting"], frame["part"]
    if part == "sent":
        frame["sent_rows"] = Paginator(
            Outbound.objects.exclude(confirmed_at=None), PAGE_SIZE
        ).get_page(request.GET.get("page"))
    if part == "moved":
        moved = known_rooms.moved()
        frame.update(moved=moved, old_rooms=known_rooms.old_rooms(), same_rooms=_same_rooms(moved, setting))
    if part == "digest":
        rows = Digest.objects.all()
        day = request.GET.get("day", "")
        page = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
        frame.update(
            digests=page, minutes=Setting._meta.get_field("digest_minute").choices, digest_to=digest.owner_now(setting),
            shown=next((d for d in rows if day == f"{d.day:%Y-%m-%d}"), None) or next(iter(page), None),
            days=digest.days(), max_kakao=digest.MAX_KAKAO,
        )
    if part == "usage":
        frame.update(
            limit_reply=views.LIMIT_REPLY,
            **_photo_space(),
            periods=[
                ("오늘", usage.summary(usage.today_start())),
                ("이번 달", usage.summary(usage.month_start())),
            ],
        )
    elif part == "names":
        frame.update(
            owner_choices=owner_choices(),
            notify_room=setting.notify_room,
            notify_now=setting.notify_now,
            notify_choices=notify_choices(),
            title_here=title.TO_OWNER,
            title_elsewhere=title.ELSEWHERE,
        )
    elif part == "rules":
        frame.update(
            rooms=Room.objects.active().filter(is_new=False, reply_allowed=True),
            log_rooms=Room.objects.active().filter(is_new=False, reply_allowed=False, log_only=True),
            material_chars=library.MAX_TOTAL,
            link_days=LINK_DAYS,
            group_links=settings.ANBUJANG_GROUP_PHOTO_LINKS,
            group_photo_reply=views.GROUP_PHOTO_REPLY,
            quiz_rooms=settings.ANBUJANG_QUIZ_ROOMS,
            server_rate=views.RATE_LIMIT,
            history_turns=memory.KEEP,
            title_here=title.TO_OWNER,
            title_elsewhere=title.ELSEWHERE,
            max_notes=memory.MAX_NOTES,
            video_count=videos.COUNT,
            watch_minutes=watch.MAX_MINUTES,
            watch_seconds=watch.DONE_BY,
            max_text=views.MAX_TEXT_LENGTH,
            max_reply=gemini.MAX_REPLY_LENGTH,
            model=settings.ANBUJANG_MODEL,
            timeout=settings.ANBUJANG_TIMEOUT,
        )
    else:
        frame["remembering"] = Room.objects.active().filter(
            Q(memories__isnull=False) | Q(summary__text__gt="")
        ).distinct().select_related("summary").prefetch_related("memories")
    return render(request, "anbujang/settings.html", frame)


@login_required
@staff_member_required
@never_cache
def help_page(request, part=None):
    if part is not None and part not in HELP_PARTS:
        raise Http404
    return render(request, "anbujang/help.html", _frame(
        "help",
        opened=part is not None,
        part=part or "call",
        parts=HELP_PARTS,
        link_days=LINK_DAYS,
        group_links=settings.ANBUJANG_GROUP_PHOTO_LINKS,
        quiz_rooms=settings.ANBUJANG_QUIZ_ROOMS,
        history_turns=memory.KEEP,
        watch_minutes=watch.MAX_MINUTES,
        around_max=memory.AROUND,
    ))


@login_required
@staff_member_required
@never_cache
def photo(request, pk):
    row = get_object_or_404(Photo.objects.exclude(file=""), pk=pk)
    when = timezone.localtime(row.sent_at or row.created_at)
    try:
        return FileResponse(
            row.file.open("rb"),
            content_type="image/jpeg",
            as_attachment=request.GET.get("download") == "1",
            filename=f"카톡사진_{when:%Y%m%d_%H%M}_{row.pk}.jpg",
        )
    except FileNotFoundError:
        raise Http404 from None


@login_required
@staff_member_required
@never_cache
def photo_small(request, pk):
    row = get_object_or_404(Photo.objects.exclude(file=""), pk=pk)
    try:
        return FileResponse(open(photos.small(row), "rb"), content_type="image/jpeg")
    except OSError:
        raise Http404 from None


@login_required
@staff_member_required
@never_cache
def photo_list(request):
    rows = Photo.objects.exclude(file="").select_related("room").order_by("-created_at", "-pk")
    return render(request, "anbujang/photo_list.html", {
        **_frame("settings", opened=True, part="photos", parts=SETTING_PARTS),
        "page": Paginator(rows, PHOTO_PAGE_SIZE).get_page(request.GET.get("page")),
        **_photo_space(),
    })


def _photo_space():
    free, percent = photos.disk()
    return {
        "photo_total": Photo.objects.exclude(file="").aggregate(n=Count("pk"), size=Sum("size", default=0)),
        "disk_free": free,
        "disk_percent": percent,
        "disk_low": free < photos.MIN_FREE,
    }


@login_required
@staff_member_required
@require_POST
def save_limit(request):
    form = LimitForm(request.POST, instance=Setting.load())
    if form.is_valid():
        form.instance.save(update_fields=["daily_limit"])
        messages.success(request, f"하루 상한을 {form.instance.daily_limit}건으로 바꿨습니다.")
    else:
        messages.error(request, "바꾸지 않았습니다. 하루 상한은 1에서 1000 사이의 숫자로 적어 주세요.")
    return _back(request, "settings", "usage")


@login_required
@staff_member_required
@require_POST
def save_digest(request):
    form = DigestForm(request.POST, instance=Setting.load())
    if form.is_valid():
        # 다른 설정을 함께 덮지 않게 이 칸들만 저장한다
        form.instance.save(update_fields=list(form.fields))
        when = form.instance.get_digest_minute_display()
        messages.success(request, f"아침 정리를 {when}에 보냅니다." if form.instance.digest_on else "아침 정리를 보내지 않습니다.")
    else:
        messages.error(request, "바꾸지 않았습니다. 시각을 목록에서 골라 주세요.")
    return redirect("anbujang_panel:settings", "digest")


@login_required
@staff_member_required
@require_POST
def make_digest(request):
    """폰이 꺼져 있어 만들지 못한 날의 정리를 만든다."""
    day = next((d for d in digest.days() if f"{d:%Y-%m-%d}" == request.POST.get("day")), None)
    if day is None:
        messages.error(request, "만들지 않았습니다. 목록에 있는 날을 골라 주세요.")
        return redirect("anbujang_panel:settings", "digest")
    if digest.make(day, again=True) == digest.WAIT:
        messages.success(request, f"{day.month}월 {day.day}일의 정리를 만들고 있습니다. 30초쯤 뒤에 화면을 새로 고쳐 주세요.")
    else:
        messages.error(request, "만들지 않았습니다. 오늘 남은 건수가 있는지 보시고 다시 눌러 주세요.")
    return redirect(f"{reverse('anbujang_panel:settings', args=['digest'])}?day={day:%Y-%m-%d}")


@login_required
@staff_member_required
@require_POST
def save_notify(request):
    form = NotifyForm(request.POST, instance=Setting.load())
    if not form.is_valid():
        messages.error(request, "바꾸지 않았습니다. 켜진 1:1 방 가운데 골라 주세요.")
    else:
        # 하루 상한을 함께 덮지 않게 이 칸만 저장한다
        form.instance.save(update_fields=["notify_room"])
        room = form.instance.notify_room
        messages.success(
            request,
            f"새 방이 생기면 '{room.name}' 카톡으로 알려 드립니다." if room else "새 방 알림을 받지 않습니다.",
        )
    return _back(request, "settings", "names")


@login_required
@staff_member_required
@require_POST
def save_owner(request):
    form = OwnerForm(request.POST, instance=Setting.load())
    if not form.is_valid():
        messages.error(request, "바꾸지 않았습니다. '답하는 방'에 있는 1:1 방 가운데 골라 주세요.")
    else:
        # 하루 상한을 함께 덮지 않게 이 칸만 저장한다
        form.instance.save(update_fields=["owner_room"])
        room = form.instance.owner_room
        messages.success(
            request,
            f"'{room.name}' 방에서만 '대표님'이라 부릅니다." if room
            else "대표님 방을 비웠습니다. 모든 방에서 이름으로 부릅니다.",
        )
    return _back(request, "settings", "names")


@login_required
@staff_member_required
@require_POST
def switch_room(request, pk):
    room = get_object_or_404(Room.objects.active(), pk=pk)
    mode = {"1": REPLY, "log": LOG, "0": OFF}.get(request.POST.get("on"))
    if mode and _needs_told(room, mode, room.is_group) and not _told(request):
        messages.error(request, "켜지 않았습니다. 방은 안내를 확인한 뒤에 켤 수 있습니다.")
    elif mode:
        room.mode = mode
        if mode != OFF:
            room.is_new = False
        room.save(update_fields=["reply_allowed", "log_only", "is_new"])
        messages.success(request, {
            REPLY: f"'{room.name}' 방에서 답합니다.",
            LOG: f"'{room.name}' 방은 답하지 않고 기록만 합니다.",
            OFF: f"'{room.name}' 방을 껐습니다.",
        }[mode])
    return _back(request, "room", pk)


@login_required
@staff_member_required
@require_POST
def add_room(request):
    data = _room_data(request)
    if data is None:
        return _back(request, "index")
    room = Room.objects.named(data["name"], data["is_group"])
    created = room is None
    if created:
        room, created = Room.objects.get_or_create(
            name=data["name"], is_group=data["is_group"]
        )
    if not created and room.deleted_at is None and not room.is_new:
        messages.error(request, f"추가하지 않았습니다. '{room.name}' 방은 이미 목록에 있습니다.")
        return redirect("anbujang_panel:room", room.pk)
    # 숨겼거나 새로 발견된 같은 방이면 그 줄을 그대로 써서 기록을 잇는다
    again = not created and room.messages.exists()
    room.deleted_at = None
    room.is_new = False
    room.mode = data["mode"]
    room.save()
    note = " 전에 나눈 대화 기록이 이어집니다." if again else ""
    messages.success(request, f"'{room.name}' 방을 추가했습니다.{note}")
    return redirect("anbujang_panel:room", room.pk)


@login_required
@staff_member_required
@require_POST
def edit_room(request, pk):
    room = get_object_or_404(Room.objects.active(), pk=pk)
    data = _room_data(request, room)
    if data is None:
        return _back(request, "room", pk)
    same = room.name.strip() == data["name"] and room.is_group == data["is_group"]
    other = None if same else Room.objects.exclude(pk=room.pk).named(data["name"], data["is_group"])
    if other:
        messages.error(
            request,
            f"고치지 않았습니다. '{other.name}' 방이 이미 있습니다. "
            "새로 발견된 방과 숨긴 방도 확인해 주세요.",
        )
        return _back(request, "room", pk)
    if room.is_group != data["is_group"]:
        room.context_from = timezone.now()
        Summary.objects.filter(room=room).delete()
    if room.name.strip() != data["name"]:  # 이름을 안 고쳤으면 폰이 알려 온 그대로 둔다
        known_rooms.rename(room, data["name"], timezone.now())
    room.is_group = data["is_group"]
    room.is_new = False
    room.mode = data["mode"]
    room.save()
    messages.success(request, f"'{room.name}' 방을 고쳤습니다.")
    return _back(request, "room", pk)


def _same_rooms(moved, setting):
    """한꺼번에 이을 수 있는 짝. 이름이 같은 방이 하나뿐일 때만이고, 대표님 방은 따로 확인을 받는다."""
    return [(new, old[0]) for new, old in moved if len(old) == 1 and not setting.is_owner(old[0]) and not old[0].is_new]


@login_required
@staff_member_required
@require_POST
def join_room(request):
    """새로 발견된 방의 번호를 전에 쓰던 방에 넘긴다. 화면에서 보고 누른 짝만 잇는다."""
    pairs = []
    for value in request.POST.getlist("pair")[:views.MAX_AUTO_ROOMS]:
        new, _, old = value.partition("-")
        if new.isdecimal() and old.isdecimal():
            pairs.append((int(new), int(old)))
    if not pairs and request.POST.get("new", "").isdecimal() and request.POST.get("old", "").isdecimal():
        pairs = [(int(request.POST["new"]), int(request.POST["old"]))]
    joined = [room for room in (known_rooms.join(*pair) for pair in pairs) if room]
    if joined:
        names = ", ".join(f"'{room.name}'" for room in joined[:5])
        more = f" 등 {len(joined)}개" if len(joined) > 5 else ""
        messages.success(request, f"{names}{more} 방을 이었습니다. 상태와 지난 대화가 그대로 이어집니다.")
    if len(joined) < max(len(pairs), 1):
        messages.error(request, "잇지 않은 방이 있습니다. 종류가 같은 옛 방을 골라 다시 눌러 주세요.")
    return redirect("anbujang_panel:settings", "moved")


@login_required
@staff_member_required
@require_POST
def delete_room(request, pk):
    room = get_object_or_404(Room.objects.active(), pk=pk)
    room.deleted_at = timezone.now()
    room.mode = OFF
    room.save(update_fields=["deleted_at", "reply_allowed", "log_only"])
    messages.success(request, f"'{room.name}' 방을 숨겼습니다. '숨긴 방 보기'에서 되돌릴 수 있습니다.")
    return _back(request, "room", pk)


@login_required
@staff_member_required
@require_POST
def restore_room(request, pk):
    room = get_object_or_404(Room.objects.hidden(), pk=pk)
    room.deleted_at = None
    room.mode = OFF
    room.save(update_fields=["deleted_at", "reply_allowed", "log_only"])
    messages.success(request, f"'{room.name}' 방을 되돌렸습니다. 꺼져 있습니다.")
    return _back(request, "room", pk)


@login_required
@staff_member_required
@require_POST
def delete_memory(request, pk):
    get_object_or_404(Memory, pk=pk).delete()
    messages.success(request, "기억해 둔 말을 지웠습니다. 대화 기록은 그대로 있습니다.")
    return _back(request, "settings", "memory")


@login_required
@staff_member_required
@require_POST
def delete_summary(request, pk):
    # 어디까지 요약했는지는 남긴다. 지운 이야기를 다시 요약하지 않게
    Summary.objects.filter(room=get_object_or_404(Room, pk=pk)).update(text="", started_at=None)
    messages.success(request, "요약을 지웠습니다. 대화 기록은 그대로 있습니다.")
    return _back(request, "settings", "memory")


def _told(request):
    """방을 켜면 무엇이 저장되고 구글로 가는지 안내를 확인했는지."""
    return request.POST.get("told") == "1"


def _room_data(request, room=None):
    form = RoomForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        if _needs_told(room, data["mode"], data["is_group"]) and not _told(request):
            messages.error(request, "저장하지 않았습니다. 방은 안내를 확인한 뒤에 켤 수 있습니다.")
            return None
        return data
    messages.error(request, "저장하지 않았습니다. 방 이름(100자까지)과 종류를 확인해 주세요.")
    return None
