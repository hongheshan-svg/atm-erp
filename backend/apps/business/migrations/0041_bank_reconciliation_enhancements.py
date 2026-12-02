from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0040_p2_warehouse_time_hr'),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='bankmatch',
            name='lean_bank_match_one_target',
        ),
        migrations.AddField(
            model_name='bankmatch',
            name='non_operating_kind',
            field=models.CharField(
                blank=True,
                choices=[
                    ('interest', '银行结息 / 利息收入'),
                    ('loan', '银行贷款本息 / 融资往来'),
                    ('petty_cash', '现金备用金存取'),
                    ('staff_advance', '员工借款 / 还款 / 代扣往来'),
                    ('bank_fee', '银行手续费 / 工本费'),
                    ('other_misc', '其他非经营往来（认证/押金等）'),
                ],
                default='',
                max_length=30,
            ),
        ),
        migrations.AddField(
            model_name='bankoffset',
            name='kind',
            field=models.CharField(
                choices=[('return', '未认领款退回 / 冲正'), ('transfer', '内部账户互转')],
                default='return',
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name='bankmatch',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        company_expense__isnull=True,
                        non_operating_kind='',
                        payment__isnull=False,
                        payroll_period__isnull=True,
                    )
                    | models.Q(
                        company_expense__isnull=True,
                        non_operating_kind='',
                        payment__isnull=True,
                        payroll_period__isnull=False,
                    )
                    | models.Q(
                        company_expense__isnull=False,
                        non_operating_kind='',
                        payment__isnull=True,
                        payroll_period__isnull=True,
                    )
                    | (
                        models.Q(
                            company_expense__isnull=True,
                            payment__isnull=True,
                            payroll_period__isnull=True,
                        )
                        & ~models.Q(non_operating_kind='')
                    )
                ),
                name='lean_bank_match_one_target',
            ),
        ),
    ]
