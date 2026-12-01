from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0007_hr_admin_role'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='wecom_userid',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.UniqueConstraint(
                condition=models.Q(('wecom_userid', ''), _negated=True),
                fields=('wecom_userid',),
                name='lean_user_wecom_userid_unique',
            ),
        ),
    ]
