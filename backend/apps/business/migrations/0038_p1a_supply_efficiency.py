import django.core.validators
from django.db import migrations, models
from django.db.models import F, Q


class Migration(migrations.Migration):
    dependencies = [
        ('business', '0037_p0_invoices_expenses_cockpit'),
    ]

    operations = [
        migrations.AddField(
            model_name='item',
            name='safety_stock',
            field=models.DecimalField(
                decimal_places=3,
                default=0,
                max_digits=18,
                validators=[django.core.validators.MinValueValidator(0)],
            ),
        ),
        migrations.AddConstraint(
            model_name='item',
            constraint=models.CheckConstraint(
                condition=Q(safety_stock__gte=0),
                name='lean_item_safety_stock_nonnegative',
            ),
        ),
        migrations.AddField(
            model_name='project',
            name='is_stock_pool',
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name='project',
            constraint=models.UniqueConstraint(
                condition=Q(is_deleted=False, is_stock_pool=True),
                fields=('is_stock_pool',),
                name='lean_single_stock_pool',
            ),
        ),
        migrations.AddField(
            model_name='purchaseline',
            name='replace_quantity',
            field=models.DecimalField(decimal_places=3, default=0, max_digits=18),
        ),
        migrations.RemoveConstraint(
            model_name='purchaseline',
            name='lean_purchase_pending_limit',
        ),
        migrations.RemoveConstraint(
            model_name='purchaseline',
            name='lean_purchase_progress_nonnegative',
        ),
        migrations.RemoveConstraint(
            model_name='purchaseline',
            name='lean_purchase_no_overreceive',
        ),
        migrations.AddConstraint(
            model_name='purchaseline',
            constraint=models.CheckConstraint(
                condition=Q(
                    pending_quantity__gte=0,
                    quantity__gte=F('received_quantity')
                    + F('cancelled_quantity')
                    + F('pending_quantity')
                    - F('replace_quantity'),
                ),
                name='lean_purchase_pending_limit',
            ),
        ),
        migrations.AddConstraint(
            model_name='purchaseline',
            constraint=models.CheckConstraint(
                condition=Q(
                    cancelled_quantity__gte=0,
                    received_quantity__gte=0,
                    replace_quantity__gte=0,
                    returned_quantity__gte=0,
                ),
                name='lean_purchase_progress_nonnegative',
            ),
        ),
        migrations.AddConstraint(
            model_name='purchaseline',
            constraint=models.CheckConstraint(
                condition=Q(quantity__gte=F('received_quantity') + F('cancelled_quantity') - F('replace_quantity')),
                name='lean_purchase_no_overreceive',
            ),
        ),
        migrations.AddConstraint(
            model_name='purchaseline',
            constraint=models.CheckConstraint(
                condition=Q(replace_quantity__lte=F('returned_quantity')),
                name='lean_purchase_replace_limit',
            ),
        ),
    ]
