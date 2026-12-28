from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from bbs.models import Post, PostType
from chat.views import _photos_html

from .models import Book, Chapter, ChapterContent, ChapterPost
from .safe_html import clean_body, clean_title
from .views import _qa_body, _qa_preview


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

    def test_youtube_gets_site_name(self):
        """유튜브에 사이트 이름을 알린다(아이패드 오류 153). 다른 화면은 그대로"""
        self.assertEqual(self.get('chapter_list', self.book.id)['Referrer-Policy'],
                         'strict-origin-when-cross-origin')
        self.assertEqual(self.get('chapter_detail', self.top.id)['Referrer-Policy'], 'same-origin')

    def test_not_on_other_pages(self):
        for name, pk in (('chapter_list', self.other.id), ('chapter_detail', self.top.id)):
            r = self.get(name, pk)
            self.assertEqual(r.status_code, 200)
            self.assertNotContains(r, 'vtOpen')
            self.assertNotContains(r, 'vtData')
