from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("anbujang", "0010_pick_notify_room"),
    ]

    operations = [
        migrations.AddField(
            model_name="photo",
            name="sender",
            field=models.CharField(blank=True, max_length=100, verbose_name="보낸 사람"),
        ),
        migrations.AddField(
            model_name="photo",
            name="sent_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="보낸 시각"),
        ),
        migrations.AddField(
            model_name="photo",
            name="size",
            field=models.PositiveIntegerField(default=0, verbose_name="파일 크기(바이트)"),
        ),
    ]
