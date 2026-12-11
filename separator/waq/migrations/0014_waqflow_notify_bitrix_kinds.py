from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('waq', '0013_warmup'),
    ]

    operations = [
        migrations.AddField(
            model_name='waqflow',
            name='notify_bitrix_kinds',
            field=models.CharField(blank=True, db_default='', default='', help_text='Виды уведомлений в Битрикс через запятую (failed, undelivered, question, unclear, deal_not_updated, booked, human, warmup); пусто — все. Telegram получает все', max_length=255),
        ),
    ]
