from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('dvdexam', '0004_alter_examanswer_unique_together_examanswer_is_retry_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='exam',
            name='subject',
            field=models.CharField(choices=[('tree', '수목'), ('disease', '병해'), ('pest', '해충 전체'), ('pest_first', '해충 1차 대상'), ('pest_past', '해충 2차 기출')], max_length=10, verbose_name='학습대상'),
        ),
    ]
