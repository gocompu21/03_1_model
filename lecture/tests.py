from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from exam.models import Subject

from .models import Lecture


class SystemLectureTests(TestCase):
    """과목이 아닌 '시스템 교육' 강의"""

    def setUp(self):
        self.subject = Subject.objects.create(name="수목해충학", code=2)
        self.client.force_login(User.objects.create_user("boss", password="x", is_staff=True))

    def post(self, **kw):
        data = {"subject": "system", "lecture_date": "2026-12-28", "period": 1,
                "title": "사이트 사용법", "video_url": "https://naver.me/abc", "is_active": "on"}
        return self.client.post(reverse("lecture:manage"), {**data, **kw}, follow=True)

    def test_등록하고_화면마다_보인다(self):
        self.assertContains(self.client.get(reverse("lecture:manage")), 'value="system"')
        self.assertContains(self.post(), '<span class="badge s">시스템 교육</span>')
        lec = Lecture.objects.get()
        self.assertIsNone(lec.subject)
        self.assertIn("시스템 교육", str(lec))
        for url in (reverse("lecture:index"), reverse("lecture:index") + "?subject=system",
                    reverse("lecture:stats") + f"?lecture={lec.id}"):
            self.assertContains(self.client.get(url), "시스템 교육")
        # 과목 표는 그대로여야 기출·모의고사 화면에 섞이지 않는다
        self.assertEqual(Subject.objects.count(), 1)

    def test_분류마다_따로_모인다(self):
        self.post()
        self.post(subject=self.subject.id, title="해충 강의")
        page = self.client.get(reverse("lecture:index") + "?subject=system")
        self.assertContains(page, "사이트 사용법")
        self.assertNotContains(page, "해충 강의")
        page = self.client.get(reverse("lecture:index") + "?subject=2")
        self.assertContains(page, "해충 강의")
        self.assertNotContains(page, "사이트 사용법")
        # 같은 날 두 분류가 섞이면 묶음 제목에는 분류를 쓰지 않는다
        days = self.client.get(reverse("lecture:index")).context["days"]
        self.assertEqual((len(days), days[0]["subject"]), (1, None))

    def test_고칠_때_분류를_바꿀_수_있다(self):
        self.post(subject=self.subject.id)
        lec = Lecture.objects.get()
        self.post(id=lec.id)
        lec.refresh_from_db()
        self.assertIsNone(lec.subject)
        page = self.client.get(reverse("lecture:manage") + f"?edit={lec.id}").content.decode()
        self.assertRegex(page, r'value="system"\s+selected')

    def test_잘못된_과목은_등록하지_않는다(self):
        for bad in ("", "999", "abc"):
            self.post(subject=bad)
        self.assertEqual(Lecture.objects.count(), 0)
