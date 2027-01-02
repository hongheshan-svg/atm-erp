import csv
import io
import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase
from openpyxl import Workbook, load_workbook

from apps.business.models import AcceptanceBill, BillMatch, Entry, Payment, Project
from apps.business.services import banking, bills_import, transfers
from apps.core.api import Conflict

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today

BANK_RAW_HEADERS = [
    '票据包号码',
    '子票区间',
    '机构名称',
    '账号',
    '票据种类',
    '交易金额（元）',
    '交易对手名称',
    '票据到期日',
    '票据出票日期',
    '出票人账号',
    '出票人全称',
    '出票人开户行行号',
    '承兑行/人全称',
    '承兑行/人账号',
    '承兑行/人开户行号',
    '收款人账号',
    '收款人全称',
    '收款人开户行行号',
    '交易日期',
    '操作类型',
    '业务类型',
    '处理结果',
    '备注',
    '操作',
    '是否自动签收',
    '票据历史状态',
]


def _csv_upload(headers, rows, filename='bills.csv', encoding='utf-8-sig'):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return SimpleUploadedFile(filename, buf.getvalue().encode(encoding), content_type='text/csv')


def _xlsx_upload(headers, rows, filename='bills.xlsx'):
    wb = Workbook()
    ws = wb.active
    ws.title = '数据'
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile(
        filename,
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


def enable_bill_account():
    from apps.business.models import BankAccount
    from apps.core.models import Company

    row = _bank_raw_row()
    Company.objects.update_or_create(pk=1, defaults={'name': row[2]})
    return BankAccount.objects.update_or_create(account=row[3], defaults={'is_active': True})[0]


def _bank_raw_row(
    *,
    bill_no='531065300001720250425001576422',
    sub_range='49500001-58700000',
    bill_type='银承',
    amount='92000.00',
    counterparty='福州世昌汽车部件有限公司',
    maturity_date='2026-10-25',
    issue_date='2026-04-25',
    trade_date=TODAY,
    op_type='签收',
    biz_type='背书转让',
    result='票交所处理成功',
    note='3月货款',
    op_action='同意签收',
    acceptor='上海浦东发展银行股份有限公司重庆大渡口支行',
):
    return [
        bill_no,
        sub_range,
        '深圳市奥特迈智能装备有限公司',
        '4000091109100670379',
        bill_type,
        amount,
        counterparty,
        maturity_date,
        issue_date,
        '83010078801100003850',
        '重庆长安凯程汽车科技有限公司',
        '310653000017',
        acceptor,
        '0',
        '310653000156',
        '0409031009221006689',
        '河北长安汽车有限公司',
        '102135111391',
        trade_date,
        op_type,
        biz_type,
        result,
        note,
        op_action,
        '否',
        '已收票可流通',
    ]


class AcceptanceBillTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today(TODAY))

    def _preview(self, role, upload, expected=200):
        response = self.clients[role].post(
            '/api/business/acceptance-bills/import-file/',
            {'file': upload},
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def _confirm(self, role, token, expected=200):
        response = self.clients[role].post(
            '/api/business/acceptance-bills/import-confirm/',
            {'token': token},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def _make_project_with_receivable(self, amount='150000.00'):
        sale = self.post(
            'sales_manager',
            'sales/',
            {
                'name': '承兑测试专机',
                'customer': self.customer.pk,
                'manager': self.users['sales_manager'].pk,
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
                'members': [self.users['member'].pk],
                'milestones': [{'title': '验收款', 'amount': amount, 'due_date': TODAY}],
            },
        )
        project_id = signed['project']
        entry = Entry.objects.get(project_id=project_id, kind='receivable')
        return project_id, entry

    def _make_confirmed_payable(self, project_id, amount='50000.00'):
        self.post(
            'manager',
            f'projects/{project_id}/revise-bom/',
            {'expected_revision': self.bom_version(project_id), 'lines': [{'item': self.item.pk, 'quantity': '1'}]},
        )
        po = self.post(
            'purchaser',
            'purchases/',
            {
                'project': project_id,
                'supplier': self.supplier.pk,
                'due_date': TODAY,
                'lines': [{'item': self.item.pk, 'quantity': '1', 'unit_price': amount}],
            },
            status=201,
        )
        self.post('purchaser', f'purchases/{po["id"]}/submit/', {})
        self.post('manager', f'purchases/{po["id"]}/approve/', {})
        po_detail = self.clients['warehouse'].get(f'/api/business/purchases/{po["id"]}/').data
        line_id = po_detail['lines'][0]['id']
        self.post(
            'warehouse',
            f'purchases/{po["id"]}/receive/',
            {'received_date': TODAY, 'lines': [{'line': line_id, 'quantity': '1'}]},
        )
        entry = Entry.objects.get(purchase_id=po['id'], kind='payable')
        rec = self.post(
            'purchase_manager',
            'reconciliations/',
            {
                'entry': entry.pk,
                'kind': 'settlement',
                'counterparty_balance': amount,
                'approved_amount': amount,
                'reason': '对账',
            },
            status=201,
        )
        self.post('finance', f'reconciliations/{rec["id"]}/confirm/', {'reason': '确认'})
        return entry, rec['id']

    def _bill(self, direction, amount, counterparty, **extra):
        return self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': direction,
                'bill_no': uuid.uuid4().hex[:30],
                'amount': amount,
                'trade_date': TODAY,
                'counterparty': counterparty,
                **extra,
            },
            status=201,
        )['id']

    def _suggestion(self, bill_id):
        return self.get('finance', 'acceptance-bills/suggestions/', {'ids': str(bill_id)}).get(str(bill_id))

    def test_historical_endorsement_keeps_total_and_caps_each_sub_bill(self):
        first = self._bill('in', '60', '甲', bill_no='B2026', sub_range='1')
        other = self._bill('in', '40', '甲', bill_no='B2026', sub_range='2')
        out = self._bill('out', '50', '乙', bill_no='B2026', sub_range='A')
        url = f'acceptance-bills/{first}/'
        before = self.get('finance', 'acceptance-bills/summary/')
        self.assertEqual(self.get('finance', url + 'endorse/')['rows'][0]['id'], out)
        data = {'outgoing': out, 'reason': '旧背书回单'}
        self.post('finance', f'acceptance-bills/{other}/endorse/', data, status=409)
        self.post('finance', url + 'endorse/', data)
        self.post('finance', url + 'endorse/', data, status=409)
        self.assertEqual(before, self.get('finance', 'acceptance-bills/summary/'))
        self.assertEqual(Decimal(self.get('finance', url + 'redeem/')['available']), 10)
        self.post(
            'finance',
            url + 'endorse/',
            {'trade_date': TODAY, 'amount': '11', 'counterparty': '丙', 'reason': '超单票上限'},
            status=409,
        )
        self.post('finance', url + 'void/', {'reason': '误作废'}, status=409)

    def test_redemption_and_endorsement_do_not_repeat_customer_cash(self):
        from apps.business.models import BankRecord

        bill = self._bill('in', '100', '甲', maturity_date=TODAY)
        bank = BankRecord.objects.create(
            date=TODAY, amount='100', account='公司', reference='银行凭证', reason='托收', counterparty='承兑行'
        )
        url = f'acceptance-bills/{bill}/'
        endorsement = {'trade_date': TODAY, 'amount': '40', 'counterparty': '乙', 'reason': '历史背书'}
        self.post('finance', url + 'endorse/', endorsement)
        data = {'amount': '60', 'bank': bank.pk, 'reason': '银行兑付回单'}
        self.post('warehouse', url + 'redeem/', data, status=403)
        self.post('finance', url + 'redeem/', {**data, 'amount': '61'}, status=409)
        match = self.post('finance', url + 'redeem/', data)['id']
        self.post('finance', url + 'redeem/', data, status=409)
        self.post('finance', url + 'endorse/', endorsement, status=409)
        self.assertEqual(self.get('finance', 'acceptance-bills/summary/')['on_hand_total'], '0.00')
        self.assertEqual(self.get('finance', url)['redemptions'][0]['reference'], '银行凭证')
        bank.refresh_from_db()
        self.assertEqual(banking.remaining(bank), 40)
        self.assertEqual(self.get('finance', url)['remaining_amount'], '100.00')
        self.post('finance', f'bank-records/{bank.pk}/unmatch/', {'match': match, 'reason': '撤销误配'})
        self.assertEqual(self.get('finance', 'acceptance-bills/summary/')['on_hand_total'], '60.00')
        self.assertEqual(banking.remaining(bank), 100)
        self.assertFalse(Payment.objects.exists())

    def test_bills_are_matched_to_receivable_and_purchase_then_confirmed(self):
        project_id, entry = self._make_project_with_receivable('150000.00')
        _, rec_id = self._make_confirmed_payable(project_id, '50000.00')
        sale_code = Project.objects.get(pk=project_id).sale.code
        received = self._bill('in', '150000', self.customer.name)
        paid = self._bill('out', '50000', self.supplier.name)
        partial = self._bill('in', '1000', self.customer.name)
        unknown = self._bill('in', '150000', '陌生单位')
        # 登记时只对上唯一项目的自动标项目，不动款项。
        self.assertEqual(
            set(AcceptanceBill.objects.filter(project_id=project_id).values_list('pk', flat=True)),
            {received, paid, partial},
        )
        found = self._suggestion(received)
        self.assertEqual((found['action'], found['target']), ('allocate', entry.pk))
        self.assertIn(sale_code, found['label'])
        found = self._suggestion(paid)
        self.assertEqual((found['action'], found['target']), ('batch', rec_id))
        self.assertIn('采购单', found['label'])
        self.assertEqual(self._suggestion(partial)['action'], '')
        self.assertIsNone(self._suggestion(unknown))
        listed = self.get('finance', 'acceptance-bills/', {'state': 'suggested'})['results']
        self.assertEqual({row['id'] for row in listed}, {received, paid, partial})

        self.post('purchaser', 'acceptance-bills/confirm-suggestions/', {'ids': [received]}, status=403)
        result = self.post(
            'finance', 'acceptance-bills/confirm-suggestions/', {'ids': [received, paid, partial, unknown]}
        )
        self.assertEqual(result['count'], 2, result)
        self.assertEqual({row['id'] for row in result['failed']}, {partial, unknown})
        self.assertEqual(BillMatch.objects.count(), 2)
        self.assertEqual(Payment.objects.get(entry=entry).amount, Decimal('150000'))
        self.assertIsNone(self._suggestion(received))

    def test_bill_with_registered_payment_is_matched_not_claimed_again(self):
        _, entry = self._make_project_with_receivable('150000.00')
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {
                'amount': '20000',
                'date': TODAY,
                'reason': '先登记',
                'method': 'bank_acceptance',
                'reference': 'DUP-BILL-1',
            },
        )
        bill_id = self._bill('in', '20000', '背书人甲', bill_no='DUP-BILL-1')
        self.assertEqual(self._suggestion(bill_id)['action'], 'match')
        self.assertEqual(self.post('finance', 'acceptance-bills/confirm-suggestions/', {'ids': [bill_id]})['count'], 1)
        self.assertEqual(Payment.objects.count(), 1)

    def _pay(self, entry, amount, status=200, **extra):
        body = {'amount': amount, 'date': TODAY, 'method': 'bank_acceptance', **extra}
        return self.post('finance', f'entries/{entry.pk}/pay/', body, status=status)

    def test_bank_and_bill_payments_require_their_identity(self):
        _, entry = self._make_project_with_receivable('1000.00')
        for method in ('bank_acceptance', 'commercial_acceptance'):
            self.assertIn('票据号码', str(self._pay(entry, '100', 400, method=method)))
        self.assertIn('本方账户', str(self._pay(entry, '100', 400, method='bank', reference='R1')))
        self.assertIn('银行流水号', str(self._pay(entry, '100', 400, method='bank', account='A1')))
        self._pay(entry, '100', method='bank', account='A1', reference='R1')
        self._pay(entry, '100', method='cash')
        self.assertEqual(Payment.objects.count(), 2)

    def test_claim_is_blocked_while_the_same_bill_is_registered_manually(self):
        _, entry = self._make_project_with_receivable('1000.00')
        # 账户、银承 / 商承选得不同，仍按票据号码认出是同一张。
        payment = self._pay(entry, '300', reference='DUP-2', account='别的账户', method='commercial_acceptance')
        bill_id = self._bill('in', '500', '背书人', bill_no='DUP-2', sub_range='1-500', account='本方账户')
        claim = {'entry': entry.pk, 'amount': '300'}
        detail = self.post('finance', f'acceptance-bills/{bill_id}/allocate/', claim, status=409)
        self.assertIn('匹配已有收付款', str(detail))
        self.assertEqual(Payment.objects.count(), 1)
        self.post('finance', f'payments/{payment["id"]}/reverse/', {'date': TODAY, 'reason': '登记错'})
        self.post('finance', f'acceptance-bills/{bill_id}/allocate/', claim)
        # 票据余额 200：认领后再手工登记同一张票，只能登记剩下的部分，且同一款项不能登记两次。
        self.assertIn('只剩 200.00', str(self._pay(entry, '300', 409, reference='DUP-2')))
        self._pay(entry, '200', reference='DUP-2:1-500')
        self.assertIn('请核对是否重复登记', str(self._pay(entry, '100', 409, reference='DUP-2')))

    def test_batch_settlement_is_blocked_while_the_same_bill_is_registered_manually(self):
        project_id, _ = self._make_project_with_receivable()
        entry, rec_id = self._make_confirmed_payable(project_id, '500.00')
        payment = self._pay(entry, '200', reference='OUT-1', reconciliation=rec_id)
        bill_id = self._bill('out', '500', self.supplier.name, bill_no='OUT-1')
        path, items = f'acceptance-bills/{bill_id}/batch-match/', [{'reconciliation': rec_id, 'amount': '300'}]
        self.assertIn('手工登记过', str(self.post('finance', path, {'items': items}, status=409)))
        self.post('finance', f'acceptance-bills/{bill_id}/match/', {'payment': payment['id']})
        self.post('finance', path, {'items': items})
        self.assertEqual(BillMatch.objects.count(), 2)

    def test_permissions_restrict_bills_to_finance_and_admin(self):
        for role in ('member', 'sales_manager', 'manager', 'purchaser', 'warehouse'):
            self.assertEqual(self.clients[role].get('/api/business/acceptance-bills/').status_code, 403)
            self.assertEqual(self.clients[role].get('/api/business/acceptance-bills/import-schema/').status_code, 403)
        self.assertEqual(self.clients['finance'].get('/api/business/acceptance-bills/').status_code, 200)
        self.assertEqual(self.clients['admin'].get('/api/business/acceptance-bills/').status_code, 200)

    def test_template_download_and_standard_import_supports_bank_and_commercial_bills(self):
        schema = self.clients['finance'].get('/api/business/acceptance-bills/import-schema/')
        self.assertEqual(schema.status_code, 200)
        self.assertEqual([c['label'] for c in schema.data['columns']], bills_import.STANDARD_HEADERS)

        xlsx_resp = self.clients['finance'].get(
            '/api/business/acceptance-bills/import-template/', {'file_format': 'xlsx'}
        )
        self.assertEqual(xlsx_resp.status_code, 200)
        book = load_workbook(io.BytesIO(xlsx_resp.content))
        self.assertEqual(book.sheetnames, ['数据', '填写说明'])
        self.assertEqual([cell.value for cell in book['数据'][1]], bills_import.STANDARD_HEADERS)
        book.close()

        html_resp = self.clients['finance'].get(
            '/api/business/acceptance-bills/import-template/', {'file_format': 'html'}
        )
        self.assertEqual(html_resp.status_code, 200)
        self.assertContains(html_resp, '承兑汇票导入模板填写说明')

        project_id, _ = self._make_project_with_receivable()
        project_code = self.clients['finance'].get(f'/api/business/projects/{project_id}/').data['code']
        rows = [
            [
                '银行承兑',
                '收票',
                '531065300001720250425001576422',
                '49500001-58700000',
                '92000.00',
                TODAY,
                '福州世昌汽车部件有限公司',
                '2026-04-25',
                '2026-10-25',
                '重庆长安凯程汽车科技有限公司',
                '上海浦东发展银行股份有限公司重庆大渡口支行',
                '河北长安汽车有限公司',
                '4000091109100670379',
                '背书转让',
                project_code,
                '一期款',
            ],
            [
                '商业承兑',
                '付票',
                '631065300001720250425001999999',
                '1-1000000',
                '10000.00',
                TODAY,
                '深圳市逸鑫精密科技有限公司',
                '2026-04-25',
                '2026-10-25',
                '某核心企业有限公司',
                '某核心企业有限公司',
                '深圳市奥特迈智能装备有限公司',
                '4000091109100670379',
                '背书转让',
                '',
                '供应商货款',
            ],
        ]
        preview = self._preview('finance', _xlsx_upload(bills_import.STANDARD_HEADERS, rows))
        self.assertTrue(preview['can_import'])
        self.assertEqual(preview['summary']['mode'], 'template')
        self.assertEqual(preview['summary']['income_count'], 1)
        self.assertEqual(preview['summary']['expense_count'], 1)
        self.assertEqual(preview['summary']['bank_bill_count'], 1)
        self.assertEqual(preview['summary']['commercial_bill_count'], 1)

        committed = self._confirm('finance', preview['token'])
        self.assertEqual(committed['count'], 2)
        self.assertEqual(committed['skipped'], 0)
        self.assertEqual(AcceptanceBill.objects.filter(bill_type='bank_acceptance', direction='in').count(), 1)
        self.assertEqual(AcceptanceBill.objects.filter(bill_type='commercial_acceptance', direction='out').count(), 1)

        # Re-uploading same file skips existing cleanly without error.
        second_preview = self._preview('finance', _xlsx_upload(bills_import.STANDARD_HEADERS, rows))
        self.assertTrue(second_preview['can_import'])
        self.assertEqual(second_preview['summary']['skipped_existing'], 2)
        second_commit = self._confirm('finance', second_preview['token'])
        self.assertEqual(second_commit['count'], 0)
        self.assertEqual(second_commit['skipped_existing'], 2)
        self.assertEqual(AcceptanceBill.objects.count(), 2)

    def test_bank_raw_export_skips_failed_and_rejected_and_allows_same_bill_in_and_out(self):
        # Incoming bank export (GB18030 CSV, matching real bank export encoding)
        in_rows = [
            _bank_raw_row(
                bill_no='531065300001720250425001576422',
                sub_range='38000001-49500000',
                bill_type='银承',
                amount='115000.00',
                counterparty='福州世昌汽车部件有限公司',
                op_type='签收',
                result='票交所处理成功',
                op_action='同意签收',
            ),
            _bank_raw_row(
                bill_no='630945200002420250529001631036',
                sub_range='1-4980000',
                bill_type='商承',
                amount='49800.00',
                counterparty='河北世昌汽车部件股份有限公司',
                op_type='签收',
                result='票交所处理成功',
                op_action='同意签收',
                acceptor='一汽解放青岛汽车有限公司',
            ),
        ]
        in_preview = self._preview('finance', _csv_upload(BANK_RAW_HEADERS, in_rows, 'icbc_in.csv', encoding='gb18030'))
        self.assertTrue(in_preview['can_import'])
        self.assertEqual(in_preview['summary']['mode'], 'bank_raw')
        self.assertEqual(in_preview['summary']['income_count'], 2)
        self.assertEqual(in_preview['summary']['bank_bill_count'], 1)
        self.assertEqual(in_preview['summary']['commercial_bill_count'], 1)
        in_commit = self._confirm('finance', in_preview['token'])
        self.assertEqual(in_commit['count'], 2)

        # Outgoing bank export: includes the SAME (bill_no, sub_range) endorsed out,
        # plus failed / rejected / non-settlement rows that MUST be auto-skipped!
        out_rows = [
            _bank_raw_row(
                bill_no='531065300001720250425001576422',
                sub_range='38000001-49500000',
                bill_type='银承',
                amount='115000.00',
                counterparty='上海维誉自动化设备有限公司',
                op_type='申请',
                result='票交所处理成功，对方同意签收',
                op_action='同意签收',
                note='货款',
            ),
            _bank_raw_row(
                bill_no='531633100009120250310101430255',
                sub_range='60736021-62448420',
                bill_type='银承',
                amount='17124.00',
                counterparty='上海依创工贸有限公司',
                op_type='申请',
                result='票交所处理失败',
                op_action='',
                note='货款',
            ),
            _bank_raw_row(
                bill_no='531334500130920250508000857158',
                sub_range='193225517-196532599',
                bill_type='银承',
                amount='33070.83',
                counterparty='广州华思电气设备有限公司',
                op_type='申请',
                result='票交所处理成功，对方拒绝签收',
                op_action='拒绝签收',
                note='',
            ),
            _bank_raw_row(
                bill_no='531334500130920250508000857158',
                sub_range='193225517-196532599',
                bill_type='银承',
                amount='33070.83',
                counterparty='东莞市精亿精密工业有限公司',
                op_type='申请',
                result='票交所处理成功，对方同意签收',
                op_action='同意签收',
                note='12月货款',
            ),
            _bank_raw_row(
                bill_no='531342407200420241127003718693',
                sub_range='42514286-43826285',
                bill_type='银承',
                amount='13120.00',
                counterparty='九江银行营业部',
                op_type='申请',
                biz_type='提示付款',
                result='票交所处理成功',
                op_action='同意签收',
            ),
        ]
        out_preview = self._preview('finance', _csv_upload(BANK_RAW_HEADERS, out_rows, 'icbc_out.csv'))
        self.assertTrue(out_preview['can_import'])
        self.assertEqual(out_preview['summary']['expense_count'], 2)
        self.assertEqual(out_preview['summary']['skipped_invalid'], 3)
        statuses = [r['status'] for r in out_preview['rows']]
        self.assertEqual(statuses[0], '可导入')
        self.assertIn('票交所处理失败', statuses[1])
        self.assertIn('对方拒绝签收', statuses[2])
        self.assertEqual(statuses[3], '可导入')
        self.assertIn('提示付款', statuses[4])

        out_commit = self._confirm('finance', out_preview['token'])
        self.assertEqual(out_commit['count'], 2)
        self.assertEqual(out_commit['skipped_invalid'], 3)
        # Total: 2 incoming + 2 effective outgoing = 4 bills.
        self.assertEqual(AcceptanceBill.objects.count(), 4)
        self.assertEqual(
            AcceptanceBill.objects.filter(
                bill_no='531065300001720250425001576422', sub_range='38000001-49500000'
            ).count(),
            2,
        )

    def test_scientific_notation_rejected_and_wrong_template_returns_hint(self):
        bad_row = _bank_raw_row(bill_no='5.31065E+29')
        preview = self._preview('finance', _csv_upload(BANK_RAW_HEADERS, [bad_row], 'mangled.csv'))
        self.assertFalse(preview['can_import'])
        self.assertIn('科学计数法', preview['errors'][0]['message'])

        wrong_headers = [label for label, _ in transfers.SCHEMAS['projects'][1]]
        wrong_resp = self._preview('finance', _csv_upload(wrong_headers, [['P1']], 'projects.csv'), expected=400)
        self.assertEqual(wrong_resp['template_hint']['code'], 'projects')

    def test_bill_allocate_batch_match_manual_match_and_unmatch_flow(self):
        project_id, receivable = self._make_project_with_receivable('120000.00')
        payable_entry, rec_id = self._make_confirmed_payable(project_id, '40000.00')

        # 1. Manual create incoming commercial acceptance bill & allocate to receivable
        in_bill = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'commercial_acceptance',
                'direction': 'in',
                'bill_no': '630000000000000000000000000001',
                'sub_range': '1-6000000',
                'amount': '60000.00',
                'trade_date': TODAY,
                'issue_date': TODAY,
                'maturity_date': '2026-12-31',
                'counterparty': self.customer.name,
                'acceptor': self.customer.name,
                'account': '4000091109100670379',
            },
            status=201,
        )
        alloc = self.post(
            'finance',
            f'acceptance-bills/{in_bill["id"]}/allocate/',
            {'entry': receivable.pk, 'amount': '60000.00', 'reason': '客户商票回款'},
        )
        match_obj = BillMatch.objects.get(pk=alloc['id'])
        payment = match_obj.payment
        self.assertEqual(payment.method, 'commercial_acceptance')
        self.assertEqual(payment.reference, '630000000000000000000000000001:1-6000000')
        self.assertEqual(payment.amount, Decimal('60000.00'))

        # Payment cannot be reversed while actively matched to an acceptance bill
        rev_blocked = self.post(
            'finance', f'payments/{payment.pk}/reverse/', {'date': TODAY, 'reason': '误录'}, status=409
        )
        self.assertIn('承兑汇票', str(rev_blocked))

        # Payment list exposes bill_matched=True
        pay_list = self.clients['finance'].get('/api/business/payments/', {'entry': receivable.pk}).data['results']
        self.assertTrue(pay_list[0]['bill_matched'])

        # Unmatch restores bill remaining amount and allows payment reversal
        self.post(
            'finance',
            f'acceptance-bills/{in_bill["id"]}/unmatch/',
            {'match': match_obj.pk, 'reason': '改配其他项目'},
        )
        bill_detail = self.clients['finance'].get(f'/api/business/acceptance-bills/{in_bill["id"]}/').data
        self.assertEqual(bill_detail['remaining_amount'], '60000.00')
        self.post('finance', f'payments/{payment.pk}/reverse/', {'date': TODAY, 'reason': '重录'})

        # 2. Outgoing bank acceptance bill -> batch-match confirmed payable reconciliation
        out_bill = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'out',
                'bill_no': '530000000000000000000000000002',
                'sub_range': '1-4000000',
                'amount': '40000.00',
                'trade_date': TODAY,
                'counterparty': self.supplier.name,
                'account': '4000091109100670379',
            },
            status=201,
        )
        batch_res = self.post(
            'finance',
            f'acceptance-bills/{out_bill["id"]}/batch-match/',
            {'items': [{'reconciliation': rec_id, 'amount': '40000.00'}], 'reason': '银承背书付货款'},
        )
        self.assertEqual(batch_res['count'], 1)
        out_pay = Payment.objects.get(entry=payable_entry)
        self.assertEqual(out_pay.method, 'bank_acceptance')
        self.assertEqual(out_pay.amount, Decimal('40000.00'))

        # 3. Manual payment with bank_acceptance + match to another bill (and reject wrong method)
        manual_pay = self.post(
            'finance',
            f'entries/{receivable.pk}/pay/',
            {
                'amount': '30000.00',
                'date': TODAY,
                'method': 'bank_acceptance',
                'account': '4000091109100670379',
                'reference': '530000000000000000000000000003',
                'reason': '手工银承收款',
            },
        )
        # Wrong method (commercial bill vs bank_acceptance payment) -> 409
        self.post(
            'finance',
            f'acceptance-bills/{in_bill["id"]}/match/',
            {'payment': manual_pay['id']},
            status=409,
        )
        # Matching bank_acceptance bill -> 200
        bank_in = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '530000000000000000000000000003',
                'amount': '30000.00',
                'trade_date': TODAY,
                'counterparty': self.customer.name,
                'account': '4000091109100670379',
            },
            status=201,
        )
        self.post('finance', f'acceptance-bills/{bank_in["id"]}/match/', {'payment': manual_pay['id']})
        detail = self.clients['finance'].get(f'/api/business/acceptance-bills/{bank_in["id"]}/').data
        self.assertEqual(detail['remaining_amount'], '0.00')

        # 4. Set project & void untouched bill
        self.post('finance', f'acceptance-bills/{in_bill["id"]}/set-project/', {'project': project_id})
        self.post('finance', f'acceptance-bills/{in_bill["id"]}/void/', {'reason': '重复登记'})
        voided = self.clients['finance'].get(f'/api/business/acceptance-bills/{in_bill["id"]}/').data
        self.assertEqual(voided['void_reason'], '重复登记')
        self.assertEqual(voided['remaining_amount'], '0.00')

    def test_manual_expense_and_payments_import_accept_bill_methods(self):
        project_id, receivable = self._make_project_with_receivable('20000.00')
        # Paid expense with bank_acceptance
        self.post(
            'finance',
            'entries/expense/',
            {
                'project': project_id,
                'title': '外协加工费',
                'amount': '5000.00',
                'due_date': TODAY,
                'paid': True,
                'method': 'bank_acceptance',
            },
            status=201,
        )
        self.assertTrue(Payment.objects.filter(entry__project_id=project_id, method='bank_acceptance').exists())

        # Standard payments import supports 商业承兑 / 银承
        pay_headers = [label for label, _ in transfers.SCHEMAS['payments'][1]]
        pay_row = {
            '款项ID': str(receivable.pk),
            '金额': '8000.00',
            '日期': TODAY,
            '说明': '商承回款',
            '结算方式': '商业承兑',
            '账户标识': '4000091109100670379',
            '银行流水号': '631065300001720250425001111111',
            '凭证ID': '',
            '对账单ID': '',
        }
        upload = _csv_upload(pay_headers, [[pay_row[h] for h in pay_headers]], 'payments.csv')
        prev = self.clients['finance'].post(
            '/api/business/payments/import-file/',
            {'file': upload},
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(prev.status_code, 200, prev.data)
        self.assertTrue(prev.data['can_import'])
        conf = self.clients['finance'].post(
            '/api/business/payments/import-confirm/',
            {'token': prev.data['token']},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(conf.status_code, 200, conf.data)
        self.assertTrue(Payment.objects.filter(entry=receivable, method='commercial_acceptance').exists())

    def test_voucher_export_uses_bill_receivable_and_bill_payable_accounts(self):
        project_id, receivable = self._make_project_with_receivable('100000.00')
        project2_id, _ = self._make_project_with_receivable('50000.00')
        _, rec_endorse = self._make_confirmed_payable(project_id, '30000.00')
        payable_issue, rec_issue = self._make_confirmed_payable(project2_id, '20000.00')

        # 1. 收票认领应收 -> 借 1121 应收票据 / 贷 1122 应收账款
        in_bill = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000001',
                'amount': '50000.00',
                'trade_date': TODAY,
                'counterparty': self.customer.name,
                'business_type': '背书',
            },
            status=201,
        )
        self.post(
            'finance',
            f'acceptance-bills/{in_bill["id"]}/allocate/',
            {'entry': receivable.pk, 'amount': '50000.00', 'reason': '银承收款'},
        )

        # 2. 背书付票核销应付 -> 借 2202 应付账款 / 贷 1121 应收票据
        out_endorse = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'out',
                'bill_no': '539000000000000000000000000001',
                'sub_range': '1-3000000',
                'amount': '30000.00',
                'trade_date': TODAY,
                'counterparty': self.supplier.name,
                'business_type': '背书',
            },
            status=201,
        )
        self.post(
            'finance',
            f'acceptance-bills/{out_endorse["id"]}/batch-match/',
            {'items': [{'reconciliation': rec_endorse, 'amount': '30000.00'}], 'reason': '背书付货款'},
        )

        # 3. 手工/开票方式银行承兑付款 -> 借 2202 应付账款 / 贷 2201 应付票据
        self.post(
            'finance',
            f'entries/{payable_issue.pk}/pay/',
            {
                'amount': '20000.00',
                'date': TODAY,
                'method': 'bank_acceptance',
                'reference': 'ISSUE-1',
                'reconciliation': rec_issue,
                'reason': '开具银承付货款',
            },
        )

        # 科目映射接口暴露 1121 与 2201
        acc_resp = self.clients['finance'].get('/api/business/vouchers/accounts/')
        self.assertEqual(acc_resp.status_code, 200)
        acc_by_key = {row['key']: row for row in acc_resp.data}
        self.assertEqual(acc_by_key['bill_receivable']['code'], '1121')
        self.assertEqual(acc_by_key['bill_payable']['code'], '2201')

        # 预览凭证明细
        preview = self.clients['finance'].get('/api/business/vouchers/', {'start': TODAY, 'end': TODAY})
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['unbalanced'], 0)
        all_lines = [line for voucher in preview.data['vouchers'] for line in voucher['lines']]
        # 收票认领应收 -> 借 1121 50000，贷 1122 50000
        self.assertTrue(any(line['account_code'] == '1121' and line['debit'] == '50000.00' for line in all_lines))
        self.assertTrue(any(line['account_code'] == '1122' and line['credit'] == '50000.00' for line in all_lines))
        # 背书付票核销应付 -> 贷 1121 30000；开票/手工银承付款 -> 贷 2201 20000
        self.assertTrue(any(line['account_code'] == '1121' and line['credit'] == '30000.00' for line in all_lines))
        self.assertTrue(any(line['account_code'] == '2201' and line['credit'] == '20000.00' for line in all_lines))

    def test_project_close_blocked_by_open_bill_until_matched_or_voided(self):
        project_id, receivable = self._make_project_with_receivable('50000.00')
        project = Project.objects.get(pk=project_id)

        bill = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000010',
                'amount': '50000.00',
                'trade_date': TODAY,
                'counterparty': self.customer.name,
                'project': project_id,
            },
            status=201,
        )

        # 未核销的项目票据阻止结项（只读检查与加锁检查均报错）
        with self.assertRaises(Conflict) as ctx:
            banking.check_close(project, lock=False)
        self.assertIn('承兑汇票', str(ctx.exception))
        with transaction.atomic(), self.assertRaises(Conflict):
            banking.check_close(project, lock=True)

        # 全额认领后允许结项
        self.post(
            'finance',
            f'acceptance-bills/{bill["id"]}/allocate/',
            {'entry': receivable.pk, 'amount': '50000.00', 'reason': '全额认领'},
        )
        with transaction.atomic():
            banking.check_close(project, lock=True)

    def test_data_checks_and_workbench_cover_open_bills_and_avoid_duplicate_false_positive(self):
        project_id, receivable = self._make_project_with_receivable('100000.00')
        bill1 = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000021',
                'amount': '20000.00',
                'trade_date': TODAY,
                'counterparty': self.customer.name,
                'account': '4000091109100670379',
            },
            status=201,
        )
        bill2 = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'commercial_acceptance',
                'direction': 'out',
                'bill_no': '639000000000000000000000000022',
                'amount': '15000.00',
                'trade_date': TODAY,
                'counterparty': self.supplier.name,
                'account': '4000091109100670379',
            },
            status=201,
        )

        # 工作台：财务看到 acceptance_bills 待办 2 条，普通成员看不到
        wb_fin = self.clients['finance'].get('/api/business/workbench/')
        self.assertEqual(wb_fin.status_code, 200)
        self.assertEqual(wb_fin.data['acceptance_bills']['count'], 2)
        wb_mem = self.clients['member'].get('/api/business/workbench/')
        self.assertNotIn('acceptance_bills', wb_mem.data)

        # 数据核对（管理员只读）：unmatched-bills 返回 2 条未核销票据
        checks = self.clients['admin'].get('/api/business/data-checks/', {'category': 'unmatched-bills'})
        self.assertEqual(checks.status_code, 200)
        by_key = {item['key']: item for item in checks.data['categories']}
        self.assertIn('unmatched-bills', by_key)
        self.assertEqual(by_key['unmatched-bills']['count'], 2)
        self.assertEqual(len(checks.data['results']), 2)
        self.assertTrue(
            checks.data['results'][0]['path'].startswith('/finance?section=bills&resource=acceptance-bills')
        )

        # 通过两笔不同票据向同一应收在同日认领相同金额 -> 均已 BillMatch 核销，不应触发 duplicate-payments 误报
        bill3 = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000023',
                'amount': '20000.00',
                'trade_date': TODAY,
                'counterparty': self.customer.name,
                'account': '4000091109100670379',
            },
            status=201,
        )
        self.post(
            'finance',
            f'acceptance-bills/{bill1["id"]}/allocate/',
            {'entry': receivable.pk, 'amount': '20000.00', 'reason': '第一张票'},
        )
        self.post(
            'finance',
            f'acceptance-bills/{bill3["id"]}/allocate/',
            {'entry': receivable.pk, 'amount': '20000.00', 'reason': '第二张票'},
        )
        checks_after = self.clients['admin'].get('/api/business/data-checks/', {'category': 'unmatched-bills'})
        after_by_key = {item['key']: item for item in checks_after.data['categories']}
        self.assertEqual(after_by_key['unmatched-bills']['count'], 1)
        self.assertEqual(checks_after.data['results'][0]['record_id'], bill2['id'])
        self.assertEqual(after_by_key['duplicate-payments']['count'], 0)

    def test_bill_pool_summary_and_cashflow_forecast_maturity_inflows(self):
        base = date.fromisoformat(TODAY)
        in_10d = (base + timedelta(days=10)).isoformat()
        in_20d = (base + timedelta(days=20)).isoformat()
        past_5d = (base - timedelta(days=5)).isoformat()

        # 票据包 A：银承收票 100000，其中 40000 已背书支付 -> 在手 60000，10 天后到期（确定回款）
        self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000031',
                'sub_range': '1-10000000',
                'amount': '100000.00',
                'trade_date': TODAY,
                'maturity_date': in_10d,
                'counterparty': self.customer.name,
                'acceptor': '工商银行',
            },
            status=201,
        )
        self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'out',
                'bill_no': '539000000000000000000000000031',
                'sub_range': '1-4000000',
                'amount': '40000.00',
                'trade_date': TODAY,
                'maturity_date': in_10d,
                'counterparty': self.supplier.name,
            },
            status=201,
        )
        # 票据包 B：商承收票 50000，20 天后到期（待触发预计回款）
        self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'commercial_acceptance',
                'direction': 'in',
                'bill_no': '639000000000000000000000000032',
                'amount': '50000.00',
                'trade_date': TODAY,
                'maturity_date': in_20d,
                'counterparty': self.customer.name,
                'acceptor': '一汽解放',
            },
            status=201,
        )
        # 票据包 C：银承收票 20000，5 天前已到期但未见付票/托收 -> 计入 matured_on_hand，不重复计入未来周
        self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000033',
                'amount': '20000.00',
                'trade_date': TODAY,
                'maturity_date': past_5d,
                'counterparty': self.customer.name,
            },
            status=201,
        )
        # 票据包 D：仅有一笔历史老票背书付票 30000（无收票记录）-> 在手池按 0 截断，不产生负数
        self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'out',
                'bill_no': '539000000000000000000000000034',
                'amount': '30000.00',
                'trade_date': TODAY,
                'counterparty': self.supplier.name,
            },
            status=201,
        )

        # 1. 验证在手票据池汇总接口
        summary = self.clients['finance'].get('/api/business/acceptance-bills/summary/')
        self.assertEqual(summary.status_code, 200, summary.data)
        self.assertEqual(summary.data['in_total'], '170000.00')
        self.assertEqual(summary.data['out_total'], '70000.00')
        self.assertEqual(summary.data['on_hand_total'], '130000.00')
        self.assertEqual(summary.data['on_hand_bank'], '80000.00')
        self.assertEqual(summary.data['on_hand_commercial'], '50000.00')
        self.assertEqual(summary.data['on_hand_count'], 3)
        self.assertEqual(summary.data['expiring_30d'], '110000.00')
        self.assertEqual(summary.data['matured_on_hand'], '20000.00')

        # 2. 验证现金流预测纳入到期票据托收流入
        cf = self.clients['finance'].get('/api/business/entries/cashflow-forecast/', {'horizon': 30})
        self.assertEqual(cf.status_code, 200, cf.data)
        self.assertEqual(cf.data['on_hand_bills']['total'], '130000.00')
        self.assertEqual(cf.data['on_hand_bills']['bank'], '80000.00')
        self.assertEqual(cf.data['on_hand_bills']['commercial'], '50000.00')
        self.assertEqual(cf.data['on_hand_bills']['matured'], '20000.00')
        self.assertEqual(cf.data['on_hand_bills']['in_horizon'], '110000.00')
        self.assertEqual(cf.data['summary']['confirmed_inflow'], '60000.00')
        self.assertEqual(cf.data['summary']['pending_inflow'], '50000.00')
        all_items = [item for week in cf.data['weeks'] for item in week['items']]
        kinds = {item['kind']: item['amount'] for item in all_items}
        self.assertEqual(kinds.get('bill_maturity_bank'), '60000.00')
        self.assertEqual(kinds.get('bill_maturity_commercial'), '50000.00')

    def test_bill_auto_apply_and_allocate_multi(self):
        project = self.active_project()
        e1 = Entry.objects.create(
            project=project,
            kind='receivable',
            title='一期票据款',
            amount=Decimal('1200.00'),
            due_date=date.fromisoformat(TODAY),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        e2 = Entry.objects.create(
            project=project,
            kind='receivable',
            title='二期票据款',
            amount=Decimal('1800.00'),
            due_date=date.fromisoformat(TODAY),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        bill_multi = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'bank_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000088',
                'amount': '3000.00',
                'trade_date': TODAY,
                'counterparty': self.customer.name,
            },
            status=201,
        )
        # 人工撤销过核销的票据应被自动匹配跳过
        e3 = Entry.objects.create(
            project=project,
            kind='receivable',
            title='三期票据款',
            amount=Decimal('900.00'),
            due_date=date.fromisoformat(TODAY),
            created_by=self.users['finance'],
            updated_by=self.users['finance'],
        )
        bill_reverted = self.post(
            'finance',
            'acceptance-bills/',
            {
                'bill_type': 'commercial_acceptance',
                'direction': 'in',
                'bill_no': '539000000000000000000000000089',
                'amount': '900.00',
                'trade_date': TODAY,
                'counterparty': self.customer.name,
            },
            status=201,
        )
        alloc = self.post(
            'finance',
            f'acceptance-bills/{bill_reverted["id"]}/allocate/',
            {'entry': e3.pk, 'amount': '900.00', 'reason': '手工认领'},
        )
        self.post(
            'finance',
            f'acceptance-bills/{bill_reverted["id"]}/unmatch/',
            {'match': alloc['id'], 'reason': '人工撤销'},
        )

        # 非财务岗位拒绝访问
        self.assertEqual(self.clients['purchaser'].get('/api/business/acceptance-bills/auto-apply/').status_code, 403)
        self.post('purchaser', 'acceptance-bills/auto-apply/', {}, status=403)

        preview = self.clients['finance'].get('/api/business/acceptance-bills/auto-apply/')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['ready_count'], 1)
        self.assertEqual(preview.data['manual_count'], 1)
        self.assertEqual(preview.data['ready'][0]['action'], 'allocate_multi')

        res = self.post('finance', 'acceptance-bills/auto-apply/', {})
        self.assertEqual(res['count'], 1)
        self.assertEqual(res['done'][0]['id'], bill_multi['id'])
        self.assertEqual(Payment.objects.filter(entry=e1).count(), 1)
        self.assertEqual(Payment.objects.filter(entry=e2).count(), 1)
        self.assertEqual(BillMatch.objects.filter(bill_id=bill_reverted['id'], reversal_of__isnull=True).count(), 1)
