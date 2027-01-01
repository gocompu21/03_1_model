"""질문과 관련된 studynamu 자료를 DB 에서 찾아 짧게 추린다.

보는 곳은 셋뿐이다: 용어 사전, 기본서 본문, 기출문제(정답과 선지별 설명).
회원 정보, 회원의 질문·답변 기록, 게시판, 풀이 기록은 찾지 않는다.

서버 메모리가 작아 색인을 메모리에 올리지 않는다. 낱말·제목·문제처럼 짧은 칸으로만
고르고, 긴 본문은 고른 몇 건만 읽는다(긴 본문 전체를 훑으면 0.5~1초가 걸린다).
다른 앱에 기대는 것은 이 파일뿐이다. 떼어 낼 때는 여기만 바꾸면 된다.
"""

import html
import logging
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser

from django.db import connection, transaction
from django.db.models import F, TextField, Value
from django.db.models.functions import Concat, Lower, Replace, StrIndex

from . import title

logger = logging.getLogger(__name__)

MAX_TOTAL = 3000  # 제미나이에 넘기는 자료 전체 글자 수
MAX_TERMS, TERM_CHARS = 3, 500
MAX_CHAPTERS, CHAPTER_CHARS = 2, 700
MAX_QUESTIONS, QUESTION_CHARS = 2, 450
MAX_KEYWORDS = 8
COMMON_IN_QUESTIONS = 40  # 이보다 많은 문제에 나오는 낱말 하나만으로는 문제를 고르지 않는다
DB_TIMEOUT_MS = 1000

# 사전에 있어도 일상 말이라 자료를 고르는 근거로 삼지 않는다
STOP_WORDS = {"나무", "수목", "식물", "안부장", *title.ALL}
# 생활에서 쓰는 말 → 사전의 말
SYNONYMS = {
    r"옮겨\s*심|옮겨\s*[가오]|옮기": "이식",
    r"가지\s*치|가지를?\s*(자르|잘라|쳐)": "전정",
    r"거름": "비료",
}
FOLLOW_UP = re.compile(
    r"^\s*(안부장(님|아)?[\s,.!?]*)?(그럼|그러면|그거|그건|그것|그게|그때|이거|이건|거기)"
)
PARTICLES = re.compile(
    r"은|는|이|가|을|를|의|에|에는|에게|에서|에도|로|으로|와|과|하고|랑|이랑|도|만|나|이나|"
    r"부터|까지|보다|처럼|같은|이란|란|이라는|라는|들|들이|들은|들을|별|류|"
    r"인가|인가요|인지|이야|야|이에요|예요|이죠|죠|요|좀"
)


@dataclass
class Material:
    text: str = ""
    sources: list = field(default_factory=list)
    ms: int = 0


def search(question, previous="", topics=None):
    """question 과 관련된 자료.

    topics: 뜻을 읽어 고른 찾을 말들(router.py). 없거나 그것으로 못 찾으면 질문의 낱말로
    찾고, 이때 '그럼 방제는?'처럼 이어 묻는 글은 앞 질문도 함께 본다.

    못 찾거나 오류가 나면 빈 자료를 돌려준다. 자료 때문에 답을 못 하는 일은 없다.
    """
    started = time.monotonic()
    query = question
    if previous and FOLLOW_UP.match(question):
        query = f"{question} {previous}"
    try:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL statement_timeout = {DB_TIMEOUT_MS}")
            parts = _collect(query, names_in(topics)) if topics else []
            parts = parts or _collect(query)
    except Exception as e:
        logger.warning("anbujang: 자료 찾기 실패 (%s)", type(e).__name__)
        parts = []

    material = Material()
    for name, text in parts:
        block = f"[{len(material.sources) + 1}] {name}\n{text}"
        if len(material.text) + len(block) + 2 > MAX_TOTAL:
            continue
        material.text += ("\n\n" if material.text else "") + block
        material.sources.append(name)
    material.ms = int((time.monotonic() - started) * 1000)
    return material


def names_in(topics):
    """[{"names": [...]}, …] 에서 쓸 수 있는 이름만 한 줄로."""
    names = [
        name.strip()[:30]
        for topic in (topics if isinstance(topics, list) else [])[:4]
        if isinstance(topic, dict) and isinstance(topic.get("names"), list)
        for name in topic["names"][:6]
        if isinstance(name, str)
    ]
    return [n for n in dict.fromkeys(names) if len(_key(n)) > 1 and _key(n) not in STOP_WORDS]


def _collect(query, names=()):
    """names: 제미나이가 고른 이름들. 우리 자료에 실제로 있는 것만 쓴다."""
    from practice.models import Chapter

    chapters = [
        (pk, f"기본서 {code} {title}", _title_keys(title))
        for pk, code, title in Chapter.objects.filter(
            content__author__is_staff=True  # 빈 목차에는 회원도 글을 쓸 수 있어 관리자 글만 본다
        ).values_list("pk", "code", "title")
    ]
    terms = _terms_in("|".join(names) or query)
    vocabulary = set(terms) | {k for c in chapters for k in c[2]}
    keywords = [
        word for name in names or [query] for word in [*_pick_words(name, vocabulary), *([_key(name)] if names else [])]
    ]
    keywords = list(dict.fromkeys(keywords))[:MAX_KEYWORDS]
    if not keywords:
        return []

    questions, rarity, count = _rank_questions(keywords)
    keywords = [k for k in keywords if k in vocabulary or count[k]]
    keywords.sort(key=lambda k: (-rarity[k], -len(k)))
    words = set(keywords) | _plain_words(query)

    parts = _chapter_parts(chapters, keywords, words)
    parts += _term_parts([terms[k] for k in keywords if k in terms], words)
    parts += _question_parts(questions, words)
    return parts


# 낱말 고르기 -----------------------------------------------------------------

def _key(text):
    return re.sub(r"\s+", "", text).lower()


def _title_keys(title):
    """'소나무 시들음병(소나무재선충병)' 은 두 이름 모두로 찾는다."""
    names = [re.sub(r"\(.*?\)", "", title), *re.findall(r"\((.*?)\)", title)]
    return [key for key in map(_key, names) if key]


def _synonyms_in(query):
    return [word for pattern, word in SYNONYMS.items() if re.search(pattern, query)]


def _terms_in(query):
    """질문 안에 글자가 그대로 들어 있는 사전 낱말. {낱말: pk}"""
    from glossary.models import Term

    text = "|".join([_key(query), *_synonyms_in(query)])
    rows = (
        Term.objects.annotate(
            key=Lower(Replace("word", Value(" "), Value("")), output_field=TextField())
        )
        .annotate(at=StrIndex(Value(text, output_field=TextField()), F("key")))
        .filter(at__gt=0)
        .order_by("pk")
        .values_list("key", "pk")
    )
    return {key: pk for key, pk in rows if len(key) > 1}


def _pick_words(query, vocabulary):
    """띄어 쓴 말의 첫머리에서 시작하는 가장 긴 낱말만 고른다.

    '경기주변'의 '기주'처럼 낱말 가운데 걸린 것과, '감사합니다'의 '감사'처럼
    뒤에 조사가 아닌 글이 붙은 짧은 것은 버린다.
    """
    vocabulary = {w for w in vocabulary if len(w) > 1 and w not in STOP_WORDS}
    longest = max(map(len, vocabulary), default=0)
    tokens = [_key(t) for t in re.findall(r"[0-9A-Za-z가-힣\-]+", query)]
    joined = "".join(tokens)
    spans, at = [], 0
    for token in tokens:
        spans.append((at, at + len(token)))
        at += len(token)
    starts = {start for start, _ in spans}

    def word_at(position):
        # 띄어 쓴 이름('미국 선녀벌레')은 말의 첫머리에서만 다음 말과 이어 본다.
        # '솔나방이 식은'의 '이식'처럼 조사와 이어지면 안 된다
        token, limit = next(
            (joined[s:e], e) for s, e in spans if s <= position < e
        ) if position < len(joined) else ("", position)
        if position in starts and not (len(token) == 1 and PARTICLES.fullmatch(token)):
            limit = len(joined)
        for n in range(min(longest, limit - position), 1, -1):
            if joined[position:position + n] in vocabulary:
                return joined[position:position + n]
        return None

    found, position = [], 0
    for start, end in spans:
        position = max(start, position)
        while position < end:
            word = word_at(position)
            if word is None:
                break
            stop = position + len(word)
            rest = joined[stop:next(e for _, e in spans if e >= stop)]
            if rest and len(word) < 3 and not PARTICLES.fullmatch(rest) and not word_at(stop):
                break
            found.append(word)
            position = stop
    found += [w for w in _synonyms_in(query) if w in vocabulary]
    return list(dict.fromkeys(found))[:MAX_KEYWORDS]


def _plain_words(query):
    """본문에서 알맞은 줄을 고를 때 쓰는 말. 조사를 뗀다."""
    words = set()
    for token in re.findall(r"[0-9A-Za-z가-힣]{2,}", query.lower()):
        for cut in range(2, len(token)):
            if PARTICLES.fullmatch(token[cut:]):
                token = token[:cut]
                break
        if token not in STOP_WORDS:
            words.add(token)
    if re.search(r"언제|몇\s*월|시기", query):
        words |= {"적기", "시기"}
    return words


# 자료별로 모으기 --------------------------------------------------------------

def _chapter_parts(chapters, keywords, words):
    from practice.models import ChapterContent

    def score(key):
        """제목이 물은 말이거나, 물은 말로 끝나거나(차응애), 물은 말이 둘 이상일 때만.

        '벚나무 가지치기'에 '벚나무 빗자루병'이 걸리지 않게 한다.
        """
        hits = [(rank, k) for rank, k in enumerate(keywords) if k in key]
        if len(hits) < 2 and not any(key.endswith(k) for _, k in hits):
            return 0
        return sum((3 if k == key else len(k) / len(key)) / (rank + 1) for rank, k in hits)

    scored = []
    for pk, name, keys in chapters:
        best = max(map(score, keys), default=0)
        if best:
            scored.append((-best, pk, name))
    names = {pk: name for _, pk, name in sorted(scored)[:MAX_CHAPTERS]}
    contents = dict(
        ChapterContent.objects.filter(chapter__in=names).values_list("chapter", "content")
    )
    return _parts(
        (name, _excerpt(_chapter_text(contents.get(pk, "")), words, CHAPTER_CHARS))
        for pk, name in names.items()
    )


def _chapter_text(source):
    """사진·영상의 출처 줄은 뺀다."""
    return "\n".join(
        line for line in _html_to_text(source).splitlines()
        if not re.match(r"\s*(사진|그림|소개 영상|영상)\b", line)
        and not re.search(r"출처:|iNaturalist|Wikimedia|CC BY|CC0", line)
    )


def _term_parts(pks, words):
    from glossary.models import Term

    pks = pks[:MAX_TERMS]
    rows = Term.objects.select_related("canonical_term").in_bulk(pks)
    parts = {}
    for pk in pks:
        term = rows[pk].canonical_term or rows[pk]
        parts[f"용어 사전 {term.word}"] = _excerpt(
            _tidy(term.content), words, TERM_CHARS, keep_first=True
        )
    return _parts(parts.items())


def _rank_questions(keywords):
    """(문제 pk 목록, 낱말마다 드문 정도, 낱말마다 나온 문제 수)"""
    from exam.models import Question

    choices = [x for n in range(1, 6) for x in (Value(" "), f"choice{n}")]
    # 0회는 회원이 만든 모의고사를 담는 자리라 기출이 아니다
    rows = Question.objects.exclude(exam__round_number=0).order_by().annotate(
        body=Lower(Concat("content", *choices, output_field=TextField()))
    ).values_list("pk", "body", "exam__round_number")

    total, count, matched = 0, Counter(), []
    for pk, body, round_number in rows.iterator():
        total += 1
        # 짧은 낱말은 띄어쓰기를 살려 본다('유전물질이 식물에'의 '이식')
        joined = _key(body)
        hits = [k for k in keywords if _is_in(k, joined if len(k) > 3 else body)]
        count.update(hits)
        if hits:
            matched.append((pk, hits, round_number))
    rarity = {k: math.log((total + 1) / (count[k] + 1)) for k in keywords}

    scored = [
        (-sum(rarity[k] for k in hits), -round_number, pk)
        for pk, hits, round_number in matched
        if len(hits) > 1 or count[hits[0]] <= COMMON_IN_QUESTIONS
    ]
    return [pk for _, _, pk in sorted(scored)[:MAX_QUESTIONS]], rarity, count


def _is_in(word, body):
    if word.isascii():  # 'pH' 가 'Phytophthora' 에 걸리지 않게
        return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", body) is not None
    return word in body


def _question_parts(pks, words):
    from exam.models import Question

    rows = Question.objects.select_related("exam").in_bulk(pks)
    parts = []
    for pk in pks:
        q = rows[pk]
        choices = {n: _tidy(getattr(q, f"choice{n}")) for n in range(1, 6)}
        answers = {str(a) for a in (q.answer if isinstance(q.answer, list) else [q.answer])}
        notes = q.choice_notes or {}
        head = "\n".join(
            [f"문제: {_html_to_text(q.content)}"]
            + [f"정답 {n}번: {text}" for n, text in choices.items() if str(n) in answers]
        )[:QUESTION_CHARS]
        body = "\n".join(
            f"{n}번 '{text}' 설명: {_tidy(notes[str(n)])}"
            for n, text in choices.items()
            if notes.get(str(n))
        )
        room = QUESTION_CHARS - len(head) - 1
        if room > 60:
            head += "\n" + _excerpt(body, words, room)
        parts.append((f"기출 {q.exam.round_number}회 {q.number}번", head.strip()))
    return parts


def _parts(pairs):
    return [(name, text) for name, text in pairs if text]


# 글 다듬기 -------------------------------------------------------------------

def _excerpt(text, words, limit, keep_first=False):
    """물은 말이 많이 든 줄부터 limit 자까지 고르고, 원래 순서로 잇는다."""
    lines, heading, scores = [], 0, []
    for line in map(str.strip, text.splitlines()):
        key = _key(line)
        score = sum(w in key for w in words)
        if re.match(r"\d+[.)]", line) and len(line) < 40:
            heading = score  # 소제목이 물은 말이면 그 아래 줄도 함께 고른다
        if len(line) > 9:
            lines.append(line)
            scores.append(max(score, heading))

    def order(i):
        return not (keep_first and i == 0), -scores[i], i

    chosen, used = {}, 0
    for i in sorted(range(len(lines)), key=order):
        room = limit - used
        if room < 40:
            break
        line = lines[i] if len(lines[i]) <= room else lines[i][: room - 1] + "…"
        chosen[i] = line
        used += len(line) + 1
    return "\n".join(chosen[i] for i in sorted(chosen))


def _tidy(text):
    """사진 표시, 태그, 마크다운, 간단한 수식 기호를 걷어 낸다."""
    text = re.sub(r"\[\[.*?\]\]", "", text or "")
    text = html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", text))
    text = re.sub(r"\\(text|mathrm|textit|mathbf)\{([^{}]*)\}", r"\2", text)
    for mark, plain in (
        ("^\\circ", "°"), ("\\circ", "°"), ("\\sim", "~"), ("\\times", "×"),
        ("\\%", "%"), ("\\,", " "), ("`", ""), ("$", ""),
    ):
        text = text.replace(mark, plain)
    text = re.sub(r"^[ \t]*(#{1,6}|[*\-])[ \t]+", "", text, flags=re.M)
    return re.sub(r"[ \t]+", " ", text.replace("*", "")).strip()


class _Text(HTMLParser):
    SKIP = {"script", "style", "button", "iframe", "svg", "figcaption", "video"}
    BLOCK = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "table", "ul", "ol"}

    def __init__(self):
        super().__init__()
        self.out, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" ")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skipping = max(0, self.skipping - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.out.append(data)


def _html_to_text(source):
    parser = _Text()
    parser.feed(source or "")
    parser.close()
    return _tidy(re.sub(r"\n\s*\n+", "\n", "".join(parser.out)))
