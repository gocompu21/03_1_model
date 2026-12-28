import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """과목을 비워 둘 수 있게 한다. 비워 둔 강의는 '시스템 교육'으로 보인다."""

    dependencies = [
        ('lecture', '0002_lectureview'),
    ]

    operations = [
        migrations.AlterField(
            model_name='lecture',
            name='subject',
            field=models.ForeignKey(blank=True, help_text='비워 두면 시스템 교육', null=True, on_delete=django.db.models.deletion.CASCADE, related_name='lectures', to='exam.subject', verbose_name='과목'),
        ),
    ]
