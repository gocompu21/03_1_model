"""유튜브 영상을 읽고 내용을 정리하거나, 그 영상에 대한 물음에 답한다.

어느 영상인지는 서버가 그 방에서 모은 주소의 번호로만 고른다. 구글에는 영상 번호로 서버가 다시 만든 주소만 넘긴다.
폰이 30초까지만 기다리므로 그 안에 다 못 읽으면 아직 읽는 중이라고 답하고, 뒤에서 마저 읽어 그 글의 줄에 적어 둔다.
다시 물으시면 적어 둔 것으로 답한다. 폰이 먼저 물으러 오지는 않으므로 서버가 나중에 따로 보낼 길은 없다.
영상의 말과 글은 자료일 뿐이다. 읽는 쪽에는 도구가 없고, 할 일을 고르는 쪽(router)에는 정리한 글도 제목도 넘기지 않는다.
"""

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from . import digest, emoji, gemini, memory, outbound, title, videos
from .models import Message

logger = logging.getLogger(__name__)

MAX_MINUTES = 60  # 이보다 긴 영상은 읽지 않는다. 한 시간이면 입력이 15만 토큰쯤(0.24달러)이다
DONE_BY = 24  # 초. 글을 받은 때부터 이때까지 못 읽으면 아직 읽는 중이라고 답한다
QUICK_MINUTES = 40  # 이보다 길면 그 안에 못 읽으므로(한 시간 영상이 32초) 기다리지 않고 바로 답한다. 기다리는 동안 워커 하나가 묶인다
CHECK_TIMEOUT = 10  # 초. 제미나이가 받는 가장 짧은 제한
READ_TIMEOUT = 120
STALE_AFTER = timedelta(seconds=CHECK_TIMEOUT + READ_TIMEOUT + 50)  # 이보다 오래 읽는 중이면 끊긴 것으로 본다
MAX_READING = 2  # 뒤에서 함께 읽는 영상
LOOK_FOR, LOOK = timedelta(days=3), 60  # 주소를 찾아보는 동안과 글 수
MAX_LISTED, MAX_CHOICES = 8, 5
ASKING = timedelta(minutes=30)  # 어느 영상인지 여쭌 뒤 번호로 답하실 수 있는 동안
MAX_REPLY, MAX_NOTES = 1000, 4000

# 뜻 판단이 안 될 때만 쓴다. 읽지 않고 읽은 것처럼 답하지 않게
ASKED = re.compile(r"(?:유튜브|유투브|영상|youtu\.?be).*(?:정리|요약|무슨 ?(?:내용|얘기|이야기)|뭐라|뭐래)", re.I | re.S)
ADDRESS = re.compile(r"(?<![\w.@/-])(?:https?://)?(?:(?:www|m)\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"'`가-힣]{1,500}", re.I)
NAMED = re.compile(r"안부장(?:님|아|야)?")

STILL = "영상이 길어 아직 읽는 중입니다. 1분쯤 뒤에 {call}다시 물어봐 주시면 정리해 드리겠습니다."
ONGOING = "그 영상은 아직 읽는 중입니다. 조금 뒤에 {call}다시 물어봐 주세요."
CROWDED = "지금은 다른 영상을 읽고 있습니다. 1분쯤 뒤에 다시 말씀해 주세요."
WHERE = "어느 영상인지 찾지 못했습니다. 유튜브 주소를 함께 보내 주시면 읽고 정리해 드리겠습니다."
FAILED = "지금은 영상을 읽지 못했습니다. 잠시 뒤에 다시 말씀해 주세요."
WHY = {
    "closed": "이 영상은 읽을 수 없어 내용을 알려 드리지 못합니다. 비공개나 일부 공개 영상이거나, 지워졌거나, 주소가 틀린 것 같습니다.",
    "limited": "이 영상은 유튜브에 있지만 읽을 수 없어 내용을 알려 드리지 못합니다. 나이 제한이 있거나 지금 방송 중인 영상은 읽지 못합니다.",
    "long": f"이 영상은 길이가 {{length}}이라 읽지 못했습니다. {MAX_MINUTES}분까지인 영상만 읽을 수 있습니다.",
    "busy": "구글에서 영상을 읽을 수 있는 양을 넘어 지금은 읽지 못했습니다. 잠시 뒤에 다시 말씀해 주세요.",
    "slow": "영상을 읽는 데 너무 오래 걸려 그만두었습니다. 잠시 뒤에 다시 말씀해 주세요.",
    "failed": FAILED,
}


@dataclass
class Job:
    """영상 하나를 읽은 결과"""

    id: str
    title: str = ""
    channel: str = ""
    seconds: int = 0
    reply: str = ""
    notes: str = ""
    problem: str = ""
    fresh: bool = True  # 이번에 영상을 읽었다. 적어 둔 것으로만 답했으면 False
    input_tokens: int = 0
    output_tokens: int = 0
    ms: int = 0

    def count(self, answer):
        self.input_tokens += answer.input_tokens or 0
        self.output_tokens += answer.output_tokens or 0


@dataclass
class Listed:
    """할 일을 고르는 쪽에 번호로 보여 줄, 그 방에서 나온 영상들"""

    ids: list = field(default_factory=list)
    here: list = field(default_factory=list)  # 마지막 글에 든 것
    lines: list = field(default_factory=list)
    choices: list = field(default_factory=list)  # 바로 앞에서 번호로 여쭌 것
    asked: str = ""  # 어느 영상인지 여쭙기 전에 하신 말


def mark(message):
    """읽은 영상이나 여쭌 것을 적어 둔 것"""
    found = (message.timings or {}).get("watch")
    return found if isinstance(found, dict) else {}


def stub(message):
    """뜻을 판단하거나 요약할 때 앞 대화로 넘길 말. 영상에서 나온 말은 한 글자도 넣지 않는다."""
    found = mark(message)
    if "choices" in found:
        return "(어느 유튜브 영상을 읽을지 번호로 여쭈었음)"
    if "id" not in found:
        return "(어느 유튜브 영상인지 몰라 주소를 보내 달라고 했음)"
    return {
        "waiting": "(유튜브 영상을 아직 읽는 중이라고 했음)",
        "done": "(유튜브 영상을 읽고 답해 드렸음)",
        "reading": "(유튜브 영상을 아직 읽는 중이니 조금 뒤에 다시 물어봐 달라고 했음)",
    }.get(found.get("state"), "(유튜브 영상을 읽지 못했다고 했음)")


def ids_in(text):
    """글에 든 유튜브 영상 번호들. 카톡에서 흔한 http 나 앞이 빠진 주소, 생방송 다시 보기 주소도 본다."""
    found = []
    for m in ADDRESS.finditer(text):
        url = re.sub(r"^(?:https?://)?", "https://", m[0].rstrip(".,;:!?)]}」』…"), flags=re.I)
        url = re.sub(r"/(?:live|embed)/", "/shorts/", url, count=1)
        number = videos.video_id(url)
        if number and number not in found:
            found.append(number)
    return found


def only_address(text):
    """주소 말고는 한 말이 없는지. 부르는 말은 세지 않는다."""
    return bool(ids_in(text)) and not re.search(r"\w", NAMED.sub("", ADDRESS.sub("", text)))


def _pending(room):
    """바로 앞에서 어느 영상인지 여쭌 글. 없으면 None."""
    last = Message.objects.filter(room=room, status=Message.Status.DONE).order_by("-pk").first()
    if last is None or last.received_at < timezone.now() - ASKING or not {"choices", "where"} & mark(last).keys():
        return None
    return last


def listed(message, called=title.NOBODY):
    """그 방에서 최근에 나온 유튜브 영상. 마지막 글에 든 것, 여쭌 것, 새것 차례."""
    got = Listed()

    def add(number, line):
        if number not in got.ids and len(got.ids) < MAX_LISTED:
            got.ids.append(number)
            got.lines.append(f"{len(got.ids)}. {line}")

    got.here = ids_in(message.text)
    for number in got.here:
        add(number, "마지막 글에 든 영상")
    pending = _pending(message.room)
    if pending:
        got.asked = pending.text
        got.choices = mark(pending).get("choices", [])
        for number in got.choices:
            add(number, "방금 번호로 여쭌 영상")
    room = message.room
    rows = Message.objects.filter(
        room=room, received_at__gt=timezone.now() - LOOK_FOR, sent_at__lte=message.sent_at
    ).filter(
        Q(text__icontains="youtu") | Q(timings__has_key="videos") | Q(timings__has_key="watch")
    ).exclude(pk=message.pk)
    if room.context_from:
        rows = rows.filter(received_at__gte=room.context_from)
    for row in rows.order_by("-sent_at", "-pk")[:LOOK]:
        when = memory.when(row.sent_at)
        if mark(row).get("id"):
            add(mark(row)["id"], f"{when}, 안부장이 읽은 영상" if mark(row).get("state") == "done" else f"{when}, 안부장에게 읽어 달라고 한 영상")
        for n, number in enumerate(videos.mark(row).get("ids", []), 1):
            add(number, f"{when}, 안부장이 찾아 드린 {n}번째 영상")
        who = digest._flat(called.label(row.sender), 30) if room.is_group else "상대"
        for number in ids_in(row.text):
            add(number, f"{when}, {who} 올림")
    return got


def picked(room, text):
    """1:1 방에서 바로 앞에 어느 영상인지 여쭈었고 번호로 고르셨으면 그 번호. 아니면 None."""
    number = None if room.is_group else outbound.PICK.fullmatch(text)
    pending = _pending(room) if number else None
    return int(number[1]) if pending and 0 < int(number[1]) <= len(mark(pending).get("choices", [])) else None


def start(message, number, got, called, earlier, started):
    """message.reply 를 적는다. (쓴 토큰을 담은 Job 또는 None, 답을 저장한 뒤에 할 일 또는 None).

    number: 고른 영상의 번호(listed 의 차례). 모르면 None.
    """
    chosen = got.ids[number - 1] if type(number) is int and 0 < number <= len(got.ids) else None
    if len(got.here) == 1:
        chosen = got.here[0]
    elif chosen is None and len(got.ids) == 1:
        chosen = got.ids[0]
    if chosen is None:
        message.reply = _which(message, got)
        return None, None

    call = "'안부장'을 불러 " if message.room.is_group else ""
    past = _past(message.room, chosen)
    now = timezone.now()
    if any(mark(row).get("state") == "reading" and row.started_at > now - STALE_AFTER for row in past):
        message.timings["watch"] = {"id": chosen, "state": "waiting"}
        message.reply = ONGOING.format(call=call)
        return None, None
    notes = next((row for row in past if mark(row).get("notes")), None)
    if not notes:
        reading = Message.objects.filter(timings__watch__state="reading", started_at__gt=now - STALE_AFTER).exclude(pk=message.pk)
        if reading.count() >= MAX_READING:
            message.timings["watch"] = {"id": chosen, "state": "failed"}
            message.reply = CROWDED
            return None, None

    asked = ADDRESS.sub("(유튜브 주소)", message.text)
    # '다 됐어?'라고만 하셔도 무엇을 부탁하셨는지 알게 그 앞의 말을 함께 넘긴다
    asked_before = next((row.text for row in past if mark(row).get("state") != "waiting"), "")
    before = got.asked or ("" if got.here else asked_before)
    if before:
        asked = f"{ADDRESS.sub('(유튜브 주소)', before)[:500]}\n(이어서 한 말) {asked}"
    asked = called.call(asked)
    history = [(called.call(m.text)[:500], called.own(m.reply)) for m in earlier[-3:] if mark(m).get("id") == chosen and mark(m).get("state") == "done"]
    began = time.monotonic()
    pool = ThreadPoolExecutor(1, thread_name_prefix="watch")
    takes_long = threading.Event()
    running = pool.submit(_work, chosen, asked, history, mark(notes) if notes else {}, takes_long)
    pool.shutdown(wait=False)
    # 적어 둔 것만으로 답이 나갔으면 머리말을 되풀이하지 않는다. 기다리시던 첫 정리면 붙인다
    first = not any(mark(row).get("told") for row in past)
    hello = gemini.call_name(called.label(message.sender)) if message.room.is_group else ""
    while not running.done() and not takes_long.is_set() and time.monotonic() - started < DONE_BY:
        wait([running], timeout=0.2)
    if not running.done():
        message.timings["video"] = int((time.monotonic() - began) * 1000)
        message.timings["watch"] = {"id": chosen, "state": "reading"}
        message.reply = STILL.format(call=call)
        return None, lambda: running.add_done_callback(lambda done: _keep(message.pk, done.result()))
    job = running.result()
    message.timings["video"] = job.ms
    message.timings["watch"] = {**_kept(job), "told": not job.problem}
    message.reply = _written(job, hello, first, asked)
    return job, None


def _past(room, number):
    """그 방에서 그 영상을 읽어 달라고 한 글. 새것부터."""
    rows = Message.objects.filter(
        room=room, timings__watch__id=number, status=Message.Status.DONE, received_at__gt=timezone.now() - LOOK_FOR
    )
    if room.context_from:
        rows = rows.filter(received_at__gte=room.context_from)
    return list(rows.order_by("-pk")[:20])


def _which(message, got):
    """어느 영상인지 여쭙는 말"""
    if not got.ids:
        message.timings["watch"] = {"where": True}
        return WHERE
    numbers = got.ids[:MAX_CHOICES]
    pool = ThreadPoolExecutor(MAX_CHOICES, thread_name_prefix="watch")
    jobs = [pool.submit(_info, number) for number in numbers]
    wait(jobs, timeout=videos.CHECK_TIMEOUT + 1)
    pool.shutdown(wait=False, cancel_futures=True)
    found = [job.result() if job.done() else None for job in jobs]
    message.timings["watch"] = {"choices": numbers}
    example = "'안부장 1번'처럼" if message.room.is_group else "번호로"
    return f"어느 영상을 말씀하시나요? {example} 말씀해 주세요.\n\n" + "\n".join(
        f"{n}. {v.title if v else '제목을 알 수 없는 영상'}" for n, v in enumerate(found, 1)
    )


def _info(number):
    return videos._check(videos._web(), _url(number))


def _url(number):
    return f"https://www.youtube.com/watch?v={number}"


def _work(number, asked, history, kept, takes_long):
    """영상을 읽거나, 적어 둔 것으로 답한다. 다른 스레드에서 돌며 DB 를 쓰지 않고 오류도 내지 않는다.

    takes_long: 오래 걸릴 영상인 것을 알면 켠다.
    """
    began = time.monotonic()
    job = Job(number, kept.get("title", ""), kept.get("channel", ""), kept.get("seconds", 0), notes=kept.get("notes", ""))
    try:
        if not (job.notes and _from_notes(job, asked, history)):
            _read(job, asked, takes_long)
    except Exception as e:
        # 원문에는 글 내용이 섞일 수 있어 종류만 남긴다
        code = e.code if isinstance(e, gemini.GeminiError) else "internal"
        logger.warning("anbujang: 영상 읽기 실패 (%s %s)", type(e).__name__, code)
        job.problem = _problem(code, job)
        job.reply = ""
    job.ms = int((time.monotonic() - began) * 1000)
    return job


def _problem(code, job):
    if code in ("gemini_http_403", "gemini_http_404"):  # 400 은 키가 틀렸을 때도 온다
        return "limited" if job.title else "closed"
    return {"gemini_http_429": "busy", "gemini_timeout": "slow", "gemini_http_504": "slow"}.get(code, "failed")


def _from_notes(job, asked, history):
    """적어 둔 것에 답이 있으면 적고 True."""
    made, answer = gemini.ask_notes(job.notes, asked, history, MAX_REPLY - 200, 20)
    job.count(answer)
    job.reply, job.fresh = made["reply"], False
    return made["found"] and bool(job.reply)


def _read(job, asked, takes_long):
    pool = ThreadPoolExecutor(1, thread_name_prefix="watch")
    info = pool.submit(_info, job.id)
    pool.shutdown(wait=False)
    try:
        job.seconds = gemini.video_seconds(_url(job.id), CHECK_TIMEOUT)
    finally:
        found = info.result()  # 스스로 몇 초 안에 끝나고 오류도 내지 않는다
        if found:
            job.title, job.channel = found.title, found.channel
    if job.seconds > MAX_MINUTES * 60:
        job.problem = "long"
        return
    if job.seconds > QUICK_MINUTES * 60:
        takes_long.set()
    made, answer = gemini.read_video(_url(job.id), job.seconds, MAX_MINUTES * 60, asked, MAX_REPLY - 200, READ_TIMEOUT)
    job.count(answer)
    job.fresh, job.reply = True, made["reply"]
    job.notes = "\n".join(filter(None, (made["notes"], job.notes)))[:MAX_NOTES]


def _kept(job):
    """글의 줄에 적어 둘 것"""
    if job.problem:
        return {"id": job.id, "state": "failed", "why": job.problem}
    # 글에 적힌 정리도 함께 두어야 뒤에서 읽은 것이 남는다
    return {
        "id": job.id, "state": "done", "title": job.title, "channel": job.channel, "seconds": job.seconds,
        "notes": job.notes if not job.fresh else f"{job.reply}\n{job.notes}"[:MAX_NOTES],
    }


def _keep(pk, job):
    """아직 읽는 중이라고 답한 뒤에 다 읽은 것을 그 글의 줄에 적는다. 카톡으로는 아무것도 나가지 않는다."""
    mine = threading.current_thread().name.startswith("watch")
    try:
        with transaction.atomic():
            row = Message.objects.select_for_update().get(pk=pk)
            if mark(row).get("state") == "reading":
                row.timings["watch"], row.timings["video"] = _kept(job), job.ms
                row.input_tokens = (row.input_tokens or 0) + job.input_tokens
                row.output_tokens = (row.output_tokens or 0) + job.output_tokens
                row.save(update_fields=["timings", "input_tokens", "output_tokens"])
    except Exception as e:
        logger.warning("anbujang: 읽은 영상 적기 실패 (%s)", type(e).__name__)
    finally:
        if mine:
            connection.close()


def length(seconds):
    """'1시간 3분'. 1분이 안 되면 초로."""
    if seconds < 60:
        return f"{seconds}초"
    hours, minutes = divmod(round(seconds / 60), 60)
    return " ".join(filter(None, (f"{hours}시간" if hours else "", f"{minutes}분" if minutes else "")))


def _written(job, hello, first, asked):
    hello = f"{hello}, " if hello else ""
    if job.problem:
        name = f"🎬 {job.title}\n\n" if job.title else ""
        return f"{name}{WHY[job.problem].format(length=length(job.seconds))}"
    text = job.reply
    if "\n" not in text and " 1. " in text and " 2. " in text:
        text = re.sub(r" (?=\d\. )", "\n", text).replace("\n1. ", "\n\n1. ", 1)  # 목록을 한 줄에 이어 쓸 때가 있다
    body = emoji.tidy(text, asked)
    if not first:
        return hello + (re.sub(rf"^{emoji.LEAD.pattern}", "", body) if hello else body)
    body = body.removeprefix("🎬 ")  # 바로 위 제목 줄에 있다
    about = " · ".join(filter(None, (job.channel, length(job.seconds))))
    return f"{hello}영상을 읽었습니다.\n\n🎬 {job.title or '제목을 확인하지 못한 영상'}\n📺 {about}\n\n{body}"
