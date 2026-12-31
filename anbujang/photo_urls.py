from django.urls import path

from . import links

app_name = "anbujang_photo"

urlpatterns = [
    path("<str:token>/", links.page, name="page"),
    path("<str:token>/<int:number>.jpg", links.image, name="image"),
]
