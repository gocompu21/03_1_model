from django.db import migrations


def pick_first_room(apps, schema_editor):
    """켜진 1:1 방이 하나뿐이면 그 방이 대표님 방이다."""
    Room = apps.get_model("anbujang", "Room")
    rooms = list(
        Room.objects.filter(is_group=False, reply_allowed=True, deleted_at__isnull=True)[:2]
    )
    if len(rooms) == 1:
        setting, _ = apps.get_model("anbujang", "Setting").objects.get_or_create(pk=1)
        setting.owner_room = rooms[0]
        setting.save(update_fields=["owner_room"])


class Migration(migrations.Migration):

    dependencies = [
        ("anbujang", "0007_owner_room"),
    ]

    operations = [
        migrations.RunPython(pick_first_room, migrations.RunPython.noop),
    ]
