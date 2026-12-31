"""카톡 사진을 확인하고 저장한다.

사진은 media/ 가 아닌 ANBUJANG_PHOTO_DIR 에 둔다. 웹 서버가 내주지 않는 곳이라
관리 화면을 거쳐 관리자만 볼 수 있다.
"""

import base64
import binascii
import io
import uuid
from datetime import timedelta

from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Photo

MAX_BYTES = 1024 * 1024
MAX_PIXELS = 13_000_000  # 압축은 작아도 펼치면 큰 그림이 있다. 서버 메모리가 작다
MAX_SIDE = 1600
MIMES = {"image/jpeg", "image/png", "image/webp"}
FORMATS = ("JPEG", "PNG", "WEBP")
KEEP_DAYS = 90


class InvalidImage(ValueError):
    pass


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


def store(room, client_id, jpeg):
    """같은 방의 같은 사진은 한 번만 저장한다."""
    photo = Photo.objects.filter(room=room, client_id=client_id).first()
    if photo and photo.file:
        return photo
    photo = photo or Photo(room=room, client_id=client_id)
    photo.created_at = timezone.now()
    photo.file.save(f"{uuid.uuid4().hex}.jpg", ContentFile(jpeg), save=False)
    try:
        with transaction.atomic():
            photo.save()
    except IntegrityError:  # 같은 사진이 동시에 들어왔다
        photo.file.delete(save=False)
        return Photo.objects.get(room=room, client_id=client_id)
    return photo


def old(days=KEEP_DAYS):
    return Photo.objects.exclude(file="").filter(
        created_at__lt=timezone.now() - timedelta(days=days)
    )
