"""业务模型共用的字段工厂、表达式与枚举。"""

from django.db import models
from django.db.models import CharField, Func, Value
from django.db.models.functions import Lower


def comparison_expression(field):
    """物料查重用的规范化文本：全角 ASCII 转半角、去掉全部空白、转小写。

    查重查询（services.masterdata）与下方函数索引共用这一表达式，数据库才能按索引精确匹配；
    TRANSLATE、REGEXP_REPLACE 和 LOWER 都是不可变函数，可以建函数索引。最终身份核对仍使用完整字段。
    """
    translated = Func(
        field,
        Value(''.join(chr(i) for i in range(0xFF01, 0xFF5F)) + '\u3000'),
        Value(''.join(chr(i) for i in range(0x21, 0x7F)) + ' '),
        function='TRANSLATE',
        output_field=CharField(),
    )
    return Lower(
        Func(
            translated,
            Value('[[:space:]]+'),
            Value(''),
            Value('g'),
            function='REGEXP_REPLACE',
            output_field=CharField(),
        )
    )


def money(**kwargs):
    return models.DecimalField(max_digits=18, decimal_places=2, default=0, **kwargs)


UNIT_PRICE_PLACES = 6
UNIT_PRICE_DIGITS = 16 + UNIT_PRICE_PLACES


def purchase_price(**kwargs):
    return models.DecimalField(max_digits=UNIT_PRICE_DIGITS, decimal_places=UNIT_PRICE_PLACES, default=0, **kwargs)


def quantity(**kwargs):
    return models.DecimalField(max_digits=18, decimal_places=3, default=0, **kwargs)


class PaymentTerm(models.TextChoices):
    MANUAL = 'manual', '指定付款日期'
    CASH = 'cash', '现付（合格收货日）'
    MONTH30 = 'month30', '月结30天'
    MONTH60 = 'month60', '月结60天'
    MONTH90 = 'month90', '月结90天'
    MONTH120 = 'month120', '月结120天'
    CUSTOM = 'custom', '月结自定义天数'
