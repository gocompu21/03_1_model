"""관리 화면 /dashboard/anbujang/ (관리자 전용)."""

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import gemini, usage, views
from .models import Message, Room, Setting

PAGE_SIZE = 20


class LimitForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["daily_limit"]


@login_required
@staff_member_required
@never_cache
def index(request):
    limit = Setting.load().daily_limit
    used = usage.used_today().count()

    rows = Message.objects.select_related("room")
    failed_only = request.GET.get("failed") == "1"
    if failed_only:
        rows = rows.filter(status=Message.Status.FAILED)

    return render(request, "anbujang/panel.html", {
        "limit": limit,
        "used": used,
        "left": max(limit - used, 0),
        "limit_reply": views.LIMIT_REPLY,
        "rooms": Room.objects.all(),
        "periods": [
            ("오늘", usage.summary(usage.today_start())),
            ("이번 달", usage.summary(usage.month_start())),
        ],
        "page": Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page")),
        "failed_only": failed_only,
        "server_rate": views.RATE_LIMIT,
        "history_turns": views.HISTORY_TURNS,
        "max_text": views.MAX_TEXT_LENGTH,
        "max_reply": gemini.MAX_REPLY_LENGTH,
        "model": settings.ANBUJANG_MODEL,
        "timeout": settings.ANBUJANG_TIMEOUT,
    })


@login_required
@staff_member_required
@require_POST
def save_limit(request):
    form = LimitForm(request.POST, instance=Setting.load())
    if form.is_valid():
        form.save()
        messages.success(request, f"하루 상한을 {form.instance.daily_limit}건으로 바꿨습니다.")
    else:
        messages.error(request, "바꾸지 않았습니다. 하루 상한은 1에서 1000 사이의 숫자로 적어 주세요.")
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def switch_room(request, pk):
    room = get_object_or_404(Room, pk=pk)
    on = request.POST.get("on")
    if on in ("0", "1"):
        room.reply_allowed = on == "1"
        room.save(update_fields=["reply_allowed"])
        state = "켰습니다" if room.reply_allowed else "껐습니다"
        messages.success(request, f"'{room.name}' 방의 답장을 {state}.")
    return redirect("anbujang_panel:index")
