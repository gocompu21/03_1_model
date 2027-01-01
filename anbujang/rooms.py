"""폰이 알려 온 글이 어느 방의 것인지 찾는다.

방 번호(phone_id)는 폰 앱이 카톡 알림에서 얻어 해시한 값이라 방 이름이 바뀌어도 그대로다.
번호가 온 글은 번호로만 찾는다. 이름이 같아도 번호가 다르면 다른 방이다. 이름만 똑같이
지은 방이 켜진 방이나 대표님 방 행세를 하지 못한다.
"""

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import Message, Outbound, Photo, Room, RoomName


class Unclear(Exception):
    """어느 방인지 하나로 정할 수 없다. 새로 만들어도 안 된다."""


def find(name, is_group, phone_id=None, at=None):
    """그 방. 모르는 방이면 None. 숨긴 방도 돌려준다.

    at: 그 이름이 적힌 글의 시각. 이름을 이보다 나중에 안 것이 아니면 새 이름으로 고친다.
    """
    if not phone_id:
        return _by_name(name, is_group)
    room = Room.objects.filter(phone_id=phone_id).first() or _claim(name, is_group, phone_id)
    if room is None:
        return None
    if room.is_group != is_group:
        raise Unclear  # 단톡방 글이 1:1 방(대표님 방일 수도 있다)으로 들어가면 안 된다
    _keep_name(room, name, at)
    return room


def _by_name(name, is_group):
    """번호를 모르는 글. 번호가 있는 방과 이름이 겹치면 고르지 않는다."""
    same = Room.objects.active().all_named(name, is_group)
    if len(same) > 1 and any(room.phone_id for room in same):
        raise Unclear
    return Room.objects.active().named(name, is_group) or Room.objects.hidden().named(name, is_group)


def _claim(name, is_group, phone_id):
    """번호가 없던 같은 이름의 방에 번호를 붙인다. 한 번 붙으면 이름으로는 바뀌지 않는다."""
    room = Room.objects.filter(phone_id=None).named(name, is_group)
    if room is None:
        return None
    try:
        with transaction.atomic():
            Room.objects.filter(pk=room.pk, phone_id=None).update(phone_id=phone_id)
    except IntegrityError:
        pass  # 같은 때 온 다른 글이 먼저 붙였다
    return Room.objects.filter(phone_id=phone_id).first()


def _keep_name(room, name, at):
    """늦게 온 옛 글의 이름으로 되돌아가지 않게, 더 나중 글의 이름일 때만 고친다."""
    if at is None:
        return
    at = min(at, timezone.now())
    with transaction.atomic():
        now = Room.objects.select_for_update().get(pk=room.pk)
        if now.name_at is None or at > now.name_at:
            rename(now, name, at)
            now.name_at = at
            now.save(update_fields=["name", "name_at"])
    room.name, room.name_at = now.name, now.name_at


def rename(room, name, at):
    """이름을 바꾸고 옛 이름을 남긴다(저장은 부른 쪽이 한다). 앞뒤 공백만 다르면 남기지 않는다."""
    if room.name.strip() != name.strip():
        RoomName.objects.create(room=room, name=room.name, until=at)
    room.name = name


def moved():
    """새로 발견된 방 가운데 전에 쓰던 방일 수 있는 것: (새 방, 이름이 같은 옛 방들)."""
    found = Room.objects.active().filter(is_new=True).exclude(phone_id=None).order_by("-last_seen_at", "pk")
    return [(room, room.twins()) for room in found if not _used(room)]


def old_rooms():
    """번호를 넘겨받을 수 있는 방. 새로 발견된 방은 아직 쓴 적이 없어 뺀다."""
    return Room.objects.filter(Q(is_new=False) | Q(messages__isnull=False)).distinct()


def _used(room):
    return (
        Message.objects.filter(room=room).exists() or Photo.objects.filter(room=room).exists()
        or Outbound.objects.filter(Q(owner_room=room) | Q(target=room)).exists()
    )


def join(new_pk, old_pk):
    """새로 발견된 방의 번호를 옛 방에 넘기고 새 줄은 지운다. 이었으면 옛 방, 못 이으면 None.

    옛 방의 상태, 대화, 기억, 대표님 방 설정은 그대로다.
    """
    with transaction.atomic():
        rows = {room.pk: room for room in Room.objects.select_for_update().filter(pk__in=[new_pk, old_pk]).order_by("pk")}
        new, old = rows.get(new_pk), rows.get(old_pk)
        if (
            not new or not old or new is old or not new.is_new or not new.phone_id or new.deleted_at
            or new.is_group != old.is_group or not old_rooms().filter(pk=old.pk).exists() or _used(new)
        ):
            return None
        Room.objects.filter(pk=new.pk).delete()
        at = new.name_at or timezone.now()
        rename(old, new.name, at)
        old.phone_id, old.name_at, old.last_seen_at = new.phone_id, at, new.last_seen_at
        old.save(update_fields=["name", "phone_id", "name_at", "last_seen_at"])
        return old
