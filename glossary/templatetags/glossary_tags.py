import re
from django import template
from django.utils.safestring import mark_safe
from glossary.models import Term, TermReference

register = template.Library()


@register.filter(name='link_terms')
def link_terms(content, source_info=None):
    """
    [[용어]] 형식을 glossary 링크로 변환
    
    Usage in template:
        {{ content|link_terms }}
        {{ content|link_terms:"chapter_content:123" }}
    
    Args:
        content: HTML 컨텐츠
        source_info: "source_type:source_id" 형식 (역참조 등록용, 선택)
    """
    if not content:
        return content
    
    # [[용어]] 패턴 찾기
    pattern = r'\[\[([^\]]+)\]\]'
    
    def replace_term(match):
        term_word = match.group(1).strip()
        
        try:
            term = Term.objects.get(word=term_word)
            
            # 역참조 등록 (source_info가 제공된 경우)
            if source_info:
                try:
                    source_type, source_id = source_info.split(':')
                    TermReference.objects.get_or_create(
                        term=term,
                        source_type=source_type,
                        source_id=int(source_id),
                        defaults={'source_title': f'{source_type} #{source_id}'}
                    )
                except (ValueError, Exception):
                    pass
            
            # 링크로 변환
            return f'<a href="/glossary/term/{term.pk}/" class="glossary-link" title="용어: {term_word}">{term_word}</a>'
        
        except Term.DoesNotExist:
            # 용어가 없으면 원본 텍스트 반환 (대괄호 없이)
            return f'<span class="glossary-missing" title="미등록 용어">{term_word}</span>'
    
    result = re.sub(pattern, replace_term, content)
    return mark_safe(result)


@register.simple_tag
def glossary_styles():
    """Glossary 링크 스타일 CSS 반환"""
    return mark_safe('''
    <style>
        /* 다른 화면(기출·복습·오답노트)의 용어 점선과 같은 모양.
           text-decoration 의 dotted 는 점이 붙어 실선처럼 뭉개진다.
           작은 점을 촘촘히 깔아 얌전하게 보이도록 한다 */
        .glossary-link {
            color: inherit;
            font-weight: inherit;
            text-decoration: none;
            cursor: pointer;
            background-image: radial-gradient(circle, #9bb0c4 0.7px, transparent 0.8px);
            background-size: 2.5px 2px;
            background-position: 0 100%;
            background-repeat: repeat-x;
            padding-bottom: 1px;
        }
        .glossary-link:hover {
            color: #1b4332;
            background-image: linear-gradient(#2d6a4f, #2d6a4f);
            background-size: 100% 1.5px;
        }
        .glossary-missing {
            color: #999;
            border-bottom: 1px dashed #ccc;
        }
    </style>
    ''')


from glossary.utils import get_terms_pattern


# HTML 태그 하나. 괄호로 묶어 split 하면 홀수 번째가 태그가 된다.
# "a < b" 같은 부등호는 태그로 보지 않는다
HTML_TAG_RE = re.compile(r'(</?[a-zA-Z][^>]*>|<!--.*?-->)', re.DOTALL)


@register.filter(name='autolink_terms')
def autolink_terms(content, subject_name=None):
    """
    텍스트 내의 용어를 자동으로 링크로 변환 (과목 기준)
    
    Usage:
        {{ text|autolink_terms:"수목병리학" }}
    """
    if not content or not subject_name:
        return content
        
    pattern, term_map = get_terms_pattern(subject_name)
    if not pattern:
        return content
        
    def replace_func(match):
        word = match.group(0)
        term = term_map.get(word)
        if term:
            # target="glossary_popup"으로 설정하여 하나의 창만 재사용
            # data-term 이 있으면 화면에서 가로채 그 자리에 뜻을 펼친다.
            # 그 처리가 없는 화면에서는 href 로 새 창이 열린다
            return (f'<a href="/glossary/term/{term.id}/" class="glossary-link" '
                    f'data-term="{term.id}" target="glossary_popup" '
                    f'title="용어: {word}">{word}</a>')
        return word
        
    # 본문에 HTML이 섞여 있으므로 태그 바깥 글자만 바꾼다.
    # 통째로 바꾸면 속성 속 글자(_nghost-... 의 host)에도 링크가 끼어들어
    # 태그가 깨지고 속성이 화면에 글자로 나온다
    parts = HTML_TAG_RE.split(str(content))
    # 이미 링크인 글자(영상·사진 출처 등)에는 넣지 않는다. 링크 안에 링크가
    # 들어가면 브라우저가 바깥 링크를 그 자리에서 끊는다
    in_link = False
    for i, part in enumerate(parts):
        if i % 2:
            tag = part[:3].lower()
            if tag in ('<a ', '<a>'):
                in_link = True
            elif tag == '</a':
                in_link = False
        elif not in_link:
            parts[i] = pattern.sub(replace_func, part)
    return mark_safe(''.join(parts))


@register.simple_tag
def get_relevant_terms(content, subject_name=None):
    """
    텍스트에 포함된 용어 목록을 반환 (중복 제거)
    
    Usage:
        {% get_relevant_terms content.content chapter.book.subject as terms %}
        {% get_relevant_terms question_object subject_object as terms %}
    """
    if not content or not subject_name:
        return []

    # Handle Subject object (if passed instead of string name)
    if hasattr(subject_name, 'name'):
        subject_name = subject_name.name
    
    # Handle content being an object (Question model)
    search_text = ""
    if isinstance(content, str):
        search_text = content
    else:
        # Check for Question-like object (with choices)
        # exam.models.Question or practice.models.PracticeQuestion
        if hasattr(content, 'content'):
            search_text += content.content + " "
        
        for i in range(1, 6):
            choice_field = f'choice{i}'
            if hasattr(content, choice_field):
                search_text += getattr(content, choice_field) + " "
        
        # Optionally include explanation if available
        if hasattr(content, 'general_chat') and content.general_chat:
            search_text += content.general_chat + " "
        if hasattr(content, 'textbook_chat') and content.textbook_chat:
            search_text += content.textbook_chat + " "
        if hasattr(content, 'explanation') and content.explanation:  # PracticeQuestion
            search_text += content.explanation + " "

    if not search_text:
        return []
        
    pattern, term_map = get_terms_pattern(subject_name)
    if not pattern:
        return []
        
    # 태그 속성에 든 글자를 용어로 잘못 잡지 않게 태그를 뺀다
    search_text = HTML_TAG_RE.sub(' ', search_text)

    found_terms = []
    found_term_ids = set()
    
    # 텍스트에서 모든 매칭 찾기
    for match in pattern.finditer(search_text):
        term = term_map.get(match.group(0))
        if term and term.id not in found_term_ids:
            found_terms.append(term)
            found_term_ids.add(term.id)
            
    if not found_terms:
        return []
        
    # 용어 객체 반환 (이미 정렬되어 있음 - utils.py에서 정렬됨? 아니, utils.py는 길이순 정렬됨)
    # 이름순 정렬 필요하면 여기서 정렬
    return sorted(found_terms, key=lambda t: t.word)


@register.filter(name='get_initial')
def get_initial(value):
    """
    한글 문자열의 초성을 반환합니다. 영문/숫자는 그대로 또는 대문자화.
    사용자 요청 그룹: 1, A, S, 가, 나, 다, 라, 마, 바, 사, 아, 자, 차, 카, 타, 파, 하
    """
    if not value:
        return ''
        
    char = value[0]
    
    # 1. 숫자
    if char.isdigit():
        return '1'
        
    # 2. 한글
    if '가' <= char <= '힣':
        # 초성 인덱스 계산
        initial_index = (ord(char) - 0xAC00) // 588
        
        # 초성 리스트 (19개)
        # ㄱ ㄲ ㄴ ㄷ ㄸ ㄹ ㅁ ㅂ ㅃ ㅅ ㅆ ㅇ ㅈ ㅉ ㅊ ㅋ ㅌ ㅍ ㅎ
        initials = ['가', '가', '나', '다', '다', '라', '마', '바', '바', '사', '사', '아', 
                    '자', '자', '차', '카', '타', '파', '하']
                    
        if 0 <= initial_index < len(initials):
            return initials[initial_index]
            
    # 3. 영문
    if 'a' <= char <= 'z':
        if char <= 'n': return 'a~n'
        return 'o~z'
    elif 'A' <= char <= 'Z':
        if char <= 'N': return 'A~N'
        return 'O~Z'
        
    return char


@register.filter(name='is_hangul')
def is_hangul(value):
    """문자열이 한글로 시작하는지 여부 반환"""
    if not value:
        return False
    return '가' <= value[0] <= '힣'


@register.filter
def summarize_question(content):
    """
    문제 내용을 간단한 주제로 요약합니다.
    예: "파이토플라스마의 설명 중 옳지 않은 것은?" -> "파이토플라스마 설명"
    """
    if not content:
        return ""
    
    text = content.strip()
    
    # HTML 태그 제거
    text = re.sub(r'<[^>]+>', '', text)
    
    # 줄바꿈을 공백으로
    text = re.sub(r'\s+', ' ', text)
    
    # 불필요한 문구 제거 패턴 (순서 중요: 긴 패턴 먼저)
    remove_patterns = [
        # 설명 관련
        r'에 대한 설명으로 옳은 것은\?*',
        r'에 대한 설명으로 옳지 않은 것은\?*',
        r'에 대한 설명 중 옳은 것은\?*',
        r'에 대한 설명 중 옳지 않은 것은\?*',
        r'의 설명으로 옳은 것은\?*',
        r'의 설명으로 옳지 않은 것은\?*',
        r'의 설명 중 옳은 것은\?*',
        r'의 설명 중 옳지 않은 것은\?*',
        r'에 관한 설명으로 옳은 것은\?*',
        r'에 관한 설명으로 옳지 않은 것은\?*',
        # 일반적인 질문 패턴
        r'으로 옳은 것은\?*',
        r'으로 옳지 않은 것은\?*',
        r'로 옳은 것은\?*',
        r'로 옳지 않은 것은\?*',
        r'중 옳은 것은\?*',
        r'중 옳지 않은 것은\?*',
        # 긴 패턴 (문장 중간~끝까지 제거)
        r'을 할 수 있는 것은\?*',
        r'를 할 수 있는 것은\?*',
        r'할 수 있는 것은\?*',
        r'이지만[^?]*것은\?*',
        r'지만[^?]*것은\?*',
        r',\s*조건에 따라서는[^?]*',
        # 끝에 오는 패턴들
        r'것은\?*$',
        r'무엇인가\?*$',
        r'무엇인가요\?*$',
        # 시작 부분 제거
        r'^다음 중 ',
        r'^다음의 ',
        r'^아래 중 ',
        r'\?$',
    ]
    
    # 패턴 제거
    for pattern in remove_patterns:
        text = re.sub(pattern, '', text)
    
    text = text.strip()
    
    # 쉼표가 있으면 첫 부분만
    if ',' in text:
        text = text[:text.find(',')]
    
    # 최대 15자
    text = text.strip()
    if len(text) > 15:
        text = text[:15]
    
    # 마지막 조사/접속어 정리
    text = re.sub(r'(은|는|이|가|을|를|의|에|며|고|하며|이며|으며|하는|하고)$', '', text.strip())
    
    return text.strip()

