from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q


class Setting(models.Model):
    """관리 화면에서 바꾸는 설정. 줄은 하나뿐이다(pk=1)."""

    daily_limit = models.PositiveIntegerField(
        "하루 상한",
        default=100,
        validators=[MinValueValidator(1), MaxValueValidator(1000)],
    )

    class Meta:
        verbose_name = "설정"
        verbose_name_plural = "설정"

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]


class Room(models.Model):
    """카톡 방. 여기 있고 답장 허용이 켜진 방의 글만 받는다."""

    name = models.CharField("방 이름", max_length=100)
    is_group = models.BooleanField("단체방", default=False)
    reply_allowed = models.BooleanField("답장 허용", default=False)
    created_at = models.DateTimeField("만든 시각", auto_now_add=True)

    class Meta:
        verbose_name = "방"
        verbose_name_plural = "방"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "is_group"], name="anbujang_room_unique"
            )
        ]

    def __str__(self):
        return self.name


class Message(models.Model):
    """받은 글 하나와 그 답."""

    class Status(models.TextChoices):
        PENDING = "pending", "답 만드는 중"
        DONE = "done", "답함"
        FAILED = "failed", "실패"
        LIMITED = "limited", "하루 상한 안내"

    room = models.ForeignKey(
        Room, on_delete=models.PROTECT, related_name="messages", verbose_name="방"
    )
    client_id = models.CharField("앱 고유값", max_length=100, unique=True)
    sender = models.CharField("보낸 사람", max_length=100)
    text = models.TextField("받은 글")
    sent_at = models.DateTimeField("보낸 시각")
    received_at = models.DateTimeField("받은 시각", auto_now_add=True)
    started_at = models.DateTimeField("답 만들기 시작")
    attempts = models.PositiveSmallIntegerField("시도 횟수", default=1)
    reply = models.TextField("답", blank=True)
    replied_at = models.DateTimeField("답한 시각", null=True, blank=True)
    status = models.CharField(
        "상태", max_length=10, choices=Status.choices, default=Status.PENDING
    )
    model_name = models.CharField("모델", max_length=100, blank=True)
    elapsed_ms = models.PositiveIntegerField("걸린 시간(ms)", null=True, blank=True)
    input_tokens = models.PositiveIntegerField("입력 토큰", null=True, blank=True)
    output_tokens = models.PositiveIntegerField("출력 토큰", null=True, blank=True)
    error_code = models.CharField("오류 코드", max_length=50, blank=True)

    class Meta:
        verbose_name = "메시지"
        verbose_name_plural = "메시지"
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["room", "started_at"], name="anbujang_room_started"),
            models.Index(
                fields=["started_at"],
                condition=Q(status="pending"),
                name="anbujang_pending",
            ),
        ]

    def __str__(self):
        return f"{self.sender}: {self.text[:30]}"

    @property
    def seconds(self):
        return round((self.elapsed_ms or 0) / 1000, 1)
