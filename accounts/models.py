import secrets

from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone


class SignupApproval(models.Model):
    """신규 가입 승인 대기.

    가입 시 계정을 is_active=False로 만들고 이 레코드를 생성한다.
    관리자가 메일 링크나 관리 페이지에서 승인해야 로그인할 수 있다.
    """

    STATUS_CHOICES = [
        ("pending", "대기"),
        ("approved", "승인"),
        ("rejected", "거부"),
    ]

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="signup_approval", verbose_name="사용자"
    )
    token = models.CharField(max_length=64, unique=True, db_index=True, verbose_name="승인 토큰")
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default="pending", db_index=True,
        verbose_name="상태",
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name="가입 IP")
    user_agent = models.CharField(max_length=500, blank=True, default="", verbose_name="기기 정보")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="요청 시각")
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name="처리 시각")
    decided_by = models.CharField(max_length=150, blank=True, default="", verbose_name="처리자")

    class Meta:
        verbose_name = "가입 승인"
        verbose_name_plural = "가입 승인"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} ({self.get_status_display()})"

    @staticmethod
    def new_token():
        return secrets.token_urlsafe(32)

    def approve(self, by=""):
        """계정을 활성화하고 승인 처리."""
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        self.status = "approved"
        self.decided_at = timezone.now()
        self.decided_by = by
        self.save(update_fields=["status", "decided_at", "decided_by"])

    def reject(self, by=""):
        """계정을 비활성으로 두고 거부 처리."""
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.status = "rejected"
        self.decided_at = timezone.now()
        self.decided_by = by
        self.save(update_fields=["status", "decided_at", "decided_by"])


def is_member_deactivated(user):
    """관리자가 비활성화한 회원인지 여부.

    승인 대기·거부된 신청자도 is_active=False 이므로 가입 승인 기록으로 가려낸다.
    승인제 이전에 가입해 승인 기록이 없는 회원은 정식 회원으로 본다.
    """
    if user.is_active:
        return False
    approval = getattr(user, "signup_approval", None)
    return approval is None or approval.status == "approved"


class UserSession(models.Model):
    """사용자 세션 추적 모델"""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sessions')
    session_key = models.CharField(max_length=40, unique=True)
    login_time = models.DateTimeField(auto_now_add=True)
    last_activity = models.DateTimeField(auto_now=True)
    last_page_name = models.CharField(max_length=100, blank=True, default='', verbose_name="마지막 페이지")
    logout_time = models.DateTimeField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)
    
    class Meta:
        verbose_name = "사용자 세션"
        verbose_name_plural = "사용자 세션"
        ordering = ['-login_time']
    
    def __str__(self):
        return f"{self.user.username} - {self.login_time.strftime('%Y-%m-%d %H:%M')}"
    
    @property
    def duration_seconds(self):
        """체류시간 (초)"""
        end_time = self.logout_time or self.last_activity
        return (end_time - self.login_time).total_seconds()
    
    @property
    def duration_formatted(self):
        """체류시간 (포맷팅)"""
        seconds = int(self.duration_seconds)
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}시간 {minutes}분"
        elif minutes > 0:
            return f"{minutes}분 {seconds}초"
        else:
            return f"{seconds}초"
    
    @property
    def is_active(self):
        """현재 활성 세션인지 여부"""
        return self.logout_time is None
    
    @classmethod
    def get_user_total_duration(cls, user):
        """사용자의 누적 체류시간 (초)"""
        sessions = cls.objects.filter(user=user)
        total = sum(s.duration_seconds for s in sessions)
        return total
    
    @classmethod
    def get_user_today_duration(cls, user):
        """사용자의 오늘 체류시간 (초)

        오늘 활동이 있는 모든 세션에서 오늘에 해당하는 시간만 계산.
        - 어제 로그인 → 오늘 활동: 오늘 자정부터 마지막 활동까지만 계산
        - 오늘 로그인: 로그인 시간부터 계산
        """
        import datetime
        today = timezone.now().date()
        today_start = timezone.make_aware(
            datetime.datetime.combine(today, datetime.time.min)
        )
        now = timezone.now()

        # 오늘 활동이 있는 세션: 오늘 로그인했거나, 마지막 활동이 오늘인 경우
        sessions = cls.objects.filter(user=user).filter(
            models.Q(login_time__date=today) |
            models.Q(last_activity__date=today)
        )

        total = 0
        for s in sessions:
            # 시작 시간: 로그인 시간 또는 오늘 자정 중 더 늦은 시간
            start = max(s.login_time, today_start)
            # 종료 시간: 로그아웃 시간 또는 마지막 활동 시간
            end = s.logout_time or s.last_activity

            # 오늘 범위 내의 시간만 계산
            if end >= today_start:
                duration = (end - start).total_seconds()
                if duration > 0:
                    total += duration

        return total
    
    @classmethod
    def format_duration(cls, seconds):
        """초를 시:분:초 형식으로 변환"""
        seconds = int(seconds)
        hours, remainder = divmod(seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}시간 {minutes}분"
        elif minutes > 0:
            return f"{minutes}분 {secs}초"
        else:
            return f"{secs}초"
    
    @property
    def device_type(self):
        """User-Agent에서 기기 종류 파싱"""
        ua = self.user_agent.lower()
        if 'ipad' in ua:
            return 'iPad'
        elif 'iphone' in ua:
            return 'iPhone'
        elif 'android' in ua:
            if 'mobile' in ua:
                return 'Android폰'
            else:
                return 'Android태블릿'
        elif 'macintosh' in ua or 'mac os' in ua:
            return 'Mac'
        elif 'windows' in ua:
            return 'Windows'
        else:
            return '기타'
    
    @property
    def device_icon(self):
        """기기 종류에 맞는 Font Awesome 아이콘 클래스"""
        device = self.device_type
        icons = {
            'iPad': 'fas fa-tablet-alt',
            'iPhone': 'fas fa-mobile-alt',
            'Android폰': 'fas fa-mobile-alt',
            'Android태블릿': 'fas fa-tablet-alt',
            'Mac': 'fas fa-laptop',
            'Windows': 'fas fa-desktop',
            '기타': 'fas fa-globe',
        }
        return icons.get(device, 'fas fa-globe')


class Attendance(models.Model):
    """QR 코드 출석 기록.

    관리자 화면에 표시된 당일자 QR을 학생이 스캔하면 한 건 생성된다.
    같은 날 중복 스캔은 unique_together로 막고, 두 번째 스캔부터는
    새 기록을 만들지 않는다.
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="attendances", verbose_name="사용자"
    )
    date = models.DateField(verbose_name="출석일")
    checked_at = models.DateTimeField(auto_now_add=True, verbose_name="체크 시각")
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name="IP")
    user_agent = models.CharField(max_length=500, blank=True, default="", verbose_name="기기 정보")

    class Meta:
        verbose_name = "출석"
        verbose_name_plural = "출석"
        unique_together = ("user", "date")
        ordering = ["-date", "-checked_at"]
        indexes = [models.Index(fields=["-date"])]

    def __str__(self):
        return f"{self.user.username} - {self.date}"
