"""유튜브 영상을 찾아 추천한다.

찾을 말은 뜻을 판단할 때(router) 미리 뽑아 오고, 제미나이의 구글 검색으로 나눠 함께 찾는다.
주소는 검색 근거에 나온 것만 쓰고, 제목과 채널은 유튜브(oembed)에 물어 확인한 것만 쓴다. 제미나이가
글로 적은 주소나 제목은 보지 않는다. 고르는 쪽은 번호와 까닭만 돌려주고, 나가는 글은 서버가 짓는다.
"""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit

import httpx

from . import emoji, gemini, memory, outbound, title
from .models import Message, Room

logger = logging.getLogger(__name__)

COUNT = 3  # 한 번에 드리는 영상
MAX_REPLIES = 4  # 앱이 나눠 보낼 수 있는 글
ENOUGH = 6  # 이만큼 모이면 더 찾지 않는다
MAX_LINKS = 12  # 검색 하나에서 살펴볼 주소
SEARCH_UNTIL = 15  # 초. 글을 받은 때부터 이때까지만 찾는다
AGAIN_BEFORE = 9  # 초. 이보다 늦었으면 해외 영상을 더 찾지 않는다
DONE_BY = 24  # 초. 이때까지 고르지 못하면 찾은 차례대로 드린다
CHECK_TIMEOUT = 4
REMEMBER = 30  # 되풀이하지 않으려고 살펴보는 앞의 답
MAX_WORDS = 60

# 뜻 판단이 안 될 때만 쓴다. 찾지 않고 찾은 것처럼 답하지 않게
ASKED = re.compile(r"(?:유튜브|유투브|youtube|영상).*(?:추천|찾아|알려|골라|보여|있을까|없을까|없나)", re.I)

FAILED = "지금은 유튜브 영상을 찾지 못했습니다. 잠시 뒤에 다시 말씀해 주세요."
REFUSED = "그런 영상은 찾아 드리지 않습니다. 다른 주제를 말씀해 주시면 찾아보겠습니다."
WHAT = "어떤 영상을 찾아 드릴까요? 주제를 말씀해 주세요."
SECRET = "비밀번호나 번호 같은 것이 들어 있어 찾지 않았습니다. 그것을 빼고 다시 말씀해 주세요."
NOTE = "내용을 본 것은 아니고 제목과 채널을 보고 골랐습니다."

REDIRECT = "vertexaisearch.cloud.google.com"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
HANGUL = re.compile(r"[가-힣]")


@dataclass
class Video:
    id: str
    title: str
    channel: str

    @property
    def korean(self):
        return bool(HANGUL.search(self.title))

    @property
    def url(self):
        return f"https://www.youtube.com/watch?v={self.id}"


@dataclass
class Found:
    videos: list = field(default_factory=list)
    searches: int = 0  # 구글에 나간 검색어 수. 요금을 이것으로 센다
    input_tokens: int = 0
    output_tokens: int = 0
    failed: int = 0  # 답을 받지 못한 검색


@lru_cache(maxsize=1)
def _web():
    """만들 때마다 인증서를 읽느라 늦어 하나를 이어서 쓴다."""
    return httpx.Client(timeout=CHECK_TIMEOUT, follow_redirects=False)


def mark(message):
    """이 답에서 드린 영상과 찾은 말"""
    found = (message.timings or {}).get("videos")
    return found if isinstance(found, dict) else {}


def stub(message):
    """뜻을 판단하거나 요약할 때 앞 대화로 넘길 말. 남이 쓴 제목은 넣지 않는다."""
    found = mark(message)
    return f"(유튜브에서 '{', '.join(found.get('words', []))}'(으)로 찾아 영상 {len(found.get('ids', []))}개를 드렸음)"


def _shown(room):
    """그 방에 이미 드린 영상"""
    rows = Message.objects.filter(room=room, status=Message.Status.DONE).order_by("-pk").only("timings")[:REMEMBER]
    return {i for row in rows for i in mark(row).get("ids", [])}


def _words(message, value):
    """찾을 말을 다듬는다. 물음에 없는 방 사람들의 이름은 뺀다."""
    if not isinstance(value, str):
        return ""
    names = {message.room.name, message.sender, *title.ALL, "안부장", *Room.objects.filter(is_group=False).values_list("name", flat=True)}
    if message.room.is_group:
        names |= set(Message.objects.filter(room=message.room).order_by("-pk").values_list("sender", flat=True)[:200])
    for name in sorted(map(title.flat, names), key=len, reverse=True):
        if len(name) >= 2 and name not in message.text:
            value = re.sub(rf"(?<!\w){re.escape(name)}(?:님|씨)?(?!\w)", " ", value)
    value = re.sub(r"\b(?:site|inurl|intitle):\S*|[\"'<>\[\]{}|]", " ", gemini.WEBSITE.sub(" ", outbound.clean(value)))
    return " ".join(value.split())[:MAX_WORDS].strip()


def recommend(message, args, started):
    """영상을 찾아 message.reply 를 적는다. 쓴 토큰을 돌려준다."""
    if args.get("unsuitable") is True:
        message.reply = REFUSED
        return Found()
    queries = args.get("queries") if isinstance(args.get("queries"), list) else []
    queries = list(dict.fromkeys(filter(None, (_words(message, q) for q in queries[:2]))))
    english = _words(message, args.get("english"))
    only = args.get("only")
    if memory.hide(message.text) != message.text or any(memory.hide(q) != q for q in (*queries, english)):
        message.reply = SECRET
        return Found()
    if not queries and not english:
        message.reply = WHAT
        return Found()
    if only == "foreign":
        queries = [english, f"best {english}"] if english else queries
    began = time.monotonic()
    shown, found, left = _shown(message.room), Found(), lambda until: until - (time.monotonic() - started)
    pool = ThreadPoolExecutor(20, thread_name_prefix="videos")
    try:
        _search(pool, _web(), queries or [english], left(SEARCH_UNTIL), found)
        usable = _usable(found.videos, shown, only)
        if len(usable) < COUNT and only != "korean" and english and english not in queries and left(AGAIN_BEFORE) > 0:
            _search(pool, _web(), [english], left(SEARCH_UNTIL), found)
            usable = _usable(found.videos, shown, only)
        picks = _pick(pool, message, queries or [english], usable, left(DONE_BY), found) if usable else []
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    message.timings["video"] = int((time.monotonic() - began) * 1000)
    words = queries or [english]
    message.timings["videos"] = {"words": words, "ids": [v.id for v, _ in picks], "searches": found.searches}
    if picks:
        parts = written(words[0], picks)
        message.reply = "\n\n".join(parts)
        message.timings["videos"]["sizes"] = [len(part) for part in parts]
    elif found.failed and not found.videos:
        message.reply = FAILED
    else:
        more = "앞에 드린 것 말고는 " if found.videos and shown & {v.id for v in found.videos} else ""
        message.reply = (
            f"유튜브에서 {more}알맞은 영상을 찾지 못했습니다. 찾아본 말은 {', '.join(_quoted(w) for w in words)}입니다. "
            "다른 말로 말씀해 주시면 다시 찾아보겠습니다."
        )
    return found


def _quoted(word):
    return f"'{word}'"


def _usable(videos, shown, only):
    videos = [v for v in videos if v.id not in shown and not (only == "korean" and not v.korean)]
    return sorted(videos, key=lambda v: v.korean is (only == "foreign"))  # 한국어 영상부터


def _search(pool, web, queries, seconds, found):
    """검색어마다 함께 찾아, 확인된 영상을 found 에 더한다. 시간이 다 되면 그때까지 찾은 것만."""
    until = time.monotonic() + seconds
    have, lists = {v.id for v in found.videos}, []
    jobs = [pool.submit(_ask_google, query) for query in queries]
    checks, waiting = {}, set(jobs)
    while waiting and time.monotonic() < until:
        done, waiting = wait(waiting, timeout=max(0, until - time.monotonic()), return_when="FIRST_COMPLETED")
        for job in done:
            if job in checks:
                continue
            try:
                links, searches, tokens = job.result()
            except Exception as e:
                # 원문에는 찾은 말이 섞일 수 있어 종류만 남긴다
                logger.warning("anbujang: 영상 찾기 실패 (%s %s)", type(e).__name__, getattr(e, "code", ""))
                found.failed += 1
                continue
            found.searches += searches
            found.input_tokens += tokens[0]
            found.output_tokens += tokens[1]
            new = [pool.submit(_check, web, link) for link in links[:MAX_LINKS]]
            checks.update(dict.fromkeys(new))
            lists.append(new)
            waiting |= set(new)
    found.failed += sum(job in waiting for job in jobs)
    # 두 검색의 결과를 번갈아 담는다
    for n in range(MAX_LINKS):
        for row in lists:
            video = row[n].result() if n < len(row) and row[n].done() else None
            if video and video.id not in have:
                have.add(video.id)
                found.videos.append(video)


def _ask_google(query):
    """(근거에 나온 주소들, 나간 검색어 수, 토큰)"""
    return gemini.search_links(f"{query} {'유튜브 영상' if HANGUL.search(query) else 'youtube video'}", SEARCH_UNTIL)


def video_id(url):
    """유튜브 영상 주소면 그 번호. 채널이나 다른 곳이면 빈 글."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return ""
    found = ""
    if parts.scheme == "https" and host in ("www.youtube.com", "youtube.com", "m.youtube.com"):
        if parts.path == "/watch":
            found = parse_qs(parts.query).get("v", [""])[0]
        elif parts.path.startswith("/shorts/"):
            found = parts.path.split("/")[2]
    elif parts.scheme == "https" and host == "youtu.be":
        found = parts.path[1:]
    return found if VIDEO_ID.fullmatch(found) else ""


def _check(web, link):
    """구글이 준 주소를 따라가 보고, 유튜브에 지금 있는 영상이면 Video. 아니면 None."""
    try:
        number = video_id(link)
        if not number and urlsplit(link).scheme == "https" and urlsplit(link).hostname == REDIRECT:
            number = video_id(web.head(link).headers.get("location", ""))
        if not number:
            return None
        got = web.get("https://www.youtube.com/oembed", params={"url": f"https://www.youtube.com/watch?v={number}", "format": "json"})
        if got.status_code != 200:
            return None
        data = got.json()
        name, channel = _line(data.get("title"), 90), _line(data.get("author_name"), 40)
        return Video(number, name, channel) if name else None
    except Exception:
        return None


def _line(text, limit):
    """남이 쓴 글을 한 줄로. 주소는 빼고 길면 자른다."""
    text = " ".join(gemini.WEBSITE.sub("", outbound.clean(text).replace("<", "(").replace(">", ")")).split()) if isinstance(text, str) else ""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _pick(pool, message, queries, videos, seconds, found):
    """[(영상, 권하는 까닭)]. 고르지 못하면 찾은 말이 제목에 든 것을 차례대로."""
    videos = videos[:12]
    listed = "\n".join(f"{n}. {v.title} / 채널 {v.channel} / {'한국어' if v.korean else '해외'}" for n, v in enumerate(videos, 1))
    job = pool.submit(gemini.pick_videos, message.text[:500], queries, listed, COUNT, max(seconds, 10))
    try:
        made, answer = job.result(timeout=max(seconds, 0))
    except Exception as e:
        logger.warning("anbujang: 영상 고르기 실패 (%s %s)", type(e).__name__, getattr(e, "code", ""))
        words = {w.lower() for q in queries for w in q.split() if len(w) >= 2}
        return [(v, "") for v in videos if any(w in v.title.lower() for w in words)][:COUNT]
    found.input_tokens += answer.input_tokens or 0
    found.output_tokens += answer.output_tokens or 0
    picks = []
    for item in made:
        n = item.get("number") if isinstance(item, dict) else None
        if type(n) is not int or not 0 < n <= len(videos) or videos[n - 1] in [v for v, _ in picks]:
            continue
        why = _line(gemini.clean_reply(item["why"]), 70) if isinstance(item.get("why"), str) else ""
        picks.append((videos[n - 1], "" if memory.hide(why) != why else emoji.strip(why)))
    return picks[:COUNT]


def written(words, picks):
    """카톡에 보낼 글들. 카톡은 글 하나에 미리보기를 하나만 붙이므로 영상마다 나누고 주소를 맨 끝에 둔다."""
    parts = []
    for n, (v, why) in enumerate(picks, 1):
        who = " · ".join(filter(None, (v.channel, "" if v.korean else "해외 영상")))
        about = "\n".join(filter(None, (f"{n}. 🎬 {v.title}", f"📺 {who}", why)))
        # 주소 바로 앞까지가 영상 이야기다. 머리말은 첫 글에, 꼬리말은 마지막 글의 주소 앞에
        head = f"유튜브에서 '{words}'(으)로 찾은 영상입니다.\n\n" if n == 1 else ""
        parts.append(f"{head}{about}\n" + (f"\n{NOTE}\n" if n == len(picks) else "") + v.url)
    return parts


def replies(message):
    """답을 영상마다 나눈 글들. 이으면(빈 줄 하나) 저장된 답과 같다. 나눌 것이 없으면 빈 목록.

    저장된 답은 하나이고 나눈 글의 길이(sizes)만 적어 둔다. 영상 목록은 늘 답의 맨 끝에 있다.
    목록 앞에 붙은 다른 말은 첫 글에 넣는다.
    """
    sizes = mark(message).get("sizes")
    if not isinstance(sizes, list) or not 2 <= len(sizes) <= MAX_REPLIES or not all(type(n) is int and n > 0 for n in sizes):
        return []
    text, parts = message.reply, []
    for size in reversed(sizes[1:]):
        if len(text) <= size + 2 or text[-size - 2:-size] != "\n\n":
            return []
        parts.append(text[-size:])
        text = text[:-size - 2]
    return [text, *reversed(parts)]
