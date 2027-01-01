"""대화창의 글을 읽기 쉽게 꾸민다. 글자는 지우거나 바꾸지 않고 색과 굵기, 들여쓰기만 준다.

받은 글을 HTML 로 내보내므로 글 조각은 모두 escape 를 거친 뒤에만 태그로 감싼다.
긴 글에서도 느려지지 않게 정규식의 되풀이에는 모두 길이 한도를 둔다.
"""

import re

from django.utils.html import escape
from django.utils.safestring import mark_safe

from . import emoji

MAX_MARKS = 8  # 한 글에서 색을 줄 곳. 많으면 오히려 읽기 어렵다

TIME = (
    r"(?:(?:오전|오후|새벽|아침|낮|저녁|밤)\s?)?(?<!\d)"
    r"(?:\d{1,2}:\d{2}(?!\d)|\d{1,2}시(?!간|기|점|도|료|험|절)(?:\s?\d{1,2}분|\s?반(?![가-힣]))?)"
)
DATE = (
    r"(?<!\d)(?:(?:\d{4}년\s?)?\d{1,2}월\s?\d{1,2}일(?:\s?\([월화수목금토일]\)|\s?[월화수목금토일]요일)?"
    r"|\d{1,2}/\d{1,2}\s?\([월화수목금토일]\))|(?<![가-힣])[월화수목금토일]요일"
)
MONEY = r"(?<![\d,])\d[\d,]{0,12}\s?(?:[천만억]\s?(?:\d{1,4}\s?[천백]?\s?)?)?원(?!인|소|칙|산|예|래|리|형|뿔|줄|종|추)"
WORDS = r"(?<![가-힣])(?:공지(?!능)|필독|마감|신청|접수|선착순|준비물)"
MARK = re.compile(
    rf"(?P<url>https?://[^\s<>\"'`]{{1,2000}})"
    rf"|(?P<when>(?:{DATE})(?:,?\s?{TIME})?|{TIME})(?:\s?[~-]\s?(?:(?:{DATE})(?:,?\s?{TIME})?|{TIME}))?(?P<due>\s?까지)?"
    rf"|(?P<money>{MONEY})|(?P<word>{WORDS})",
    re.I,
)
ITEM = re.compile(r"([ \t]{0,8})([-•·*]|\d{1,2}[.)](?!\d)|[①-⑳])([ \t]{1,4})(?=\S)|([ \t]{0,8})([①-⑳])()(?=\S)")
LABEL = re.compile(r"([가-힣A-Za-z][가-힣A-Za-z0-9 ·/()]{0,14})(?<![\d ])[ ]?[:：](?!//)(?=\s?\S)")
NOTICE_LABEL = re.compile(r"(?:모임 ?)?(?:장소|일시|날짜|시간|기간|준비물|신청|접수|마감|회비|참가비|교육비|수강료|비용|대상|문의|계좌|주소|내용)(?: ?방법| ?기간| ?기한)?$")

NOTICE = re.compile(
    r"[^\w가-힣]{0,6}(?:(?:긴급|중요) ?)?(?:필독|(?:공지|안내)(?:사항|문)?(?=\s{0,3}(?:[\])}>】〉》:：!]|$)))"
    r"|.{0,60}(?:공지|안내) ?(?:합니다|드립니다|드려요|말씀)|.{1,40} 안내[ .!]{0,3}$"
)
APPLY = re.compile(r"(?<![가-힣])(?:신청|접수|모집|등록)")
CLOSE = re.compile(r"마감|까지|기한|선착순")
FILE = re.compile(r"https?://\S|[\w가-힣)\]]\.(?:pdf|hwpx?|docx?|xlsx?|pptx?|zip)(?![a-z0-9])", re.I)
ONLY_DATE, ONLY_TIME = re.compile(DATE), re.compile(TIME)


def kind(text):
    """글의 종류 하나: 공지, 신청·마감, 일정, 자료. 분명하지 않으면 빈 글자."""
    text = text.strip()
    first = text.split("\n", 1)[0].strip()[:200]
    asks = text.endswith(("?", "？"))
    if NOTICE.match(first) and not first.endswith(("?", "？")):
        return "공지"
    if not asks and APPLY.search(text) and CLOSE.search(text):
        return "신청·마감"
    if not asks and ONLY_DATE.search(text) and ONLY_TIME.search(text):
        return "일정"
    return "자료" if FILE.search(text) else ""


def dress(text, answer=False):
    """꾸민 HTML. answer: 안부장 답이면 소제목과 모든 '라벨: 내용'도 꾸민다."""
    lines = text.split("\n")
    marker = _Marker(words=kind(text) in ("공지", "신청·마감"))
    out = []
    for i, line in enumerate(lines):
        line = line.rstrip("\r")
        following = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if not line.strip():
            out.append('<div class="gap">\n</div>')
        elif answer and _is_heading(line, following, first=not i or not lines[i - 1].strip()):
            out.append(f'<div class="head">{escape(line)}</div>')
        elif m := ITEM.match(line):
            lead, sign, space = (m[1], m[2], m[3]) if m[2] else (m[4], m[5], "")
            deep = ' class="item2"' if len(lead) >= 2 else ""
            body = _line(line[m.end():], marker, answer)
            out.append(f'<div class="li"><span{deep}>{escape(lead + sign + space)}</span><span>{body}</span></div>')
        else:
            out.append(f"<div>{_line(line, marker, answer)}</div>")
    return mark_safe("".join(out))


def _is_heading(line, following, first=False):
    """'1. 솔나방'처럼 바로 아래에 내용이 딸린 짧은 줄, '방제:'처럼 쌍점으로 끝나는 줄, '[방제]'.

    묶음의 첫 줄(first)이 '🧴 방제'처럼 이모지로 시작하는 짧은 이름이어도 소제목이다.
    """
    sign = emoji.LEAD.match(line)
    line = (line[sign.end():] if sign else line).strip()
    if not line or len(line) > 32:
        return False
    if sign and first and following and not LABEL.match(line) and not line.endswith((".", "?", "!", "요", "다")):
        return True
    if re.match(r"\d{1,2}[.)]\s", line):
        return bool(following) and not re.match(r"\d{1,2}[.)]\s", following) and not line.endswith((".", "?", "요", "다"))
    return line.endswith((":", "：")) and len(line) > 1 and line[0] not in "-•·*" or bool(re.fullmatch(r"\[[^\]]{1,28}\]|#{1,4} .{1,28}", line))


def _line(line, marker, answer):
    sign = emoji.LEAD.match(line)
    lead = sign.end() if sign else len(line) - len(line.lstrip())
    m = LABEL.match(line[lead:])
    if m and (answer or NOTICE_LABEL.match(m[1])):
        end = lead + m.end()
        return f'<b class="label">{escape(line[:end])}</b>{marker(line[end:])}'
    return marker(line)


class _Marker:
    """날짜, 금액, 링크, 중요한 낱말에 색을 준다. 같은 낱말은 한 글에서 처음 한 번만.

    words: 공지·신청 같은 낱말에도 색을 줄지. "저 신청할게요" 같은 잡담에는 주지 않는다.
    """

    def __init__(self, words):
        self.words = words
        self.left, self.seen = MAX_MARKS, set()

    def __call__(self, text):
        out, at = [], 0
        for m in MARK.finditer(text):
            whole = m[0]
            if m["url"]:
                whole = whole.rstrip(".,;:!?)]}」』…")
                if len(whole) < 11:
                    continue
                piece = f'<a href="{escape(whole)}" target="_blank" rel="noopener noreferrer">{escape(whole)}</a>'
            elif not self.left or whole in self.seen or (m["word"] and not self.words):
                continue
            else:
                self.left -= 1
                self.seen.add(whole)
                piece = f'<b class="{"hot" if m["word"] or m["due"] else "key"}">{escape(whole)}</b>'
            out += [escape(text[at:m.start()]), piece]
            at = m.start() + len(whole)
        out.append(escape(text[at:]))
        return "".join(out)
