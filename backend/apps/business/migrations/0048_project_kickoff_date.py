from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('business', '0047_procurement_controls')]

    operations = [
        migrations.AddField(
            model_name='project',
            name='kickoff_date',
            field=models.DateField(blank=True, null=True),
        ),
    ]
