import html
import json
import random
import re
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.db.models import Count, Max
from django.db.models.functions import Substr
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from practice.models import Chapter

from .models import PestAttempt, PestBookmark, PestCourse, PestQuestion


@login_required
def index(request):
    """코스 목록과 내 최고 기록."""
    # annotate가 GROUP BY를 만들면 Meta.ordering이 적용되지 않으므로 직접 정렬한다
    courses = (
        PestCourse.objects.filter(is_active=True)
        .annotate(q_count=Count("questions"))
        .filter(q_count__gt=0)
        .order_by("order", "id")
    )

    best = {
        row["course_id"]: row["best"]
        for row in PestAttempt.objects.filter(
            user=request.user, finished_at__isnull=False
        )
        .values("course_id")
        .annotate(best=Max("correct_count"))
    }

    for c in courses:
        c.my_best = best.get(c.id)

    return render(request, "pestid/index.html", {"courses": courses})


# 목차와 암기 자료의 이름이 다른 같은 해충 (목차 이름 -> 암기 이름)
FIRST_ROUND_CODE = r"^7\.[1-5]\.[0-9]+$"
CHAPTER_ALIAS = {
    "두충밤나방": "큰얼룩무늬밤나방",
    "큰붉은잎밤나방": "왕붉은잎큰나방",
    "주홍날개꽃매미": "꽃매미",
}


# 목차 본문 맨 위에 넣은 소개 영상
VIDEO_RE = re.compile(
    r'class="intro-video".*?youtube\.com/embed/([\w-]{11})\?start=(\d+)(?:&amp;end=(\d+))?'
    r'.*?color:#555;">(.*?) · 출처: <a [^>]*>(.*?)</a>',
    re.S,
)


def _intro_video(content):
    """목차 본문에서 소개 영상 정보를 읽는다. 없으면 None."""
    m = VIDEO_RE.search(content or "")
    if not m:
        return None
    return {
        "v": m[1],
        "s": int(m[2]),
        "e": int(m[3]) if m[3] else None,
        "label": html.unescape(m[4]),
        "src": html.unescape(m[5]),
        "nocc": "unloadModule" in m[0],
    }


def _label_photos(content):
    """목차 본문에서 지시선과 설명을 얹은 사진들을 읽는다.

    인포그래픽(textbook_) 앞에 놓인 사진이 그것이다. 크기 비교 그림과
    암기 사진을 그대로 옮긴 것(이름에 label 이 없는 _dvd_)은 뺀다.
    """
    head = (content or "").partition("/textbook_")
    if not head[1]:
        return []
    return [
        src
        for src in re.findall(r'<img[^>]*src="(/media/uploads/content_images/[^"]+)"', head[0])
        if "_sizeref_" not in src and ("_dvd_" not in src or "label" in src)
    ]


# 목차에 없거나 목차에 빠진 해충의 지시선 사진과 소개 영상 {암기 이름: {"labels": [...], "video": {...}}}
EXTRA_PATH = Path(__file__).with_name("memorize_extra.json")


def _extra():
    return json.loads(EXTRA_PATH.read_text(encoding="utf-8"))


def first_round_names():
    """1차 시험 목차(수목해충학 7.1~7.5)에 있는 해충의 암기 이름. DVD 시험 출제에도 쓴다."""
    titles = Chapter.objects.filter(code__regex=FIRST_ROUND_CODE).values_list("title", flat=True)
    return {CHAPTER_ALIAS.get(t.strip(), t.strip()) for t in titles}


def _first_round():
    """1차 시험 목차(수목해충학 7.1~7.5)에 있는 해충.

    {암기 이름: 목차 이름}, {암기 이름: 소개 영상}, {암기 이름: 지시선 사진들} 을 돌려준다.
    """
    names, videos, labels = {}, {}, {}
    # 영상과 지시선 사진은 본문 앞쪽에 있으므로 앞부분만 읽는다 (본문 전체는 무겁다)
    rows = Chapter.objects.filter(code__regex=FIRST_ROUND_CODE).values_list(
        "title", Substr("content__content", 1, 9000)
    )
    for title, head in rows:
        title = title.strip()
        name = CHAPTER_ALIAS.get(title, title)
        names[name] = title
        videos[name] = _intro_video(head)
        labels[name] = _label_photos(head)
    return names, videos, labels


@login_required
def memorize(request):
    """해충 암기. 코스 구분 없이 전체 해충을 사진 -> 정보 순으로 넘겨본다.

    채점이 없으므로 정답 정보를 그대로 내려준다.
    """
    base = PestQuestion.objects.filter(course__is_active=True).select_related("course")
    total_all = base.count()

    marked_ids = set(
        PestBookmark.objects.filter(user=request.user).values_list("question_id", flat=True)
    )

    first, videos, labels = _first_round()
    for name, item in _extra().items():
        videos[name] = videos.get(name) or item.get("video")
        labels[name] = labels.get(name) or item.get("labels", [])
    first_qs = base.filter(name__in=first)

    # 시험이 가까울 때는 기출 종만, 1차 목차에 있는 종만, 또는 내가 등록한 관심 해충만 추려 본다
    scope = request.GET.get("scope", "all")
    if scope == "past":
        selected = base.filter(exam_stars__gt=0)
    elif scope == "first":
        selected = first_qs
    elif scope == "marked":
        selected = base.filter(id__in=marked_ids)
    else:
        scope = "all"
        selected = base

    questions = list(selected.order_by("course__order", "order", "id"))

    payload = [
        {
            "id": q.id,
            "marked": q.id in marked_ids,
            "image": q.image.url,
            # 목차와 이름이 다르면 두 이름을 함께 적는다
            "name": f"{q.name} ({first[q.name]})" if first.get(q.name, q.name) != q.name else q.name,
            # 쉼표 뒤는 같은 뜻의 별해라 사진 위에서는 대표값만 보여준다
            "fields": [
                {"label": label, "value": value.split(",")[0].strip()}
                for key, label, value in q.answer_fields()
                if key != "name"
            ],
            "course": q.course.name,
            "taxon": " ".join(x for x in (q.taxon_order, q.taxon_family) if x),
            "video": videos.get(q.name),
            "labels": labels.get(q.name, []),
            "stars": q.exam_stars,
            "exam": q.exam_note,
            # 채점 항목은 아니지만 함께 외우면 좋은 참고 정보
            "extra": [
                {"label": label, "value": value}
                for label, value in (
                    ("기주", q.main_host),
                    ("월동처", q.overwinter_place),
                )
                if value
            ],
        }
        for q in questions
    ]

    order = "sequence"
    if request.GET.get("order") == "random":
        random.shuffle(payload)
        order = "random"

    return render(request, "pestid/memorize.html", {
        "cards_json": json.dumps(payload, ensure_ascii=False),
        "total": len(payload),
        "order": order,
        "scope": scope,
        "past_count": base.filter(exam_stars__gt=0).count(),
        "first_count": first_qs.count(),
        "scope_past_count": sum(1 for q in questions if q.exam_stars > 0),
        "marked_count": len(marked_ids),
        "total_all": total_all,
    })


@login_required
def bookmark(request):
    """관심 해충 등록/해제 API."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid json"}, status=400)

    question = PestQuestion.objects.filter(id=body.get("question_id")).first()
    if not question:
        return JsonResponse({"error": "not found"}, status=404)

    if body.get("marked"):
        PestBookmark.objects.get_or_create(user=request.user, question=question)
        marked = True
    else:
        PestBookmark.objects.filter(user=request.user, question=question).delete()
        marked = False

    return JsonResponse({
        "ok": True,
        "marked": marked,
        "count": PestBookmark.objects.filter(user=request.user).count(),
    })


@login_required
def play(request, course_id):
    """퀴즈 화면. 문제 데이터를 JSON으로 함께 내려준다.

    객관식 보기는 같은 코스의 다른 값에서 뽑는다. 후보가 부족하면
    해당 항목은 주관식으로 출제한다.
    """
    course = get_object_or_404(PestCourse, id=course_id, is_active=True)
    mode = request.GET.get("mode", "choice")
    if mode not in ("choice", "typing"):
        mode = "choice"

    questions = list(course.questions.all())
    if not questions:
        return render(request, "pestid/index.html", {
            "courses": PestCourse.objects.filter(is_active=True),
            "error": "이 코스에는 아직 문제가 없습니다.",
        })

    # 항목별 오답 후보 풀 (중복 제거)
    pools = {}
    for key in PestQuestion.FIELD_LABELS:
        values = {
            getattr(q, key).split(",")[0].strip()
            for q in questions
            if getattr(q, key, "").strip()
        }
        pools[key] = sorted(values)

    payload = []
    for q in questions:
        fields = []
        for key, label, correct in q.answer_fields():
            # 표시용 정답은 첫 번째 값, 실제 채점은 서버가 담당
            display = correct.split(",")[0].strip()
            item = {"key": key, "label": label}

            if mode == "choice":
                distractors = [v for v in pools[key] if v != display]
                random.shuffle(distractors)
                picked = distractors[:3]
                if len(picked) < 3:
                    # 보기를 채울 수 없으면 이 항목만 주관식으로
                    item["type"] = "typing"
                else:
                    options = picked + [display]
                    random.shuffle(options)
                    item["type"] = "choice"
                    item["options"] = options
            else:
                item["type"] = "typing"

            fields.append(item)

        payload.append({
            "id": q.id,
            "image": q.image.url,
            "fields": fields,
        })

    random.shuffle(payload)

    return render(request, "pestid/play.html", {
        "course": course,
        "mode": mode,
        "questions_json": json.dumps(payload, ensure_ascii=False),
        "total": len(payload),
    })


@login_required
def grade(request):
    """단일 항목 채점 API. 정답 판정은 서버에서만 한다."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid json"}, status=400)

    q = PestQuestion.objects.filter(id=body.get("question_id")).first()
    key = body.get("key", "")
    if not q or key not in PestQuestion.FIELD_LABELS:
        return JsonResponse({"error": "not found"}, status=404)

    return JsonResponse({
        "correct": q.is_correct(key, body.get("answer", "")),
        "answer": getattr(q, key, ""),
    })


@login_required
def finish(request):
    """도전 결과 저장."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid json"}, status=400)

    course = PestCourse.objects.filter(id=body.get("course_id")).first()
    if not course:
        return JsonResponse({"error": "course not found"}, status=404)

    mode = body.get("mode", "choice")
    if mode not in ("choice", "typing"):
        mode = "choice"

    try:
        total = int(body.get("total", 0))
        correct = int(body.get("correct", 0))
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid score"}, status=400)

    attempt = PestAttempt.objects.create(
        user=request.user,
        course=course,
        mode=mode,
        total_count=total,
        correct_count=correct,
        finished_at=timezone.now(),
    )

    return JsonResponse({
        "ok": True,
        "score": attempt.score_percent,
        "correct": attempt.correct_count,
        "total": attempt.total_count,
    })
