"""사진 링크 페이지 /anbujang/photo/<긴 주소>/. 로그인 없이 열린다.

주소를 아는 사람만 볼 수 있고 LINK_DAYS 뒤에 닫힌다. 보여 주는 것은 pictures.py 가
찾은 studynamu 사진뿐이다. 누가 무엇을 물었는지는 이 페이지에 싣지 않는다.
"""

from functools import wraps

from django.conf import settings
from django.http import FileResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from . import pictures
from .models import PhotoLink


def public(view):
    """검색에 안 나오게 하고, 주소가 다른 사이트로 새지 않게 한다."""

    @require_safe
    @wraps(view)
    def wrapper(request, token, **kwargs):
        link = PhotoLink.objects.filter(token=token).first()
        if link is None:
            response = _closed(request, 404)
        elif link.expires_at <= timezone.now():
            response = _closed(request, 410)
        else:
            response = view(request, link, **kwargs)
        response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response["Referrer-Policy"] = "no-referrer"
        response.setdefault("Cache-Control", "no-store")
        return response

    return wrapper


@public
def page(request, link):
    sections, number = [], 0
    for item in link.items:
        shots = []
        rows = pictures.pictures(item)
        for row in rows:
            shots.append(reverse("anbujang_photo:image", args=[link.token, number]))
            number += 1
        if rows:
            sections.append({
                "name": item["name"],
                "images": shots,
                "facts": pictures.describe(item["kind"], rows[0]),
            })
    if not sections:
        return _closed(request, 404)
    names = ", ".join(s["name"] for s in sections)
    facts = sections[0]["facts"][:2]
    return render(request, "anbujang/photo_link.html", {
        "title": f"{names} 사진",
        "summary": " · ".join(f"{label}: {value}" for label, value in facts if label),
        "sections": sections,
        "url": link.url,
        "og_image": settings.SITE_URL + sections[0]["images"][0],
        "expires_at": link.expires_at,
    })


@public
def image(request, link, number):
    rows = [row for item in link.items for row in pictures.pictures(item)]
    if number >= len(rows):
        return _closed(request, 404)
    response = FileResponse(rows[number].image.open("rb"), content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=3600"
    return response


def _closed(request, status):
    return render(request, "anbujang/photo_link.html", {
        "title": "사진을 볼 수 없습니다", "expired": status == 410,
    }, status=status)
