from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('business', '0091_inbox_acceptance_bills')]
    operations = [
        migrations.AddField(
            model_name='expenseclaim',
            name='ticket_items',
            field=models.JSONField(default=list, blank=True),
        ),
    ]
