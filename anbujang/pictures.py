"""사진을 달라는 글인지 보고, studynamu 에 있는 사진을 이름으로 찾는다.

보는 곳은 해충(pestid)·병해(diseaseid)·수목(treeid) 암기 사진뿐이다.
카톡으로 받은 사진(anbujang.Photo)은 여기서도 사진 페이지에서도 읽지 않는다.

이름은 정확히 맞는 것만 쓴다. '미국선녀벌레'에 '선녀벌레'를, '장수 하늘소'에
'하늘소'를 보내지 않는다. 가릴 수 없으면 못 찾은 것으로 한다.
"""

import logging
import re
from dataclasses import dataclass, field

from django.apps import apps

from . import title

logger = logging.getLogger(__name__)

KINDS = {
    "pestid": "PestQuestion",
    "diseaseid": "DiseaseQuestion",
    "treeid": "TreeQuestion",
}
MAX_NAMES = 3  # 링크 하나에 담는 이름

# 흔히 부르는 말 → 사진에 적힌 이름
ALIASES = {
    "등나무": "등",
    "송충이": "솔나방",
    "재선충": "소나무재선충병",
    "재선충병": "소나무재선충병",
    "소나무재선충": "소나무재선충병",
    "이태리포플러": "이태리포플라",
}

_GIVE = r"(줘|주세|주라|줄래|줄\s*수|주실|주십|주시|달라|다오|봐)(?!서|도|야\s*[가-힣])"
_PHOTO = r"(?:사진|이미지)"
ASK = re.compile(
    rf"{_PHOTO}(?:[을를도은이만]|으로|\s|좀|하나|한\s*장|몇\s*장|링크)*"
    rf"(?:(?:보여|보내|찾아|구해|띄워|올려)\s*(?:{_GIVE}|[.?!~\s]*$)"
    rf"|{_GIVE.replace('|봐', '')}|부탁|있어(?!서|도|야)|있나|있을까|있니|있습"
    r"|볼\s*수|볼래|보고\s*싶)"
)
ASK_SHORT = re.compile(rf"{_PHOTO}(?:[을도]|\s|좀|요|하나|한\s*장)*[.?!~\s]*$")

PARTICLES = ("이랑", "하고", "은", "는", "이", "가", "을", "를", "의", "도", "랑", "와", "과", "만", "좀", "들")
JOINERS = ("이랑", "하고", "랑", "와", "과")
# 이름 뒤에 붙여도 같은 사진을 달라는 말
PARTS = {
    "유충", "애벌레", "성충", "어른벌레", "약충", "알", "번데기", "고치", "잎", "꽃", "열매",
    "수피", "껍질", "나무껍질", "줄기", "가지", "겨울눈", "피해", "증상", "병징", "표징",
    "실물", "모습", "생김새", "생긴", "모양", "관련", "대한", "대해", "나온",
}
FILLERS = {
    "안부장", "안부장님", "안부장아", "혹시", "그럼", "그러면", "그거", "그것", "그", "이거", "이것",
    "이", "저", "아까", "방금", "지금", "다시", "또", "한번", "한", "번", "하나", "좀", "네", "예", "넵", "응", "어", "음", "아", "아니",
    "그리고", "및", "말한", "물어본", "얘기한", "이야기한", "실제", "선명한", "다른", "studynamu", "스터디나무",
    "보여", "보여줘", "보내", "보내줘", "줘", "주세요", *title.ALL, "어떻게", "생겼는지", "생겼어", "뭔지", "어떤지",
    "궁금해", "고마워", "고맙습니다", "감사합니다", "감사", "잘", "봤어", "알겠어", "알았어", "그렇구나", "좋아", "오케이",
}
VERB = re.compile(r".+(하는|사는|먹는|생기는|걸리는|나는|생긴|걸린|붙은|했던|이라는|라는)$")
# 뒤에 오는 이름과 한 낱말이 아닌 말: 꾸미는 말, 조사가 붙은 말, 끝난 말
LINKED = re.compile(r"(는|은|한|던|된|린|긴|난|준|에|에서|이|가|을|를|도|고|서|면|데|줘|요|해|와|과|랑)$")


@dataclass
class Found:
    asked: bool = False  # 사진을 달라는 글인지
    items: list = field(default_factory=list)  # [{"kind": "pestid", "name": "솔나방"}]

    @property
    def names(self):
        return [item["name"] for item in self.items]


def find(text, previous="", has_photo=False):
    """has_photo: 글과 함께 사진이 왔는지. '솔나방 사진?'만으로는 달라는 말로 보지 않는다."""
    match = ASK.search(text) or (None if has_photo else ASK_SHORT.search(text))
    if match is None:
        return Found()
    before, after = text[: match.start()], text[match.end():]
    sentences = re.split(r"[.!?\n]", before)
    try:
        known = _known()
        # 같은 문장부터 앞쪽으로 거슬러 본다. 알 수 없는 말이 나오면 거기서 멈춘다.
        # '장수하늘소 사진'에 앞서 묻던 솔나방 사진을 보내면 안 된다
        items, unknown = [], False
        for sentence in reversed(sentences):
            items, unknown = _read(sentence, known)
            if items or unknown:
                break
        if not items and not unknown:
            items = _read(after, known)[0]
        if not items and not unknown:
            items = _read(previous, known)[0]
        return Found(True, [i for i in items if pictures(i)][:MAX_NAMES])
    except Exception as e:
        logger.warning("anbujang: 사진 찾기 실패 (%s)", type(e).__name__)
    return Found(True)


def pick(topics, text):
    """제미나이가 고른 이름에서 우리 사진에 있는 것. topics 는 router.py 의 묶음들."""
    try:
        known, items = _known(), []
        for topic in topics if isinstance(topics, list) else []:
            names = topic.get("names") if isinstance(topic, dict) else None
            keys = [_key(n) for n in names if isinstance(n, str)] if isinstance(names, list) else []
            hit = next((known[k] for k in keys if k in known and not _part_of_other(k, keys, text)), None)
            if hit:
                items.append({"kind": hit[0], "name": hit[1]})
        items = [item for n, item in enumerate(items) if item not in items[:n]]
        return Found(True, [i for i in items if pictures(i)][:MAX_NAMES])
    except Exception as e:
        logger.warning("anbujang: 사진 찾기 실패 (%s)", type(e).__name__)
    return Found(True)


def _part_of_other(key, keys, text):
    """'장수하늘소'를 물었는데 '하늘소'를 고른 것처럼 다른 이름의 뒷부분인지."""
    for token in re.findall(r"[0-9A-Za-z가-힣]+", text.lower()):
        at = token.find(key)
        if at > 0 and not any(token.startswith(k) and len(k) >= at + len(key) for k in keys if k != key):
            return True
    return False


def pictures(item):
    """그 이름의 사진 줄. 정해 둔 세 앱의 폴더에 있는 파일만 돌려준다."""
    kind = item.get("kind")
    if kind not in KINDS:
        return []
    rows = apps.get_model(kind, KINDS[kind]).objects.filter(name=item.get("name") or "-")
    return [
        row for row in rows.order_by("order", "pk")
        if re.fullmatch(rf"{kind}/[^/\\]+", row.image.name or "")
        and row.image.storage.exists(row.image.name)
    ]


def describe(kind, row):
    """사진 아래에 적는 짧은 설명. [(이름표, 내용)]"""
    def first(value):  # 이 칸들의 쉼표는 별해 구분자다
        return value.split(",")[0].strip()

    if kind == "pestid":
        pairs = [
            ("분류", " ".join(filter(None, [row.taxon_order, row.taxon_family]))),
            ("기주", row.main_host or first(row.host)),
            ("연 발생횟수", first(row.occurrence)),
            ("월동태", first(row.overwinter)),
        ]
    elif kind == "diseaseid":
        pairs = [
            ("기주", row.host), ("병원균", row.pathogen),
            ("중간기주", row.alt_host), ("참고", row.note),
        ]
    else:
        lines = [line for line in row.description_lines() if len(line) > 14]
        pairs = [("" if n else "특징", line) for n, line in enumerate(lines[:3])]
    return [(label, value.strip()) for label, value in pairs if value.strip()]


def _key(text):
    return re.sub(r"[\s·\-]+", "", text).lower()


def _known():
    """{이름을 붙여 쓴 것: (앱, 적힌 이름)}"""
    exact, loose = {}, {}
    for kind, model in KINDS.items():
        for name in apps.get_model(kind, model).objects.order_by().values_list("name", flat=True):
            if not name:
                continue
            exact.setdefault(_key(name), (kind, name))
            # '벚나무류 갈색고약병'은 '벚나무 갈색고약병'으로, '화상병(불마름병)'은 두 이름으로도 찾는다
            for other in [re.sub(r"류(?=\s)", "", name), *re.split(r"[()]", name)]:
                if other.strip():
                    loose.setdefault(_key(other), (kind, name))
    known = {**loose, **exact}
    for word, name in ALIASES.items():
        if _key(name) in known:
            known.setdefault(word, known[_key(name)])
    # '등'은 '솔나방 등'의 '등'과 가릴 수 없다. '등나무'로만 찾는다
    return {k: v for k, v in known.items() if len(k) > 1}


def _forms(token):
    """(조사와 '유충' 따위를 뗀 말, 잇는 말이 붙었는지)"""
    yield token, False
    stems = [(token, False)]
    for p in PARTICLES:
        if token.endswith(p) and len(token) > len(p) + 1:
            stems.append((token[: -len(p)], p in JOINERS))
    yield from stems[1:]
    for stem, joined in stems:
        for part in PARTS:
            if stem.endswith(part) and len(stem) > len(part) + 1:
                yield stem[: -len(part)], joined


def _read(text, known):
    """(찾은 이름들, 모르는 말이 있는지). 이름을 믿을 수 없으면 ([], True).

    이름 앞에 모르는 말이 그냥 붙어 있으면('장수 하늘소', '소나무 흰가루병')
    다른 것을 가리키는 말이므로 쓰지 않는다. 뒤에 오는 말은 가리지 않는다.
    """
    tokens = [t.lower() for t in re.findall(r"[0-9A-Za-z가-힣()\-·]+|,", text)]
    items, unknown, tree_before, last, i = [], False, False, None, 0
    while i < len(tokens):
        token = tokens[i]
        hit = _name_at(tokens, i, known)
        if hit:
            (kind, name), length, joins = hit
            if last == "word" or (last in KINDS and last != kind):
                return [], True
            if kind == "diseaseid" and tree_before:  # '밤나무에 생기는 흰가루병'
                return [], True
            items.append({"kind": kind, "name": name})
            last = "free" if joins else kind
            i += length
            continue
        i += 1
        stems = {stem for stem, _ in _forms(token)}
        if token == ",":
            last = "free"
        elif token == "말고":
            items, last = items[:-1], "free"
        elif stems & (FILLERS | PARTS):
            # '솔나방 유충 매미나방'은 그대로 이어 보고, '유충이랑'처럼 이으면 끊는다
            if last not in KINDS or token.endswith(JOINERS):
                last = "free"
        else:
            tree_before = tree_before or "나무" in token
            unknown = unknown or not VERB.fullmatch(token)
            last = "free" if LINKED.search(token) else "word"
    return [item for n, item in enumerate(items) if item not in items[:n]], unknown


def _name_at(tokens, start, known):
    """start 에서 시작하는 가장 긴 이름. '미국 선녀벌레'처럼 띄어 쓴 것도 붙여 본다."""
    for length in range(min(4, len(tokens) - start), 0, -1):
        head = "".join(tokens[start:start + length - 1])
        for last, joins in _forms(tokens[start + length - 1]):
            hit = known.get(_key(head + last))
            if hit:
                return hit, length, joins
    return None
