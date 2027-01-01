"""답에 넣는 이모지. 제미나이가 고르고, 목록 밖이거나 자리가 틀리거나 너무 많은 것은 여기서 덜어 낸다.

줄 맨 앞(번호가 있으면 번호 바로 뒤)에만 둔다. 사람이 쓴 글에는 쓰지 않는다.
"""

import re

# 대표님이 웃는 얼굴, 하트, 반짝이는 것은 싫어하신다
MEANINGS = {
    "🌿": "인사, 안부", "🌳": "나무", "🌲": "소나무 같은 바늘잎나무", "🌱": "싹, 심기, 거름", "🌸": "꽃", "🍎": "열매, 과일",
    "🍂": "잎이 상한 모습, 병", "🍄": "곰팡이, 병원균", "🐛": "애벌레, 해충", "🦋": "벌레의 어른벌레", "🔍": "알아보는 법, 살필 점",
    "🧴": "약, 방제", "✂️": "가지치기, 자르기", "💧": "물, 물 주기", "☀️": "햇빛, 더위", "🌡️": "온도", "📅": "시기, 날짜",
    "⏰": "시각, 걸리는 시간", "📍": "장소, 있는 곳", "✅": "할 일, 좋은 점", "⚠️": "주의할 점", "📌": "중요한 점, 정리",
    "💡": "요령, 까닭", "📖": "뜻, 설명", "📝": "공부, 시험, 적을 것", "💬": "이야기, 의견", "🎬": "영상", "📷": "사진",
    "🍚": "음식, 재료", "🏠": "집, 살림", "🧺": "빨래, 청소", "🛒": "준비물, 살 것", "💰": "돈, 값", "🚗": "길, 이동", "🔧": "도구, 고치는 법",
}
MOST = 8  # 긴 답에 넣는 수
SHORT = 3  # 이 줄 수까지는 하나만

PROMPT = f"""- 읽기 좋게 이모지를 조금 씁니다. 줄의 맨 앞에만 하나씩, 번호가 있으면 번호 바로 뒤에 붙이고 한 칸 띕니다. 예: "1. 🐛 솔나방", "📅 시기: 5월". 문장 가운데나 끝에는 넣지 않습니다.
- 여러 가지를 알려 주는 답은 소제목과 항목마다 뜻이 맞는 이모지를 붙여 모두 4~{MOST}개를 씁니다. 같은 것을 두 번 쓰지 않고, 맞는 것이 없는 줄에는 붙이지 않습니다. 짧은 답과 인사에는 어울릴 때만 맨 앞에 하나를 씁니다.
- 아프거나 힘든 일, 걱정, 슬픈 소식, 다툼, 사과에는 이모지를 쓰지 않습니다.
- 쓸 수 있는 이모지는 이것뿐입니다: {', '.join(f'{sign}({meaning})' for sign, meaning in MEANINGS.items())}. 얼굴, 하트, 반짝이는 것은 쓰지 않습니다.
"""

# ♀, ★, ✓, ① 처럼 글에서 기호로 쓰는 것은 세지 않는다
_BASE = (
    "[\U0001F000-\U0001FAFF]|[\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF\u2190-\u21FF\u25A0-\u25FF\u3030\u303D\u3297\u3299]\uFE0F"
    "|[\u2600\u2614\u2615\u2648-\u2653\u267F\u2693\u26A0\u26A1\u26AA\u26AB\u26BD\u26BE\u26C4\u26C5\u26CE\u26D4\u26EA\u26F2\u26F3\u26F5"
    "\u26FA\u26FD\u2702\u2705\u270A\u270B\u2728\u274C\u274E\u2753-\u2755\u2757\u2764\u2795-\u2797\u27B0\u27BF\u2B1B\u2B1C\u2B50\u2B55"
    "\u231A\u231B\u23E9-\u23F3\u23F8-\u23FA]"
)
_ONE = rf"(?:[0-9#*]\uFE0F?\u20E3|(?:{_BASE})(?:[\uFE0E\uFE0F\U0001F3FB-\U0001F3FF]|[\U000E0020-\U000E007F]|\u200D(?:{_BASE}|[\u2640\u2642]))*)"
ONE = re.compile(_ONE)
LEAD = re.compile(rf"[ \t]*{_ONE}[ \t]*")
_LINE = re.compile(rf"(?P<mark>[ \t]*(?:\d{{1,2}}[.)]|[·①-⑳])?[ \t]*)(?P<signs>(?:{_ONE}[ \t]*)+)(?P<after>(?:\d{{1,2}}[.)][ \t]+)?)")
_KNOWN = {sign.rstrip("\uFE0F"): sign for sign in MEANINGS}

# 이런 말에 답할 때는 모두 뺀다. 나무가 아프다는 말은 여기 들지 않는다
SAD = re.compile(
    r"돌아가[셨시]|별세|부고|장례|조문|상을 당|수술|입원|응급|우울|죽고 ?싶|속상|슬[프퍼픈]|괴로|외로|눈물|힘들|힘드|지[쳐쳤]|불안|걱정(?:이|돼|되|스)"
    r"|(?:몸|머리|배|허리|목|무릎|다리|팔|어깨|가슴|속|마음|이빨|치아|손목|발목)[이가도은는]? ?(?:너무 |많이 |자꾸 |계속 )?아[프파픈팠]"
)
SORRY = re.compile(r"죄송|사과드|유감|안타깝|속상|위로[를의]|힘드[시셨]|걱정[이되]")


def strip(text):
    """이모지를 모두 뺀 글"""
    return tidy(text, most=0)


def only_from(text, source):
    """source(대표님이 쓰신 글)에 없는 이모지를 뺀 글"""
    had = {m[0].rstrip("\uFE0F") for m in ONE.finditer(source)}
    return _drop(text, lambda sign: sign.rstrip("\uFE0F") in had)


def tidy(text, asked="", quoted="", most=MOST):
    """제미나이가 쓴 답에서 쓸 자리의 쓸 것만 남긴다.

    asked: 답을 받을 글. quoted: 답에 옮겨 적는 사람들의 글. 거기 있던 이모지는 글 속에 있어도 둔다.
    """
    if not ONE.search(text):
        return text
    text = re.sub(r"^[ \t]*([0-9])\uFE0F?\u20E3[ \t]*", r"\1. ", text, flags=re.M)  # 네모 속 숫자도 번호다
    lines = text.split("\n")
    written = [line for line in lines if line.strip()]
    if SAD.search(asked) or SORRY.search(written[0] if written else ""):
        most = 0
    elif len(written) <= SHORT:
        most = min(most, 1)
    # 이모지를 두고 물었으면 그 이모지는 글이다
    about = {m[0] for m in ONE.finditer(asked)} if re.search(r"이모지|이모티콘|무슨 ?뜻|의미", asked) else set()
    about |= {m[0] for m in ONE.finditer(quoted)}
    used, out = set(), []
    for line in lines:
        lead, rest = "", line
        m = _LINE.match(line)
        if m and line[m.end():].strip():
            sign = _KNOWN.get(ONE.search(m["signs"])[0].rstrip("\uFE0F"))
            number = m["mark"] if m["mark"].strip() else m["after"]
            lead, rest = number.rstrip() + " " if number.strip() else "", line[m.end():]
            if sign and sign not in used and len(used) < most:
                used.add(sign)
                lead += f"{sign} "
        cleaned = _drop(rest, lambda sign: sign in about)
        if cleaned.strip() or not line.strip():
            out.append(lead + cleaned)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _drop(text, keep):
    if not ONE.search(text):
        return text
    text = re.sub(rf"([ \t]*)({_ONE})", lambda m: m[0] if keep(m[2]) else "", text)
    return re.sub(r"^[ \t]+(?=\S)", "", text, flags=re.M)
