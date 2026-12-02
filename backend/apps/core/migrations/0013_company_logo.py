from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('core', '0012_wecom_config'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='logo',
            field=models.FileField(blank=True, default='', upload_to='company_logos/'),
        ),
    ]
