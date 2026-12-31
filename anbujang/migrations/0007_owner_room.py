import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("anbujang", "0006_photo_link"),
    ]

    operations = [
        migrations.AddField(
            model_name="setting",
            name="owner_room",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="anbujang.room", verbose_name="대표님 방"),
        ),
    ]
