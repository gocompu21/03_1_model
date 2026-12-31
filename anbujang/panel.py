"""관리 화면 /dashboard/anbujang/ (관리자 전용)."""

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import gemini, library, photos, usage, views
from .models import LINK_DAYS, Message, Photo, Room, Setting

PAGE_SIZE = 20
PHOTO_PAGE_SIZE = 24
LOW_DISK = 1024**3  # 이보다 적게 남으면 붉게 알린다


class LimitForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["daily_limit"]


class NotifyForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["notify_room"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notify_room"].queryset = notify_choices()


def notify_choices():
    return Room.objects.active().filter(is_group=False, reply_allowed=True)


class OwnerForm(forms.ModelForm):
    class Meta:
        model = Setting
        fields = ["owner_room"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner_room"].queryset = owner_choices()


def owner_choices():
    """'답하는 방' 목록의 1:1 방. 꺼 둔 방도 고를 수 있다."""
    return Room.objects.active().filter(is_group=False, is_new=False)


class RoomForm(forms.Form):
    name = forms.CharField(max_length=100)
    is_group = forms.TypedChoiceField(
        choices=[("0", "1:1"), ("1", "단톡방")], coerce=lambda v: v == "1"
    )
    reply_allowed = forms.BooleanField(required=False)


@login_required
@staff_member_required
@never_cache
def index(request):
    setting = Setting.load()
    limit = setting.daily_limit
    used = usage.used_today().count()

    rows = Message.objects.select_related("room", "photo", "photo_link")
    failed_only = request.GET.get("failed") == "1"
    if failed_only:
        rows = rows.filter(status=Message.Status.FAILED)

    return render(request, "anbujang/panel.html", {
        "limit": limit,
        "notify_room": setting.notify_room,
        "notify_now": setting.notify_now,
        "notify_choices": notify_choices(),
        "owner_room": setting.owner_room,
        "owner_choices": owner_choices(),
        "used": used,
        **_photo_space(),
        "left": max(limit - used, 0),
        "limit_reply": views.LIMIT_REPLY,
        "rooms": Room.objects.active().filter(is_new=False),
        "found": Room.objects.active().filter(is_new=True).order_by("-last_seen_at", "name"),
        "hidden": Room.objects.hidden().order_by("-deleted_at"),
        "auto_count": Room.objects.filter(auto_added=True).count(),
        "auto_max": views.MAX_AUTO_ROOMS,
        "periods": [
            ("오늘", usage.summary(usage.today_start())),
            ("이번 달", usage.summary(usage.month_start())),
        ],
        "page": Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page")),
        "failed_only": failed_only,
        "material_chars": library.MAX_TOTAL,
        "link_days": LINK_DAYS,
        "group_links": settings.ANBUJANG_GROUP_PHOTO_LINKS,
        "group_photo_reply": views.GROUP_PHOTO_REPLY,
        "server_rate": views.RATE_LIMIT,
        "history_turns": views.HISTORY_TURNS,
        "max_text": views.MAX_TEXT_LENGTH,
        "max_reply": gemini.MAX_REPLY_LENGTH,
        "model": settings.ANBUJANG_MODEL,
        "timeout": settings.ANBUJANG_TIMEOUT,
    })


@login_required
@staff_member_required
@never_cache
def photo(request, pk):
    row = get_object_or_404(Photo.objects.exclude(file=""), pk=pk)
    when = timezone.localtime(row.sent_at or row.created_at)
    try:
        return FileResponse(
            row.file.open("rb"),
            content_type="image/jpeg",
            as_attachment=request.GET.get("download") == "1",
            filename=f"카톡사진_{when:%Y%m%d_%H%M}_{row.pk}.jpg",
        )
    except FileNotFoundError:
        raise Http404 from None


@login_required
@staff_member_required
@never_cache
def photo_small(request, pk):
    row = get_object_or_404(Photo.objects.exclude(file=""), pk=pk)
    try:
        return FileResponse(open(photos.small(row), "rb"), content_type="image/jpeg")
    except OSError:
        raise Http404 from None


@login_required
@staff_member_required
@never_cache
def photo_list(request):
    rows = Photo.objects.exclude(file="").select_related("room").order_by("-created_at", "-pk")
    return render(request, "anbujang/photo_list.html", {
        "page": Paginator(rows, PHOTO_PAGE_SIZE).get_page(request.GET.get("page")),
        **_photo_space(),
    })


def _photo_space():
    free, percent = photos.disk()
    return {
        "photo_total": Photo.objects.exclude(file="").aggregate(n=Count("pk"), size=Sum("size", default=0)),
        "disk_free": free,
        "disk_percent": percent,
        "disk_low": free < LOW_DISK,
    }


@login_required
@staff_member_required
@require_POST
def save_limit(request):
    form = LimitForm(request.POST, instance=Setting.load())
    if form.is_valid():
        form.instance.save(update_fields=["daily_limit"])
        messages.success(request, f"하루 상한을 {form.instance.daily_limit}건으로 바꿨습니다.")
    else:
        messages.error(request, "바꾸지 않았습니다. 하루 상한은 1에서 1000 사이의 숫자로 적어 주세요.")
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def save_notify(request):
    form = NotifyForm(request.POST, instance=Setting.load())
    if not form.is_valid():
        messages.error(request, "바꾸지 않았습니다. 켜진 1:1 방 가운데 골라 주세요.")
    else:
        # 하루 상한을 함께 덮지 않게 이 칸만 저장한다
        form.instance.save(update_fields=["notify_room"])
        room = form.instance.notify_room
        messages.success(
            request,
            f"새 방이 생기면 '{room.name}' 카톡으로 알려 드립니다." if room else "새 방 알림을 받지 않습니다.",
        )
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def save_owner(request):
    form = OwnerForm(request.POST, instance=Setting.load())
    if not form.is_valid():
        messages.error(request, "바꾸지 않았습니다. '답하는 방'에 있는 1:1 방 가운데 골라 주세요.")
    else:
        # 하루 상한을 함께 덮지 않게 이 칸만 저장한다
        form.instance.save(update_fields=["owner_room"])
        room = form.instance.owner_room
        messages.success(
            request,
            f"'{room.name}' 방에서만 '대표님'이라 부릅니다." if room
            else "대표님 방을 비웠습니다. 모든 방에서 이름으로 부릅니다.",
        )
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def switch_room(request, pk):
    room = get_object_or_404(Room.objects.active(), pk=pk)
    on = request.POST.get("on")
    if on == "1" and not room.reply_allowed and not _told(request):
        messages.error(request, "켜지 않았습니다. 방은 안내를 확인한 뒤에 켤 수 있습니다.")
    elif on in ("0", "1"):
        room.reply_allowed = on == "1"
        if room.reply_allowed:
            room.is_new = False
        room.save(update_fields=["reply_allowed", "is_new"])
        state = "켰습니다" if room.reply_allowed else "껐습니다"
        messages.success(request, f"'{room.name}' 방의 답장을 {state}.")
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def add_room(request):
    data = _room_data(request)
    if data is None:
        return redirect("anbujang_panel:index")
    room = Room.objects.named(data["name"], data["is_group"])
    created = room is None
    if created:
        room, created = Room.objects.get_or_create(
            name=data["name"], is_group=data["is_group"]
        )
    if not created and room.deleted_at is None and not room.is_new:
        messages.error(request, f"추가하지 않았습니다. '{room.name}' 방은 이미 목록에 있습니다.")
        return redirect("anbujang_panel:index")
    # 숨겼거나 새로 발견된 같은 방이면 그 줄을 그대로 써서 기록을 잇는다
    again = not created and room.messages.exists()
    room.deleted_at = None
    room.is_new = False
    room.reply_allowed = data["reply_allowed"]
    room.save()
    note = " 전에 나눈 대화 기록이 이어집니다." if again else ""
    messages.success(request, f"'{room.name}' 방을 추가했습니다.{note}")
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def edit_room(request, pk):
    room = get_object_or_404(Room.objects.active(), pk=pk)
    data = _room_data(request, room)
    if data is None:
        return redirect("anbujang_panel:index")
    other = Room.objects.exclude(pk=room.pk).named(data["name"], data["is_group"])
    if other:
        messages.error(
            request,
            f"고치지 않았습니다. '{other.name}' 방이 이미 있습니다. "
            "새로 발견된 방과 숨긴 방도 확인해 주세요.",
        )
        return redirect("anbujang_panel:index")
    if room.is_group != data["is_group"]:
        room.context_from = timezone.now()
    if room.name.strip() != data["name"]:  # 이름을 안 고쳤으면 폰이 알려 온 그대로 둔다
        room.name = data["name"]
    room.is_group = data["is_group"]
    room.is_new = False
    room.reply_allowed = data["reply_allowed"]
    room.save()
    messages.success(request, f"'{room.name}' 방을 고쳤습니다.")
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def delete_room(request, pk):
    room = get_object_or_404(Room.objects.active(), pk=pk)
    room.deleted_at = timezone.now()
    room.reply_allowed = False
    room.save(update_fields=["deleted_at", "reply_allowed"])
    messages.success(request, f"'{room.name}' 방을 숨겼습니다. '숨긴 방 보기'에서 되돌릴 수 있습니다.")
    return redirect("anbujang_panel:index")


@login_required
@staff_member_required
@require_POST
def restore_room(request, pk):
    room = get_object_or_404(Room.objects.hidden(), pk=pk)
    room.deleted_at = None
    room.reply_allowed = False
    room.save(update_fields=["deleted_at", "reply_allowed"])
    messages.success(request, f"'{room.name}' 방을 되돌렸습니다. 답장은 꺼져 있습니다.")
    return redirect("anbujang_panel:index")


def _told(request):
    """방을 켜면 무엇이 저장되고 구글로 가는지 안내를 확인했는지."""
    return request.POST.get("told") == "1"


def _room_data(request, room=None):
    form = RoomForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        # 종류를 바꾸면 답하는 규칙이 달라지므로 켜져 있던 방도 다시 묻는다
        already_on = (
            room is not None and room.reply_allowed and room.is_group == data["is_group"]
        )
        if data["reply_allowed"] and not already_on and not _told(request):
            messages.error(request, "저장하지 않았습니다. 방은 안내를 확인한 뒤에 켤 수 있습니다.")
            return None
        return data
    messages.error(request, "저장하지 않았습니다. 방 이름(100자까지)과 종류를 확인해 주세요.")
    return None
