"""기출문제를 DB 에서 꺼내 카톡으로 내고 채점한다.

물음·보기·정답·설명은 DB 에 적힌 것만 쓴다. 제미나이는 무엇을 찾을지만 정하고(router.py)
여기 글에는 손대지 않는다. 풀던 문제는 방마다 QuizState 한 줄에 적어 둔다.
"""

import html
import random
import re
from datetime import timedelta

from django.conf import settings
from django.db.models import TextField, Value
from django.db.models.functions import Concat, Lower, Replace
from django.utils import timezone

from .models import QuizState

MAX_REPLY = 1000
LASTS = timedelta(hours=1)  # 이만큼 말이 없으면 풀던 문제를 끝낸다
LIST_SIZE = 10
MAX_GROUPS, MAX_NAMES = 4, 6
CHOICES = range(1, 6)
SUBJECTS = ("수목병리학", "수목해충학", "수목생리학", "산림토양학", "수목관리학")
GENERIC = {"기출", "기출문제", "문제", "시험", "시험문제", "나무의사", "나무", "수목", "안부장"}
NEXT_HINT = "다음 문제로 갈까요?"
NOTES_HINT = "'해설'이라고 하시면 보기마다 설명해 드립니다."
LAST_HINT = "마지막 문제입니다. 다른 주제를 말씀하시면 또 찾아 드립니다."


def allowed(room, is_owner):
    """기출을 내는 방인지. ANBUJANG_QUIZ_ROOMS: owner(대표님 방만), direct(1:1 모두), all."""
    where = settings.ANBUJANG_QUIZ_ROOMS
    return is_owner or where == "all" or (where == "direct" and not room.is_group)


def active(room):
    """풀던 문제. 없거나 1시간이 지났으면 None."""
    state = QuizState.objects.filter(room=room, updated_at__gt=timezone.now() - LASTS).first()
    return state if state and state.question_ids else None


# 제미나이 없이 알아듣는 말 -----------------------------------------------------

_END = r"(?:요|이요|이에요|입니다|이야|주세요|줘|좀)?"
SHORTCUTS = (
    (re.compile(rf"([1-5])\s*(?:번\s*{_END})?"), "answer_question"),
    (re.compile(rf"다음\s*(?:문제|거|것)?\s*{_END}"), "next_question"),
    (re.compile(rf"(?:정답|답)(?:은|이)?\s*{_END}"), "show_answer"),
    (re.compile(r"포기(?:요|할래|할게|하자|합니다)?|(?:잘\s*)?(?:모르겠|몰라)(?:다|어|네|는데|습니다|요|어요|네요)?"), "show_answer"),
    (re.compile(rf"(?:해설|풀이|설명)\s*{_END}"), "show_explanation"),
    (re.compile(rf"(?:문제\s*)?목록\s*{_END}"), "list_questions"),
    (re.compile(r"끝(?:낼래|내자|이요|입니다)?"), "stop_quiz"),
    (re.compile(rf"그만\s*(?:할래|하자|할게|풀래|풀게)?\s*{_END}"), "stop_quiz"),
)
# 뜻 판단이 실패했을 때, 문제를 달라는 말인지 어림잡는다
ABOUT_QUIZ = re.compile(r"기출|(?:시험|문제).{0,10}(?:내|뽑|풀|찾|줘|주세|보여)")
DIRECT = re.compile(r"(\d{1,2})\s*회\s*(\d{1,3})\s*번\s*(?:문제)?\s*(?:보여)?\s*(?:줘|주세요)?")


def shortcut(text):
    """풀던 문제가 있을 때 뜻이 하나뿐인 짧은 말. (할 일, 값) 또는 None."""
    text = re.sub(r"^\s*안부장(?:님|아)?[\s,.!~]*", "", text)
    text = re.sub(r"[\s.!?~,]+$", "", text).strip().translate(str.maketrans("①②③④⑤", "12345"))
    for pattern, name in SHORTCUTS:
        match = pattern.fullmatch(text)
        if match:
            return name, ({"choices": [int(match[1])]} if name == "answer_question" else {})
    match = DIRECT.fullmatch(text)
    if match:
        return "find_questions", {"rounds": [int(match[1])], "number": int(match[2])}
    return None


# 할 일 -----------------------------------------------------------------------

def act(room, state, name, args, text=""):
    """(답, 새로 적을 상태). 상태가 None 이면 바뀐 것이 없다. 저장은 부른 쪽이 한다."""
    if name == "find_questions":
        return _find(room, state, args, text)
    if state is None:
        return "지금 풀고 있는 문제가 없습니다. '재선충 기출 뽑아 줘'처럼 말씀해 주세요.", None
    if name == "stop_quiz":
        state.question_ids = []
        return "네, 문제 풀기를 마쳤습니다.", state
    if name == "list_questions":
        return _list(state), state
    if name == "next_question":
        if state.position + 1 >= len(state.question_ids):
            return LAST_HINT, state
        state.position += 1
        state.answered = False
    question = current(state)
    if question is None:  # 그사이 지워진 문제
        state.question_ids = []
        return "그 문제를 찾을 수 없습니다. 다시 찾아 달라고 말씀해 주세요.", state
    if name == "next_question":
        return _ask(state, question), state
    if name == "answer_question":
        chosen = _numbers(args.get("choices"), CHOICES)
        if not chosen or len(chosen) != len(args.get("choices")):
            return "1번에서 5번 가운데 하나를 골라 주세요.", state
        if len(chosen) > 1 and len(_answers(question)) == 1:
            return "정답은 하나입니다. 하나만 골라 주세요.", state
        state.answered = True
        return _grade(state, question, chosen), state
    state.answered = True
    return (_explain if name == "show_explanation" else _grade)(state, question, []), state


def _numbers(values, valid):
    """제미나이가 준 값에서 쓸 수 있는 수만."""
    if not isinstance(values, list):
        return []
    found = [int(v) for v in values if type(v) in (int, float) and v == int(v) and int(v) in valid]
    return list(dict.fromkeys(found))


def _questions():
    from exam.models import Question

    # 0회는 회원이 만든 모의고사를 담는 자리라 기출이 아니다
    return Question.objects.exclude(exam__round_number=0).select_related("exam", "subject")


def current(state):
    """지금 낸 문제. 그사이 지워졌으면 None."""
    return _questions().filter(pk=state.question_ids[state.position]).first()


def _rounds():
    from exam.models import Exam

    return sorted(
        Exam.objects.exclude(round_number=0).filter(questions__isnull=False)
        .order_by().distinct().values_list("round_number", flat=True)
    )


def _span(rounds):
    low, high = min(rounds), max(rounds)
    return f"{low}회" if low == high else f"{low}~{high}회"


def _find(room, state, args, text):
    rounds = _rounds()
    if not rounds:
        return "studynamu 에 기출문제가 없습니다.", None
    asked = args.get("rounds") or []
    wanted = _numbers(asked, rounds)
    if asked and not wanted:
        return f"그 회차는 없습니다. {_span(rounds)} 기출이 있습니다.", None
    number = args.get("number")
    if number is not None:
        number = (_numbers([number], range(1, 1000)) or [None])[0]
        if number is None or len(wanted) != 1:
            return "몇 회 몇 번인지 함께 말씀해 주세요. 예: 9회 39번", None
        return _one(room, state, wanted[0], number)

    recent = _numbers([args.get("recent_rounds")], range(1, 100))
    if recent and not wanted:
        wanted = rounds[-recent[0]:]
    subject = args.get("subject") if args.get("subject") in SUBJECTS else None
    groups = _groups(args.get("topics"))
    label = _label(groups, text)
    rows = _questions()
    if wanted:
        rows = rows.filter(exam__round_number__in=wanted)
    if subject:
        rows = rows.filter(subject__name=subject)

    found, left_out = _search(rows, groups)
    where = " ".join(filter(None, [_span(wanted) if wanted else "", subject]))
    what = " ".join(filter(None, [where, label]))
    if not found:
        if left_out:
            r, n = left_out[0]
            return f"{what} 기출은 그림이나 표가 있는 문제뿐입니다. 사이트에서 {r}회 {n}번을 봐 주세요.", None
        return f"{what} 기출은 studynamu 에 없습니다({_span(wanted or rounds)}에서 찾았습니다).", None

    if not groups and len(wanted) != 1:  # 주제가 없으면 아무거나 하나
        random.shuffle(found)
        head = f"{what} 기출에서 골라 드립니다." if what else "기출에서 골라 드립니다."
    else:
        span = "" if wanted else f"({_span([r for _, r in found])})"
        head = f"{what} 기출이 {len(found)}개 있습니다{span}."
    if left_out and groups:
        head += f" 그림이나 표가 있는 {len(left_out)}개는 뺐으니 사이트에서 봐 주세요."
    new = QuizState(room=room, question_ids=[pk for pk, _ in found], label=what[:100])
    return f"{head}\n\n{_ask(new, current(new))}", new


def _one(room, state, round_number, number):
    """'9회 39번 보여 줘'. 풀던 목록에 있으면 그 자리로, 없으면 그 회차를 이어서."""
    question = _questions().filter(exam__round_number=round_number, number=number).first()
    if question is None:
        return f"{round_number}회 {number}번은 studynamu 에 없습니다.", None
    if has_picture(question):
        return f"{round_number}회 {number}번은 그림이나 표가 있는 문제라 카톡으로는 보여 드릴 수 없습니다. 사이트에서 봐 주세요.", None
    if state and question.pk in state.question_ids:
        state.position = state.question_ids.index(question.pk)
        state.answered = False
        return _ask(state, question), state
    rows = _questions().filter(exam__round_number=round_number, number__gte=number)
    ids = [q.pk for q in rows.order_by("number").iterator(chunk_size=50) if not has_picture(q)]
    new = QuizState(room=room, question_ids=ids, label=f"{round_number}회")
    return _ask(new, question), new


# 찾기 ------------------------------------------------------------------------

def _key(text):
    return re.sub(r"[\s·\-]+", "", text).lower()


def _groups(topics):
    """[{"names": ["소나무재선충병", "재선충"]}, …] 를 다듬는다. 한 묶음은 같은 것의 여러 이름."""
    groups = []
    for topic in topics if isinstance(topics, list) else []:
        names = topic.get("names") if isinstance(topic, dict) else None
        names = [n.strip()[:30] for n in names if isinstance(n, str)] if isinstance(names, list) else []
        names = [n for n in dict.fromkeys(names) if len(_key(n)) > 1 and _key(n) not in GENERIC]
        if names:
            groups.append(names[:MAX_NAMES])
    return groups[:MAX_GROUPS]


def _label(groups, text):
    """대표님이 쓰신 말이 있으면 그 말로, 없으면 첫 이름으로 부른다."""
    said = _key(text)
    return ", ".join(next((n for n in names if _key(n) in said), names[0]) for names in groups)


def _search(rows, groups):
    """([(pk, 회차)], 그림이 있어 뺀 [(회차, 번호)]). 물음에 있는 것 먼저, 그다음 최근 회차부터."""
    keys = [[_key(n) for n in names] for names in groups]
    choices = [x for n in CHOICES for x in (Value(" "), f"choice{n}")]
    joined = Concat("content", *choices, output_field=TextField())
    for mark in (" ", "-", "·"):
        joined = Replace(joined, Value(mark), Value(""), output_field=TextField())
    rows = rows.annotate(joined=Lower(joined))
    for names in keys:
        rows = rows.filter(_any("joined", names))
    longer = {name: _longer_names(name, sum(keys, [])) for names in keys for name in names}

    found, left_out = [], []
    # 서버 메모리가 작다. DB 에서 걸러 낸 것만 조금씩 읽는다
    for q in rows.order_by().iterator(chunk_size=50):
        stem, rest = plain(q.content), " ".join(plain(getattr(q, f"choice{n}")) for n in CHOICES)
        if not all(any(_is_in(n, f"{stem} {rest}", longer[n]) for n in names) for names in keys):
            continue
        if has_picture(q):
            left_out.append((q.exam.round_number, q.number))
            continue
        in_stem = all(any(_is_in(n, stem, longer[n]) for n in names) for names in keys)
        found.append((not in_stem, -q.exam.round_number, q.number, q.pk))
    return [(pk, -r) for _, r, _, pk in sorted(found)], sorted(left_out, reverse=True)


def _any(field, names):
    from django.db.models import Q

    query = Q()
    for name in names:
        query |= Q(**{f"{field}__contains": name})
    return query


def _longer_names(key, asked):
    """'선녀벌레'를 물으면 '미국선녀벌레'는 다른 벌레다. 그 이름은 지운 뒤에 찾는다."""
    from pestid.models import PestQuestion

    names = {_key(n) for n in PestQuestion.objects.order_by().values_list("name", flat=True)}
    if key not in names:
        return []
    return sorted((n for n in names if key in n and n not in asked), key=len, reverse=True)


def _is_in(key, text, longer):
    if key.isascii():  # 'pH' 가 'Phytophthora' 에 걸리지 않게
        return re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", text.lower()) is not None
    text = _key(text)
    for name in longer:
        text = text.replace(name, "\n")
    return key in text


# 카톡에 적는 글 ---------------------------------------------------------------

def has_picture(question):
    """그림이나 표가 있어 글자만으로는 풀 수 없는 문제"""
    if question.image:
        return True
    text = " ".join([question.content, *(getattr(question, f"choice{n}") for n in CHOICES)])
    return re.search(r"<(img|table|svg)\b", text, re.I) is not None


def _answers(question):
    values = question.answer if isinstance(question.answer, list) else [question.answer]
    return [n for n in CHOICES if n in values or str(n) in values]


def _ask(state, question):
    where = f" · {state.position + 1}/{len(state.question_ids)}" if len(state.question_ids) > 1 else ""
    lines = [f"📝 [{question.exam.round_number}회 {question.number}번 · {question.subject.name}{where}]", plain(question.content), ""]
    lines += [f"{n}. {plain(getattr(question, f'choice{n}'))}" for n in CHOICES]
    return "\n".join([*lines, "", "몇 번일까요?"])


def _answer_line(question):
    answers = _answers(question)
    if len(answers) == 5:
        return "모든 보기가 정답으로 처리된 문제입니다."
    if len(answers) > 1:
        return f"정답은 {', '.join(f'{n}번' for n in answers)}입니다(그중 하나만 골라도 정답)."
    return f"정답은 {answers[0]}번입니다." if answers else "정답이 적혀 있지 않은 문제입니다."


def _grade(state, question, chosen):
    """채점. chosen 이 비었으면 정답만 알려 준다."""
    answers = _answers(question)
    lines = [_answer_line(question)]
    if chosen and answers:
        right = set(chosen) <= set(answers)
        picked = ", ".join(f"{n}번" for n in chosen)
        lines[0] = ("✅ 맞았습니다. " if right else f"{picked}은 정답이 아닙니다. ") + lines[0]
    show = [n for n in chosen if n not in answers] + (answers if len(answers) < 5 else chosen)
    return _with_notes(state, question, lines[0], show, answers, NOTES_HINT)


def _explain(state, question, _):
    return _with_notes(state, question, _answer_line(question), list(CHOICES), _answers(question))


def _with_notes(state, question, head, numbers, answers, hint=""):
    tail = NEXT_HINT if state.position + 1 < len(state.question_ids) else LAST_HINT
    tail = f"{tail} {hint}".strip()
    notes = question.choice_notes if isinstance(question.choice_notes, dict) else {}
    texts = {n: plain(notes.get(str(n))) for n in numbers}
    texts = {n: text for n, text in texts.items() if text}
    labels = {n: f"{n}번{'(정답)' if n in answers and len(answers) < 5 else ''}: " for n in texts}
    more = f"나머지 설명은 사이트 {question.exam.round_number}회 {question.number}번에 있습니다. "
    room = MAX_REPLY - len(head) - len(tail) - len(more) - sum(len(x) + 2 for x in labels.values()) - 6
    limit = _fair_limit([len(t) for t in texts.values()], room)
    cut = {n: _cut(text, limit) for n, text in texts.items()}
    if cut != texts:
        tail = more + tail
    return "\n\n".join([head, *(labels[n] + cut[n] for n in cut), tail])


def _fair_limit(lengths, room):
    """길이를 모두 더해 room 을 넘지 않게 하나마다 줄 수 있는 가장 긴 길이."""
    limit = max(lengths, default=0)
    while limit > 40 and sum(min(n, limit) for n in lengths) > room:
        limit -= 10
    return limit


def _cut(text, limit):
    if len(text) <= limit:
        return text
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", text[:limit])]
    if ends and ends[-1] >= limit // 3:
        return text[: ends[-1]]
    return text[: limit - 1].rstrip() + "…"


def _list(state):
    start = state.position
    ids = state.question_ids[start:start + LIST_SIZE]
    rows = {q.pk: q for q in _questions().filter(pk__in=ids)}
    lines = [f"📌 {state.label or '기출'} 문제 {len(state.question_ids)}개 가운데 {start + 1}~{start + len(ids)}번째입니다."]
    for pk in ids:
        if pk in rows:
            q = rows[pk]
            stem = " ".join(plain(q.content).split())
            lines.append(f"{q.exam.round_number}회 {q.number}번  {stem[:34]}{'…' if len(stem) > 34 else ''}")
    return "\n".join([*lines, "", "'9회 39번 보여 줘'처럼 말씀하시면 그 문제를 드립니다."])


# HTML·수식을 글자로 ------------------------------------------------------------

BLOCK = re.compile(r"\s*</?(?:br|div|p|li|ul|ol|tr|h[1-6])\b[^>]*>\s*", re.I)
TAG = re.compile(r"</?[a-zA-Z][^>]*>")  # '<보기>' 는 글이므로 남긴다
SUP = str.maketrans("0123456789+-=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ")
SUB = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")
SYMBOLS = {
    "psi": "ψ", "Psi": "Ψ", "rho": "ρ", "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "Delta": "Δ",
    "mu": "μ", "pi": "π", "sigma": "σ", "theta": "θ", "lambda": "λ", "times": "×", "div": "÷", "cdot": "·",
    "sim": "~", "approx": "≈", "circ": "°", "sum": "Σ", "pm": "±", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥",
    "neq": "≠", "rightarrow": "→", "to": "→", "leftarrow": "←", "rightleftharpoons": "⇌", "left": "", "right": "",
    "quad": " ",
}


def plain(source):
    """카톡에서 읽히는 글자로. 줄은 살리고 태그·수식 기호·사진 표시는 걷어 낸다."""
    text = re.sub(r"\[\[.*?\]\]", "", source or "", flags=re.S)
    text = re.sub(r"<sup>(.*?)</sup>", lambda m: _shift(m[1], SUP, "^"), text, flags=re.S | re.I)
    text = re.sub(r"<sub>(.*?)</sub>", lambda m: _shift(m[1], SUB, ""), text, flags=re.S | re.I)
    text = html.unescape(TAG.sub("", BLOCK.sub("\n", text))).replace("\xa0", " ").replace("\r", "")
    text = re.sub(r"\$\$?(.+?)\$\$?", lambda m: _math(m[1]), text, flags=re.S)
    text = _commands(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S).replace("`", "")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r" *\n\s*", "\n", text).strip()


def _shift(text, table, mark):
    """모두 바꿀 수 있을 때만 작은 글자로 적는다."""
    moved = text.translate(table)
    return moved if all(a != b for a, b in zip(text, moved)) else mark + text


def _math(text):
    text = re.sub(r"\^\s*(?:\{\s*\\circ\s*\}|\\circ)", "°", _unwrap(text))
    text = _commands(text)
    text = re.sub(r"\^(?:\{([^{}]*)\}|(\S))", lambda m: _shift(m[1] or m[2] or "", SUP, "^"), text)
    text = re.sub(r"_(?:\{([^{}]*)\}|(\S))", lambda m: _shift(m[1] or m[2] or "", SUB, ""), text)
    return re.sub(r"[{}]", "", text)


def _unwrap(text):
    return re.sub(r"\\(?:text|mathrm|mathbf|mathit|textit|textbf|operatorname)\s*\{([^{}]*)\}", r"\1", text)


def _commands(text):
    text = _unwrap(text)

    def fraction(match):
        top, bottom = (f"({x})" if re.search(r"[\s+\-×]", x.strip()) else x.strip() for x in match.groups())
        return f"{top}/{bottom}"

    for _ in range(3):
        text = re.sub(r"\\d?frac\s*\{((?:[^{}]|\{[^{}]*\})*)\}\s*\{((?:[^{}]|\{[^{}]*\})*)\}", fraction, text)
    text = re.sub(r"\\([,;:! ])", " ", text)
    text = re.sub(r"\\([%&#$_{}])", r"\1", text)
    # '\\mum' 처럼 뒤 글자가 붙은 것도 있어 아는 이름까지만 바꾼다
    text = re.sub(rf"\\({'|'.join(sorted(SYMBOLS, key=len, reverse=True))})", lambda m: SYMBOLS[m[1]], text)
    return text.replace("mol_c", "molc")
