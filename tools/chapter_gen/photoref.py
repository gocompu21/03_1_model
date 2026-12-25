# 목차 이름과 같은 pestid(DVD 암기) 사진과, 목차 본문에 이미 붙어 있는 사진을
# 모두 참조로 넣어 인포그래픽을 만든다.
#
# 대시보드 뷰(/dashboard/api/textbook/image/)는 글만 넘기므로 벌레 생김새를
# 모델이 상상해서 그린다. 같은 종의 실제 사진을 함께 넘기면 색·형태·피해 모습이
# 실물에 가까워진다. (글자 오타는 이걸로 줄지 않는다. 확인은 그대로 해야 한다)
#
# 본문 사진에서 전에 만든 인포그래픽(temp_infographics)은 뺀다. 틀린 그림을 다시
# 베끼기 때문이다. 두 곳의 사진이 같은 파일이면 한 번만 넣는다.
# 사진이 하나도 없으면 글만으로 만든다.
import hashlib, html, os, re, time, mimetypes
from urllib.parse import unquote, urlparse

from django.conf import settings

# 모델이 한 번에 받는 참조 이미지 한도. 넘치면 앞에서부터 이만큼만 넣고 알린다.
MAX_PHOTOS = 14

# 나노 바나나 3. 바꿀 때는 client.models.list() 로 이름을 먼저 확인할 것
IMAGE_MODEL = 'gemini-nano-banana-3'

# pestid 사진은 여러 장을 세로로 이어 붙인 시트이고, 본문 사진에는 칸이 나뉜
# 교과서 그림 스캔도 있다. 그대로 주면 배치와 글자를 따라 그리므로 형태 참조로만
# 쓰라고 못박는다.
_PHOTO_NOTE = """
{n} reference image(s) of this actual topic are attached. Study ALL of them and use
them ONLY to get the real colours, body shape, posture, waxy secretions and damage
appearance right.
Some are strips of several separate close-up shots, and some are scanned textbook
figures divided into panels. Do NOT copy their layout, framing or number of panels,
do NOT copy any text in them (captions, figure numbers, panel letters such as
A, B, C, D), and do not paste any part of them into the result.
Design your own infographic layout and draw everything yourself.
"""

_PROMPT = """
Create a highly educational and visually appealing infographic for the following topic:
Topic: {title}

Key Concepts:
{context}
{photo_note}{vocab}
Requirements:
1. Visual Style: Realistic style (highly detailed and accurate). High resolution.
2. Layout: Organized, easy to follow flow. Show each item once - never repeat a
   heading, caption or icon anywhere in the figure.
3. Content: Visualize the key concepts mentioned above (e.g., insect anatomy, lifecycle, classification).
4. Reference: Match the real-world visual characteristics in the attached reference images accurately.
5. No text overload: Use icons, diagrams, and short labels rather than long text.
6. Language: Korean labels only - no English labels. Every Korean word must be a
   real, correctly spelled word. Never invent syllables.
7. Life cycle: draw it as a simple ring of stages joined by arrows, going clockwise
   in the order the text gives - overwintering stage first, then each later stage.
   Every arrow must point from a stage to the one that actually follows it. An
   egg-laying arrow leaves the ADULT, never the egg. Do NOT draw a twelve-month
   calendar ring: put the month beside its own stage label instead, because month
   ticks and stage positions drift apart and the order comes out wrong.
{extra}
"""

# 자주 깨지는 낱말은 대개 이 전문어들이다. 본문에 있는 것만 골라 올바른 표기를
# 미리 건네면 모델이 베껴 쓸 근거가 생긴다.
#   '믐길이'(몸길이) '곰슬'(곰솔) '불완진변테'(불완전변태) '그물응병'(그을음병)
# 금지 목록이 아니라 허용 목록이어야 한다. 틀린 글자를 프롬프트에 넣으면
# 그 글자가 그림에 그대로 찍힌다.
_TERMS = [
    '몸길이', '무시충', '유시충', '약충', '성충', '간모', '알', '번데기',
    '암컷성충', '수컷성충', '노숙약충', '정착약충', '후약충', '전성충',
    '더듬이', '겹눈', '뿔관', '끝편', '끝판', '배 등판', '가운뎃가슴',
    '종아리마디', '육질돌기', '센털', '알주머니', '밀랍', '왁스물질',
    '기주', '기주식물', '여름기주', '겨울기주', '기주이동',
    '월동', '월동란', '부화', '산란', '탈피', '우화', '하기휴면',
    '단위생식', '자가수정', '불완전변태', '완전변태', '세대',
    '흡즙', '즙액', '감로', '그을음병', '부생성 그을음병', '조기 낙엽',
    '수세 약화', '고사', '피해율', '밀도',
    '방제', '천적', '무당벌레류', '풀잠자리류', '꽃등에류',
    '가지치기', '소각', '약제 살포', '기계유유제',
    '생물적 방제', '화학적 방제', '물리적 방제', '경종적 방제',
    '분포', '흰색', '하얀색', '노란색', '담황색', '흑갈색', '적갈색', '암갈색',
]


def _vocab_note(context, title):
    """본문에 나오는 전문어만 골라 올바른 표기를 건넨다."""
    hit = [t for t in _TERMS if t in context]
    if title and title not in hit:
        hit.insert(0, title)
    if len(hit) < 3:
        return ''
    return ("""
Spelling reference - these Korean words appear in this topic. When a label needs
one of them, copy it exactly as written here, character for character:
%s
""" % '  '.join(hit))


def find_photo(title):
    """목차 이름과 같은 pestid 사진의 절대 경로. 없으면 None."""
    from pestid.models import PestQuestion

    want = (title or '').strip()
    if not want:
        return None
    for q in PestQuestion.objects.all():
        if want in [n.strip() for n in (q.name or '').split(',')]:
            path = os.path.join(settings.MEDIA_ROOT, q.image.name)
            return path if os.path.exists(path) else None
    return None


def _unlabeled(path):
    """강의용 이름표를 얹은 사진(<원본>_label.jpg, _label1.jpg …)이면 원본 경로."""
    m = re.match(r'(.+)_label\d*\.\w+$', path)
    if m:
        for ext in ('.jpg', '.png', '.jpeg', '.webp'):
            if os.path.isfile(m.group(1) + ext):
                return m.group(1) + ext
    return path


def body_photos(chapter):
    """목차 본문 <img> 의 절대 경로 목록 (본문 순서). 만든 인포그래픽은 뺀다."""
    from practice.models import ChapterContent

    root = os.path.realpath(settings.MEDIA_ROOT)
    out = []
    for cc in ChapterContent.objects.filter(chapter=chapter):
        for src in re.findall(r'<img\b[^>]*?\ssrc\s*=\s*["\']([^"\']+)["\']',
                              cc.content or '', re.I):
            url = unquote(urlparse(html.unescape(src)).path)
            if 'temp_infographics' in url or not url.startswith(settings.MEDIA_URL):
                continue
            path = os.path.realpath(os.path.join(root, url[len(settings.MEDIA_URL):]))
            path = _unlabeled(path)
            if path.startswith(root + os.sep) and os.path.isfile(path):
                out.append(path)
            else:
                print('  참조 사진 없음: %s' % url)
    return out


def find_photos(chapter):
    """참조로 넘길 사진 전부. pestid 사진이 먼저, 그다음 본문 사진.

    내용이 같은 파일은 한 번만 넣는다.
    """
    first = find_photo(chapter.title)
    out, seen = [], set()
    for path in ([first] if first else []) + body_photos(chapter):
        with open(path, 'rb') as f:
            key = hashlib.md5(f.read()).hexdigest()
        if key not in seen:
            seen.add(key)
            out.append(path)
    if len(out) > MAX_PHOTOS:
        print('  참조 사진 %d장 중 앞의 %d장만 넣음' % (len(out), MAX_PHOTOS))
    return out[:MAX_PHOTOS]


def generate(chapter, context, extra='', photo=None):
    """인포그래픽을 만들고 (media URL, 사진을 썼는지) 를 돌려준다.

    photo 는 경로 하나 또는 목록. 주지 않으면 pestid 와 본문에서 찾아 모두 쓴다.
    끝내 없으면 글만으로 만든다.
    """
    from google import genai
    from google.genai import types

    if photo is None:
        photos = find_photos(chapter)
    else:
        photos = [photo] if isinstance(photo, str) else list(photo)

    prompt = _PROMPT.format(
        title=chapter.title,
        context=context,
        photo_note=_PHOTO_NOTE.format(n=len(photos)) if photos else '',
        vocab=_vocab_note(context, chapter.title),
        extra=('8. %s' % extra) if extra else '',
    )

    parts = [types.Part.from_text(text=prompt)]
    for path in photos:
        mime = mimetypes.guess_type(path)[0] or 'image/jpeg'
        with open(path, 'rb') as f:
            data = f.read()
        parts.append(types.Part.from_bytes(data=data, mime_type=mime))
        print('  참조 사진 넘김: %s (%s, %d바이트)' % (
            os.path.relpath(path, settings.MEDIA_ROOT), mime, len(data)))

    client = genai.Client(api_key=settings.GEMINI_API_KEY)
    cfg = types.GenerateContentConfig(
        response_modalities=['IMAGE'],
        image_config=types.ImageConfig(aspect_ratio='16:9', image_size='1K'),
    )

    data = mime_out = None
    for chunk in client.models.generate_content_stream(
            model=IMAGE_MODEL,
            contents=[types.Content(role='user', parts=parts)],
            config=cfg):
        if not chunk.candidates or not chunk.candidates[0].content.parts:
            continue
        # 그림보다 글(생각)이 먼저 오기도 하므로 조각을 모두 본다
        for part in chunk.candidates[0].content.parts:
            if part.inline_data and part.inline_data.data and not getattr(part, 'thought', False):
                data, mime_out = part.inline_data.data, part.inline_data.mime_type
        if data:
            break

    if not data:
        raise RuntimeError('이미지 생성 실패')

    ext = mimetypes.guess_extension(mime_out) or '.png'
    name = 'textbook_%d_%d%s' % (chapter.id, int(time.time()), ext)
    out_dir = os.path.join(settings.MEDIA_ROOT, 'temp_infographics')
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, name), 'wb') as f:
        f.write(data)

    return os.path.join(settings.MEDIA_URL, 'temp_infographics', name).replace('\\', '/'), bool(photos)
