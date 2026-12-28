from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('exam', '0014_topicquestionset_chapter'),
    ]

    operations = [
        migrations.AddField(
            model_name='topicquestionsetitem',
            name='marks',
            field=models.JSONField(blank=True, default=list, help_text='[{"at": 0(문제) 또는 1~5(선지), "text": "짚을 말", "why": "짧은 이유"}]', verbose_name='고른 이유가 된 자리'),
        ),
    ]
