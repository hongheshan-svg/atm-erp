"""凭证导出：按业务日期把已发生的资金、库存和开票事实生成记账凭证草稿，导出给金蝶、用友等财务软件导入。

系统不建总账，只按固定规则「业务驱动财务」，每张凭证追溯到来源单据，借贷必平：
- 收款：借 银行存款（现金收款为库存现金）/ 贷 应收账款；退款、冲销按反方向。
- 付款：借 应付账款 / 贷 银行存款；项目费用付款：借 生产成本 / 贷 银行存款。
- 采购收货：借 原材料 / 贷 应付账款（按入库金额，即含税单价）；采购退货、反审冲回：按冲减应付借应付账款、
  按出库成本贷原材料，差额计入生产成本（与系统的「采购退货价差」同口径）。
- 领料、旧版报废、送修出库：借 生产成本 / 贷 原材料；退料相反。委外发料、回料对委托加工物资。
- 盘点：盘盈借原材料、贷待处理财产损溢；盘亏相反。
- 销项发票：借 应收账款（价税合计）/ 贷 主营业务收入（不含税）、应交税费-销项税额。
- 公司费用：借 管理费用 / 贷 银行存款。
不生成：期初库存、库位调拨（同一科目内部）、进项发票（入库已按含税金额计入原材料，一般纳税人请在财务软件中
拆分进项税）、工资（人力薪资在财务软件中另行处理）。

同一领料单、同一采购单同一天的收货、同一天同一项目的其他库存流水各合成一张凭证，其余每笔一张。
科目编码按《小企业会计准则》默认，可在「凭证科目」中按本公司科目表修改（存于 Company.voucher_accounts）。
"""

from collections import OrderedDict
from datetime import date
from decimal import Decimal

from django.db.models import Prefetch
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.models import Company
from apps.core.permissions import FINANCE, MANAGERS, has_role, reports_allowed, require_role

from ..models import BillMatch, CompanyExpense, Invoice, Payment, StockMove
from . import tabular
from .common import audit, fields, rounded

ZERO = Decimal('0')
DEFAULT_ACCOUNTS = OrderedDict(
    [
        ('bank', ('1002', '银行存款')),
        ('cash', ('1001', '库存现金')),
        ('bill_receivable', ('1121', '应收票据')),
        ('bill_payable', ('2201', '应付票据')),
        ('receivable', ('1122', '应收账款')),
        ('payable', ('2202', '应付账款')),
        ('inventory', ('1403', '原材料')),
        ('outsource', ('1408', '委托加工物资')),
        ('project_cost', ('4001', '生产成本')),
        ('revenue', ('5001', '主营业务收入')),
        ('output_tax', ('22210102', '应交税费-应交增值税（销项税额）')),
        ('stock_loss', ('1901', '待处理财产损溢')),
        ('admin_expense', ('5602', '管理费用')),
    ]
)
ACCOUNT_LABELS = {
    'bank': '银行收付',
    'cash': '现金收付',
    'bill_receivable': '承兑汇票（应收票据 / 背书转让）',
    'bill_payable': '承兑汇票（应付票据 / 开票）',
    'receivable': '应收客户款',
    'payable': '应付供应商款',
    'inventory': '库存材料',
    'outsource': '委外在制材料',
    'project_cost': '项目成本（材料、费用、退货价差）',
    'revenue': '销售收入',
    'output_tax': '销项税额',
    'stock_loss': '盘盈盘亏待处理',
    'admin_expense': '公司费用',
}


def accounts():
    configured = Company.objects.filter(pk=1).values_list('voucher_accounts', flat=True).first() or {}
    result = {}
    for key, (code, name) in DEFAULT_ACCOUNTS.items():
        custom = configured.get(key) or {}
        result[key] = (custom.get('code') or code, custom.get('name') or name)
    return result


def require_voucher_reader(user):
    """凭证汇总全公司收付款、出入库金额、发票与公司费用，不按项目拆分：只给管理员、财务和获授权的总经理。

    普通项目经理的金额只限负责或参与的项目，不能经凭证读到其他项目和公司层面的款项。
    """
    require_role(user, FINANCE | MANAGERS)
    if not (has_role(user, FINANCE) or reports_allowed(user)):
        raise PermissionDenied('凭证汇总全公司款项，仅财务、管理员或获授权的总经理可查看。')


def account_settings(user):
    require_voucher_reader(user)
    current = accounts()
    return [
        {
            'key': key,
            'label': ACCOUNT_LABELS[key],
            'code': current[key][0],
            'name': current[key][1],
            'default_code': code,
            'default_name': name,
        }
        for key, (code, name) in DEFAULT_ACCOUNTS.items()
    ]


def save_accounts(user, data):
    """财务或管理员按本公司科目表修改对照；留空恢复默认。直接保存，写审计。"""
    require_role(user, FINANCE)
    fields(data, {'accounts'})
    rows = data.get('accounts')
    if not isinstance(rows, list):
        raise ValidationError({'accounts': '请提交科目列表。'})
    configured = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('key') not in DEFAULT_ACCOUNTS:
            raise ValidationError({'accounts': '科目项不正确。'})
        code = str(row.get('code') or '').strip()
        name = str(row.get('name') or '').strip()
        if len(code) > 40 or len(name) > 80:
            raise ValidationError({'accounts': '科目编码最多40字、名称最多80字。'})
        default_code, default_name = DEFAULT_ACCOUNTS[row['key']]
        if (code or default_code) != default_code or (name or default_name) != default_name:
            configured[row['key']] = {'code': code or default_code, 'name': name or default_name}
    company, _ = Company.objects.get_or_create(pk=1)
    before = company.voucher_accounts
    company.voucher_accounts = configured
    company.save(update_fields=['voucher_accounts'])
    audit(user, 'company.voucher_accounts', company, before=before, after=configured)
    return account_settings(user)


def period(params):
    today = timezone.localdate()
    try:
        start = date.fromisoformat(params.get('start')) if params.get('start') else today.replace(day=1)
        end = date.fromisoformat(params.get('end')) if params.get('end') else today
    except ValueError as exc:
        raise ValidationError({'start': '日期格式应为 YYYY-MM-DD。'}) from exc
    if start > end:
        raise ValidationError({'start': '开始日期不能晚于结束日期。'})
    if (end - start).days > 366:
        raise ValidationError({'start': '一次最多导出一年的凭证。'})
    return start, end


class Builder:
    def __init__(self):
        self.vouchers = OrderedDict()
        self.accounts = accounts()

    def add(self, key, day, summary, source, account, amount, *, customer='', supplier='', project=''):
        """amount 为正记借方、为负记贷方；同一凭证内同科目同辅助项合并。"""
        if not amount:
            return
        voucher = self.vouchers.setdefault(
            key, {'date': day, 'summary': summary, 'source': source, 'lines': OrderedDict()}
        )
        code, name = self.accounts[account]
        line = voucher['lines'].setdefault(
            (code, customer, supplier, project),
            {
                'account_code': code,
                'account_name': name,
                'customer': customer,
                'supplier': supplier,
                'project': project,
                'amount': ZERO,
            },
        )
        line['amount'] += amount

    def result(self):
        rows = []
        for voucher in sorted(self.vouchers.values(), key=lambda row: (row['date'], row['source'])):
            lines = [line for line in voucher['lines'].values() if line['amount']]
            if not lines:
                continue
            debit = sum((line['amount'] for line in lines if line['amount'] > 0), ZERO)
            credit = -sum((line['amount'] for line in lines if line['amount'] < 0), ZERO)
            rows.append({**voucher, 'lines': lines, 'debit': debit, 'credit': credit, 'balanced': debit == credit})
        for number, row in enumerate(rows, start=1):
            row['number'] = number
        return rows


def label(project):
    return f'{project.code} {project.name}' if project else ''


def _payment_settlement_account(payment):
    if payment.method == 'cash':
        return 'cash'
    if payment.method in {'bank_acceptance', 'commercial_acceptance'}:
        if payment.entry.kind == 'receivable':
            return 'bill_receivable'
        active_matches = getattr(payment, 'active_bill_matches', None)
        if active_matches is None:
            active_matches = list(
                payment.bill_matches.filter(reversal_of__isnull=True, reversal__isnull=True).select_related('bill')
            )
        if active_matches:
            biz = active_matches[0].bill.business_type or ''
            if any(keyword in biz for keyword in ('出票', '开票')):
                return 'bill_payable'
            return 'bill_receivable'
        return 'bill_payable'
    return 'bank'


def payments(builder, start, end):
    queryset = (
        Payment.objects.filter(date__gte=start, date__lte=end)
        .select_related('entry__project__sale__customer', 'entry__purchase__supplier', 'entry__project')
        .prefetch_related(
            Prefetch(
                'bill_matches',
                queryset=BillMatch.objects.filter(reversal_of__isnull=True, reversal__isnull=True).select_related(
                    'bill'
                ),
                to_attr='active_bill_matches',
            )
        )
    )
    for payment in queryset.order_by('date', 'pk'):
        entry = payment.entry
        project = label(entry.project)
        cash = _payment_settlement_account(payment)
        key = ('payment', payment.pk)
        source = f'收付款 #{payment.pk}'
        if entry.kind == 'receivable':
            sale = getattr(entry.project, 'sale', None)
            customer = sale.customer.name if sale else ''
            summary = f'收{customer}{entry.title}' if payment.amount > 0 else f'退{customer}{entry.title}'
            builder.add(key, payment.date, summary, source, cash, payment.amount)
            builder.add(
                key, payment.date, summary, source, 'receivable', -payment.amount, customer=customer, project=project
            )
        elif entry.kind == 'payable':
            supplier = entry.purchase.supplier.name if entry.purchase_id else ''
            summary = f'付{supplier}{entry.title}' if payment.amount > 0 else f'{supplier}退款 {entry.title}'
            builder.add(
                key, payment.date, summary, source, 'payable', payment.amount, supplier=supplier, project=project
            )
            builder.add(key, payment.date, summary, source, cash, -payment.amount)
        else:
            summary = f'付项目费用 {entry.title}'
            builder.add(key, payment.date, summary, source, 'project_cost', payment.amount, project=project)
            builder.add(key, payment.date, summary, source, cash, -payment.amount)


def stock_moves(builder, start, end):
    queryset = (
        StockMove.objects.annotate(day=Coalesce('received_date', TruncDate('created_at')))
        .filter(day__gte=start, day__lte=end)
        .exclude(kind__in=['opening', 'transfer'])
        .select_related('project', 'partner', 'purchase_line__purchase__supplier', 'stock__item', 'slip')
        .order_by('day', 'pk')
    )
    for move in queryset:
        value = move.value
        project = label(move.project)
        day = move.day
        if move.kind in {'receipt', 'receipt_reversal', 'purchase_return'}:
            purchase = move.purchase_line.purchase if move.purchase_line_id else None
            supplier = purchase.supplier.name if purchase else ''
            key = ('purchase', purchase.pk if purchase else move.pk, day)
            source = f'采购 {purchase.code}' if purchase else f'库存流水 #{move.pk}'
            if move.kind == 'receipt':
                summary = f'{supplier}到货入库 {purchase.code if purchase else ""}'.strip()
                builder.add(key, day, summary, source, 'inventory', value, project=project)
                builder.add(key, day, summary, source, 'payable', -value, supplier=supplier, project=project)
            else:
                summary = f'{supplier}{"采购退货" if move.kind == "purchase_return" else "采购反审冲回"} {purchase.code if purchase else ""}'.strip()
                credit = move.supplier_credit
                builder.add(key, day, summary, source, 'payable', credit, supplier=supplier, project=project)
                builder.add(key, day, summary, source, 'inventory', value, project=project)
                # 冲减应付与出库成本的差额即采购退货价差，计入项目成本。
                builder.add(key, day, summary, source, 'project_cost', -(credit + value), project=project)
        elif move.kind in {'issue', 'return', 'scrap', 'rework'}:
            key = ('slip', move.slip_id, day) if move.slip_id else ('material', move.project_id, move.kind, day)
            source = (
                f'领料单 {move.slip.code}' if move.slip_id else f'{project or "公用"} {StockMove.Kind(move.kind).label}'
            )
            summary = (
                f'{project}领料 {move.slip.code}' if move.slip_id else f'{project}{StockMove.Kind(move.kind).label}'
            )
            builder.add(key, day, summary, source, 'project_cost', -value, project=project)
            builder.add(key, day, summary, source, 'inventory', value)
        elif move.kind in {'outsource_issue', 'outsource_return'}:
            partner = move.partner.name if move.partner_id else ''
            key = ('outsource', move.partner_id, day)
            summary = f'委外{"发料" if move.kind == "outsource_issue" else "回料"} {partner}'
            builder.add(key, day, summary, f'委外 {partner}', 'outsource', -value, supplier=partner, project=project)
            builder.add(key, day, summary, f'委外 {partner}', 'inventory', value)
        elif move.kind == 'count':
            key = ('count', day)
            summary = '库存盘点差异'
            builder.add(key, day, summary, '盘点', 'inventory', value)
            builder.add(key, day, summary, '盘点', 'stock_loss', -value)


def invoices(builder, start, end):
    queryset = Invoice.objects.filter(
        direction='output', voided_at__isnull=True, invoice_date__gte=start, invoice_date__lte=end
    ).select_related('partner', 'project')
    for invoice in queryset.order_by('invoice_date', 'pk'):
        key = ('invoice', invoice.pk)
        project = label(invoice.project)
        customer = invoice.partner.name
        summary = f'开具{customer}发票 {invoice.invoice_number}'
        source = f'销项发票 {invoice.invoice_number}'
        builder.add(
            key, invoice.invoice_date, summary, source, 'receivable', invoice.amount, customer=customer, project=project
        )
        builder.add(
            key,
            invoice.invoice_date,
            summary,
            source,
            'revenue',
            -rounded(invoice.amount - invoice.tax_amount),
            project=project,
        )
        builder.add(key, invoice.invoice_date, summary, source, 'output_tax', -invoice.tax_amount)


def expenses(builder, start, end):
    queryset = CompanyExpense.objects.filter(cancelled=False, date__gte=start, date__lte=end)
    for expense in queryset.order_by('date', 'pk'):
        key = ('expense', expense.pk)
        summary = f'{expense.get_category_display()} {expense.title}'
        source = f'公司费用 #{expense.pk}'
        builder.add(key, expense.date, summary, source, 'admin_expense', expense.amount)
        builder.add(key, expense.date, summary, source, 'bank', -expense.amount)


def build(user, params):
    require_voucher_reader(user)
    start, end = period(params)
    builder = Builder()
    payments(builder, start, end)
    stock_moves(builder, start, end)
    invoices(builder, start, end)
    expenses(builder, start, end)
    return start, end, builder.result()


def text(value):
    return f'{value:.2f}'


def preview(user, params):
    start, end, vouchers = build(user, params)
    return {
        'start': start.isoformat(),
        'end': end.isoformat(),
        'count': len(vouchers),
        'unbalanced': sum(not row['balanced'] for row in vouchers),
        'debit_total': text(sum((row['debit'] for row in vouchers), ZERO)),
        'vouchers': [
            {
                'number': row['number'],
                'date': row['date'].isoformat(),
                'summary': row['summary'],
                'source': row['source'],
                'debit': text(row['debit']),
                'balanced': row['balanced'],
                'lines': [
                    {
                        **{
                            key: line[key]
                            for key in ('account_code', 'account_name', 'customer', 'supplier', 'project')
                        },
                        'debit': text(line['amount']) if line['amount'] > 0 else '',
                        'credit': text(-line['amount']) if line['amount'] < 0 else '',
                    }
                    for line in row['lines']
                ],
            }
            for row in vouchers
        ],
    }


HEADERS = [
    '凭证日期',
    '凭证字',
    '凭证号',
    '摘要',
    '科目编码',
    '科目名称',
    '借方金额',
    '贷方金额',
    '客户',
    '供应商',
    '项目',
    '来源单据',
]


def export(user, params, file_format):
    start, end, vouchers = build(user, params)
    body = []
    for row in vouchers:
        for line in row['lines']:
            body.append(
                [
                    row['date'].isoformat(),
                    '记',
                    row['number'],
                    row['summary'],
                    line['account_code'],
                    line['account_name'],
                    text(line['amount']) if line['amount'] > 0 else '',
                    text(-line['amount']) if line['amount'] < 0 else '',
                    line['customer'],
                    line['supplier'],
                    line['project'],
                    row['source'],
                ]
            )
    tabular.check_export_size(len(body))
    return tabular.document(f'vouchers-{start}-{end}', HEADERS, body, file_format, numeric={6, 7})
