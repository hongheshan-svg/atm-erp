import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier

from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from openpyxl import Workbook, load_workbook

from apps.business.models import BankMatch, BankRecord, Payment
from apps.business.services import bank_import, finance
from apps.core.models import ActionReceipt, AuditLog, Company

from .test_commercial_chain import BusinessFixtures

# A matched record without import evidence inside the locked period stays as recorded (contract: locked raw records).
LOCKED_SKIP = '已登记（锁账期内保留原记录，跳过）'


def file(rows=None, name='bank.xlsx', missing=False, income='100.00'):
    book = Workbook()
    sheet = book.active
    rows = rows or [
        ['[HISTORYDETAIL]'],
        bank_import.ICBC,
        [
            '000000000',
            '001234567890',
            '2026-01-01 12:00:00',
            '贷',
            '' if missing else '客户',
            '',
            '货款',
            '',
            '',
            '业务发生账号:123456789012',
            income,
            '',
            '',
            '1000.00',
        ],
        [
            '000000000',
            '009876543210',
            '2026-01-02 12:00:00',
            '借',
            '员工',
            '',
            '备用金',
            '',
            '',
            '',
            '',
            '20.00',
            '',
            '980.00',
        ],
    ]
    for row in rows:
        sheet.append(row)
    stream = io.BytesIO()
    book.save(stream)
    return SimpleUploadedFile(name, stream.getvalue())


def reexport(stamp='2026-1-1 12:00:00', *, duplicate=False, missing=False):
    book = load_workbook(file(missing=missing))
    sheet = book.active
    if duplicate:
        sheet.append([cell.value for cell in sheet[3]])
        sheet['C5'] = stamp
    else:
        sheet['C3'] = stamp
        sheet['K3'] = '100.000'
        sheet['N3'] = '1,000.0'
    stream = io.BytesIO()
    book.save(stream)
    book.close()
    return SimpleUploadedFile('重新导出.xlsx', stream.getvalue())


def huaxia(core='000123'):
    rows = [
        ['账号：', '123456789012'],
        ['币种：', '人民币'],
        [],
        [],
        [],
        ['收入总金额：', '100', '收入总笔数：', '1'],
        ['支出总金额：', '0', '支出总笔数：', '0'],
        bank_import.HXB,
        ['1', '2026-01-01', '12:00:00', '', '100', '1000', '001234567890', '客户', '银行', core, '货款'],
    ]
    return file(rows, name='华夏.xlsx')


def legacy_fingerprint(account, value, source):
    identity = [
        source['bank'],
        account,
        source['timestamp'],
        str(value),
        source['balance'],
        source['counterparty_account'],
        source['original_reference'],
    ]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


class BankImportTests(BusinessFixtures, TestCase):
    def setUp(self):
        self.setup_business()

    def preview(self, upload=None, role='finance', status=200):
        result = self.clients[role].post(
            '/api/business/bank-records/import-file/', {'file': upload or file()}, format='multipart'
        )
        self.assertEqual(result.status_code, status, result.data)
        return result.data

    def confirm(self, token, role='finance', status=200):
        return self.post(role, 'bank-records/import-confirm/', {'token': token}, status=status)

    def test_native_preview_commit_repeat_and_reexport(self):
        preview = self.preview()
        self.assertEqual(BankRecord.objects.count(), 0)
        self.assertEqual(preview['summary']['income'], '100.00')
        self.assertEqual(preview['summary']['expense'], '20.00')
        self.assertTrue(preview['can_import'])
        self.assertEqual(
            [column['label'] for column in preview['columns']],
            ['银行日期', '账户', '流水号 / 导入标识', '对方户名', '收入 / 支出', '说明'],
        )
        self.assertEqual(preview['row_count'], 2)
        self.assertEqual(preview['rows'][1]['data']['amount'], '-20.00')
        self.assertEqual(self.confirm(preview['token']), {'count': 2, 'skipped': 0})
        self.assertEqual(self.confirm(preview['token']), {'count': 2, 'skipped': 0})
        # New filename, preview and user still deduplicate by transaction, not batch nonce.
        another = self.preview(file(name='renamed.xlsx'), role='admin')
        self.assertEqual(self.confirm(another['token'], role='admin'), {'count': 0, 'skipped': 2})
        self.assertEqual(BankRecord.objects.count(), 2)
        self.assertEqual(Payment.objects.count(), 0)
        self.assertEqual(BankRecord.objects.first().source['original_reference'], '000000000')
        self.assertEqual(len(set(BankRecord.objects.values_list('reference', flat=True))), 2)

    def test_import_registers_account_with_bank_detected_from_file_format(self):
        from apps.business.models import BankAccount

        self.confirm(self.preview()['token'])
        account = BankAccount.objects.get(account=BankRecord.objects.first().account)
        self.assertEqual(account.bank, 'ICBC')
        rows = self.clients['finance'].get('/api/business/bank-records/').data['results']
        self.assertTrue(all(row['bank_label'] == '中国工商银行' for row in rows))
        self.assertTrue(rows[0]['account_label'].startswith('中国工商银行 ****'))

    def test_bank_accounts_map_numbers_to_banks_and_guess_personal_card_heads(self):
        from apps.business.bank_codes import guess_bank
        from apps.business.models import BankAccount

        self.assertEqual(guess_bank('6222 0212 3456 7890 123'), 'ICBC')
        self.assertEqual(guess_bank('6214180000000000'), 'NBCB')
        # 对公账号没有统一卡头，不猜。
        self.assertEqual(guess_bank('1234500000000001'), '')
        self.post('finance', 'bank-accounts/', {'account': '1234500000000001'}, status=400)
        self.post('finance', 'bank-accounts/', {'account': '12345', 'bank': 'HZB'}, status=400)
        self.post('purchaser', 'bank-accounts/', {'account': '1234500000000001', 'bank': 'HZB'}, status=403)
        created = self.post(
            'finance',
            'bank-accounts/',
            {'account': '1234 5000 0000 0001', 'bank': 'HZB', 'alias': '一般户'},
            status=201,
        )
        self.assertEqual(BankAccount.objects.get(pk=created['id']).account, '1234500000000001')
        card = self.post('finance', 'bank-accounts/', {'account': '6222021234567890123'}, status=201)
        self.assertEqual(BankAccount.objects.get(pk=card['id']).bank, 'ICBC')
        self.post('finance', 'bank-accounts/', {'account': '1234500000000001', 'bank': 'HZB'}, status=400)
        listed = self.clients['finance'].get('/api/business/bank-accounts/').data['results']
        self.assertIn('杭州银行 一般户 ****0001', [row['label'] for row in listed])
        # 手工登记新账号的流水：自动补一条账户，开户行待补，补上后流水按账号显示开户行。
        self.post(
            'finance',
            'bank-records/',
            {'amount': '10', 'date': '2026-09-01', 'account': '9988776655', 'reference': 'M-1', 'counterparty': '甲'},
            status=201,
        )
        pending = BankAccount.objects.get(account='9988776655')
        self.assertEqual(pending.bank, '')
        row = self.clients['finance'].get('/api/business/bank-records/?account=9988776655').data['results'][0]
        self.assertEqual(row['account_label'], '开户行待补 ****6655')
        response = self.clients['finance'].patch(
            f'/api/business/bank-accounts/{pending.pk}/',
            {'bank': 'HXB', 'alias': '基本户'},
            format='json',
            HTTP_IDEMPOTENCY_KEY='bank-account-edit',
        )
        self.assertEqual(response.status_code, 200, response.data)
        row = self.clients['finance'].get('/api/business/bank-records/?account=9988776655').data['results'][0]
        self.assertEqual((row['bank_label'], row['account_label']), ('华夏银行', '华夏银行 基本户 ****6655'))

    def test_equivalent_timestamp_and_money_reexport_cannot_create_second_payment(self):
        self.confirm(self.preview()['token'])
        repeated = self.preview(reexport())
        self.assertTrue(repeated['can_import'], repeated['errors'])
        self.assertTrue(all(row['status'] == '已导入（跳过）' for row in repeated['rows']))
        self.assertEqual(self.confirm(repeated['token']), {'count': 0, 'skipped': 2})
        self.assertEqual(BankRecord.objects.count(), 2)
        bank = BankRecord.objects.get(amount='100')
        entry = self.active_project().entries.get(kind='receivable')
        balance = finance.balance(entry)
        payload = {'entry': entry.pk, 'amount': '100', 'reason': '认领原始银行收入'}
        self.post('finance', f'bank-records/{bank.pk}/allocate/', payload)
        counts = (
            Payment.objects.count(),
            BankMatch.objects.count(),
            ActionReceipt.objects.count(),
            AuditLog.objects.count(),
        )
        self.post('finance', f'bank-records/{bank.pk}/allocate/', payload, status=409)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(BankMatch.objects.count(), 1)
        self.assertEqual(finance.balance(entry), balance - 100)
        self.assertEqual(
            (
                Payment.objects.count(),
                BankMatch.objects.count(),
                ActionReceipt.objects.count(),
                AuditLog.objects.count(),
            ),
            counts,
        )

    def test_historical_raw_timestamp_fingerprint_is_recognized_without_changing_locked_evidence(self):
        self.confirm(self.preview(reexport(missing=True))['token'])
        bank = BankRecord.objects.get(amount='100')
        self.post('finance', f'bank-records/{bank.pk}/review/', {'counterparty': '已核实客户', 'reason': '核实旧流水'})
        entry = self.active_project().entries.get(kind='receivable')
        self.post(
            'finance',
            f'bank-records/{bank.pk}/allocate/',
            {'entry': entry.pk, 'amount': '100', 'reason': '原记录已认领'},
        )
        source = bank.source
        legacy = legacy_fingerprint(bank.account, bank.amount, source)
        legacy_reference = f'IMPORT-ICBC-{legacy[:40]}'
        # Represent a pre-upgrade row whose fingerprint included the original date formatting.
        BankRecord.objects.filter(pk=bank.pk).update(import_fingerprint=legacy, reference=legacy_reference)
        self.lock_history()
        preview = self.preview(file(missing=True))
        self.assertTrue(preview['can_import'], preview['errors'])
        self.assertEqual(self.confirm(preview['token']), {'count': 0, 'skipped': 2})
        self.assertEqual(BankRecord.objects.count(), 2)
        bank.refresh_from_db()
        self.assertEqual((bank.import_fingerprint, bank.reference, bank.source), (legacy, legacy_reference, source))
        self.assertEqual(bank.counterparty, '已核实客户')
        self.assertFalse(bank.needs_review)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(BankMatch.objects.get().bank_id, bank.pk)

    def test_equivalent_timestamp_rows_in_one_file_reject_whole_batch(self):
        preview = self.preview(reexport(duplicate=True))
        self.assertFalse(preview['can_import'])
        self.assertIsNone(preview['token'])
        self.assertIn('文件内有完全重复的交易', str(preview['errors']))
        self.assertFalse(BankRecord.objects.exists())

    def test_missing_historical_evidence_and_ambiguous_matches_block_import(self):
        self.confirm(self.preview()['token'])
        bank = BankRecord.objects.get(amount='100')
        source = bank.source
        BankRecord.objects.filter(pk=bank.pk).update(source={})
        preview = self.preview(reexport())
        self.assertFalse(preview['can_import'])
        self.assertIsNone(preview['token'])
        self.assertIn('原始证据不足', str(preview['errors']))
        BankRecord.objects.filter(pk=bank.pk).update(source=source)
        source = {**source, 'timestamp': '2026-1-1 12:00:00'}
        old = legacy_fingerprint(bank.account, bank.amount, source)
        BankRecord.objects.create(
            account=bank.account,
            date=bank.date,
            amount=bank.amount,
            counterparty=bank.counterparty,
            reference=f'IMPORT-ICBC-{old[:40]}',
            import_fingerprint=old,
            source=source,
            reason='模拟升级前重复记录',
        )
        preview = self.preview(reexport())
        self.assertFalse(preview['can_import'])
        self.assertIsNone(preview['token'])
        self.assertIn('存在多条相同交易', str(preview['errors']))
        self.assertEqual(BankRecord.objects.count(), 3)
        self.assertFalse(Payment.objects.exists())

    def test_old_unfinished_token_normalizes_inside_execute_and_completed_payload_stays_stable(self):
        def old_token():
            batch = signing.loads(self.preview(reexport())['token'], salt='bank-import')
            for row in batch['records']:
                old = legacy_fingerprint(row['data']['account'], row['data']['amount'], row['source'])
                row['fingerprint'] = old
                row['data']['reference'] = f'IMPORT-ICBC-{old[:40]}'
            return signing.dumps(batch, salt='bank-import', compress=True), batch

        token, batch = old_token()
        pending, _ = old_token()
        self.assertEqual(self.confirm(token), {'count': 2, 'skipped': 0})
        canonical = self.preview()['rows'][0]['fingerprint']
        bank = BankRecord.objects.get(amount='100')
        self.assertEqual(bank.import_fingerprint, canonical)
        self.assertEqual(bank.reference, f'IMPORT-ICBC-{canonical[:40]}')
        receipt = ActionReceipt.objects.get(key='bank-import-batch:' + batch['nonce'])
        encoded = json.dumps(batch, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        self.assertEqual(receipt.fingerprint, hashlib.sha256(encoded.encode()).hexdigest())
        self.lock_history()
        self.assertEqual(self.confirm(pending), {'count': 0, 'skipped': 2})
        self.assertEqual(self.confirm(token), {'count': 2, 'skipped': 0})
        self.assertEqual(BankRecord.objects.count(), 2)

    def test_different_transaction_time_balance_account_or_original_reference_is_not_collapsed(self):
        self.confirm(self.preview()['token'])
        for cell, value in [
            ('C3', '2026-01-01 12:00:01'),
            ('N3', '1000.01'),
            ('B3', '001234567891'),
            ('A3', '000000001'),
        ]:
            with self.subTest(cell=cell):
                book = load_workbook(file())
                book.active[cell] = value
                stream = io.BytesIO()
                book.save(stream)
                book.close()
                preview = self.preview(SimpleUploadedFile('不同交易.xlsx', stream.getvalue()))
                self.assertTrue(preview['can_import'], preview['errors'])
                self.assertEqual(self.confirm(preview['token']), {'count': 1, 'skipped': 1})
        self.assertEqual(BankRecord.objects.count(), 6)

    def test_missing_name_preserved_and_review_required(self):
        preview = self.preview(file(missing=True))
        self.confirm(preview['token'])
        bank = BankRecord.objects.get(needs_review=True)
        self.assertEqual(bank.source['counterparty'], '')
        from apps.business.services.banking import check_review
        from apps.core.api import Conflict

        with self.assertRaises(Conflict):
            check_review(bank)
        self.post('finance', f'bank-records/{bank.pk}/review/', {'counterparty': '核实客户', 'reason': '银行回单核对'})
        bank.refresh_from_db()
        self.assertFalse(bank.needs_review)
        self.assertEqual(bank.source['counterparty'], '')
        self.assertTrue(AuditLog.objects.filter(operation='bank.review').exists())
        self.confirm(self.preview(file(missing=True))['token'])
        bank.refresh_from_db()
        self.assertEqual(bank.counterparty, '核实客户')
        self.assertFalse(bank.needs_review)

    def test_legacy_import_is_enriched_without_duplicate_money(self):
        preview = self.preview()
        record = preview['rows'][0]
        self.post('finance', 'bank-records/', {**record['data'], 'reference': record['legacy_reference']}, status=201)
        self.assertEqual(self.confirm(preview['token']), {'count': 1, 'skipped': 1})
        self.assertEqual(BankRecord.objects.count(), 2)
        self.assertEqual(BankRecord.objects.filter(import_fingerprint__isnull=True).count(), 0)

    def manual(self, reference, amount='100.00'):
        data = {
            'amount': amount,
            'date': '2026-01-01',
            'account': '123456789012',
            'reference': reference,
            'counterparty': '客户',
            'reason': '先手工登记到账',
        }
        return self.post('finance', 'bank-records/', data, status=201)['id']

    def test_manual_record_with_same_bank_reference_is_the_imported_transaction(self):
        bank = self.manual('000123')
        preview = self.preview(huaxia())
        self.assertTrue(preview['can_import'], preview['errors'])
        self.assertEqual(preview['rows'][0]['status'], '已导入（跳过）')
        self.assertEqual(self.confirm(preview['token']), {'count': 0, 'skipped': 1})
        record = BankRecord.objects.get()
        self.assertEqual(record.pk, bank)
        self.assertEqual(record.source['original_reference'], '000123')
        again = self.preview(huaxia())
        self.assertEqual(self.confirm(again['token']), {'count': 0, 'skipped': 1})
        self.assertEqual(BankRecord.objects.count(), 1)
        self.post('finance', f'bank-records/{bank}/void/', {'reason': '测试同号不同金额'})
        self.manual('000123', amount='90.00')
        changed = self.preview(huaxia())
        self.assertFalse(changed['can_import'])
        self.assertIn('日期或金额不同', str(changed['errors']))

    def test_manual_record_without_comparable_reference_blocks_import_until_voided(self):
        # ICBC voucher numbers are shared by rows, so the manual reference cannot identify the transfer.
        bank = self.manual('000000000')
        preview = self.preview()
        self.assertFalse(preview['can_import'])
        self.assertIsNone(preview['token'])
        self.assertEqual([error['row'] for error in preview['errors']], [3])
        self.assertIn(f'手工银行记录 ID {bank}', preview['errors'][0]['message'])
        self.assertIn('疑似同一笔', preview['errors'][0]['message'])
        self.assertIn('作废误录的手工记录', preview['errors'][0]['message'])
        self.post('finance', f'bank-records/{bank}/void/', {'reason': '与银行导入重复'})
        preview = self.preview()
        self.assertTrue(preview['can_import'], preview['errors'])
        self.assertEqual(self.confirm(preview['token']), {'count': 2, 'skipped': 0})
        self.assertEqual(BankRecord.objects.filter(void_reason='').count(), 2)

    def test_manual_suspect_added_after_preview_blocks_confirmation_without_side_effects(self):
        preview = self.preview()
        self.manual('客户转账')
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        self.assertIn('疑似同一笔', str(self.confirm(preview['token'], status=400)))
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)

    def test_huaxia_manual_record_with_different_reference_is_a_different_transfer(self):
        self.manual('000999')
        preview = self.preview(huaxia())
        self.assertTrue(preview['can_import'], preview['errors'])
        self.assertEqual(self.confirm(preview['token']), {'count': 1, 'skipped': 0})
        self.assertEqual(BankRecord.objects.count(), 2)

    def remove(self, bank):
        self.post('admin', 'record-deletions/', {'resource': 'bank-records', 'ids': [bank], 'reason': '整理列表'})

    def listed(self, role='finance'):
        return {row['id'] for row in self.get(role, 'bank-records/', {'page_size': 100})['results']}

    def test_admin_deleted_record_is_flagged_and_skipped_while_active_duplicate_is_unchanged(self):
        self.confirm(self.preview()['token'])
        active, deleted = BankRecord.objects.get(amount='100'), BankRecord.objects.get(amount='-20')
        # Bank records are ledger rows: an administrator can only delete them once they are ended (voided here).
        self.post('finance', f'bank-records/{deleted.pk}/void/', {'reason': '误作废后整理'})
        self.remove(deleted.pk)
        self.assertEqual(self.listed(), {active.pk})
        before = (BankRecord.objects.count(), AuditLog.objects.filter(operation='record.delete').count())
        preview = self.preview(file(name='再次下载.xlsx'))
        self.assertTrue(preview['can_import'], preview['errors'])
        self.assertEqual([row['status'] for row in preview['rows']], ['已导入（跳过）', bank_import.DELETED_SKIP])
        self.assertEqual([notice['row'] for notice in preview['notices']], [4])
        notice = preview['notices'][0]['message']
        for fragment in [
            '第 4 行',
            f'记录 ID {deleted.pk}',
            deleted.reference,
            '管理员删除',
            '不会重复导入',
            '已删除记录',
        ]:
            self.assertIn(fragment, notice)
        # Only the record's own identifiers; never another record's amount or counterparty.
        self.assertNotIn('20.00', notice)
        self.assertNotIn('员工', notice)
        result = self.confirm(preview['token'])
        self.assertEqual(result, {'count': 0, 'skipped': 2})
        self.assertEqual(self.confirm(preview['token']), result)
        self.assertEqual(
            (BankRecord.objects.count(), AuditLog.objects.filter(operation='record.delete').count()), before
        )
        self.assertEqual(self.listed(), {active.pk})

    def test_admin_deleted_manual_record_flag_stays_within_finance_scope(self):
        bank = self.manual('000123')
        entry = self.active_project().entries.get(kind='receivable')
        self.post('finance', f'bank-records/{bank}/allocate/', {'entry': entry.pk, 'amount': '100', 'reason': '认领'})
        self.remove(bank)
        preview = self.preview(huaxia())
        self.assertEqual(preview['rows'][0]['status'], bank_import.DELETED_SKIP)
        self.assertIn(f'记录 ID {bank}，流水号“000123”', preview['notices'][0]['message'])
        # Import is finance work (admin + finance); the deleted-record list is admin-only, but the named record
        # stays readable to finance by ID, so the notice discloses nothing outside the importer's scope.
        self.get('finance', 'record-deletions/', {'resource': 'bank-records'}, status=403)
        self.assertNotIn(bank, self.listed())
        self.assertEqual(self.get('finance', f'bank-records/{bank}/')['reference'], '000123')
        self.assertEqual(self.confirm(preview['token']), {'count': 0, 'skipped': 1})
        self.assertEqual(BankRecord.objects.get().source['original_reference'], '000123')
        # A voided manual record is not the same transaction; deleting it does not block or flag the real one.
        voided = self.manual('000777')
        self.post('finance', f'bank-records/{voided}/void/', {'reason': '录错'})
        self.remove(voided)
        again = self.preview(huaxia('000777'))
        self.assertEqual((again['rows'][0]['status'], again['notices']), ('可导入', []))
        self.assertEqual(self.confirm(again['token']), {'count': 1, 'skipped': 0})

    def test_permissions_token_binding_and_tamper(self):
        self.preview(role='member', status=403)
        preview = self.preview()
        self.confirm(preview['token'], role='admin', status=400)
        self.confirm(preview['token'] + 'x', status=400)
        self.confirm(preview['token'], role='member', status=403)
        self.assertEqual(BankRecord.objects.count(), 0)

    def test_bad_money_formula_and_file_rejected(self):
        result = self.preview(file(income='100.001'))
        self.assertFalse(result['can_import'])
        self.assertIn('最多两位小数', result['errors'][0]['message'])
        self.assertNotIn('ErrorDetail', result['errors'][0]['message'])
        self.preview(file(income='=10+20'), status=400)
        self.preview(SimpleUploadedFile('bad.xls', b'not excel'), status=400)
        self.assertEqual(BankRecord.objects.count(), 0)

    def test_invalid_date_and_long_fields_have_chinese_row_errors(self):
        for cell, value, expected in [('C3', 'bad-date', '交易日期或时间格式不正确'), ('E3', '户名' * 76, '对方户名')]:
            with self.subTest(cell=cell):
                book = load_workbook(file())
                book.active[cell] = value
                stream = io.BytesIO()
                book.save(stream)
                book.close()
                result = self.preview(SimpleUploadedFile('bank.xlsx', stream.getvalue()))
                self.assertFalse(result['can_import'])
                self.assertIsNone(result['token'])
                self.assertEqual(result['errors'][0]['row'], 3)
                self.assertIn(expected, result['errors'][0]['message'])
                self.assertNotIn('ErrorDetail', result['errors'][0]['message'])
                self.assertNotIn('counterparty', result['errors'][0]['message'])
                self.assertFalse(BankRecord.objects.exists())

    def test_huaxia_header_mismatch_blocks_import(self):
        rows = [
            ['账号：', '123456789012'],
            ['币种：', '人民币'],
            [],
            [],
            [],
            ['收入总金额：', '101', '收入总笔数：', '1'],
            ['支出总金额：', '0', '支出总笔数：', '0'],
            bank_import.HXB,
            ['1', '2026-01-01', '12:00:00', '', '100', '100', '001234567890', '客户', '银行', '000123', '货款'],
        ]
        preview = self.preview(file(rows))
        self.assertFalse(preview['can_import'])
        self.assertIsNone(preview['token'])
        rows[5][1] = '100'
        valid = self.preview(file(rows))
        self.assertTrue(valid['can_import'])
        self.assertEqual(valid['rows'][0]['source']['original_reference'], '000123')

    def test_huaxia_equivalent_timestamp_and_money_reexport_is_skipped(self):
        rows = [
            ['账号：', '123456789012'],
            ['币种：', '人民币'],
            [],
            [],
            [],
            ['收入总金额：', '100', '收入总笔数：', '1'],
            ['支出总金额：', '0', '支出总笔数：', '0'],
            bank_import.HXB,
            ['1', '2026-01-01', '12:00:00', '', '100', '1000', '001234567890', '客户', '银行', '000123', '货款'],
        ]
        self.assertEqual(self.confirm(self.preview(file(rows))['token']), {'count': 1, 'skipped': 0})
        rows[8][1], rows[8][2], rows[8][4], rows[8][5] = '2026-1-1', '12:0:0', '100.000', '1,000.0'
        preview = self.preview(file(rows, name='华夏重导.xlsx'))
        self.assertTrue(preview['can_import'], preview['errors'])
        self.assertEqual(self.confirm(preview['token']), {'count': 0, 'skipped': 1})
        self.assertEqual(BankRecord.objects.count(), 1)

    def test_conflict_at_confirmation_rolls_back_whole_batch(self):
        preview = self.preview()
        last = preview['rows'][1]
        self.post('finance', 'bank-records/', {**last['data'], 'amount': '-99'}, status=201)
        self.confirm(preview['token'], status=400)
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertEqual(Payment.objects.count(), 0)

    def test_confirmation_uses_one_receipt_and_bounded_queries_per_row(self):
        def rows(minute, count):
            return file(
                [
                    ['[HISTORYDETAIL]'],
                    bank_import.ICBC,
                    *[
                        [
                            f'{minute:03d}{index:06d}',
                            '001234567890',
                            f'2026-01-01 12:{minute:02d}:{index:02d}',
                            '贷',
                            '客户',
                            '',
                            '货款',
                            '',
                            '',
                            '业务发生账号:123456789012',
                            f'{index + 1}.00',
                            '',
                            '',
                            f'{1000 + index}.00',
                        ]
                        for index in range(count)
                    ],
                ],
                name=f'批量{minute}.xlsx',
            )

        statements = {}
        for minute, count in ((1, 2), (2, 6)):
            preview = self.preview(rows(minute, count))
            self.assertTrue(preview['can_import'], preview['errors'])
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.confirm(preview['token']), {'count': count, 'skipped': 0})
            sql = [query['sql'] for query in queries.captured_queries]
            statements[count] = len(sql)
            # The batch perform fetches the user and writes its receipt once; rows add no nested receipts.
            self.assertEqual(sum('FROM "lean_user"' in query for query in sql), 1)
            self.assertEqual(sum('"lean_action_receipt"' in query for query in sql), 3)
        # Each new row: identity lookups, duplicate checks, model validation, insert and its two audit entries.
        self.assertLessEqual(statements[6] - statements[2], 4 * 15)
        self.assertEqual(
            list(ActionReceipt.objects.values_list('operation', flat=True)), ['bank.import', 'bank.import']
        )
        self.assertEqual(BankRecord.objects.filter(import_fingerprint__isnull=False).count(), 8)
        self.assertEqual(AuditLog.objects.filter(operation='bank.create').count(), 8)
        self.assertEqual(AuditLog.objects.filter(operation='bank.import-evidence').count(), 8)

    def test_matching_pending_name_rejected_before_payment(self):
        project = self.active_project()
        entry = project.entries.get(kind='receivable')
        self.confirm(self.preview(file(missing=True))['token'])
        bank = BankRecord.objects.get(needs_review=True)
        self.post(
            'finance',
            f'bank-records/{bank.pk}/allocate/',
            {'entry': entry.pk, 'amount': '100', 'reason': '试图认领'},
            status=409,
        )
        self.assertEqual(Payment.objects.count(), 0)

    def lock_history(self):
        company, _ = Company.objects.get_or_create(pk=1)
        company.locked_through = date(2026, 1, 31)
        company.save()

    def test_locked_period_import_creates_raw_evidence_once_without_payment(self):
        self.lock_history()
        preview = self.preview()
        self.assertTrue(preview['can_import'])
        self.assertFalse(BankRecord.objects.exists())
        self.assertEqual(self.confirm(preview['token']), {'count': 2, 'skipped': 0})
        self.assertEqual(self.confirm(preview['token']), {'count': 2, 'skipped': 0})
        self.assertEqual(
            self.confirm(self.preview(file(name='历史流水副本.xlsx'))['token']), {'count': 0, 'skipped': 2}
        )
        self.assertEqual(BankRecord.objects.count(), 2)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(BankMatch.objects.exists())
        for bank in BankRecord.objects.all():
            self.assertTrue(bank.import_fingerprint)
            self.assertEqual(bank.source['original_reference'], '000000000')
            self.assertIn('timestamp', bank.source)
        self.assertEqual(AuditLog.objects.filter(operation='bank.create').count(), 2)
        self.assertEqual(AuditLog.objects.filter(operation='bank.import-evidence').count(), 2)

    def test_locked_raw_bank_record_can_be_registered_but_cannot_post_or_be_changed(self):
        project = self.active_project()
        entry = project.entries.get(kind='receivable')
        data = self.preview()['rows'][0]['data']
        self.lock_history()
        bank = self.post('finance', 'bank-records/', data, status=201)['id']
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        for path, body in [
            (f'bank-records/{bank}/allocate/', {'entry': entry.pk, 'amount': '100', 'reason': '禁止锁期认领入账'}),
            (f'entries/{entry.pk}/pay/', {'amount': '100', 'date': '2026-01-01', 'reason': '禁止锁期补录收款'}),
            (f'bank-records/{bank}/void/', {'reason': '禁止修改锁期原始记录'}),
        ]:
            with self.subTest(path=path):
                result = self.post('finance', path, body, status=409)
                self.assertIn('锁账', str(result))
                self.assertFalse(Payment.objects.exists())
                self.assertFalse(BankMatch.objects.exists())
                self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)
        self.assertEqual(BankRecord.objects.get(pk=bank).void_reason, '')

    def test_locked_import_retains_missing_name_and_still_blocks_review_edit(self):
        self.lock_history()
        self.confirm(self.preview(file(missing=True))['token'])
        bank = BankRecord.objects.get(needs_review=True)
        self.assertEqual(bank.source['counterparty'], '')
        self.post(
            'finance', f'bank-records/{bank.pk}/review/', {'counterparty': '客户', 'reason': '历史核实'}, status=409
        )
        bank.refresh_from_db()
        self.assertTrue(bank.needs_review)
        self.assertEqual(bank.source['counterparty'], '')

    def test_locked_legacy_record_is_kept_unchanged_while_new_rows_import(self):
        # 旧格式流水号含整份文件的哈希；openpyxl 保存时写入当前时间（精确到秒），重新生成的文件
        # 跨秒就不再相同。「副本」必须逐字节复制原文件，否则在较慢的 CI 上会偶发匹配不到。
        original = file()
        content = original.file.getvalue()
        preview = self.preview(original)
        last = preview['rows'][1]
        bank = self.post(
            'finance', 'bank-records/', {**last['data'], 'reference': last['legacy_reference']}, status=201
        )['id']
        original = BankRecord.objects.get(pk=bank)
        self.lock_history()
        # The preview taken before the manual record existed is rechecked at confirmation: no batch rollback.
        self.assertEqual(self.confirm(preview['token']), {'count': 1, 'skipped': 1})
        self.assertEqual(BankRecord.objects.count(), 2)
        kept = BankRecord.objects.get(pk=bank)
        self.assertIsNone(kept.import_fingerprint)
        self.assertEqual((kept.source, kept.updated_at), ({}, original.updated_at))
        self.assertTrue(BankRecord.objects.exclude(pk=bank).get().import_fingerprint)
        self.assertFalse(AuditLog.objects.filter(operation='bank.import-evidence', resource=f'bankrecord:{bank}'))
        repeated = self.preview(SimpleUploadedFile('历史流水副本.xlsx', content))
        self.assertTrue(repeated['can_import'], repeated['errors'])
        self.assertEqual([row['status'] for row in repeated['rows']], ['已导入（跳过）', LOCKED_SKIP])
        self.assertEqual(self.confirm(repeated['token']), {'count': 0, 'skipped': 2})
        self.assertEqual(BankRecord.objects.count(), 2)

    def test_locked_manual_record_is_skipped_until_its_date_leaves_the_locked_period(self):
        bank = self.manual('000123')
        original = BankRecord.objects.get(pk=bank)
        self.lock_history()
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                preview = self.preview(huaxia())
                self.assertTrue(preview['can_import'], preview['errors'])
                self.assertEqual(preview['rows'][0]['status'], LOCKED_SKIP)
                self.assertEqual(self.confirm(preview['token']), {'count': 0, 'skipped': 1})
                kept = BankRecord.objects.get()
                self.assertEqual(kept.pk, bank)
                self.assertEqual(
                    (kept.import_fingerprint, kept.source, kept.updated_at), (None, {}, original.updated_at)
                )
        self.assertFalse(AuditLog.objects.filter(operation='bank.import-evidence').exists())
        # Moving the cutoff before the bank date restores today's enrichment, once, without a second record.
        Company.objects.filter(pk=1).update(locked_through=date(2025, 12, 31))
        preview = self.preview(huaxia())
        self.assertEqual(preview['rows'][0]['status'], '已导入（跳过）')
        self.assertEqual(self.confirm(preview['token']), {'count': 0, 'skipped': 1})
        enriched = BankRecord.objects.get()
        self.assertEqual(enriched.pk, bank)
        self.assertEqual(enriched.import_fingerprint, preview['rows'][0]['fingerprint'])
        self.assertEqual(enriched.source['original_reference'], '000123')
        self.assertEqual(AuditLog.objects.filter(operation='bank.import-evidence').count(), 1)
        self.lock_history()
        again = self.preview(huaxia())
        self.assertEqual(again['rows'][0]['status'], '已导入（跳过）')
        self.assertEqual(self.confirm(again['token']), {'count': 0, 'skipped': 1})
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(operation='bank.import-evidence').count(), 1)

    def test_huaxia_shifted_header_and_manual_account_fallback(self):
        rows = [
            [],
            [],
            [],
            [],
            [],
            ['币种：', '人民币', '户名：', '测试设备有限公司'],
            ['查询日期：', '2026-01-01至2026-05-31'],
            ['交易方向：', '全部'],
            ['排序方向：', '由近及远'],
            ['收入总金额：', '100.00', '收入总笔数：', '1'],
            ['支出总金额：', '25.5', '支出总笔数：', 1.0],
            bank_import.HXB,
            [
                '1',
                '2026-01-16',
                '18:07:36',
                '',
                '100.00',
                '200.00',
                '4000091109100670379',
                '客户甲',
                '工行',
                '104298',
                '人行跨行收款',
                '货款',
            ],
            [
                '2',
                '2026-01-17',
                '09:10:00',
                '25.5',
                '',
                '174.50',
                '20897000003330133',
                '银行贷款户',
                '华夏',
                '104299',
                '柜台贷款还款',
                '',
            ],
        ]
        # 文件不含本方账号时，提示 account_required=true 并不直接放行
        missing = self.clients['finance'].post(
            '/api/business/bank-records/import-file/',
            {'file': file(rows, name='华夏缺账号.xlsx')},
            format='multipart',
        )
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(str(missing.data.get('account_required')), 'true')
        self.assertEqual(str(missing.data.get('detected_bank')), 'HXB')

        # 非法手工账号被拒绝
        bad_acc = self.clients['finance'].post(
            '/api/business/bank-records/import-file/',
            {'file': file(rows, name='华夏缺账号.xlsx'), 'account': 'not-digits'},
            format='multipart',
        )
        self.assertEqual(bad_acc.status_code, 400)

        # 补充有效本方账号后可预览并原子导入，且账号接口返回已导入账号
        ok = self.clients['finance'].post(
            '/api/business/bank-records/import-file/',
            {'file': file(rows, name='华夏缺账号.xlsx'), 'account': '10873000000431255'},
            format='multipart',
        )
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertTrue(ok.data['can_import'])
        self.assertEqual(ok.data['summary']['check'], '收入、支出总额和笔数与银行表头汇总一致。')
        self.assertEqual(self.confirm(ok.data['token']), {'count': 2, 'skipped': 0})
        self.assertEqual(
            self.clients['finance'].get('/api/business/bank-records/accounts/').data,
            {
                'accounts': ['10873000000431255'],
                'ai': {'ready': False, 'documents': False, 'name': '', 'document_name': ''},
            },
        )

        # 原文件已自带账号时，手工填写不一致账号必须被拦截（以原文件为准）
        conflict = self.clients['finance'].post(
            '/api/business/bank-records/import-file/',
            {'file': huaxia(), 'account': '999999999999'},
            format='multipart',
        )
        self.assertEqual(conflict.status_code, 400)
        self.assertIn('不一致', str(conflict.data))

    def test_icbc_fallback_account_patterns_and_manual_account_for_partial_export(self):
        # 区间内无“业务发生账号”，但贷方行含“收款人帐号”时可自动识别本方账号
        rows_with_payee = [
            ['[HISTORYDETAIL]'],
            bank_import.ICBC,
            [
                '000000000',
                '001234567890',
                '2026-05-07 10:58:04',
                '贷',
                '海外客户',
                '',
                '货款',
                '跨境汇入',
                '',
                '收款人帐号:4000091109100670379 备注:回款',
                '684,385.00',
                '',
                '',
                '726,392.58',
            ],
        ]
        preview = self.preview(file(rows_with_payee, name='工行月中.xlsx'))
        self.assertTrue(preview['can_import'])
        self.assertEqual(preview['rows'][0]['data']['account'], '4000091109100670379')

        # 借方行中的“收款人帐号”属于对方而非本方，绝不能误识别为本方账号
        rows_outgoing_only = [
            ['[HISTORYDETAIL]'],
            bank_import.ICBC,
            [
                '000000000',
                '9558851001028164453',
                '2026-05-29 16:11:23',
                '借',
                '差旅平台',
                '',
                '差旅费',
                '差旅费',
                '充值款',
                '收款人帐号:9558851001028164453 指令编号:HQP123',
                '',
                '10,000.00',
                '',
                '225,954.49',
            ],
        ]
        missing = self.clients['finance'].post(
            '/api/business/bank-records/import-file/',
            {'file': file(rows_outgoing_only, name='工行仅支出.xlsx')},
            format='multipart',
        )
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(str(missing.data.get('account_required')), 'true')
        with_manual = self.clients['finance'].post(
            '/api/business/bank-records/import-file/',
            {'file': file(rows_outgoing_only, name='工行仅支出.xlsx'), 'account': '4000091109100670379'},
            format='multipart',
        )
        self.assertEqual(with_manual.status_code, 200, with_manual.data)
        self.assertEqual(with_manual.data['rows'][0]['data']['account'], '4000091109100670379')

    def test_batch_review_internal_transfer_and_non_operating_settlement(self):
        # 1. 批量核实缺失户名（手续费 + 结息）
        missing_rows = [
            ['[HISTORYDETAIL]'],
            bank_import.ICBC,
            [
                '000000000',
                '',
                '2026-05-01 22:20:47',
                '借',
                '',
                '',
                '',
                '余额变动提醒手续费',
                '',
                '业务发生账号:4000091109100670379',
                '',
                '10.00',
                '',
                '42,566.68',
            ],
            [
                '000000000',
                '',
                '2026-05-01 22:20:45',
                '借',
                '',
                '',
                '',
                '跨行汇款手续费',
                '',
                '业务发生账号:4000091109100670379',
                '',
                '13.50',
                '',
                '42,576.68',
            ],
            [
                '000000000',
                '',
                '2026-03-21 00:54:28',
                '贷',
                '',
                '',
                '',
                '利息',
                '',
                '业务发生账号:4000091109100670379',
                '77.81',
                '',
                '',
                '542,941.90',
            ],
        ]
        self.assertEqual(self.confirm(self.preview(file(missing_rows))['token']), {'count': 3, 'skipped': 0})
        ids = list(BankRecord.objects.filter(needs_review=True).order_by('pk').values_list('pk', flat=True))
        self.assertEqual(len(ids), 3)
        # 非财务无权批量核实
        self.post('member', 'bank-records/batch-review/', {'ids': ids, 'counterparty': '中国工商银行'}, status=403)
        batch_res = self.post(
            'finance',
            'bank-records/batch-review/',
            {'ids': ids, 'counterparty': '中国工商银行', 'reason': '工行回单批量核实'},
        )
        self.assertEqual(batch_res['count'], 3)
        self.assertEqual(BankRecord.objects.filter(needs_review=True).count(), 0)
        # 重复批量核实已核实记录被拒绝
        self.post('finance', 'bank-records/batch-review/', {'ids': ids[:1], 'counterparty': '中国工商银行'}, status=409)

        # 2. 非经营 / 往来核销（收入结息 + 支出手续费），并支持撤销匹配恢复余额
        interest_bank = BankRecord.objects.get(amount='77.81')
        fee_bank = BankRecord.objects.get(amount='-10.00')
        m1 = self.post(
            'finance',
            f'bank-records/{interest_bank.pk}/match-non-operating/',
            {'kind': 'interest', 'amount': '77.81', 'reason': '一季度存款结息'},
        )
        self.post(
            'finance',
            f'bank-records/{fee_bank.pk}/match-non-operating/',
            {'kind': 'bank_fee', 'amount': '10.00', 'reason': '短信费'},
        )
        detail = self.clients['finance'].get(f'/api/business/bank-records/{interest_bank.pk}/').data
        self.assertEqual(detail['remaining_amount'], '0.00')
        self.assertEqual(detail['matches'][0]['non_operating_kind'], 'interest')
        self.assertIn('银行结息', detail['matches'][0]['payment__entry__title'])
        self.assertEqual(Payment.objects.count(), 0)
        # 撤销非经营匹配
        self.post('finance', f'bank-records/{interest_bank.pk}/unmatch/', {'match': m1['id'], 'reason': '误操作撤销'})
        after_unmatch = self.clients['finance'].get(f'/api/business/bank-records/{interest_bank.pk}/').data
        self.assertEqual(after_unmatch['remaining_amount'], '77.81')

        # 3. 不同银行账户内部互转核销（工行出 -100000 ↔ 华夏入 +100000）及撤销
        icbc_out = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '-100000.00',
                'date': '2026-01-16',
                'account': '4000091109100670379',
                'reference': 'ICBC-XFER-1',
                'counterparty': '本公司',
                'reason': '往来款转华夏',
            },
            status=201,
        )['id']
        hxb_in = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '100000.00',
                'date': '2026-01-16',
                'account': '10873000000431255',
                'reference': '2026-01-16:104298',
                'counterparty': '本公司',
                'reason': '工行转入',
            },
            status=201,
        )['id']
        # 同账户互转被拒绝
        same_acct_in = self.post(
            'finance',
            'bank-records/',
            {
                'amount': '100000.00',
                'date': '2026-01-16',
                'account': '4000091109100670379',
                'reference': 'ICBC-IN-1',
                'counterparty': '本公司',
                'reason': '同账户',
            },
            status=201,
        )['id']
        self.post(
            'finance',
            f'bank-records/{icbc_out}/internal-transfer/',
            {'counterpart': same_acct_in, 'amount': '100000.00', 'reason': '同账户应失败'},
            status=409,
        )
        # 跨账户互转成功（从支出侧发起）
        xfer = self.post(
            'finance',
            f'bank-records/{icbc_out}/internal-transfer/',
            {'counterpart': hxb_in, 'amount': '100000.00', 'reason': '工行调拨至华夏'},
        )
        out_data = self.clients['finance'].get(f'/api/business/bank-records/{icbc_out}/').data
        in_data = self.clients['finance'].get(f'/api/business/bank-records/{hxb_in}/').data
        self.assertEqual(out_data['remaining_amount'], '0.00')
        self.assertEqual(in_data['remaining_amount'], '0.00')
        self.assertEqual(out_data['returns'][0]['kind'], 'transfer')
        self.assertEqual(in_data['returns'][0]['kind'], 'transfer')
        # 普通 reverse-return 不能撤销内部互转
        self.post(
            'finance', f'bank-records/{hxb_in}/reverse-return/', {'offset': xfer['id'], 'reason': '错入口'}, status=404
        )
        # 从收入侧撤销内部互转，两边余额同步恢复
        self.post('finance', f'bank-records/{hxb_in}/reverse-transfer/', {'offset': xfer['id'], 'reason': '重配互转'})
        self.assertEqual(
            self.clients['finance'].get(f'/api/business/bank-records/{icbc_out}/').data['remaining_amount'], '100000.00'
        )
        self.assertEqual(
            self.clients['finance'].get(f'/api/business/bank-records/{hxb_in}/').data['remaining_amount'], '100000.00'
        )
        # 重复撤销被拒绝
        self.post(
            'finance',
            f'bank-records/{hxb_in}/reverse-transfer/',
            {'offset': xfer['id'], 'reason': '重复撤销'},
            status=409,
        )


class BankImportConcurrencyTests(BusinessFixtures, TransactionTestCase):
    def setUp(self):
        self.setup_business()

    def test_two_users_import_same_transactions_concurrently(self):
        self.concurrent_imports([file(), file()])

    def test_two_users_import_equivalent_timestamp_formats_concurrently(self):
        self.concurrent_imports([file(), reexport()])

    def test_concurrent_confirmations_recheck_manual_bank_records(self):
        from rest_framework.exceptions import ValidationError

        tokens = {
            name: [
                (self.users[role], bank_import.preview(self.users[role], build())['token'])
                for role in ['admin', 'finance']
            ]
            for name, build in [('icbc', file), ('huaxia', huaxia)]
        }
        manual = {
            'amount': '100.00',
            'date': '2026-01-01',
            'account': '123456789012',
            'reference': '000123',
            'counterparty': '客户',
            'reason': '先手工登记',
        }
        self.post('finance', 'bank-records/', manual, status=201)
        counts = (ActionReceipt.objects.count(), AuditLog.objects.count())
        # 两个确认同时出发，才能证明锁内重查而不是先后执行碰巧没撞上；Barrier 可循环复用于两轮。
        start = Barrier(2)

        def run(job):
            close_old_connections()
            try:
                start.wait(timeout=10)
                return bank_import.confirm(*job)
            except ValidationError as exc:
                return str(exc.detail)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, tokens['icbc']))
        self.assertTrue(all('疑似同一笔' in result for result in results), results)
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertEqual((ActionReceipt.objects.count(), AuditLog.objects.count()), counts)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, tokens['huaxia']))
        self.assertEqual(sorted(result['skipped'] for result in results), [1, 1], results)
        self.assertEqual(sum(result['count'] for result in results), 0)
        self.assertEqual(BankRecord.objects.get().source['original_reference'], '000123')

    def concurrent_imports(self, uploads):
        jobs = [
            (self.users[role], bank_import.preview(self.users[role], upload)['token'])
            for role, upload in zip(['admin', 'finance'], uploads, strict=True)
        ]

        start = Barrier(2)

        def run(job):
            close_old_connections()
            try:
                start.wait(timeout=10)
                return bank_import.confirm(*job)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, jobs))
        self.assertEqual(sum(result['count'] for result in results), 2)
        self.assertEqual(sum(result['skipped'] for result in results), 2)
        self.assertEqual(BankRecord.objects.count(), 2)
