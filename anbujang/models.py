import secrets
from datetime import timedelta

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from . import title


class Setting(models.Model):
    """관리 화면에서 바꾸는 설정. 줄은 하나뿐이다(pk=1)."""

    daily_limit = models.PositiveIntegerField(
        "하루 상한",
        default=100,
        validators=[MinValueValidator(1), MaxValueValidator(1000)],
    )
    # 비어 있으면 알리지 않는다. 꺼지거나 숨긴 방이면 고른 것은 남기되 알리지 않는다
    notify_room = models.ForeignKey(
        "Room", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", verbose_name="새 방 알림 받을 방",
    )
    # 이 방에서만 상대를 '대표님'이라 부른다. 비어 있으면 모두 이름으로 부른다
    owner_room = models.ForeignKey(
        "Room", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", verbose_name="대표님 방",
    )
    # 아침 정리(digest.py). 시각은 자정부터의 분이고 정오 전까지만 보낸다
    digest_on = models.BooleanField("아침 정리 보내기", default=True)
    digest_minute = models.PositiveSmallIntegerField(
        "아침 정리 시각", default=8 * 60,
        choices=[(m, f"오전 {m // 60}시{' 30분' if m % 60 else ''}") for m in range(5 * 60, 11 * 60 + 1, 30)],
    )
    # 끄면 기록만인 방의 글은 구글로 보내지 않는다
    digest_logged = models.BooleanField("기록만인 방도 정리", default=True)

    class Meta:
        verbose_name = "설정"
        verbose_name_plural = "설정"

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]

    @property
    def notify_now(self):
        """지금 새 방 알림을 보낼 수 있는 방. 켜진 1:1 방이 아니면 None."""
        room = self.notify_room
        if room and room.reply_allowed and not room.is_group and room.deleted_at is None:
            return room
        return None

    def title_in(self, room):
        """그 방에 나갈 글에서 대표님을 부르는 법. 부르는 말에만 쓰고 권한에는 쓰지 않는다(title.py)."""
        found = title.Title(title.names_of(self.owner_room), title.TO_OWNER if self.is_owner(room) else title.ELSEWHERE)
        if not room.is_group and not self.is_owner(room) and found.is_mine(room.name):
            return title.NOBODY  # 이름이 같은 다른 분의 1:1 방. 그 이름은 그 방 상대의 것이다
        return found

    def is_owner(self, room):
        return not room.is_group and room.pk == self.owner_room_id


class ActiveRooms(models.QuerySet):
    def active(self):
        return self.filter(deleted_at__isnull=True)

    def hidden(self):
        return self.filter(deleted_at__isnull=False)

    def named(self, name, is_group):
        """그 이름의 방. 앞뒤 공백은 가리지 않되, 글자까지 똑같은 방이 있으면 그것을 고른다.

        폰 앱은 알림에 적힌 이름 그대로 비교하므로 저장된 이름은 다듬지 않는다.
        """
        return min(self.all_named(name, is_group), key=lambda room: (room.name != name, room.pk), default=None)

    def all_named(self, name, is_group):
        plain = name.strip()
        rows = self.filter(is_group=is_group, name__contains=plain).order_by("pk")
        return [room for room in rows if room.name.strip() == plain]


class Room(models.Model):
    """카톡 방. 여기 있고 답장 허용이 켜진 방의 글만 받는다.

    폰에 알림이 온 방은 폰 앱이 알려 와 꺼진 채로 들어온다(is_new). 켜는 것은
    언제나 관리 화면에서 사람이 한다.
    지우거나 숨긴 방도 줄은 남긴다. 대화 기록이 이 줄에 매여 있고, 줄이 있어야
    알림이 또 와도 다시 올라오지 않는다.
    """

    name = models.CharField("방 이름", max_length=100)
    is_group = models.BooleanField("단체방", default=False)
    reply_allowed = models.BooleanField("답장 허용", default=False)
    # 글을 저장만 하고 답도 안내도 하지 않는다. 답장 허용과 함께 켤 수 없다
    log_only = models.BooleanField("기록만", default=False)
    # 폰 앱이 카톡 알림에서 얻어 해시한 값(rooms.py). 이름이 바뀌어도 그대로라 이것으로 먼저 찾는다
    phone_id = models.CharField("방 번호", max_length=64, null=True, blank=True, unique=True, editable=False)
    name_at = models.DateTimeField("이름을 안 글의 시각", null=True, blank=True, editable=False)
    created_at = models.DateTimeField("만든 시각", auto_now_add=True)
    deleted_at = models.DateTimeField("숨긴 시각", null=True, blank=True)
    is_new = models.BooleanField("새로 발견", default=False)
    auto_added = models.BooleanField("자동 등록", default=False)
    last_seen_at = models.DateTimeField("마지막 알림", null=True, blank=True)
    # 1:1 과 단톡방을 바꾸면 그 앞의 대화는 문맥으로 넘기지 않는다.
    # 둘만의 이야기가 단톡방 답에 나오면 안 된다
    context_from = models.DateTimeField("문맥 시작", null=True, blank=True)

    objects = ActiveRooms.as_manager()

    class Meta:
        verbose_name = "방"
        verbose_name_plural = "방"
        ordering = ["name"]
        constraints = [
            # 번호가 있는 방끼리는 이름이 같을 수 있다
            models.UniqueConstraint(
                fields=["name", "is_group"], condition=Q(phone_id=None), name="anbujang_room_unique"
            ),
            models.CheckConstraint(
                condition=~Q(reply_allowed=True, log_only=True), name="anbujang_room_one_mode"
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def mode(self):
        """answer(답하기), log(기록만), off(꺼짐)"""
        return "answer" if self.reply_allowed else "log" if self.log_only else "off"

    @mode.setter
    def mode(self, value):
        self.reply_allowed, self.log_only = value == "answer", value == "log"

    def twins(self):
        """이름과 종류가 같은 다른 방들(숨긴 방도)."""
        return [room for room in Room.objects.all_named(self.name, self.is_group) if room.pk != self.pk]


class RoomName(models.Model):
    """방의 옛 이름. 이름이 바뀔 때마다 한 줄씩 남는다."""

    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="old_names", verbose_name="방")
    name = models.CharField("옛 이름", max_length=100)
    until = models.DateTimeField("바뀐 때")

    class Meta:
        verbose_name = "방의 옛 이름"
        verbose_name_plural = "방의 옛 이름"
        ordering = ["-until", "-pk"]


def photo_storage():
    return FileSystemStorage(
        location=settings.ANBUJANG_PHOTO_DIR,
        file_permissions_mode=0o600,
        directory_permissions_mode=0o700,
    )


class Photo(models.Model):
    """카톡으로 받은 사진. 지우지 않는다."""

    room = models.ForeignKey(
        Room, on_delete=models.PROTECT, related_name="photos", verbose_name="방"
    )
    client_id = models.CharField("앱 고유값", max_length=100)
    file = models.FileField("파일", storage=photo_storage, upload_to="%Y%m", blank=True)
    created_at = models.DateTimeField("저장 시각", default=timezone.now)
    sender = models.CharField("보낸 사람", max_length=100, blank=True)
    sent_at = models.DateTimeField("보낸 시각", null=True, blank=True)
    size = models.PositiveIntegerField("파일 크기(바이트)", default=0)
    # 사진이 글보다 먼저 오기도 해서 글을 찾기 전에도 적어 둔다
    message_client_id = models.CharField("함께 온 글의 앱 고유값", max_length=100, blank=True, db_index=True)

    class Meta:
        verbose_name = "사진"
        verbose_name_plural = "사진"
        constraints = [
            models.UniqueConstraint(
                fields=["room", "client_id"], name="anbujang_photo_unique"
            )
        ]


class Message(models.Model):
    """받은 글 하나와 그 답."""

    class Status(models.TextChoices):
        PENDING = "pending", "답 만드는 중"
        DONE = "done", "답함"
        FAILED = "failed", "실패"
        LIMITED = "limited", "하루 상한 안내"
        SKIPPED = "skipped", "부른 것이 아니라 답 안 함"
        LOGGED = "logged", "기록만 함"

    room = models.ForeignKey(
        Room, on_delete=models.PROTECT, related_name="messages", verbose_name="방"
    )
    client_id = models.CharField("앱 고유값", max_length=100, unique=True)
    sender = models.CharField("보낸 사람", max_length=100)
    text = models.TextField("받은 글")
    photo = models.ForeignKey(
        Photo, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="messages", verbose_name="사진",
    )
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
    sources = models.JSONField("함께 넘긴 자료", default=list, blank=True)
    source_note = models.CharField("답 끝의 근거", max_length=300, blank=True)
    search_ms = models.PositiveIntegerField("자료 찾은 시간(ms)", null=True, blank=True)
    # {"router": 뜻 판단 ms, "answer": 답 ms, "faults": 메모리가 모자라 디스크에서 되읽은 횟수}. 늦은 까닭을 나중에 알아보려고 남긴다
    # "read" 는 대표님이 물으신 다른 방의 번호와 기간(reading.py)이다
    timings = models.JSONField("단계별 시간", default=dict, blank=True)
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
    def is_silent(self):
        """카톡으로 아무것도 보내지 않는 글(단톡방)"""
        return self.status == self.Status.SKIPPED or (
            self.status == self.Status.LIMITED and not self.reply
        )

    @property
    def status_text(self):
        if self.status == self.Status.SKIPPED and self.error_code:
            return "부른 것인지 판단하지 못해 답 안 함"
        if self.status == self.Status.LIMITED and not self.reply:
            return "하루 상한을 넘어 답 안 함"
        return self.get_status_display()

    @property
    def seconds(self):
        return round((self.elapsed_ms or 0) / 1000, 1)

    @property
    def stages(self):
        """'뜻 판단 0.6초, 자료 0.1초, 답 2.1초, 그 밖 0.2초'"""
        if not self.timings:
            return ""
        spent = {"뜻 판단": self.timings.get("router"), "자료": self.search_ms, "영상": self.timings.get("video"), "답": self.timings.get("answer")}
        spent["그 밖"] = max((self.elapsed_ms or 0) - sum(ms or 0 for ms in spent.values()), 0)
        text = ", ".join(f"{name} {ms / 1000:.1f}초" for name, ms in spent.items() if ms is not None)
        faults = self.timings.get("faults")
        return f"{text}, 디스크에서 되읽음 {faults}번" if faults else text

    @property
    def reply_text(self):
        """카톡으로 나가는 글. 근거와 사진 링크는 reply 에 넣지 않고 여기서 붙인다.

        reply 는 다음 물음의 문맥으로 제미나이에 가므로 주소가 섞이면 안 되고,
        근거도 제미나이가 흉내 내어 지어 쓰면 안 된다.
        """
        link = getattr(self, "photo_link", None)
        parts = [self.reply, self.source_note, link and f"📷 {link.title}\n{link.url}"]
        return "\n\n".join(part for part in parts if part)


def link_token():
    return secrets.token_hex(16)


class Outbound(models.Model):
    """대표님이 다른 방에 보내라고 하신 글. 확인을 받은 글만 앱에 넘긴다."""

    class Status(models.TextChoices):
        CHOOSING = "choosing", "방을 여쭙는 중"
        DRAFT = "draft", "확인 기다림"
        CANCELLED = "cancelled", "보내지 않음"
        HANDED = "handed", "앱에 넘김, 결과 기다림"
        SENT = "sent", "카톡에 넘김"
        FAILED = "failed", "보내지 못함"
        UNKNOWN = "unknown", "나갔는지 모름"

    key = models.CharField("앱에 주는 고유값", max_length=32, unique=True, default=link_token)
    owner_room = models.ForeignKey(Room, on_delete=models.PROTECT, related_name="+", verbose_name="시키신 방")
    ordered_by = models.ForeignKey(Message, on_delete=models.PROTECT, related_name="+", verbose_name="시키신 글")
    confirmed_by = models.OneToOneField(
        Message, null=True, blank=True, on_delete=models.PROTECT, related_name="+", verbose_name="승낙하신 글"
    )
    target = models.ForeignKey(
        Room, null=True, blank=True, on_delete=models.PROTECT, related_name="outbounds", verbose_name="보낼 방"
    )
    target_name = models.CharField("보낼 때의 방 이름", max_length=100, blank=True)
    choices = models.JSONField("고르실 방", default=list, blank=True)
    text = models.TextField("보낼 글")
    status = models.CharField("상태", max_length=10, choices=Status.choices, default=Status.DRAFT)
    reason = models.CharField("못 보낸 까닭", max_length=20, blank=True)
    created_at = models.DateTimeField("보여 드린 시각", default=timezone.now)
    confirmed_at = models.DateTimeField("승낙하신 시각", null=True, blank=True)
    reported_at = models.DateTimeField("결과를 들은 시각", null=True, blank=True)

    class Meta:
        verbose_name = "대표님 지시로 보낸 글"
        verbose_name_plural = "대표님 지시로 보낸 글"
        ordering = ["-id"]


class Digest(models.Model):
    """하루치 아침 정리. 여러 방의 이야기가 모여 있어 답을 만들 때 읽지 않는다."""

    class Status(models.TextChoices):
        MAKING = "making", "만드는 중"
        FAILED = "failed", "만들지 못함"
        EMPTY = "empty", "정리할 글 없음"
        READY = "ready", "보내지 않음"
        HANDED = "handed", "앱에 넘김, 결과 기다림"
        SENT = "sent", "카톡에 넘김"
        UNKNOWN = "unknown", "나갔는지 모름"

    day = models.DateField("정리한 날", unique=True)
    status = models.CharField("상태", max_length=10, choices=Status.choices, default=Status.FAILED)
    reason = models.CharField("까닭", max_length=50, blank=True)
    kakao = models.TextField("카톡에 보낸 글", blank=True)
    full = models.TextField("전체 글", blank=True)
    total = models.PositiveIntegerField("글 수", default=0)
    room_count = models.PositiveIntegerField("방 수", default=0)
    left_out = models.PositiveIntegerField("빼고 정리한 글 수", default=0)
    started_at = models.DateTimeField("만들기 시작", null=True, blank=True)
    calls = models.PositiveSmallIntegerField("제미나이를 부른 횟수", default=0)
    model_name = models.CharField("모델", max_length=100, blank=True)
    input_tokens = models.PositiveIntegerField("입력 토큰", default=0)
    output_tokens = models.PositiveIntegerField("출력 토큰", default=0)
    room = models.ForeignKey(Room, null=True, blank=True, on_delete=models.SET_NULL, related_name="+", verbose_name="보낸 방")
    key = models.CharField("앱에 주는 고유값", max_length=32, unique=True, default=link_token)
    past_keys = models.JSONField("앞서 못 보낸 고유값", default=list, blank=True)
    sends = models.PositiveSmallIntegerField("앱에 넘긴 횟수", default=0)
    handed_at = models.DateTimeField("앱에 넘긴 시각", null=True, blank=True)
    reported_at = models.DateTimeField("결과를 들은 시각", null=True, blank=True)

    class Meta:
        verbose_name = "아침 정리"
        verbose_name_plural = "아침 정리"
        ordering = ["-day"]


class QuizState(models.Model):
    """그 방에서 풀던 기출문제. 방마다 한 줄."""

    room = models.OneToOneField(
        Room, on_delete=models.CASCADE, related_name="quiz", verbose_name="방"
    )
    question_ids = models.JSONField("문제들", default=list)
    position = models.PositiveIntegerField("몇 번째", default=0)
    answered = models.BooleanField("답함", default=False)
    label = models.CharField("주제", max_length=100, blank=True)
    updated_at = models.DateTimeField("마지막으로 푼 시각", default=timezone.now)

    class Meta:
        verbose_name = "풀던 문제"
        verbose_name_plural = "풀던 문제"


class Memory(models.Model):
    """"기억해 둬"라고 한 말. 그 방에서만 쓴다."""

    room = models.ForeignKey(
        Room, on_delete=models.CASCADE, related_name="memories", verbose_name="방"
    )
    text = models.CharField("기억해 둔 말", max_length=200)
    created_at = models.DateTimeField("들은 시각", default=timezone.now)

    class Meta:
        verbose_name = "기억해 둔 말"
        verbose_name_plural = "기억해 둔 말"
        ordering = ["pk"]


class Summary(models.Model):
    """최근 대화보다 앞에 나눈 이야기의 요약. 방마다 한 줄."""

    room = models.OneToOneField(
        Room, on_delete=models.CASCADE, related_name="summary", verbose_name="방"
    )
    text = models.TextField("요약", blank=True)
    until = models.PositiveBigIntegerField("여기까지 요약한 메시지", default=0)
    started_at = models.DateTimeField("요약 시작", null=True, blank=True)
    updated_at = models.DateTimeField("요약한 시각", null=True, blank=True)

    class Meta:
        verbose_name = "대화 요약"
        verbose_name_plural = "대화 요약"


LINK_DAYS = 30


def link_expiry():
    return timezone.now() + timedelta(days=LINK_DAYS)


class PhotoLink(models.Model):
    """답에 붙여 보낸 studynamu 사진 링크. 사진을 새로 올려도 이어지게 이름으로 적는다."""

    message = models.OneToOneField(
        Message, on_delete=models.CASCADE, related_name="photo_link", verbose_name="메시지"
    )
    token = models.CharField("주소", max_length=64, unique=True, default=link_token)
    items = models.JSONField("사진 이름", default=list)
    created_at = models.DateTimeField("만든 시각", default=timezone.now)
    expires_at = models.DateTimeField("닫히는 시각", default=link_expiry)

    class Meta:
        verbose_name = "사진 링크"
        verbose_name_plural = "사진 링크"

    @property
    def title(self):
        return f"{', '.join(item['name'] for item in self.items)} 사진 보기"

    @property
    def url(self):
        return settings.SITE_URL + reverse("anbujang_photo:page", args=[self.token])

    @property
    def is_open(self):
        return self.expires_at > timezone.now()
