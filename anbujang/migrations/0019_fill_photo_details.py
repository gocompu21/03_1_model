from django.db import migrations


def fill(apps, schema_editor):
    """앞서 받은 사진에 보낸 사람·시각과 크기를 적는다."""
    Message = apps.get_model("anbujang", "Message")
    for photo in apps.get_model("anbujang", "Photo").objects.all():
        message = Message.objects.filter(photo=photo).order_by("pk").first()
        if message:
            photo.sender, photo.sent_at = message.sender, message.sent_at
            photo.message_client_id = message.client_id
        try:
            photo.size = photo.file.size
        except (OSError, ValueError):
            pass  # 파일이 없는 줄
        photo.save(update_fields=["sender", "sent_at", "size", "message_client_id"])


class Migration(migrations.Migration):

    dependencies = [
        ("anbujang", "0018_photo_details"),
    ]

    operations = [
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
