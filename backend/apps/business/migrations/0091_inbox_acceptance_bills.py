from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('business', '0090_audit_followup')]
    operations = [
        migrations.AlterField(
            model_name='inboxfolder',
            name='flow',
            field=models.CharField(
                choices=[
                    ('bank', '银行流水'),
                    ('invoice', '发票'),
                    ('bills', '承兑汇票'),
                    ('items', '物料档案'),
                    ('partners', '客户与供应商'),
                    ('sales', '销售单'),
                    ('projects', '项目'),
                    ('purchases', '采购单（草稿）'),
                    ('tasks', '项目任务'),
                    ('entries', '项目费用'),
                    ('contract', '销售合同'),
                    ('quote', '供应商报价单'),
                    ('statement', '供应商对账单'),
                    ('delivery', '送货单'),
                    ('ticket', '报销票据'),
                ],
                max_length=20,
            ),
        ),
    ]
