from django.db import migrations

# 与 services/buy_kinds.py 的 item_kind 同一规则：先看标准件/非标件，没填的看编码类别，再看有没有图号。
CUSTOM = """(CASE
    WHEN item.part_type <> '' THEN item.part_type = 'custom'
    WHEN item.product_category <> '' THEN item.product_category IN ('11', '12', '13', '19')
    ELSE item.drawing_number <> '' END)"""

# 以前一张单里两类都有的，按金额大的一类归；金额一样再看行数，仍一样的归标准件。
PURCHASES = f"""
UPDATE lean_purchase SET kind = 'custom' WHERE id IN (
    SELECT purchase_id FROM (
        SELECT line.purchase_id,
               SUM(CASE WHEN {CUSTOM} THEN 1 ELSE -1 END * line.quantity * line.unit_price) AS amount,
               SUM(CASE WHEN {CUSTOM} THEN 1 ELSE -1 END) AS lines
        FROM lean_purchase_line line JOIN lean_item item ON item.id = line.item_id
        WHERE NOT line.is_deleted GROUP BY line.purchase_id
    ) total WHERE amount > 0 OR (amount = 0 AND lines > 0)
)"""

INQUIRIES = f"""
UPDATE lean_inquiry SET kind = 'custom' WHERE id IN (
    SELECT line.inquiry_id FROM lean_inquiry_line line JOIN lean_item item ON item.id = line.item_id
    WHERE NOT line.is_deleted GROUP BY line.inquiry_id
    HAVING SUM(CASE WHEN {CUSTOM} THEN 1 ELSE -1 END) > 0
)"""

# 只供一类的供应商，以前的月度对账就是这一类的；两类都供的保持为空，仍按合在一起的金额核对。
STATEMENTS = """
UPDATE lean_supplier_statement statement SET kind = one.kind FROM (
    SELECT supplier_id, MIN(kind) AS kind FROM lean_purchase GROUP BY supplier_id HAVING COUNT(DISTINCT kind) = 1
) one WHERE one.supplier_id = statement.supplier_id"""


# 收件目录和自定义技能勾过“采购员”的，两种新采购员照样能用；换岗后不用再逐个去勾。
FOLDERS = """
UPDATE lean_inbox_folder SET roles = roles || ARRAY['standard_purchaser', 'custom_purchaser']::varchar(20)[]
WHERE 'purchaser' = ANY(roles)"""

SKILLS = """
UPDATE lean_assistant_skill SET roles = roles || '["standard_purchaser", "custom_purchaser"]'::jsonb
WHERE roles @> '["purchaser"]'::jsonb"""


class Migration(migrations.Migration):
    """已有的采购单、询价单和月度对账归到标准件或非标件；数量、金额、状态和审批记录都不变。"""

    dependencies = [('business', '0081_purchase_kinds')]
    operations = [migrations.RunSQL([PURCHASES, INQUIRIES, STATEMENTS, FOLDERS, SKILLS], migrations.RunSQL.noop)]
