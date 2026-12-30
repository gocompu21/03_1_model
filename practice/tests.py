import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bbs.models import Post, PostType
from chat.views import _photos_html
from glossary.models import Subject, Term

from .models import Book, Chapter, ChapterContent, ChapterPost
from .safe_html import clean_body, clean_title
from .views import DICTATE_LIMIT, _qa_body, _qa_preview


class ChapterAskTests(TestCase):
    """목차 화면의 관련 Q&A: 질의는 회원 모두, 찾아 연결하기·해제는 관리자"""

    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user('staff', password='x', is_staff=True)
        cls.member = User.objects.create_user('member', password='x')
        cls.other = User.objects.create_user('other', password='x')
        book = Book.objects.create(name='수목해충학', subject='수목해충학')
        cls.chapter = Chapter.objects.create(book=book, code='7.1.20', title='회양목명나방')
        cls.chapter2 = Chapter.objects.create(book=book, code='7.1.21', title='솔나방')
        cls.doctor = PostType.objects.create(name='주치의')
        cls.textbook = PostType.objects.create(name='수목해충학')
        cls.notice = PostType.objects.create(name='공지')
        cls.page = reverse('practice:chapter_detail', args=[cls.chapter.id])
        cls.link = reverse('practice:api_link_post', args=[cls.chapter.id])
        cls.unlink = reverse('practice:api_unlink_post', args=[cls.chapter.id])
        cls.search = reverse('practice:api_search_bbs_posts', args=[cls.chapter.id])

    def post(self, author=None, kind=None, minutes=0, title='월동태는?',
             content='<h3>핵심 개념</h3><p>유충</p>'):
        p = Post.objects.create(author=author or self.member, type=kind or self.doctor,
                                title=title, content=content)
        if minutes:
            Post.objects.filter(pk=p.pk).update(
                created_at=timezone.now() - timedelta(minutes=minutes))
        return p

    def try_link(self, post, user=None, url=None):
        self.client.force_login(user or self.member)
        return self.client.post(url or self.link, {'post_id': post.pk})

    # ----- 화면 -----
    ADMIN_ONLY = ('id="link-old"', 'post-search-input', 'bbs-list', 'unlinkPost',
                  'searchBbsPosts', 'linkBbsPost', 'class="unlink-btn"',
                  '이미 있는 글 찾아 연결하기')

    def test_member_sees_ask_but_not_admin_tools(self):
        self.client.force_login(self.member)
        for _ in range(2):  # 연결된 글이 없을 때와 있을 때
            html = self.client.get(self.page).content.decode()
            for text in ('관련 Q&A', 'id="ask-input"', 'id="ask-open"', 'id="ask-choice"',
                         'id="ask-status"', 'data-kind="doctor"', '📖 기본서 (수목해충학)',
                         'async function askNow', '게시판(질문 공유방)'):
                self.assertIn(text, html)
            for text in self.ADMIN_ONLY:
                self.assertNotIn(text, html)
            ChapterPost.objects.create(chapter=self.chapter, post=self.post(),
                                       linked_by=self.staff)

    def test_staff_page_keeps_admin_tools(self):
        ChapterPost.objects.create(chapter=self.chapter, post=self.post(), linked_by=self.staff)
        self.client.force_login(self.staff)
        html = self.client.get(self.page).content.decode()
        for text in self.ADMIN_ONLY + ('id="ask-input"', 'async function askNow'):
            self.assertIn(text, html)

    def test_saved_page_uses_same_box(self):
        content = ChapterContent.objects.create(
            chapter=self.chapter, author=self.staff, content='본문')
        ChapterPost.objects.create(
            chapter=self.chapter, linked_by=self.staff,
            post=self.post(title='<font color="#ff0000">빨강</font><img src=x onerror=alert(1)>'))
        self.client.force_login(self.staff)
        html = self.client.post(reverse('practice:content_update', args=[content.id]),
                                {'content': '고침'}).content.decode()
        self.assertIn('<font color="#ff0000">빨강</font></a>', html)
        self.assertNotIn('onerror=alert', html)
        self.assertIn('data-kind="book"', html)

    # ----- 연결 -----
    def test_member_links_own_new_post(self):
        for kind in (self.doctor, self.textbook):
            p = self.post(kind=kind, minutes=9)
            r = self.try_link(p)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()['success'])
            self.assertEqual(ChapterPost.objects.get(post=p).linked_by, self.member)

    def test_member_cannot_link_others(self):
        plain = Post.objects.create(author=self.member, title='종류 없음', content='x')
        for p in (self.post(author=self.other), self.post(minutes=11),
                  self.post(kind=self.notice), plain):
            r = self.try_link(p)
            self.assertEqual(r.status_code, 403)
            self.assertIn('직접 질의한 글만', r.json()['error'])
        self.assertFalse(ChapterPost.objects.exists())

    def test_member_cannot_move_linked_post(self):
        p = self.post()
        self.try_link(p)
        url2 = reverse('practice:api_link_post', args=[self.chapter2.id])
        self.assertFalse(self.try_link(p, url=url2).json()['success'])
        self.assertEqual(ChapterPost.objects.get(post=p).chapter, self.chapter)

    def test_bad_post_id(self):
        self.client.force_login(self.member)
        self.assertFalse(self.client.post(self.link, {'post_id': 'abc'}).json()['success'])

    def test_staff_links_any_post(self):
        for p in (self.post(author=self.other, minutes=9999), self.post(kind=self.notice)):
            self.assertTrue(self.try_link(p, user=self.staff).json()['success'])

    def test_search_and_unlink_are_staff_only(self):
        p = self.post(author=self.other)
        ChapterPost.objects.create(chapter=self.chapter, post=p, linked_by=self.staff)
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.search).status_code, 302)
        self.assertEqual(self.client.post(self.unlink, {'post_id': p.pk}).status_code, 302)
        self.assertTrue(ChapterPost.objects.exists())
        self.client.force_login(self.staff)
        self.assertEqual(len(self.client.get(self.search).json()['posts']), 1)
        self.assertTrue(self.client.post(self.unlink, {'post_id': p.pk}).json()['success'])

    def test_anonymous_is_blocked(self):
        p = self.post()
        self.assertEqual(self.client.get(self.page).status_code, 302)
        self.assertEqual(self.client.get(self.search).status_code, 302)
        for url in (self.link, self.unlink, reverse('chat:api_ask'), reverse('notebook:api_ask')):
            self.assertEqual(self.client.post(url, {'post_id': p.pk}).status_code, 302)
        self.assertFalse(ChapterPost.objects.exists())

    def test_bad_html_is_cleaned_everywhere(self):
        bad = '<b>제목</b><img src=x onerror=alert(1)><script>alert(2)</script>'
        User.objects.filter(pk=self.member.pk).update(first_name='<img src=x onerror=alert(3)>')
        p = self.post(title=bad, content=bad + '</div></div><p>끝</p>')
        link = self.try_link(p).json()['link']
        self.assertEqual(link['title'], '<b>제목</b>')
        self.assertEqual(link['author'], '')
        html = self.client.get(self.page).content.decode()
        self.client.force_login(self.staff)
        found = self.client.get(self.search).content.decode()
        for text in (str(link), html, found):
            self.assertNotIn('onerror=alert', text)
            self.assertNotIn('alert(2)', text)


class SafeHtmlTests(SimpleTestCase):
    def test_title_keeps_old_colour(self):
        t = '<font color="#ff0000">빨간</font> 글 <b>굵게</b>'
        self.assertEqual(clean_title(t), t)
        self.assertEqual(clean_title('<a href="/x">가</a><h1 onclick=x>나</h1><font color="red;x" style="a:b">다</font>'),
                         '가나<font>다</font>')

    def test_dangerous_parts_are_removed(self):
        for bad in ('<script>alert(1)</script>', '<style>*{display:none}</style>',
                    '<iframe src="//x">alert</iframe>', '<ScRiPt >alert(1)</sCrIpT >',
                    '<img src=x onerror=alert(1)', '<img src="javascript:alert(1)">',
                    '<img src="data:text/html,alert">', '<!-- alert -->', '<script>alert(1)'):
            out = clean_body('가' + bad)
            self.assertNotIn('<', out.replace('&lt;', ''), bad)
            self.assertTrue(out.startswith('가'))
        for url in ('javascript:alert(1)', ' JaVa\tScript:alert(1)', 'java&#10;script:alert(1)',
                    'vbscript:x', 'data:text/html,x', '&#1;javascript:x'):
            self.assertEqual(clean_body('<a href="%s" onclick="x">가</a>' % url), '<a>가</a>')
        self.assertEqual(clean_body('<svg onload=alert(1)><math><p onmouseover="x">가</p>'), '<p>가</p>')
        # 속성에서 빠져나오기
        self.assertEqual(clean_body('<img src="/a.jpg" alt=\'" onerror="x\'>'),
                         '<img src="/a.jpg" alt="&quot; onerror=&quot;x">')

    def test_links_and_images_kept(self):
        for ok in ('<a href="https://a.kr/?q=1:2">가</a>', '<a href="/bbs/1/">가</a>',
                   '<img src="/media/a.jpg" alt="사진" width="50%">',
                   '<ol start="3"><li>가</li></ol>',
                   '<pre><code class="language-python">x</code></pre>',
                   '<table><tr><td colspan="2" style="text-align: center">가</td></tr></table>'):
            self.assertEqual(clean_body(ok), ok)

    def test_style_and_class(self):
        out = clean_body('<div class="lightbox-overlay active" style="color:red;position:fixed;'
                         'background:url(//x);width:expression(1);p\\6fsition:fixed;margin:-99px">가</div>')
        self.assertEqual(out, '<div style="color: red">가</div>')

    def test_unbalanced_tags_cannot_break_page(self):
        self.assertEqual(clean_body('</div></div><p>가<strong>나'), '<p>가<strong>나</strong></p>')
        self.assertEqual(clean_body('<p>가<p>나</p>'), '<p>가</p><p>나</p>')
        self.assertEqual(clean_body('<ul><li>가<li>나</ul>'), '<ul><li>가</li><li>나</li></ul>')
        self.assertLess(clean_body('<b>' * 5000).count('<b>'), 101)

    def test_text_entities_and_math_kept(self):
        for same in ('a &lt; b &amp;&amp; c &gt; d', '$Ca^{2+}$ 와 $x_1 &lt; 3$',
                     '\\(\\frac{1}{2}\\)', '&amp;lt;b&amp;gt;', '따옴표 "가" \'나\''):
            self.assertEqual(clean_body(same), same)
            self.assertEqual(clean_title(same), same)
        self.assertEqual(clean_title('pH < 7 & 온도 > 3'), 'pH &lt; 7 &amp; 온도 &gt; 3')
        self.assertIn('$Ca^{2+}$', _qa_body('<p>$Ca^{2+}$</p>'))

    def test_math_cannot_make_links(self):
        for bad in (r'$\href{javascript:alert(1)}{x}$', r'$\hr<wbr>ef{javascript:x}{y}$',
                    r'$\hr<!-- -->ef{javascript:x}{y}$', r'$\style{position:fixed}{x}$'):
            for out in (clean_title(bad), _qa_body(bad), _qa_preview(bad)):
                self.assertNotRegex(out, r'\\(href|style)')
        self.assertNotIn(r'\href', _qa_preview(r'$\hr<u></u>ef{javascript:x}{y}$'))

    def test_preview(self):
        self.assertIn('pv-head', _qa_preview('<h3>핵심 개념</h3><p>유충</p>'))
        self.assertNotIn('<img', _qa_preview('&lt;img src=x onerror=alert(1)&gt;'))
        _qa_preview('\ue00099\ue001 가')  # 미리보기 표시 글자를 흉내 내도 멈추지 않는다

    def test_chat_photos_survive(self):
        html = _photos_html([SimpleNamespace(image=SimpleNamespace(url='/media/chat/a.jpg'))])
        out = _qa_body(html + '<h3>사진 소견</h3>')
        self.assertIn('<div class="chat-photos" style="margin-bottom: 16px">'
                      '<a href="/media/chat/a.jpg" target="_blank" rel="noopener">'
                      '<img src="/media/chat/a.jpg" alt="질문 사진" style="max-width: 100%; '
                      'max-height: 420px; border-radius: 8px; margin: 0 8px 8px 0"></a></div>', out)


class VideoTourTests(TestCase):
    """수목해충학 목차 목록의 7 과 7.1 사이에 놓는 '전체 영상보기'"""

    VIDEO = ('<div class="intro-video"><button onclick="https://www.youtube.com/embed/%s'
             '?start=5&amp;end=20&amp;rel=0"></button><div style="font-size:13px; color:#555;">'
             '소개 영상 15초 · 성충 · 출처: <a href="#">채널</a></div></div>')

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('member', password='x')
        book = Book.objects.create(name='수목해충학', subject='수목해충학')
        cls.top = Chapter.objects.create(book=book, code='7', title='가해형태에 따른 해충')
        mid = {c: Chapter.objects.create(book=book, parent=cls.top, code=c, title=c)
               for c in ('7.1', '7.2')}
        for code, title, video in (('7.1.10', '열째', 'aaaaaaaaa10'), ('7.2.1', '다음 절', 'aaaaaaaa201'),
                                   ('7.1.2', '둘째', 'aaaaaaaaa02'), ('7.1.3', '영상 없음', ''),
                                   # 본문에는 없고 암기 자료에만 영상이 있는 해충
                                   ('7.2.18', '돈나무이', '')):
            c = Chapter.objects.create(book=book, parent=mid[code[:3]], code=code, title=title)
            ChapterContent.objects.create(chapter=c, author=cls.user,
                                          content=cls.VIDEO % video if video else '본문')
        cls.book = book
        cls.other = Book.objects.create(name='수목병리학', subject='수목병리학')
        Chapter.objects.create(book=cls.other, code='7', title='다른 과목 7장')

    def get(self, name, pk):
        self.client.force_login(self.user)
        return self.client.get(reverse('practice:' + name, args=[pk]))

    def test_order_and_missing(self):
        r = self.get('chapter_list', self.book.id)
        tour = r.context['video_tour']
        self.assertEqual([i['code'] for i in tour['items']], ['7.1.2', '7.1.10', '7.2.1', '7.2.18'])
        self.assertEqual([g['code'] for g in tour['groups']], ['7.1', '7.2'])
        self.assertEqual([m['code'] for m in tour['missing']], ['7.1.3'])
        first = tour['items'][0]
        self.assertEqual((first['v'], first['s'], first['e'], first['src']), ('aaaaaaaaa02', 5, 20, '채널'))
        self.assertContains(r, '영상 4편')
        # 7 줄 다음, 7.1 줄 앞에 한 번만 놓인다
        html = r.content.decode()
        self.assertEqual(html.count('id="vtOpen"'), 1)
        spots = [html.index(x) for x in ('id="chapter-%d"' % self.top.id, 'id="children-%d"' % self.top.id,
                                         'id="vtOpen"', 'id="chapter-%d"' % self.top.children.first().id)]
        self.assertEqual(spots, sorted(spots))

    def test_caption_and_voice_go_to_tour(self):
        """본문 영상의 자막과 우리말 해설이 전체 영상보기에도 나온다. 없는 영상은 그대로"""
        body = ChapterContent.objects.get(chapter__code='7.1.10')
        body.content = body.content.replace('<button ', (
            '<button data-voice="[[&quot;/media/body_voice/a/00.mp3&quot;, 2.5]]" '
            'data-cap="[[6, &quot;알 &gt; 애벌레&quot;]]" '))
        body.save()
        items = {i['code']: i for i in self.get('chapter_list', self.book.id).context['video_tour']['items']}
        self.assertEqual(items['7.1.10']['cap'], [[6, '알 > 애벌레']])
        self.assertEqual(items['7.1.10']['voice'], [['/media/body_voice/a/00.mp3', 2.5]])
        self.assertNotIn('cap', items['7.1.2'])
        self.assertNotIn('voice', items['7.1.2'])

    def test_youtube_gets_site_name(self):
        """유튜브에 사이트 이름을 알린다(아이패드 오류 153). 다른 화면은 그대로"""
        self.assertEqual(self.get('chapter_list', self.book.id)['Referrer-Policy'],
                         'strict-origin-when-cross-origin')
        self.assertEqual(self.get('chapter_detail', self.top.id)['Referrer-Policy'], 'same-origin')

    def test_progress_bar_under_body_video(self):
        """본문에 영상이 있는 목차에만 진행 바 조각이 붙는다"""
        for code, there in (('7.1.2', True), ('7.1.3', False)):
            r = self.get('chapter_detail', Chapter.objects.get(code=code).id)
            self.assertEqual(r.status_code, 200)
            self.assertEqual('bv-bar' in r.content.decode(), there, code)

    def test_bottom_buttons(self):
        """맨 아래에 '목차'와 '다음'. 마지막 목차에는 '다음'이 없다"""
        def nav(code):
            html = self.get('chapter_detail', Chapter.objects.get(code=code).id).content.decode()
            return html.split('<div class="bottom-nav">')[1].split('</div>')[0]
        # 7.1.3 다음은 내용 없는 제목 7.2 를 건너뛰고 7.2.1
        self.assertIn('>목차</a>', nav('7.1.3'))
        self.assertIn('href="%s"' % reverse('practice:chapter_detail',
                                            args=[Chapter.objects.get(code='7.2.1').id]), nav('7.1.3'))
        self.assertIn('>다음</a>', nav('7.1.3'))
        self.assertNotIn('다음', nav('7.2.18'))

    def test_not_on_other_pages(self):
        for name, pk in (('chapter_list', self.other.id), ('chapter_detail', self.top.id)):
            r = self.get(name, pk)
            self.assertEqual(r.status_code, 200)
            self.assertNotContains(r, 'vtOpen')
            self.assertNotContains(r, 'vtData')


@override_settings(GEMINI_API_KEY='secret-key')
class DictateTokenTests(TestCase):
    """질문 받아쓰기: 회원에게 한 번만 쓰는 임시 토큰을 내준다. 구글은 흉내 낸다"""

    @classmethod
    def setUpTestData(cls):
        cls.member = User.objects.create_user('member', password='x')
        book = Book.objects.create(name='수목해충학', subject='수목해충학')
        cls.chapter = Chapter.objects.create(book=book, code='1.1', title='외골격 (외표피, 원표피 등)')
        Chapter.objects.create(book=book, code='1.2', title='대벌레')
        ChapterContent.objects.create(
            chapter=cls.chapter, author=cls.member, content='왁스층은 물을 막는다')
        subject = Subject.objects.create(name='수목해충학')
        for word in ('가루이류', '왁스층'):
            Term.objects.create(word=word, content='-').subjects.add(subject)
        cls.url = reverse('practice:api_dictate_token', args=[cls.chapter.id])

    def ask(self, status=200, body=None, error=None):
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps({'name': 'auth_tokens/abc'} if body is None else body).encode()
        with mock.patch('requests.post', return_value=resp, side_effect=error) as post:
            r = self.client.post(self.url)
        self.assertNotIn('secret-key', r.content.decode())
        return r, post

    def test_token(self):
        self.client.force_login(self.member)
        r, post = self.ask()
        self.assertEqual(r.json(), {'token': 'auth_tokens/abc', 'model': 'gemini-transcribe-live-1'})
        sent = post.call_args.kwargs['json']
        self.assertEqual(sent['uses'], 1)
        # 본문에 나오는 말이 앞에 온다
        setup = sent['bidiGenerateContentSetup']['inputAudioTranscription']
        self.assertEqual(setup['languageCodes'], ['ko-KR'])
        self.assertEqual(setup['customVocabulary'], ['외골격', '외표피', '왁스층', '대벌레', '가루이류'])

    def test_who_can_call(self):
        self.assertEqual(self.ask()[0].status_code, 302)   # 비로그인
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.member)
        self.assertRedirects(strict.post(self.url), reverse('accounts:user_login'),
                             fetch_redirect_response=False)

    def test_limit(self):
        self.client.force_login(self.member)
        for _ in range(DICTATE_LIMIT):
            self.assertEqual(self.ask()[0].status_code, 200)
        r, post = self.ask()
        self.assertEqual(r.status_code, 429)
        self.assertIn('여러 번', r.json()['error'])
        post.assert_not_called()

    def test_google_errors_are_hidden(self):
        self.client.force_login(self.member)
        for kwargs, status in (({'status': 429, 'body': {'error': 'quota detail'}}, 429),
                               ({'status': 400, 'body': {'error': 'quota detail'}}, 502),
                               ({'body': {}}, 502),
                               ({'error': requests.Timeout('quota detail')}, 502)):
            with self.assertLogs('practice.views', 'WARNING'):
                r, _ = self.ask(**kwargs)
            self.assertEqual(r.status_code, status)
            self.assertIn('다시 눌러 주세요', r.json()['error'])
            self.assertNotIn('quota', r.content.decode())

    def test_button_is_before_ask(self):
        self.client.force_login(self.member)
        html = self.client.get(reverse('practice:chapter_detail', args=[self.chapter.id])).content.decode()
        spots = [html.index(s) for s in ('id="ask-input"', 'id="ask-mic"', 'id="ask-open"')]
        self.assertEqual(spots, sorted(spots))


class OtherSubjectBadgeTests(TestCase):
    """기출문제풀이: 다른 과목 시험에 나온 문제에만 과목 이름표가 붙는다"""

    def test_badge(self):
        from exam.models import Exam, Question, Subject, TopicQuestionSet, TopicQuestionSetItem
        user = User.objects.create_user('member', password='x')
        pest = Subject.objects.create(name='수목해충학', code=2)
        manage = Subject.objects.create(name='수목관리학', code=5)
        exam = Exam.objects.create(round_number=11)
        book = Book.objects.create(name='수목해충학', subject='수목해충학')
        chapter = Chapter.objects.create(book=book, code='7.2.2', title='버즘나무방패벌레')
        topic = TopicQuestionSet.objects.create(
            title='버즘나무방패벌레', subject=pest, chapter=chapter, created_by=user, is_public=True)
        for order, (subject, number) in enumerate(((pest, 30), (manage, 121)), 1):
            q = Question.objects.create(
                exam=exam, subject=subject, number=number, content=f'문제 {number}', answer=[1],
                choice1='가', choice2='나', choice3='다', choice4='라', choice5='마')
            TopicQuestionSetItem.objects.create(question_set=topic, question=q, order=order)
        self.client.force_login(user)
        for url in (reverse('practice:chapter_detail', args=[chapter.id]),
                    reverse('study:topic_solve', args=[topic.id])):
            html = self.client.get(url).content.decode()
            self.assertEqual(html.count('class="other-subject"'), 1)
            self.assertLess(html.index('문제 30'), html.index('수목관리학에서 출제'))
            self.assertLess(html.index('수목관리학에서 출제'), html.index('문제 121'))
        # 본문에서 들어온 기출풀이는 위쪽 단추가 본문으로, 그냥 들어오면 문제집 목록으로 간다
        detail, solve = (reverse('practice:chapter_detail', args=[chapter.id]),
                         reverse('study:topic_solve', args=[topic.id]))
        self.assertContains(self.client.get(detail), f'href="{solve}?from=chapter"')
        self.assertContains(self.client.get(detail), 'id="exam-sets"')
        self.assertContains(self.client.get(f'{solve}?from=chapter'), f'href="{detail}#exam-sets"')
        self.assertNotContains(self.client.get(solve), f'{detail}#exam-sets')
        self.assertContains(self.client.get(solve), '목록으로')
        self.assertNotContains(self.client.get(f'{solve}?from=chapter'), '내용 다시 보기')
        self.assertContains(self.client.get(solve), '내용 다시 보기')
        ChapterContent.objects.create(chapter=chapter, author=user, content='본문')
        # 목차 목록에는 문제마다 회차만 나온다
        html = self.client.get(reverse('practice:chapter_list', args=[book.id])).content.decode()
        self.assertEqual(html.count('<span class="round-badge" data-round="11">11</span>'), 1)
        self.assertEqual(html.count('data-round="11" title="다른 과목에서 출제">11</span>'), 1)
        self.assertIn('class="freq-note"', html)
        # 주제별 학습 표에는 다른 과목 문제 수가 보인다
        html = self.client.get(f'/study/?tab=topic&subject={pest.id}').content.decode()
        self.assertIn('<span class="other-count">관리학 1</span>', html)
        self.assertIn('2<span class="other-round">(1)</span>', html)
