"""대표님을 부르는 말을 한곳에 둔다.

어느 방에 나가는 글인지로 가른다. 대표님 1:1 방에 나가는 글(다른 방 정리, 아침 정리도)은 TO_OWNER,
단톡방과 다른 분의 1:1 방에 나가는 글은 ELSEWHERE 로만 쓴다. 바꿀 때는 아래 두 줄만 고친다.
글쓴이가 대표님인지는 대표님 방의 지금 이름과 옛 이름으로 안다. 단톡방의 이름은 누구나 똑같이
지을 수 있으므로 부르는 말에만 쓴다. 대표님 방에서만 되는 일은 Setting.is_owner(방 번호)로만 가린다.
"""

import re
from dataclasses import dataclass

TO_OWNER = "대표님"
ELSEWHERE = "튜터님"
ALL = tuple(dict.fromkeys((TO_OWNER, ELSEWHERE, "대표님")))  # 어느 말로 적혀 있어도 같은 분으로 알아듣는다

# 이름 뒤에 붙여 부르는 말. '이사'나 '부장'은 님이 있을 때만 본다 (김상현 이사 갔대)
CALLS = r"(?:대표이사|대표|사장|회장|이사|부장|팀장|원장|소장|교수|박사|선생|튜터)?\s?님|대표이사|대표|사장|선생|튜터|씨"
# 받침이 없는 말 뒤의 토씨와 이름에만 붙는 '이'(상현이가)를 받침이 있는 '…님'에 맞게 바꾼다
JOSA_FIX = {
    "이가": "이", "이는": "은", "이를": "을", "이도": "도", "이한테": "한테", "이에게": "에게", "이의": "의",
    "가": "이", "는": "은", "를": "을", "와": "과", "랑": "이랑", "나": "이나", "로": "으로", "라고": "이라고", "라는": "이라는",
    "야": "", "아": "", "예요": "이에요",
}
JOSA = (
    "이에요", "입니다", "이라고", "이라는", "이랑", "이나", "이고", "이며", "이야", "으로", "에게서", "에게", "한테서", "한테",
    "께서", "처럼", "보다", "부터", "까지", "하고", "께", "이", "은", "을", "의", "과", "도", "만", "에",
)
_AFTER = "|".join(sorted({*JOSA_FIX, *JOSA}, key=len, reverse=True))
_BEFORE = r"(^|[.,!?~\n]\s*|(?<!\w)(?:네|예|넵|안녕하세요|그럼|그리고)\s+)"

_ANY = "|".join(t.removesuffix("님") for t in ALL)
# "대표님이라고 불러", "나 대표님이야"
ASKS_TITLE = re.compile(
    rf"(?:{_ANY})님?\s?(?:이?라고|으?로)\s*(?:만\s*)?(?:불러|부르|불렀|기억)"
    rf"|(?<!\w)(?:나|난|내가|저|전|제가)(?:는|도)?\s+(?:{_ANY})(?:님?(?:이|인|입|야|예)|님?(?!\w))"
)


def flat(name):
    return " ".join(name.split())


def names_of(room):
    """대표님 방의 지금 이름과 옛 이름. 방을 정하지 않았으면 빈 묶음."""
    if room is None:
        return frozenset()
    return frozenset(filter(None, map(flat, (room.name, *room.old_names.values_list("name", flat=True)))))


def others(to):
    """그 방에서 쓰지 않는 말들"""
    return [t for t in ALL if t != to]


@dataclass(frozen=True)
class Title:
    """한 방에 나갈 글에서 대표님을 부르는 법. names: 대표님의 이름들, to: 부르는 말."""

    names: frozenset = frozenset()
    to: str = ELSEWHERE

    def is_mine(self, sender):
        """대표님 이름으로 온 글인지. 이름이 모두 같을 때만."""
        return flat(sender) in self.names

    def label(self, sender):
        """누구 글인지 적을 이름. 대표님이 아니면서 이름을 '튜터'나 '대표님'이라고만 지은 사람은 가려 적는다."""
        sender = flat(sender)
        if sender in self.names:
            return self.to
        bare = re.sub(r"[\W_]", "", sender).removesuffix("님")
        if self.names and bare in {t.removesuffix("님") for t in ALL}:
            return f"다른 분({sender})"
        return sender

    def call(self, text, polite=False):
        """글 속의 대표님 이름을 부르는 말로. 이름이 더 긴 다른 사람(김상현주)은 그대로 둔다.

        polite: '님'이나 '씨'를 붙여 부른 것만. 내보낼 글에 이름 그대로 써 달라고 하셨을 수도 있을 때.
        """
        wide = sorted((n for n in self.names if len(n) >= 2 and n not in ALL), key=len, reverse=True)
        if not wide or not text:
            return text
        one = "|".join(re.escape(n).replace(r"\ ", r"\s+") for n in wide)
        pattern = (
            rf"(?<!\w)(?:{one})(?:\s?(?P<call>{CALLS})){'' if polite else '?'}"
            rf"(?P<josa>(?:{_AFTER})?)(?P<more>(?:도|만|은|는)?)(?!\w)"
        )

        def change(m):
            josa = m["josa"]
            if not (m["call"] or "").endswith("님"):
                josa = JOSA_FIX.get(josa, josa)
            return self.to + josa + m["more"]

        return re.sub(pattern, change, text)

    def own(self, reply, polite=False):
        """안부장이 전에 한 답. 다른 말로 불렀던 것을 따라 하지 않게 바꾼다. '거래처 대표님'은 그대로 둔다."""
        if not self.names:
            return reply
        old = "|".join(map(re.escape, others(self.to)))
        return self.call(re.sub(rf"{_BEFORE}(?:{old})", rf"\g<1>{self.to}", reply), polite)


NOBODY = Title()  # 아무것도 바꾸지 않는다
