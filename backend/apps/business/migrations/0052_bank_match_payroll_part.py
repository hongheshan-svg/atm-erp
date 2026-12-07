from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0051_bank_account_opening'),
    ]

    operations = [
        migrations.AddField(
            model_name='bankmatch',
            name='payroll_part',
            field=models.CharField(
                blank=True,
                choices=[
                    ('', '实发工资'),
                    ('social_security', '社保'),
                    ('housing_fund', '公积金'),
                    ('income_tax', '个税'),
                ],
                default='',
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name='bankmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(('payroll_part', ''), ('payroll_period__isnull', False), _connector='OR'),
                name='lean_bank_match_payroll_part',
            ),
        ),
    ]
