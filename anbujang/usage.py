"""오늘·이번 달 사용량. '하루'는 한국 시각 자정부터다."""

from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import Message

Status = Message.Status


def today_start():
    return timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)


def month_start():
    return today_start().replace(day=1)


def used_today():
    """상한에 세는 글: 오늘 제미나이에 물은 글. 실패한 것도 센다.

    기록만 한 글은 제미나이에 묻지 않아 세지 않는다.
    '3번', '다음'처럼 제미나이 없이 답한 글은 모델 이름이 비어 있고, 세지 않는다.
    """
    return (
        Message.objects.filter(started_at__gte=today_start())
        .exclude(status__in=[Status.LIMITED, Status.LOGGED])
        .exclude(status=Status.DONE, model_name="")
    )


def summary(since):
    return Message.objects.filter(started_at__gte=since).aggregate(
        done=Count("pk", filter=Q(status=Status.DONE)),
        failed=Count("pk", filter=Q(status=Status.FAILED)),
        skipped=Count("pk", filter=Q(status=Status.SKIPPED)),
        limited=Count("pk", filter=Q(status=Status.LIMITED)),
        input_tokens=Sum("input_tokens", default=0),
        output_tokens=Sum("output_tokens", default=0),
    )
