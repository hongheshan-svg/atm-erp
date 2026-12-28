"""Phase 1 (P0) 核心业务闭环验证：发票台账、经营驾驶舱、报销与公司费用、物理齐套、呆滞料与批量退料。"""

import csv
import io
import tempfile
import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from openpyxl import load_workbook

from apps.business.models import (
    BankMatch,
    CompanyExpense,
    Document,
    Entry,
    ExpenseClaim,
    HRAttendancePeriod,
    HRAttendanceRecord,
    HRPayrollItem,
    HRPayrollPeriod,
    Invoice,
    Item,
    Partner,
    Project,
    PurchaseLine,
    Stock,
    StockMove,
    Task,
)
from apps.core.models import Company

from .support import force_status
from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today


class P0CoreLoopsTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))
        self.tmpdir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=self.tmpdir))
        self.users['admin'].set_password('P0-Admin-Pass-2026!')
        self.users['admin'].save(update_fields=['password'])

    def _create_signed_project(self, name='P0闭环专机', amount='100000'):
        sale = self.post(
            'sales_manager',
            'sales/',
            {
                'name': name,
                'customer': self.customer.pk,
                'manager': self.users['sales_manager'].pk,
                'equipment_quantity': 2,
                'warranty_months': 12,
                'due_date': TODAY,
            },
            status=201,
        )
        self.post('sales_manager', f'sales/{sale["id"]}/quote/', {'amount': amount, 'reason': '报价'})
        signed = self.post(
            'sales_manager',
            f'sales/{sale["id"]}/sign/',
            {
                'date': TODAY,
                'manager': self.users['manager'].pk,
                'members': [
                    self.users['member'].pk,
                    self.users['mechanical_engineer'].pk,
                    self.users['production_manager'].pk,
                ],
                'milestones': [
                    {'title': '预付款', 'amount': str(Decimal(amount) * Decimal('0.4')), 'due_date': TODAY},
                    {'title': '验收款', 'amount': str(Decimal(amount) * Decimal('0.6')), 'due_date': TODAY},
                ],
            },
        )
        return sale['id'], Project.objects.get(pk=signed['project'])

    def _upload(self, role, owner_field, owner_id, category='receipt', filename='ticket.pdf'):
        f = SimpleUploadedFile(filename, b'%PDF-1.4\n%p0\n', content_type='application/pdf')
        resp = self.clients[role].post(
            '/api/business/documents/',
            {owner_field: owner_id, 'category': category, 'file': f},
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        return Document.objects.get(pk=resp.data['id'])

    def test_company_partner_tax_fields_and_invoice_ledger_reconciliation(self):
        # 1. 公司与往来单位开票资料
        Company.objects.get_or_create(pk=1, defaults={'name': '原公司'})
        comp_resp = self.clients['admin'].patch(
            '/api/core/company/1/',
            {
                'name': '智造自动化有限公司',
                'address': '苏州高新区科技路1号',
                'phone': '0512-66668888',
                'tax_id': '91320500MA12345678',
                'bank_name': '招商银行苏州高新支行',
                'bank_account': '5129000123456789',
            },
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(comp_resp.status_code, 200, comp_resp.data)
        self.assertEqual(comp_resp.data['tax_id'], '91320500MA12345678')
        self.assertEqual(comp_resp.data['bank_account'], '5129000123456789')

        partner = self.post(
            'admin',
            'partners/',
            {
                'code': 'CUST-TAX-1',
                'name': '含税信息客户',
                'kind': 'customer',
                'tax_id': '91310000MA99887766',
                'bank_name': '工商银行上海分行',
                'bank_account': '1001223344556677',
                'invoice_type': 'vat_special',
            },
            status=201,
        )
        self.assertEqual(Partner.objects.get(pk=partner['id']).tax_id, '91310000MA99887766')

        # 2. 签约项目 + 采购收货 + 进项/销项发票
        sale_id, project = self._create_signed_project('发票闭环项目', '113000')
        doc = self._upload('finance', 'project', project.pk, 'receipt', 'inv-scan.pdf')

        # 销项开票：113000 含税 @ 13% -> 税额 13000.00
        out_inv = self.post(
            'finance',
            'invoices/',
            {
                'direction': 'output',
                'invoice_type': 'vat_special',
                'invoice_number': 'INV-OUT-001',
                'invoice_date': TODAY,
                'tax_rate': '13.00',
                'amount': '113000.00',
                'sale': sale_id,
                'document': doc.pk,
                'note': '首期全额专票',
            },
            status=201,
        )
        self.assertEqual(out_inv['tax_amount'], '13000.00')
        self.assertEqual(out_inv['amount_excl_tax'], '100000.00')

        # 被发票引用的附件不能删除
        self.post('finance', f'documents/{doc.pk}/remove/', {'reason': '误删尝试'}, status=409)

        # 重复发票号被拒；非财务写入被拒
        self.post(
            'finance',
            'invoices/',
            {
                'direction': 'output',
                'invoice_number': 'INV-OUT-001',
                'invoice_date': TODAY,
                'amount': '1000',
                'sale': sale_id,
            },
            status=409,
        )
        self.post(
            'purchaser',
            'invoices/',
            {
                'direction': 'input',
                'invoice_number': 'INV-DENY',
                'invoice_date': TODAY,
                'amount': '100',
                'partner': self.supplier.pk,
            },
            status=403,
        )

        # 建 BOM + 采购单 + 收货，再登进项发票
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '5'}]},
        )
        po = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'quantity': '5', 'unit_price': '2260.00'}],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{po["id"]}/submit/', {})
        self.post('manager', f'purchases/{po["id"]}/approve/', {})
        line_id = PurchaseLine.objects.get(purchase_id=po['id']).pk
        self.post(
            'warehouse',
            f'purchases/{po["id"]}/receive/',
            {'location': '主仓', 'new_location': True, 'lines': [{'line': line_id, 'quantity': '5'}]},
        )
        in_inv = self.post(
            'finance',
            'invoices/',
            {
                'direction': 'input',
                'invoice_type': 'vat_special',
                'invoice_number': 'INV-IN-001',
                'invoice_date': TODAY,
                'tax_rate': '13.00',
                'amount': '11300.00',
                'purchase': po['id'],
            },
            status=201,
        )
        self.assertEqual(in_inv['tax_amount'], '1300.00')

        # 权限范围与汇总校验
        fin_list = self.get('finance', 'invoices/')
        self.assertEqual(fin_list['summary']['output_amount'], '113000.00')
        self.assertEqual(fin_list['summary']['input_amount'], '11300.00')
        self.assertEqual(fin_list['summary']['vat_net_estimate'], '11700.00')
        self.assertEqual(self.get('purchaser', 'invoices/')['count'], 1)  # 仅进项
        self.assertEqual(self.get('sales_manager', 'invoices/')['count'], 1)  # 仅本人销售销项
        self.get('member', 'invoices/', status=403)

        # 导出 XLSX
        exp = self.clients['finance'].get('/api/business/invoices/', {'file_format': 'xlsx'})
        self.assertEqual(exp.status_code, 200)
        wb = load_workbook(io.BytesIO(exp.content))
        self.assertEqual(wb.active.max_row, 3)

        # 客户对账单显示已开票/未开票；供应商月度对账显示已收票/未收票
        cust_rec = self.get('finance', 'sales/customer-reconciliation/', {'customer': self.customer.pk})
        sale_row = next(r for r in cust_rec['results'] if r['sale'] == sale_id)
        self.assertEqual(Decimal(sale_row['invoiced_amount']), Decimal('113000.00'))
        self.assertEqual(Decimal(sale_row['uninvoiced_amount']), Decimal('0.00'))

        sup_rec = self.get(
            'finance',
            'reconciliations/supplier-monthly/',
            {'supplier': self.supplier.pk, 'month': TODAY[:7]},
        )
        po_row = next(r for r in sup_rec['rows'] if r['purchase'] == po['id'])
        self.assertEqual(Decimal(po_row['invoiced']), Decimal('11300.00'))
        self.assertEqual(Decimal(po_row['uninvoiced']), Decimal('0.00'))

        # 作废后可重新登记同号发票
        self.post('finance', f'invoices/{in_inv["id"]}/void/', {'reason': '供应商重开发票'})
        self.post('finance', f'invoices/{in_inv["id"]}/void/', {'reason': '重复作废'}, status=409)
        recreated = self.post(
            'finance',
            'invoices/',
            {
                'direction': 'input',
                'invoice_number': 'INV-IN-001',
                'invoice_date': TODAY,
                'amount': '11300.00',
                'purchase': po['id'],
            },
            status=201,
        )
        self.assertNotEqual(recreated['id'], in_inv['id'])

    def test_invoice_by_receivable_node_attachment_and_consistency(self):
        sale_id, project = self._create_signed_project('按节点开票专机', '100000')
        other_sale, other_project = self._create_signed_project('另一合同专机', '50000')
        node = Entry.objects.get(project=project, title='验收款')
        other_node = Entry.objects.get(project=other_project, title='预付款')

        # 1) 按收款节点登记：只填节点即可带出销售单、客户与项目
        inv = self.post(
            'finance',
            'invoices/',
            {
                'direction': 'output',
                'invoice_number': 'NODE-001',
                'invoice_date': TODAY,
                'amount': '60000',
                'entry': node.pk,
            },
            status=201,
        )
        self.assertEqual(
            (inv['entry'], inv['entry_title'], inv['sale'], inv['project']), (node.pk, '验收款', sale_id, project.pk)
        )
        self.assertEqual(inv['partner'], self.customer.pk)

        # 2) 节点与销售单、项目不一致时拒绝，不再静默挂错合同
        base = {'direction': 'output', 'invoice_date': TODAY, 'amount': '100'}
        self.post(
            'finance',
            'invoices/',
            {**base, 'invoice_number': 'X1', 'sale': sale_id, 'entry': other_node.pk},
            status=400,
        )
        self.post(
            'finance',
            'invoices/',
            {**base, 'invoice_number': 'X2', 'project': project.pk, 'entry': other_node.pk},
            status=400,
        )
        self.post(
            'finance',
            'invoices/',
            {**base, 'invoice_number': 'X3', 'sale': sale_id, 'project': other_project.pk},
            status=400,
        )
        self.assertFalse(Invoice.objects.filter(invoice_number__in=['X1', 'X2', 'X3']).exists())

        # 3) 附件只能取本发票所属项目的文件
        own = self._upload('finance', 'project', project.pk, 'receipt', 'node-001.pdf')
        foreign = self._upload('finance', 'project', other_project.pk, 'receipt', 'other.pdf')
        self.post(
            'finance',
            'invoices/',
            {**base, 'invoice_number': 'X4', 'entry': node.pk, 'document': foreign.pk},
            status=400,
        )
        self.post('finance', f'invoices/{inv["id"]}/attach/', {'document': foreign.pk}, status=400)
        self.post('purchaser', f'invoices/{inv["id"]}/attach/', {'document': own.pk}, status=403)
        attached = self.post('finance', f'invoices/{inv["id"]}/attach/', {'document': own.pk})
        self.assertEqual((attached['document'], attached['document_name']), (own.pk, 'node-001.pdf'))
        self.post('finance', f'documents/{own.pk}/remove/', {'reason': '误删'}, status=409)

        # 4) 无项目的发票不能挂附件；作废后不能再挂
        loose = self.post(
            'finance',
            'invoices/',
            {**base, 'invoice_number': 'LOOSE-1', 'partner': self.customer.pk},
            status=201,
        )
        self.post('finance', f'invoices/{loose["id"]}/attach/', {'document': own.pk}, status=400)
        self.post('finance', f'invoices/{inv["id"]}/void/', {'reason': '红冲重开'})
        self.post('finance', f'invoices/{inv["id"]}/attach/', {'document': own.pk}, status=409)

    def test_invoice_batch_import_preview_confirm_and_row_errors(self):
        from apps.business.services import transfers

        sale_id, project = self._create_signed_project('批量开票专机', '100000')
        sale_code = project.sale.code
        node = Entry.objects.get(project=project, title='预付款')
        columns = transfers.SCHEMAS['invoices'][1]

        def upload(rows, role='finance'):
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow([label for label, _ in columns])
            writer.writerows([[row.get(key, '') for _, key in columns] for row in rows])
            return self.clients[role].post(
                '/api/business/invoices/import-file/',
                {'file': SimpleUploadedFile('invoices.csv', stream.getvalue().encode('utf-8-sig'))},
                format='multipart',
            )

        # 模板与填写说明可下载；非财务不能导入
        self.assertEqual(self.clients['finance'].get('/api/business/invoices/import-template/').status_code, 200)
        schema = self.get('finance', 'invoices/import-schema/')
        self.assertEqual(schema['title'], '发票')
        self.assertIn('销项开票', next(c for c in schema['columns'] if c['key'] == 'direction')['options'])
        self.assertEqual(upload([], role='purchaser').status_code, 403)

        rows = [
            {
                'direction': '销项开票',
                'invoice_type': '增值税专票',
                'invoice_number': '00012345',
                'invoice_date': TODAY,
                'amount': '40000',
                'tax_rate': '13',
                'sale': sale_code,
                'entry': str(node.pk),
            },
            {
                'direction': '销项',
                'invoice_type': '增值税普票',
                'invoice_number': '00012346',
                'invoice_date': TODAY,
                'amount': '1000',
                'tax_rate': '0',
                'partner': self.customer.code,
                'note': '补开普票',
            },
        ]
        preview = upload(rows)
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertFalse(preview.data.get('errors'), preview.data)
        self.assertFalse(Invoice.objects.exists())  # 预览不落库
        done = self.post('finance', 'invoices/import-confirm/', {'token': preview.data['token']})
        self.assertEqual(done['count'], 2)
        first = Invoice.objects.get(invoice_number='00012345')
        self.assertEqual((first.entry_id, first.sale_id, first.project_id), (node.pk, sale_id, project.pk))
        self.assertEqual(first.tax_amount, Decimal('4601.77'))
        second = Invoice.objects.get(invoice_number='00012346')
        self.assertEqual(
            (second.invoice_type, second.partner_id, second.project_id), ('vat_normal', self.customer.pk, None)
        )

        # 已登记的发票号自动跳过；找不到销售单、缺少往来单位逐行提示，整批不保存
        bad = upload(
            [
                {**rows[0]},
                {
                    'direction': '销项开票',
                    'invoice_number': 'N-2',
                    'invoice_date': TODAY,
                    'amount': '10',
                    'sale': 'NO-SUCH',
                },
                {'direction': '销项开票', 'invoice_number': 'N-3', 'invoice_date': TODAY, 'amount': '10'},
            ]
        )
        self.assertEqual(bad.status_code, 200, bad.data)
        self.assertEqual(sorted(error['row'] for error in bad.data['errors']), [3, 4])
        self.assertEqual(Invoice.objects.count(), 2)

    def test_cockpit_employer_payroll_company_expenses_and_bank_matching(self):
        # 1. 员工薪资方案含企业社保/公积金 -> 算薪发薪 -> 银行代发核销
        self.post(
            'hr_admin',
            'hr-compensation/',
            {
                'employee': self.users['member'].pk,
                'base_salary': '10000',
                'position_allowance': '2000',
                'social_security_personal': '1000',
                'housing_fund_personal': '800',
                'social_security_company': '2500',
                'housing_fund_company': '800',
            },
        )
        month = TODAY[:7]
        att_period = HRAttendancePeriod.objects.create(
            month=month,
            status=HRAttendancePeriod.Status.LOCKED,
            locked_by=self.users['hr_admin'],
            locked_at=timezone.now(),
        )
        HRAttendanceRecord.objects.create(
            period=att_period,
            employee=self.users['member'],
            scheduled_days=Decimal('21.75'),
            actual_days=Decimal('21.75'),
            review_status=HRAttendanceRecord.ReviewStatus.RESOLVED,
        )
        gen = self.post('hr_admin', 'hr-payroll/generate/', {'month': month})
        item = HRPayrollItem.objects.get(period_id=gen['period']['id'], employee=self.users['member'])
        self.assertEqual(item.social_security_company, Decimal('2500.00'))
        self.assertEqual(item.housing_fund_company, Decimal('800.00'))
        self.assertEqual(item.employer_cost, item.gross_pay + Decimal('3300.00'))

        self.post('hr_admin', 'hr-payroll/submit/', {'month': month})
        self.post('finance', 'hr-payroll/finance-confirm/', {'month': month})
        self.post('admin', 'hr-payroll/approve-pay/', {'month': month}, status=403)
        self.post('general_manager', 'hr-payroll/approve-pay/', {'month': month})
        period = HRPayrollPeriod.objects.get(month=month)

        bank_pay = self.post(
            'finance',
            'bank-records/',
            {
                'amount': f'-{item.net_pay}',
                'date': TODAY,
                'account': '招行基本户',
                'reference': 'PAYROLL-2026-06',
                'counterparty': '代发工资专户',
                'reason': '代发6月工资',
            },
            status=201,
        )
        matched = self.post(
            'finance',
            f'bank-records/{bank_pay["id"]}/match-payroll/',
            {'payroll_period': period.pk, 'amount': str(item.net_pay), 'reason': '核销6月工资'},
        )
        bank_detail = self.get('finance', f'bank-records/{bank_pay["id"]}/')
        self.assertEqual(Decimal(bank_detail['remaining_amount']), Decimal('0.00'))
        self.assertIn(f'月度工资 · {month}', bank_detail['matches'][0]['payment__entry__title'])

        # 撤销非 payment 银行匹配
        self.post(
            'finance',
            f'bank-records/{bank_pay["id"]}/unmatch/',
            {'match': matched['id'], 'reason': '重核对'},
        )
        self.assertEqual(
            Decimal(self.get('finance', f'bank-records/{bank_pay["id"]}/')['remaining_amount']), item.net_pay
        )
        # 再次核销
        self.post(
            'finance',
            f'bank-records/{bank_pay["id"]}/match-payroll/',
            {'payroll_period': period.pk, 'amount': str(item.net_pay)},
        )

        # 2. 公司级运营费用 + 银行核销 + 取消拦截
        comp_exp = self.post(
            'finance',
            'company-expenses/',
            {
                'category': 'rent',
                'title': '6月厂房租金',
                'amount': '18000.00',
                'date': TODAY,
                'payee': '工业园物业',
            },
            status=201,
        )
        bank_rent = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '-18000.00',
                'date': TODAY,
                'account': '招行基本户',
                'reference': 'RENT-2026-06',
                'counterparty': '工业园物业',
            },
            status=201,
        )
        m_rent = self.post(
            'finance',
            f'bank-records/{bank_rent["id"]}/match-company-expense/',
            {'company_expense': comp_exp['id'], 'amount': '18000.00'},
        )
        # 已核销的公司费用不能取消
        self.post('finance', f'company-expenses/{comp_exp["id"]}/cancel/', {'reason': '误录'}, status=409)
        self.post('finance', f'bank-records/{bank_rent["id"]}/unmatch/', {'match': m_rent['id'], 'reason': '撤销'})
        self.post('finance', f'company-expenses/{comp_exp["id"]}/cancel/', {'reason': '误录'})
        # 重新录一笔有效公司费用供经营驾驶舱统计
        self.post(
            'finance',
            'company-expenses/',
            {'category': 'utilities', 'title': '6月水电费', 'amount': '4200.00', 'date': TODAY, 'payee': '供电局'},
            status=201,
        )
        # 社保扣款记成「税费社保」：单独返回，驾驶舱合计人工与费用时不与工资全口径重复相加
        self.post(
            'finance',
            'company-expenses/',
            {'category': 'tax_social', 'title': '6月社保', 'amount': '800.00', 'date': TODAY, 'payee': '社保中心'},
            status=201,
        )

        # 3. 经营驾驶舱 + 30/60/90 天资金预测 + 账龄 + 呆滞料金额
        _, project = self._create_signed_project('驾驶舱项目', '200000')
        report = self.get('admin', 'reports/')
        company_kpi = report['company']
        self.assertGreaterEqual(Decimal(company_kpi['backlog_amount']), Decimal('200000.00'))
        self.assertEqual(Decimal(company_kpi['ytd_company_expense']), Decimal('5000.00'))
        self.assertEqual(Decimal(company_kpi['ytd_company_tax_social']), Decimal('800.00'))
        self.assertEqual(Decimal(company_kpi['ytd_payroll_employer_cost']), item.employer_cost)
        self.assertEqual(len(company_kpi['monthly_trend']), 6)
        proj_row = next(r for r in report['results'] if r['id'] == project.pk)
        for field in ('gross_profit', 'gross_margin_pct', 'forecast_cost', 'projected_margin_pct', 'risk_level'):
            self.assertIn(field, proj_row)

        for view in ('cash30', 'cash60', 'cash90'):
            cash = self.get('admin', 'reports/', {'view': view})
            self.assertIn('summary', cash)
            self.assertEqual(
                Decimal(cash['summary']['payroll_outflow']),
                item.employer_cost * (1 if view == 'cash30' else 2 if view == 'cash60' else 3),
            )

        aging = self.get('admin', 'reports/', {'view': 'aging'})
        self.assertIn('summary', aging)
        self.assertIn('top_overdue_customers', aging['summary'])

    def test_expense_claim_sod_auto_posting_and_delivery_vs_service_cost_split(self):
        _, project = self._create_signed_project('报销与售后拆分项目', '100000')
        # 建一个交付物料成本 + 一个售后任务 + 两笔关联同一售后任务的报销（检验不撞 Entry.task OneToOne）
        self.post(
            'admin', 'stocks/opening/', {'item': self.item.pk, 'quantity': '10', 'unit_cost': '500', 'reason': '期初'}
        )
        stock = Stock.objects.get(item=self.item)
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {'expected_revision': self.bom_version(project.pk), 'lines': [{'item': self.item.pk, 'quantity': '4'}]},
        )
        # 交付领料 2 件 = 1000 元
        self.post('warehouse', 'stocks/issue/', {'project': project.pk, 'stock': stock.pk, 'quantity': '2'})
        # 售后任务 + 售后领料 1 件 = 500 元
        svc_task = Task.objects.create(
            project=project,
            kind='service',
            title='客户现场排查故障',
            assignee=self.users['member'],
            due_date=date.fromisoformat(TODAY),
        )
        self.post(
            'warehouse',
            'stocks/issue/',
            {'project': project.pk, 'stock': stock.pk, 'task': svc_task.pk, 'quantity': '1'},
        )
        # 员工提交两笔关联同一售后任务的报销 + 上传票据附件
        c1 = self.post(
            'member',
            'expense-claims/',
            {
                'category': 'service',
                'project': project.pk,
                'task': svc_task.pk,
                'expense_date': TODAY,
                'amount': '680.00',
                'title': '售后往返高铁票',
                'submit': True,
            },
            status=201,
        )
        self._upload('member', 'expense_claim', c1['id'], 'receipt', 'train-ticket.pdf')
        c2 = self.post(
            'member',
            'expense-claims/',
            {
                'category': 'service',
                'project': project.pk,
                'task': svc_task.pk,
                'expense_date': TODAY,
                'amount': '320.00',
                'title': '售后现场住宿',
                'submit': True,
            },
            status=201,
        )
        # 员工提交一笔公司日常报销（无项目）
        c3 = self.post(
            'member',
            'expense-claims/',
            {
                'category': 'office',
                'expense_date': TODAY,
                'amount': '150.00',
                'title': '采购打印纸',
                'submit': True,
            },
            status=201,
        )
        # 项目经理自己提交的报销不能自审
        pm_claim = self.post(
            'manager',
            'expense-claims/',
            {
                'category': 'travel',
                'project': project.pk,
                'expense_date': TODAY,
                'amount': '200.00',
                'title': '项目经理差旅',
                'submit': True,
            },
            status=201,
        )
        self.post('manager', f'expense-claims/{pm_claim["id"]}/approve/', {}, status=403)

        # 工作台对审批人展示待审报销
        wb_pm = self.get('manager', 'workbench/')
        self.assertIn('expense_claims', wb_pm)

        # 项目经理审批 c1/c2，财务审批 c3，财务核付全部三笔
        for cid in (c1['id'], c2['id']):
            self.post('manager', f'expense-claims/{cid}/approve/', {'note': '核对属实'})
            paid = self.post('finance', f'expense-claims/{cid}/pay/', {'pay_date': TODAY, 'method': 'bank'})
            self.assertEqual(paid['status'], 'paid')
            self.assertIsNotNone(paid['entry'])
        self.post('finance', f'expense-claims/{c3["id"]}/approve/', {'note': '同意'})
        paid3 = self.post('finance', f'expense-claims/{c3["id"]}/pay/', {'pay_date': TODAY})
        self.assertIsNotNone(paid3['company_expense'])
        self.assertTrue(CompanyExpense.objects.filter(pk=paid3['company_expense']).exists())

        # 核对交付成本 vs 质保/售后成本精确拆分
        cost = self.get('finance', f'projects/{project.pk}/cost/')
        self.assertEqual(Decimal(cost['delivery_total']), Decimal('1000.00'))
        self.assertEqual(Decimal(cost['service_materials']), Decimal('500.00'))
        self.assertEqual(Decimal(cost['service_expenses']), Decimal('1000.00'))
        self.assertEqual(Decimal(cost['service_total']), Decimal('1500.00'))
        self.assertEqual(Decimal(cost['total']), Decimal('2500.00'))

        analysis = self.get('finance', f'projects/{project.pk}/cost-analysis/')
        self.assertEqual(Decimal(analysis['service_total']), Decimal('1500.00'))
        self.assertEqual(Decimal(analysis['delivery_total']), Decimal('1000.00'))

        # 核付登错：撤销后费用不再计入成本，报销回到待核付，可退回修改或重新核付。
        for claim_id in (c2['id'], c3['id']):
            path = f'expense-claims/{claim_id}/'
            self.post('manager', path + 'unpay/', {'reason': '日期错'}, status=403)
            undone = self.post('finance', path + 'unpay/', {'reason': '日期错'})
            self.assertEqual(
                (undone['status'], undone['entry'], undone['company_expense'], undone['can_pay']),
                ('approved', None, None, True),
            )
            self.post('finance', path + 'unpay/', {'reason': '再撤'}, status=409)
        self.assertTrue(CompanyExpense.objects.get(pk=paid3['company_expense']).cancelled)
        cost = self.get('finance', f'projects/{project.pk}/cost/')
        self.assertLess(Decimal(cost['total']), Decimal('2500.00'))
        self.post('finance', f'expense-claims/{c2["id"]}/pay/', {'pay_date': TODAY, 'method': 'bank'})
        cost = self.get('finance', f'projects/{project.pk}/cost/')
        self.assertEqual(Decimal(cost['total']), Decimal('2500.00'))

    def test_physical_kitting_schedule_mismatch_stale_stock_and_batch_return(self):
        _, project = self._create_signed_project('齐套与批量退料项目', '80000')
        item2 = Item.objects.create(code='IT-P0-2', name='标准导轨', part_type='standard', unit='根')
        # 2 个物料，2 个装配单元；物料1需日期 TODAY+5，采购交期 TODAY+12 -> 交期冲突！
        req_date = (date.fromisoformat(TODAY) + timedelta(days=5)).isoformat()
        late_due = (date.fromisoformat(TODAY) + timedelta(days=12)).isoformat()
        self.post(
            'manager',
            f'projects/{project.pk}/revise-bom/',
            {
                'expected_revision': self.bom_version(project.pk),
                'lines': [
                    {'item': self.item.pk, 'quantity': '5', 'assembly_unit': '上料单元', 'required_date': req_date},
                    {'item': item2.pk, 'quantity': '2', 'assembly_unit': '机架单元', 'required_date': req_date},
                ],
            },
        )
        # 物料2已有现存合格库存 4 件 -> 物理齐套；物料1无现存，下采购单且交期晚于需求日期
        self.post('admin', 'stocks/opening/', {'item': item2.pk, 'quantity': '4', 'unit_cost': '200', 'reason': '期初'})
        po = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project.pk,
                'supplier': self.supplier.pk,
                'due_date': late_due,
                'lines': [{'item': self.item.pk, 'quantity': '5', 'unit_price': '100', 'due_date': late_due}],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{po["id"]}/submit/', {})
        self.post('manager', f'purchases/{po["id"]}/approve/', {})

        # 核对真实齐套率：50%（仅物料2物理在库，物料1在途不算齐套），且物料1标交期冲突
        dem = self.get('production_manager', f'projects/{project.pk}/demand/')
        self.assertEqual(dem['kitting']['kitting_pct'], 50.0)
        self.assertEqual(dem['kitting']['mismatch_lines'], 1)
        row1 = next(r for r in dem['lines'] if r['item'] == self.item.pk)
        self.assertFalse(row1['physical_ready'])
        self.assertTrue(row1['date_mismatch'])
        self.assertEqual(row1['promised_due_date'], late_due)

        # 物料跟踪支持 date_mismatch=true 筛选
        mt = self.get('production_manager', 'material-tracking/', {'project': project.pk, 'date_mismatch': 'true'})
        self.assertEqual(mt['count'], 1)
        self.assertTrue(mt['results'][0]['date_mismatch'])

        # 工作台展示 kitting_projects
        wb_prod = self.get('production_manager', 'workbench/')
        self.assertIn('kitting_projects', wb_prod)
        self.assertEqual(wb_prod['kitting_projects']['results'][0]['kitting_pct'], 50.0)

        # 到货入隔离待检（pending_quantity）：仍不算物理齐套，标记 quarantine
        line_id = PurchaseLine.objects.get(purchase_id=po['id']).pk
        self.post(
            'warehouse',
            f'purchases/{po["id"]}/receive/',
            {
                'location': '主仓',
                'new_location': True,
                'lines': [{'line': line_id, 'quantity': '0', 'pending_quantity': '5'}],
            },
        )
        dem_q = self.get('production_manager', f'projects/{project.pk}/demand/')
        self.assertEqual(dem_q['kitting']['kitting_pct'], 50.0)
        self.assertEqual(dem_q['kitting']['quarantine_lines'], 1)

        # 质检合格放行后：真实齐套率立即变 100%！
        self.post(
            'warehouse',
            f'purchases/{po["id"]}/quality-accept/',
            {'location': '主仓', 'lines': [{'line': line_id, 'quantity': '5'}], 'reason': 'IQC合格'},
        )
        dem_ok = self.get('production_manager', f'projects/{project.pk}/demand/')
        self.assertEqual(dem_ok['kitting']['kitting_pct'], 100.0)
        self.assertEqual(dem_ok['kitting']['mismatch_lines'], 0)

        # 开放给工程师与生产主管只读查库存 & 呆滞料（隐藏成本金额）
        old_time = timezone.now() - timedelta(days=120)
        st2 = Stock.objects.get(item=item2)
        Stock.objects.filter(pk=st2.pk).update(updated_at=old_time)
        with connection.cursor() as cursor:
            cursor.execute(
                f'UPDATE {connection.ops.quote_name(StockMove._meta.db_table)} SET created_at = %s WHERE stock_id = %s',
                [old_time, st2.pk],
            )

        eng_stocks = self.get('mechanical_engineer', 'stocks/')
        self.assertGreater(eng_stocks['count'], 0)
        self.assertNotIn('value', eng_stocks['results'][0])

        eng_stale = self.get('mechanical_engineer', 'stocks/stale/', {'days': '90'})
        self.assertEqual(eng_stale['count'], 1)
        self.assertNotIn('value', eng_stale['results'][0])
        self.assertNotIn('total_value', eng_stale)

        fin_stale = self.get('finance', 'stocks/stale/', {'days': '90'})
        self.assertEqual(fin_stale['count'], 1)
        self.assertEqual(fin_stale['results'][0]['value'], '800.00')
        self.assertEqual(fin_stale['total_value'], '800.00')

        # 批量退料：先领料 2 笔，再一次批量退回至指定库位
        st1 = Stock.objects.get(item=self.item)
        m1 = self.post('warehouse', 'stocks/issue/', {'project': project.pk, 'stock': st1.pk, 'quantity': '3'})
        m2 = self.post('warehouse', 'stocks/issue/', {'project': project.pk, 'stock': st2.pk, 'quantity': '2'})
        ret = self.post(
            'warehouse',
            'stocks/return-batch/',
            {
                'project': project.pk,
                'reason': '完工统一退余料',
                'lines': [
                    {'move': m1['id'], 'quantity': '1', 'location': '余料仓'},
                    {'move': m2['id'], 'quantity': '1'},
                ],
            },
        )
        self.assertEqual(ret['count'], 2)
        self.assertEqual(Stock.objects.get(item=self.item, location='余料仓').quantity, Decimal('1.000'))
        self.assertEqual(Stock.objects.get(pk=st2.pk).quantity, Decimal('3.000'))

    def test_module_purge_handles_p0_tables_and_cross_links(self):
        Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})
        sale_id, project = self._create_signed_project('清空验证P0项目', '50000')
        self.post(
            'finance',
            'invoices/',
            {
                'direction': 'output',
                'invoice_number': 'INV-PURGE-1',
                'invoice_date': TODAY,
                'amount': '50000.00',
                'sale': sale_id,
            },
            status=201,
        )
        claim = self.post(
            'member',
            'expense-claims/',
            {'category': 'office', 'expense_date': TODAY, 'amount': '99.00', 'title': '测试报销', 'submit': True},
            status=201,
        )
        self._upload('member', 'expense_claim', claim['id'], 'receipt', 'purge-ticket.pdf')
        self.post(
            'finance',
            'company-expenses/',
            {'category': 'other', 'title': '测试公司费用', 'amount': '500.00', 'date': TODAY},
            status=201,
        )

        # 单独清空 sales：解除发票的 sale_id 引用，发票记录保留
        sale_res = self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['sales'],
                'confirmed_modules': ['sales'],
                'reason': '测试清空销售',
                'confirm_text': '确认清空',
                'password': 'P0-Admin-Pass-2026!',
            },
        )
        self.assertGreaterEqual(sale_res['unlinked'].get('invoice_sales', 0), 1)
        self.assertEqual(Invoice.all_objects.count(), 1)
        self.assertIsNone(Invoice.objects.get().sale_id)

        # 单独清空 finance：清空发票、报销单及附件、公司费用
        self.post(
            'admin',
            'module-purge/',
            {
                'modules': ['finance'],
                'confirmed_modules': ['finance'],
                'reason': '测试清空财务',
                'confirm_text': '确认清空',
                'password': 'P0-Admin-Pass-2026!',
            },
        )
        self.assertEqual(Invoice.all_objects.count(), 0)
        self.assertEqual(ExpenseClaim.all_objects.count(), 0)
        self.assertEqual(CompanyExpense.all_objects.count(), 0)
        self.assertEqual(Document.all_objects.filter(expense_claim_id__isnull=False).count(), 0)
        self.assertEqual(BankMatch.all_objects.count(), 0)
        self.assertEqual(Entry.all_objects.count(), 0)
        # 锁账日期不阻断强制清空，且 Company 保留
        self.assertTrue(Company.objects.filter(pk=1).exists())


class PayrollRemittanceTests(BusinessFixtures, TestCase):
    """社保、公积金、个税代缴：关键词加金额给出核销建议，财务确认后按工资表该部分核销；实发工资余额不受影响。"""

    def setUp(self):
        self.setup_business()
        self.period = HRPayrollPeriod.objects.create(month='2026-05')
        force_status(self.period, HRPayrollPeriod.Status.PAID)
        for user, base in [(self.users['member'], '1000'), (self.users['purchaser'], '500')]:
            HRPayrollItem.objects.create(
                period=self.period,
                employee=user,
                net_pay=Decimal(base) * 8,
                social_security_personal=Decimal(base),
                social_security_company=Decimal(base) * 2,
                housing_fund_personal=Decimal(base) / 2,
                housing_fund_company=Decimal(base) / 2,
                income_tax=Decimal(base) / 10,
            )
        # 社保 1500 + 3000 = 4500；公积金 1500；个税 150；实发 12000

    def bank(self, amount, counterparty, reason, reference):
        return self.post(
            'finance',
            'bank-records/',
            {
                'amount': amount,
                'date': TODAY,
                'account': '招行基本户',
                'reference': reference,
                'counterparty': counterparty,
                'reason': reason,
            },
            status=201,
        )['id']

    def test_suggest_and_confirm_social_security_and_tax(self):
        social = self.bank('-4500.00', '某市社会保险事业管理中心', '5月社保', 'SS-1')
        tax = self.bank('-150.00', '国家税务总局某区税务局', '代扣个人所得税', 'TAX-1')
        wrong_amount = self.bank('-4400.00', '某市社会保险事业管理中心', '5月社保', 'SS-2')
        no_keyword = self.bank('-1500.00', '某某物业', '5月租金', 'RENT-1')
        found = self.get('finance', f'bank-records/suggestions/?ids={social},{tax},{wrong_amount},{no_keyword}')
        self.assertEqual(set(found), {str(social), str(tax)})
        self.assertEqual((found[str(social)]['action'], found[str(social)]['part']), ('payroll', 'social_security'))
        self.assertIn('社保', found[str(social)]['label'])
        self.assertIn('含「社保」', found[str(social)]['basis'])
        self.assertEqual(found[str(tax)]['part'], 'income_tax')

        result = self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [social, tax]})
        self.assertEqual(result['count'], 2, result)
        parts = dict(BankMatch.objects.filter(payroll_period=self.period).values_list('payroll_part', 'amount'))
        self.assertEqual(parts, {'social_security': Decimal('4500.00'), 'income_tax': Decimal('150.00')})
        detail = self.get('finance', f'bank-records/{social}/')
        self.assertEqual(Decimal(detail['remaining_amount']), Decimal('0.00'))
        self.assertIn('社保代缴', detail['matches'][0]['payment__entry__title'])

        paid = {row['id']: row for row in self.get('finance', 'hr-payroll/?scope=paid')['results']}[self.period.pk]
        self.assertEqual(paid['bank_unmatched'], '12000.00')  # 实发工资余额不受代缴核销影响
        self.assertEqual(paid['remittances']['social_security']['unmatched'], '0.00')
        self.assertEqual(
            paid['remittances']['housing_fund'], {'label': '公积金', 'total': '1500.00', 'unmatched': '1500.00'}
        )
        # 已核销的部分不再给建议
        again = self.bank('-4500.00', '某市社会保险事业管理中心', '补缴社保', 'SS-3')
        self.assertEqual(self.get('finance', f'bank-records/suggestions/?ids={again}'), {})

    def test_manual_match_by_part_capped_and_keywords_configurable(self):
        fund = self.bank('-2000.00', '住房公积金管理中心', '5月缴存', 'HF-1')
        over = self.clients['finance'].post(
            f'/api/business/bank-records/{fund}/match-payroll/',
            {'payroll_period': self.period.pk, 'part': 'housing_fund', 'amount': '1600.00'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='hf-over',
        )
        self.assertEqual(over.status_code, 409, over.data)
        self.assertIn('未核销公积金余额（剩余 1500.00 元）', str(over.data))
        bad = self.clients['finance'].post(
            f'/api/business/bank-records/{fund}/match-payroll/',
            {'payroll_period': self.period.pk, 'part': 'pension', 'amount': '100.00'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='hf-bad',
        )
        self.assertEqual(bad.status_code, 400, bad.data)
        # 关键词留空即不给该类建议；可用顿号分隔填写
        exact = self.bank('-1500.00', '住房公积金管理中心', '5月缴存', 'HF-2')
        self.assertIn(str(exact), self.get('finance', f'bank-records/suggestions/?ids={exact}'))
        current = self.get('admin', 'procurement-rules/')
        payload = {
            key: current[key]
            for key in (
                'second_approval_amount',
                'invoice_match',
                'invoice_tolerance',
                'reserve_lead_days',
                'payment_separation_amount',
            )
        }
        saved = self.post(
            'admin',
            'procurement-rules/',
            {**payload, 'remittance_keywords': {'social_security': '社保、医保', 'housing_fund': '', 'income_tax': []}},
        )
        self.assertEqual(
            saved['remittance_keywords'], {'social_security': ['社保', '医保'], 'housing_fund': [], 'income_tax': []}
        )
        self.assertEqual(self.get('finance', f'bank-records/suggestions/?ids={exact}'), {})
