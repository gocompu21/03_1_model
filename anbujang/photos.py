"""카톡 사진을 확인하고 저장한다.

사진은 media/ 가 아닌 ANBUJANG_PHOTO_DIR 에 둔다. 웹 서버가 내주지 않는 곳이라
관리 화면을 거쳐 관리자만 볼 수 있다.
"""

import base64
import binascii
import io
import os
import re
import shutil
import uuid

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Message, Photo

MAX_BYTES = 1024 * 1024
MAX_PIXELS = 13_000_000  # 압축은 작아도 펼치면 큰 그림이 있다. 서버 메모리가 작다
MAX_SIDE = 1600
MIMES = {"image/jpeg", "image/png", "image/webp"}
FORMATS = ("JPEG", "PNG", "WEBP")
SMALL_SIDE = 320  # 모아 보기의 작은 그림
ONLY_PHOTO = re.compile(r"(?:사진|묶음 ?사진)(?: ?\d+장)?[을를] 보냈습니다\.?")  # 사진만 온 알림 글
MIN_FREE = 2 * 1024**3  # 디스크가 이보다 적게 남으면 사진을 더 받지 않는다. 다 차면 사이트가 멈춘다


class InvalidImage(ValueError):
    pass


class NoSpace(Exception):
    """디스크에 남은 자리가 MIN_FREE 보다 적다"""


def clean(mime, data):
    """base64 사진을 다시 그려 JPEG 바이트로 돌려준다. 위치 같은 부가 정보는 남지 않는다."""
    from PIL import Image, ImageOps

    if mime not in MIMES or not isinstance(data, str) or len(data) > MAX_BYTES * 4 // 3 + 4:
        raise InvalidImage
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise InvalidImage from None
    if not raw or len(raw) > MAX_BYTES:
        raise InvalidImage
    try:
        with Image.open(io.BytesIO(raw), formats=FORMATS) as image:
            if image.width * image.height > MAX_PIXELS:
                raise InvalidImage
            image.draft("RGB", (MAX_SIDE, MAX_SIDE))
            image = ImageOps.exif_transpose(image)
            image.thumbnail((MAX_SIDE, MAX_SIDE))
            image = image.convert("RGBA")
            plain = Image.new("RGB", image.size, "white")
            plain.paste(image, mask=image.getchannel("A"))
    except InvalidImage:
        raise
    except Exception:
        # 깨진 그림이 내는 오류는 종류가 많다
        raise InvalidImage from None
    out = io.BytesIO()
    plain.save(out, "JPEG", quality=88, optimize=True)
    return out.getvalue()


def saved(room, client_id):
    """이미 저장한 사진. 없으면 None."""
    return Photo.objects.exclude(file="").filter(room=room, client_id=client_id).first()


def store(room, client_id, jpeg, data):
    """같은 방의 같은 사진은 한 번만 저장한다. data: 함께 온 글의 client_id, sender, sent_at."""
    photo = Photo.objects.filter(room=room, client_id=client_id).first()
    if photo and photo.file:
        return photo
    if disk()[0] < MIN_FREE:
        raise NoSpace
    photo = photo or Photo(room=room, client_id=client_id)
    photo.created_at = timezone.now()
    photo.sender, photo.sent_at, photo.size = data["sender"], data["sent_at"], len(jpeg)
    photo.message_client_id = data["client_id"]
    photo.file.save(f"{uuid.uuid4().hex}.jpg", ContentFile(jpeg), save=False)
    try:
        with transaction.atomic():
            photo.save()
    except IntegrityError:  # 같은 사진이 동시에 들어왔다
        photo.file.delete(save=False)
        return Photo.objects.get(room=room, client_id=client_id)
    return photo


def link(room, client_ids, given=None):
    """사진과 글을 잇는다. 어느 쪽이 먼저 왔든 뒤에 온 쪽을 저장한 다음에 부른다.

    글 하나에 사진이 여럿이면 글에는 첫 장을 적고, 모두는 Photo.message_client_id 로 찾는다.
    given: 글 하나와 함께 온 사진. 앞의 다른 글과 같은 사진일 수도 있다.
    """
    waiting = {}
    for photo in Photo.objects.filter(room=room, message_client_id__in=client_ids).exclude(file="").order_by("pk"):
        waiting.setdefault(photo.message_client_id, photo)
    if given:
        waiting.setdefault(client_ids[0], given)
    for client_id, photo in waiting.items():
        Message.objects.filter(room=room, client_id=client_id, photo=None).update(photo=photo)


def small(photo):
    """모아 보기에 쓸 작은 그림의 경로. 처음 볼 때 만들어 사진 옆에 둔다."""
    from PIL import Image

    path = f"{os.path.splitext(photo.file.path)[0]}_s.jpg"
    if not os.path.exists(path):
        temp = f"{path}.{uuid.uuid4().hex}"
        with Image.open(photo.file.path) as image:
            image.draft("RGB", (SMALL_SIDE, SMALL_SIDE))
            image.thumbnail((SMALL_SIDE, SMALL_SIDE))
            image.save(temp, "JPEG", quality=78)
        os.chmod(temp, 0o600)
        os.replace(temp, path)  # 두 화면이 동시에 만들어도 반쪽 파일이 보이지 않는다
    return path


def shape(photo):
    """사진의 (너비, 높이). 그림은 펼치지 않고 머리말만 읽는다. 파일이 없거나 깨졌으면 None."""
    from PIL import Image

    try:
        with Image.open(photo.file.path) as image:
            return image.size
    except (OSError, ValueError):
        return None


def disk():
    """사진을 두는 디스크의 (남은 바이트, 쓴 비율 %). df 와 같은 방식으로 센다."""
    path = settings.ANBUJANG_PHOTO_DIR
    while not os.path.exists(path):  # 아직 한 장도 받지 않아 폴더가 없을 수 있다
        path = os.path.dirname(path)
    usage = shutil.disk_usage(path)
    return usage.free, round(usage.used * 100 / (usage.used + usage.free))
