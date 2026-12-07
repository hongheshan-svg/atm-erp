from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0050_reservation_release'),
    ]

    operations = [
        migrations.AddField(
            model_name='bankaccount',
            name='opening_balance',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name='bankaccount',
            name='opening_date',
            field=models.DateField(blank=True, null=True),
        ),
    ]
