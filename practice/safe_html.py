"""회원이 쓴 글을 모두의 화면에 내보내기 전에 거른다.

허용한 태그와 속성만 새로 써서 내보낸다(모르는 것은 버린다).
글자는 한 번 풀었다가 다시 이스케이프하므로 &lt; 가 두 번 바뀌지 않고,
$...$ 수식도 그대로 남는다.
"""
import re
from html import escape
from html.parser import HTMLParser

TITLE_TAGS = frozenset('font b strong i em u sub sup span'.split())
BODY_TAGS = TITLE_TAGS | frozenset(
    'p div br hr h1 h2 h3 h4 h5 h6 ul ol li a img code pre blockquote mark '
    'table thead tbody tr th td'.split())
VOID_TAGS = frozenset(['br', 'hr', 'img'])
# 태그만이 아니라 안의 내용까지 버린다
DROP_WITH_CONTENT = frozenset(
    'script style iframe noscript object template title noembed noframes'.split())
# 이 태그가 오면 열려 있던 <p> 는 저절로 닫힌다 (브라우저와 같게)
CLOSES_P = frozenset(
    'p div hr h1 h2 h3 h4 h5 h6 ul ol pre blockquote table'.split())
# 닫는 태그를 빼먹었을 때 앞의 것을 닫아 준다
CLOSES_SAME = {'li': ('li',), 'tr': ('td', 'th', 'tr'),
               'td': ('td', 'th'), 'th': ('td', 'th')}
MAX_DEPTH = 100

# 화면을 덮는 class(라이트박스 등)를 글에서 부르지 못하게 쓰는 것만 둔다
SAFE_CLASS = re.compile(r'(?:chat-photos|pv-head|language-[\w+-]+)\Z')
SAFE_STYLE = re.compile(
    r'(?:color|background(?:-color)?|font(?:-(?:family|size|style|weight))?|'
    r'text-(?:align|decoration|indent)|line-height|letter-spacing|'
    r'(?:margin|padding|border)(?:-[a-z-]+)?|(?:(?:max|min)-)?(?:width|height)|'
    r'display|vertical-align|list-style(?:-type)?|white-space|word-break|'
    r'overflow-wrap|overflow(?:-[xy])?|float|clear)\Z')
SAFE_CSS_FUNC = frozenset(['rgb', 'rgba', 'hsl', 'hsla', 'linear-gradient'])

# MathJax 는 수식 안에서도 링크·꾸밈을 만들 수 있다: \href{javascript:...}{x}
TEX_UNSAFE = re.compile(
    r'\\(?:href|style|class|cssId|data|mmlToken|bbox|require)(?![A-Za-z])')
# 미리보기(_plain_preview)가 표시로 쓰는 글자. 글에 있으면 화면이 깨진다
RESERVED = re.compile('[\x00\ue000\ue001]')


def _safe_url(value):
    url = re.sub(r'[\x00-\x20\x7f-\xa0]', '', value)
    scheme = re.match(r'([^/?#]*?):', url)
    if scheme and scheme.group(1).lower() not in ('http', 'https'):
        return ''
    return url


def _safe_style(value):
    kept = []
    for decl in value.split(';'):
        name, colon, val = decl.partition(':')
        name, val = name.strip().lower(), val.strip()
        if not colon or not val or not SAFE_STYLE.match(name):
            continue
        if re.search(r'[\\<>{}@]|/\*|url\s*\(|expression|position|javascript', val, re.I):
            continue
        if any(f.lower() not in SAFE_CSS_FUNC
               for f in re.findall(r'([\w-]*)\s*\(', val)):
            continue
        # 음수 여백으로 글을 상자 밖에 띄워 다른 단추를 덮지 못하게
        if name.startswith('margin') and re.search(r'(?:^|\s)-', val):
            continue
        kept.append('%s: %s' % (name, val))
    return '; '.join(kept)


class _Cleaner(HTMLParser):
    def __init__(self, tags, title=False):
        super().__init__(convert_charrefs=True)
        self.tags = tags
        self.title = title
        self.out = []
        self.stack = []
        self.dropping = None

    def _attrs(self, tag, attrs):
        got = {}
        for name, value in attrs:
            got.setdefault(name, value or '')

        keep = []
        if tag == 'font' and re.match(r'#?[0-9A-Za-z]+\Z', got.get('color', '')):
            keep.append(('color', got['color']))
        if self.title:
            return keep

        if tag == 'a' and _safe_url(got.get('href', '')):
            keep.append(('href', _safe_url(got['href'])))
            if got.get('target') == '_blank':
                keep += [('target', '_blank'), ('rel', 'noopener')]
        if tag == 'img':
            keep.append(('src', _safe_url(got.get('src', ''))))
            if 'alt' in got:
                keep.append(('alt', got['alt']))
        numeric = {'img': ('width', 'height'), 'ol': ('start',),
                   'td': ('colspan', 'rowspan'), 'th': ('colspan', 'rowspan')}
        for name in numeric.get(tag, ()):
            if re.match(r'[0-9]{1,4}%?\Z', got.get(name, '')):
                keep.append((name, got[name]))
        classes = ' '.join(c for c in got.get('class', '').split() if SAFE_CLASS.match(c))
        if classes:
            keep.append(('class', classes))
        style = _safe_style(got.get('style', ''))
        if style:
            keep.append(('style', style))
        return keep

    def _pop(self):
        self.out.append('</%s>' % self.stack.pop())

    def handle_starttag(self, tag, attrs):
        if self.dropping:
            return
        if tag in DROP_WITH_CONTENT:
            self.dropping = tag
            return
        if tag not in self.tags:
            return
        if tag == 'img' and not _safe_url(dict(attrs).get('src') or ''):
            return
        if tag in CLOSES_P and self.stack and self.stack[-1] == 'p':
            self._pop()
        while self.stack and self.stack[-1] in CLOSES_SAME.get(tag, ()):
            self._pop()
        if tag not in VOID_TAGS:
            if len(self.stack) >= MAX_DEPTH:
                return
            self.stack.append(tag)
        self.out.append('<%s%s>' % (tag, ''.join(
            ' %s="%s"' % (n, escape(v)) for n, v in self._attrs(tag, attrs))))

    def handle_endtag(self, tag):
        if self.dropping:
            if tag == self.dropping:
                self.dropping = None
            return
        # 짝 없는 닫는 태그는 버린다. 그대로 두면 바깥 상자가 닫힌다
        if tag in self.stack:
            while self.stack[-1] != tag:
                self._pop()
            self._pop()

    def handle_data(self, data):
        if not self.dropping:
            self.out.append(escape(data, quote=False))

    def result(self):
        while self.stack:
            self._pop()
        # 버린 태그 때문에 떨어져 있던 글자가 이어지기도 하므로 맨 끝에 본다
        return TEX_UNSAFE.sub(r'\\ ', ''.join(self.out))


def _clean(source, tags, title=False):
    if not source:
        return ''
    parser = _Cleaner(tags, title)
    parser.feed(RESERVED.sub('', str(source)))
    parser.close()
    return RESERVED.sub('', parser.result())


def clean_title(source):
    """글 제목. 글자 꾸밈과 <font color> 만 남긴다."""
    return _clean(source, TITLE_TAGS, title=True)


def clean_body(source):
    """글 본문과 미리보기."""
    return _clean(source, BODY_TAGS)
