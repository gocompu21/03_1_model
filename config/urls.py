"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import path, include

from django.conf import settings
from django.conf.urls.static import static

from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
)

urlpatterns = [
    path("admin/", admin.site.urls),
    # JWT 토큰 인증 (모바일 앱용)
    path("api/token/", TokenObtainPairView.as_view(), name="token_obtain_pair"),
    path("api/token/refresh/", TokenRefreshView.as_view(), name="token_refresh"),
    path("", include("main.urls")),
    path("accounts/", include("accounts.urls")),
    path("exam/", include("exam.urls")),
    path("study/", include("study.urls")),
    path("chat/", include("chat.urls")),
    path("notebook/", include("notebook.urls")),
    path("bbs/", include("bbs.urls")),
    path("mypage/", include("mypage.urls")),
    path("mock_exam/", include("mock_exam.urls")),
    path("practice/", include("practice.urls")),
    path("glossary/", include("glossary.urls")),
    path("pestid/", include("pestid.urls")),
    path("diseaseid/", include("diseaseid.urls")),
    path("treeid/", include("treeid.urls")),
    path("dvdexam/", include("dvdexam.urls")),
    path("lecture/", include("lecture.urls")),
    path("dashboard/anbujang/", include("anbujang.panel_urls")),
    path("dashboard/", include("dashboard.urls")),
    path("poll/", include("poll.urls")),
    path("api/anbujang/", include("anbujang.urls")),
    path("anbujang/photo/", include("anbujang.photo_urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

# Trigger Server Reload
