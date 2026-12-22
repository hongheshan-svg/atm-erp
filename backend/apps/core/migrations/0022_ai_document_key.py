from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('core', '0021_mail_state'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='ai_document_key_encrypted',
            field=models.TextField(blank=True, default=''),
        ),
    ]
