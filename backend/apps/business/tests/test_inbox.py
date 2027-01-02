"""收件目录：银行流水、发票文件放进目录后的登记、入账、拦截、重试和整份撤销。数据均为虚构。"""

import io
import re
import tempfile
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook

from apps.business.models import (
    AcceptanceBill,
    BankMatch,
    BankRecord,
    BillMatch,
    InboxEntry,
    InboxFile,
    InboxFolder,
    Invoice,
    Item,
    Partner,
    Payment,
)
from apps.business.services import bank_balance, bank_import, banking, finance, inbox, transfers
from apps.core.models import AuditLog, Company

from .test_commercial_chain import TODAY, BusinessFixtures, freeze_today
from .test_tax_invoices import BUYER, OWN, SELLER, invoice, number, workbook

ACCOUNT = '123456789012'


def bank_file(rows, start='1000', name='流水.xlsx', account=ACCOUNT, order=None, tamper=None):
    """工行格式流水：rows 为 [(日期时间, 金额, 对方户名, 摘要, 对方账号)]，余额从 start 起自动累计。

    order 重排行的先后；tamper 为 {行下标: 余额}，改写某行余额。
    """
    balance, body = Decimal(start), []
    for index, row in enumerate(rows):
        stamp, value, party, memo, other = (*row, '', '')[:5]
        stamp = stamp if ' ' in stamp else f'{stamp} 10:00:00'
        value = Decimal(value)
        balance += value
        shown = (tamper or {}).get(index, balance)
        body.append(
            [
                # 凭证号跟着交易走，同一笔在前后两份文件里相同。
                re.sub(r'\D', '', stamp),
                other,
                stamp,
                '贷' if value > 0 else '借',
                party,
                '',
                memo,
                '',
                '',
                f'业务发生账号:{account}' if account else '',
                str(value) if value > 0 else '',
                str(-value) if value < 0 else '',
                '',
                str(shown),
            ]
        )
    book = Workbook()
    for row in [['[HISTORYDETAIL]'], bank_import.ICBC, *([body[i] for i in order] if order else body)]:
        book.active.append(row)
    stream = io.BytesIO()
    book.save(stream)
    return SimpleUploadedFile(name, stream.getvalue())


class InboxFixtures(BusinessFixtures):
    def setUp(self):
        self.setup_business()
        self.enterContext(freeze_today('2026-09-30'))
        self.media = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=self.media))
        self.project = self.active_project()

    def folder(self, flow='bank', *, auto=False, roles=('finance',), status=201, role='admin', **extra):
        data = {'name': f'目录{uuid.uuid4().hex[:6]}', 'flow': flow, 'roles': list(roles), 'auto_post': auto, **extra}
        return self.post(role, 'inbox/folders/', data, status=status).get('id')

    def put(self, folder, file, *, role='finance', status=201, **extra):
        response = self.clients[role].post(
            f'/api/business/inbox/folders/{folder}/upload/',
            {'file': file, **extra},
            format='multipart',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def act(self, file, name='process', data=None, *, role='finance', status=200):
        return self.post(role, f'inbox/files/{file}/{name}/', data or {}, status=status)

    def entries(self, role='finance', **params):
        return self.get(role, 'inbox/entries/', params)['results']

    def counts(self, file):
        view = self.get('finance', 'inbox/files/', {'file': file})['results'][0]
        return view['posted'], view['ready'], view['waiting']

    def settled_order(self, amount, *, confirmed=True):
        """已收货的采购单；confirmed 时付款对账单也已确认。"""
        # 这些入账用例导入 9 月初的流水，普通结算须有此前的收货依据。
        with freeze_today('2026-08-31'):
            purchase = self.purchase(self.project, qty='1', price=amount)
            lines = [{'line': purchase.lines.get().pk, 'quantity': '1'}]
            self.post('warehouse', f'purchases/{purchase.pk}/receive/', {'lines': lines})
        if confirmed:
            self.reconciliation_data(purchase.entry)
        return purchase


class InboxFolderTests(InboxFixtures, TestCase):
    def sort_file(self, file, *, role='finance', use_ai=False, status=200):
        response = self.clients[role].post(
            '/api/business/inbox/sort/', {'file': file, 'use_ai': '1' if use_ai else '0'}, format='multipart'
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_mixed_preview_respects_account_conflicts_and_rechecks_on_upload(self):
        chosen = self.folder(account=ACCOUNT)
        self.folder(account='999999999999')
        self.folder('invoice')
        raw = bank_file([('2026-09-01', '5', '客户')]).read()

        def sample(name='未知.xlsx'):
            return SimpleUploadedFile(name, raw)

        with patch.object(inbox.ai, 'ask') as ask:
            result = self.sort_file(sample(), use_ai=True)
            self.assertEqual(result['folder'], chosen)
            self.assertIsNone(self.sort_file(sample('发票.xlsx'), use_ai=True)['folder'])
            self.assertIsNone(self.sort_file(sample('发票和对账单.xlsx'), use_ai=True)['folder'])
            ask.assert_not_called()
        self.assertFalse(InboxFile.objects.exists())
        self.patch_folder(chosen, auto_post=True)
        self.put(chosen, sample(), revision=result['revision'], status=409)
        self.assertFalse(InboxFile.objects.exists())
        self.assertFalse(BankRecord.objects.exists())
        self.patch_folder(chosen, auto_post=False)
        current = self.sort_file(sample())
        uploaded = self.put(chosen, sample(), revision=current['revision'])
        again = self.sort_file(sample('改名.xlsx'))
        self.assertEqual(again['existing'], uploaded['id'])
        self.assertIsNone(again['folder'])
        self.assertEqual(InboxFile.objects.count(), 1)

    def test_sort_default_folders_and_forbidden_types(self):
        inbox.install_default_folders()
        raw = workbook([invoice(1)])
        with patch.object(inbox.ai, 'ask') as ask:
            actual = self.sort_file(SimpleUploadedFile('九月.xlsx', raw), use_ai=True)
            self.assertEqual(actual['folder'], InboxFolder.objects.get(flow='invoice').pk)
            self.put(actual['folder'], SimpleUploadedFile('九月.xlsx', raw))
            hidden = self.sort_file(SimpleUploadedFile('九月.xlsx', raw), role='warehouse', use_ai=True)
            self.assertIsNone(hidden['folder'])
            self.assertIsNone(hidden['existing'])
            statement = self.sort_file(
                SimpleUploadedFile('供应商对账单.csv', '甲,乙\n1,2'.encode()), role='purchase_manager'
            )
            self.assertEqual(statement['folder'], InboxFolder.objects.get(flow='statement').pk)
            ask.assert_not_called()

    def test_sort_limits_model_to_available_types_and_rechecks_actor(self):
        chosen = self.folder('invoice')
        self.folder('bank', is_active=False)

        def sample():
            return SimpleUploadedFile('未知.csv', '甲,乙\n1,2'.encode())

        def revoke(*args, **kwargs):
            user = self.users['finance']
            type(user).objects.filter(pk=user.pk).update(role='member')
            return [{'kind': 'invoice'}]

        with (
            patch.object(inbox.ai, 'status', return_value={'ready': True, 'documents': False}),
            patch.object(inbox.ai, 'ask') as ask,
        ):
            self.assertIsNone(self.sort_file(sample())['folder'])
            ask.assert_not_called()
            ask.return_value = [{'kind': 'invoice'}]
            self.assertEqual(self.sort_file(sample(), use_ai=True)['folder'], chosen)
            self.assertEqual(ask.call_args.kwargs['purpose'], 'inbox-sort')
            self.assertNotIn('银行流水', ask.call_args.args[0])
            ask.return_value = [{'kind': 'contract'}]
            self.assertIsNone(self.sort_file(sample(), use_ai=True)['folder'])
            ask.side_effect = revoke
            self.sort_file(sample(), use_ai=True, status=403)
        self.assertFalse(InboxFile.objects.exists())

    def test_system_defaults_follow_role_union_without_external_intake_and_preserve_custom_choices(self):
        configured = self.folder(name='承兑汇票', roles=[], is_active=False)
        rows = inbox.install_default_folders()
        self.assertEqual(len(rows), 17)
        self.assertEqual(inbox.install_default_folders(), [])
        self.assertFalse(InboxFolder.objects.get(pk=configured).is_active)
        self.assertFalse(any(row.auto_post or row.drop_user_id or row.mail_from or row.account for row in rows))
        for role, user in self.users.items():
            actual = {f.flow for f in inbox.folders_for(user) if f.is_active}
            expected = {
                flow
                for flow, rule in inbox.FLOWS.items()
                if flow != 'bank' and (role == 'admin' or role in rule['roles'])
            }
            self.assertEqual(actual, expected, role)
        self.assertEqual({f.flow for f in inbox.folders_for(self.users['member'])}, {'ticket'})
        self.assertNotEqual(
            *[
                next(f.pk for f in inbox.folders_for(self.users[r]) if f.flow == 'purchases')
                for r in ('standard_purchaser', 'custom_purchaser')
            ]
        )
        self.assertTrue(InboxFolder.objects.get(flow='bills').name.startswith('承兑汇票（默认'))
        account = self.users['warehouse']
        account.additional_roles = ['finance']
        account.save()
        self.assertEqual(
            {f.flow for f in inbox.folders_for(account)},
            {'delivery', 'ticket', 'partners', 'bills', 'entries', 'invoice'},
        )
        account.additional_roles = []
        account.save()
        self.put(
            InboxFolder.objects.get(flow='bills').pk,
            bank_file([('2026-09-01', '5', '客户')]),
            role='warehouse',
            status=403,
        )
        self.assertFalse(InboxFile.objects.exists())

    def test_shared_partner_upload_does_not_grant_access_to_other_peoples_originals(self):
        inbox.install_default_folders()
        folder = InboxFolder.objects.get(name='供应商档案')
        file = InboxFile.objects.create(
            folder=folder,
            created_by=self.users['finance'],
            file='example.xlsx',
            original_name='example.xlsx',
            sha256='a' * 64,
            size=1,
        )
        InboxEntry.objects.create(file=file, row=1)
        self.assertIn(folder, inbox.folders_for(self.users['hr_admin']))
        self.assertEqual(self.entries('hr_admin', file=file.pk, view='all'), [])
        view = self.get('hr_admin', 'inbox/folders/')
        shown = next(row for row in view['folders'] if row['id'] == folder.pk)
        self.assertEqual((shown['waiting'], shown['files']), (0, 0))
        self.assertFalse(inbox._visible(self.users['hr_admin']).filter(pk=file.pk).exists())
        self.assertTrue(inbox._visible(self.users['admin']).filter(pk=file.pk).exists())
        self.assertTrue(inbox._visible(self.users['finance']).filter(pk=file.pk).exists())
        self.assertEqual(
            self.clients['hr_admin'].get(f'/api/business/inbox/files/{file.pk}/download/').status_code, 403
        )

    def test_delete_empty_folder_is_admin_only_audited_and_not_recreated_on_upgrade(self):
        inbox.install_default_folders()
        folder = InboxFolder.objects.get(flow='bank')
        path = f'/api/business/inbox/folders/{folder.pk}/'
        data = {'revision': folder.updated_at.isoformat()}

        def remove(role, key):
            return self.clients[role].delete(path, data, format='json', HTTP_IDEMPOTENCY_KEY=key)

        self.assertEqual(remove('finance', 'deny').status_code, 403)
        self.patch_folder(folder.pk, name='新名称')
        self.assertEqual(remove('admin', 'changed').status_code, 409)
        folder.refresh_from_db()
        data['revision'] = folder.updated_at.isoformat()
        self.assertEqual(remove('admin', 'confirmed').status_code, 200)
        self.assertEqual(remove('admin', 'confirmed').status_code, 200)
        self.assertFalse(InboxFolder.objects.filter(pk=folder.pk).exists())
        self.assertTrue(InboxFolder.all_objects.get(pk=folder.pk).is_deleted)
        self.assertEqual(inbox.install_default_folders(), [])
        self.assertEqual(AuditLog.objects.filter(operation='inbox.folder_delete').count(), 1)
        self.assertEqual(remove('admin', 'again').status_code, 404)
        self.assertNotEqual(self.folder(name='新名称'), folder.pk)

    def test_delete_refuses_upload_after_dialog_opened_and_external_intake(self):
        for external in (True, False):
            folder = self.folder(drop_user=self.users['finance'].pk if external else None)
            data = {'revision': InboxFolder.objects.get(pk=folder).updated_at.isoformat()}
            if not external:
                self.put(folder, bank_file([('2026-09-01', '5', '客户')]))
            response = self.clients['admin'].delete(
                f'/api/business/inbox/folders/{folder}/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
            )
            self.assertEqual(response.status_code, 409, response.data)
            self.assertTrue(InboxFolder.objects.filter(pk=folder).exists())
        self.assertEqual(InboxFile.objects.count(), 1)
        self.assertFalse(AuditLog.objects.filter(operation='inbox.folder_delete').exists())

    def test_only_admin_changes_folders_and_roles_come_from_the_flow(self):
        folder = self.folder(name='工行流水')
        self.assertFalse(InboxFolder.objects.get().auto_post)
        view = self.get('finance', 'inbox/folders/')
        self.assertFalse(view['editable'])
        self.assertEqual([row['name'] for row in view['folders']], ['工行流水'])
        self.assertEqual(view['folders'][0]['role_labels'], ['财务'])
        self.folder(role='finance', status=403)
        self.folder(name='工行流水', status=400)
        # 采购没有录入银行流水的权限，管理员也不能在目录里授给他。
        self.folder(roles=['purchaser'], status=400)
        self.folder(flow='purchase', status=400)
        self.folder(flow='invoice', account=ACCOUNT, status=400)
        self.assertEqual(self.get('purchaser', 'inbox/folders/')['folders'], [])
        self.patch_folder(folder, auto_post=True, name='工行基本户')
        self.assertTrue(InboxFolder.objects.get(pk=folder).auto_post)
        change = AuditLog.objects.filter(operation='inbox.folder').latest('pk').detail
        self.assertEqual((change['before']['auto_post'], change['after']['auto_post']), (False, True))

    def patch_folder(self, folder, status=200, **changes):
        record = InboxFolder.objects.get(pk=folder)
        data = {name: getattr(record, name) for name in ('name', 'flow', 'roles', 'account', 'auto_post', 'is_active')}
        response = self.clients['admin'].patch(
            f'/api/business/inbox/folders/{folder}/',
            {**data, **changes},
            format='json',
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, status, response.data)

    def test_roles_and_active_state_decide_who_can_put_files(self):
        folder = self.folder(roles=[])
        content = bank_file([('2026-09-01', '100', '客户')])
        # 没有勾选财务时只有管理员能用，财务连目录都看不到。
        self.put(folder, content, status=403)
        self.assertEqual(self.get('finance', 'inbox/folders/')['folders'], [])
        self.put(folder, content, role='purchaser', status=403)
        self.patch_folder(folder, roles=['finance'])
        content.seek(0)
        file = self.put(folder, content)['id']
        self.patch_folder(folder, flow='invoice', status=400)
        self.patch_folder(folder, is_active=False)
        self.put(folder, bank_file([('2026-09-02', '50', '客户')], start='1100'), status=409)
        # 停用后已收的文件仍能查看和处理。
        self.assertEqual(self.counts(file), (0, 0, 1))


class InboxBankTests(InboxFixtures, TestCase):
    def receivable(self):
        return self.project.entries.get(kind='receivable')

    def test_without_auto_posting_finance_confirms_in_one_click(self):
        folder = self.folder()
        result = self.put(folder, bank_file([('2026-09-01', '10000', '客户'), ('2026-09-02', '-88', '陌生单位')]))
        self.assertEqual((result['status'], result['rows'], result['balance']), ('done', 2, 'first'))
        self.assertEqual((result['posted'], result['ready'], result['waiting']), (0, 1, 1))
        self.assertEqual((BankRecord.objects.count(), Payment.objects.count()), (2, 0))
        notes = {row['row']: row['note'] for row in self.entries()}
        self.assertIn('认领到', notes[3])
        self.assertIn('没有唯一对应「陌生单位」的供应商', notes[4])
        self.act(result['id'], data={'post': True}, role='purchaser', status=403)
        done = self.act(result['id'], data={'post': True})
        self.assertEqual((done['posted'], done['ready'], done['waiting']), (1, 0, 1))
        self.assertEqual(finance.balance(self.receivable()), 0)
        payment = Payment.objects.get()
        self.assertEqual((payment.created_by, payment.amount), (self.users['finance'], Decimal('10000')))
        self.assertIn('确认入账：流水.xlsx第3行', payment.reason)
        # 再点一次不会重复入账。
        self.act(result['id'], data={'post': True})
        self.assertEqual(Payment.objects.count(), 1)

    def test_confirming_another_file_cannot_post_a_review_or_mail_entry(self):
        folder = self.folder()
        first = self.put(folder, bank_file([('2026-09-01', '10000', '客户')]))
        second = self.put(folder, bank_file([('2026-09-02', '-88', '陌生单位')]))
        InboxFolder.objects.filter(pk=folder).update(auto_post=True)
        for flags in ({'summary': {'review': True}}, {'summary': {}, 'mailed_from': 'bank@example.com'}):
            InboxFile.objects.filter(pk=first['id']).update(**flags)
            self.act(second['id'], data={'post': True})
            self.assertFalse(Payment.objects.exists())
        self.act(first['id'], data={'post': True})
        self.assertEqual(Payment.objects.count(), 1)

    def test_manual_post_after_clock_adjustment_does_not_skip_or_repeat(self):
        folder = self.folder()
        file = self.put(folder, bank_file([('2026-09-01', '10000', '客户')]))['id']
        InboxEntry.objects.filter(file_id=file).update(updated_at=timezone.now() + timedelta(minutes=3))
        for _ in range(2):
            done = self.act(file, data={'post': True})
            self.assertEqual((done['posted'], done['ready'], done['waiting']), (1, 0, 0))
        self.assertEqual(Payment.objects.count(), 1)

    def test_earlier_transfer_is_kept_for_review_without_booking(self):
        order = self.settled_order('500')
        result = self.put(self.folder(auto=True), bank_file([('2026-08-30', '-500', '供应商')]))
        self.assertEqual((result['posted'], result['waiting']), (0, 1))
        self.assertIn('早于首次有效收货', self.entries()[0]['note'])
        self.assertEqual(finance.balance(order.entry), 500)
        self.assertFalse(Payment.objects.exists())

    def test_auto_posting_covers_income_and_one_transfer_for_several_orders(self):
        orders = [self.settled_order(amount) for amount in ('120', '230', '310')]
        folder = self.folder(auto=True)
        result = self.put(folder, bank_file([('2026-09-01', '10000', '客户'), ('2026-09-02', '-660', '供应商')]))
        self.assertEqual((result['posted'], result['ready'], result['waiting']), (2, 0, 0))
        self.assertEqual([finance.balance(order.entry) for order in orders], [0, 0, 0])
        self.assertEqual(finance.balance(self.receivable()), 0)
        self.assertEqual(self.entries(), [])
        rows = {row['row']: row for row in self.entries(file=result['id'], view='all')}
        self.assertEqual([rows[3]['status_label'], rows[4]['status_label']], ['已入账', '已入账'])
        self.assertIn('核销 3 张对账单合计 660.00', rows[4]['note'])
        self.assertIn('自动入账', Payment.objects.filter(entry=orders[0].entry).get().reason)

    def test_same_content_is_received_once_and_other_folder_adds_nothing(self):
        folder, other = self.folder(auto=True), self.folder(auto=True)
        rows = [('2026-09-01', '10000', '客户')]
        file = bank_file(rows)
        self.put(folder, file)
        file.seek(0)
        file.name = '改了名字.xlsx'
        self.assertIn('这份文件已经在目录里了', str(self.put(folder, file, status=409)))
        file.seek(0)
        again = self.put(other, file)
        self.assertEqual((again['status'], again['known'], again['posted']), ('done', 1, 0))
        self.assertIn('之前都已登记', again['message'])
        self.assertEqual((BankRecord.objects.count(), Payment.objects.count()), (1, 1))
        # 目录里只留下真正收下的文件，被拒绝的那次不留文件。
        self.assertEqual(len([path for path in Path(self.media).rglob('*') if path.is_file()]), 2)

    def test_file_in_the_wrong_folder_is_refused_whole(self):
        Company.objects.update_or_create(pk=1, defaults={'name': OWN[1], 'tax_id': OWN[0]})
        folder, invoices = self.folder(auto=True), self.folder('invoice', auto=True)
        wrong = self.put(folder, SimpleUploadedFile('发票.xlsx', workbook([invoice(1)])))
        self.assertEqual(wrong['status'], 'rejected')
        self.assertIn('未识别支持的银行原始表头', wrong['message'])
        swapped = self.put(invoices, bank_file([('2026-09-01', '10000', '客户')]))
        self.assertEqual(swapped['status'], 'rejected')
        self.assertEqual((BankRecord.objects.count(), Invoice.objects.count(), InboxEntry.objects.count()), (0, 0, 0))
        self.assertIn('只收 .xlsx', str(self.put(folder, SimpleUploadedFile('a.dwg', b'PK'), status=400)))
        scan = self.put(folder, SimpleUploadedFile('a.pdf', b'%PDF-1.4'))
        self.assertIn('要靠 AI 识别，目前没有启用', scan['message'])
        self.act(scan['id'], 'remove')
        # 没处理成的算待处理，移除后同一份内容可以重新放。
        waiting = {row['id']: row['waiting'] for row in self.get('finance', 'inbox/folders/')['folders']}
        self.assertEqual((waiting[folder], waiting[invoices]), (1, 1))
        self.act(wrong['id'], 'remove')
        self.assertEqual(self.get('finance', 'inbox/files/', {'folder': folder})['count'], 0)
        self.assertEqual(
            self.put(folder, SimpleUploadedFile('发票.xlsx', workbook([invoice(1)])))['status'], 'rejected'
        )

    def test_broken_balance_blocks_the_file_until_a_person_gives_a_reason(self):
        folder = self.folder(auto=True)
        first = self.put(folder, bank_file([('2026-09-01', '100', '甲'), ('2026-09-02', '-20', '乙')]))
        self.assertEqual(first['balance'], 'first')
        # 上一份停在 1080，这一份从 1500 开始：中间漏了一段。
        file = bank_file([('2026-09-05', '10000', '客户')], start='1500')
        gap = self.put(folder, file)
        self.assertEqual((gap['status'], gap['gap']), ('rejected', True))
        self.assertIn('余额 1,080.00，这份文件从 1,500.00 开始，差 420.00', gap['message'])
        self.assertEqual((BankRecord.objects.count(), Payment.objects.count()), (2, 0))
        self.act(gap['id'])
        self.assertEqual(BankRecord.objects.count(), 2)
        done = self.act(gap['id'], data={'gap_reason': '9 月 3 日、4 日在另一个文件里，已逐笔核对'})
        self.assertEqual((done['status'], done['balance'], done['posted']), ('done', 'gap', 1))
        self.assertIn('已逐笔核对', done['message'])
        detail = AuditLog.objects.filter(operation='inbox.process').latest('pk').detail
        self.assertIn('已逐笔核对', detail['gap_reason'])
        # 改过余额的文件在哪一行断开要说清楚。
        broken = self.put(folder, bank_file([('2026-09-06', '1', '甲'), ('2026-09-07', '2', '乙')], tamper={1: 9999}))
        self.assertIn('第 4 行的余额', broken['message'])

    def test_connected_file_passes_and_registered_rows_are_not_posted_again(self):
        folder = self.folder()
        self.put(folder, bank_file([('2026-09-01', '100', '甲'), ('2026-09-02', '-20', '乙')]))
        # 前后重叠、倒序导出：重叠的那一笔认出来跳过，只登记新的一笔。
        overlap = [('2026-09-02', '-20', '乙'), ('2026-09-03', '30', '丙')]
        result = self.put(folder, bank_file(overlap, start='1100', order=[1, 0]))
        self.assertEqual((result['status'], result['balance'], result['known']), ('done', 'ok', 1))
        self.assertEqual(BankRecord.objects.count(), 3)
        self.assertEqual(self.get('finance', 'inbox/folders/')['folders'][0]['balance_passed'], 1)
        # 补更早的一段：最后余额要接上已登记的第一笔。
        earlier = self.put(folder, bank_file([('2026-08-31', '400', '丁')], start='600'))
        self.assertEqual((earlier['status'], earlier['balance']), ('done', 'ok'))
        apart = self.put(folder, bank_file([('2026-08-01', '1', '丁')], start='100'))
        self.assertIn('请从紧挨着已登记的那一段补起', apart['message'])
        # 覆盖同一段日期、却少了中间一笔的文件，也不会被当成完整的。
        partial = [('2026-08-31', '400', '丁'), ('2026-09-01', '80', '甲'), ('2026-09-03', '30', '丙')]
        missing = self.put(folder, bank_file(partial, start='600'))
        self.assertEqual(missing['status'], 'rejected')

    def test_statement_confirmed_later_is_posted_with_the_next_file(self):
        order = self.settled_order('500', confirmed=False)
        folder = self.folder(auto=True)
        first = self.put(folder, bank_file([('2026-09-01', '-500', '供应商')]))
        self.assertEqual((first['posted'], first['waiting']), (0, 1))
        self.assertIn('归属', self.entries()[0]['note'])
        self.reconciliation_data(order.entry)
        self.put(folder, bank_file([('2026-09-02', '10000', '客户')], start='500'))
        self.assertEqual(self.counts(first['id']), (1, 0, 0))
        self.assertEqual(finance.balance(order.entry), 0)

    def test_payment_to_an_unfiled_account_is_left_to_a_person(self):
        order = self.settled_order('500')
        Partner.objects.filter(pk=self.supplier.pk).update(bank_account='622200112233')
        folder = self.folder(auto=True)
        rows = [('2026-09-01', '-500', '供应商', '货款', '622200119999')]
        result = self.put(folder, bank_file(rows))
        self.assertEqual((result['posted'], result['waiting']), (0, 1))
        self.assertIn('尾号 9999', self.entries()[0]['note'])
        self.assertEqual(finance.balance(order.entry), 500)

    def test_refused_posting_shows_the_reason_and_other_rows_continue(self):
        # 流水可以补登到已锁账的日期（只是证据），但不能补记那天的收款；其余行照常入账。
        order = self.settled_order('500')
        Company.objects.update_or_create(pk=1, defaults={'locked_through': '2026-09-05'})
        rows = [('2026-09-01', '10000', '客户'), ('2026-09-10', '-500', '供应商')]
        result = self.put(self.folder(auto=True), bank_file(rows))
        self.assertEqual((result['posted'], result['waiting']), (1, 1))
        self.assertRegex(self.entries()[0]['note'], '认领到.*但没能入账：业务已锁账至 2026-09-05')
        self.assertEqual((finance.balance(order.entry), finance.balance(self.receivable())), (0, 10000))

    def test_retry_after_reversal_does_not_post_again(self):
        folder = self.folder(auto=True)
        user = self.users['finance']
        data = bank_file([('2026-09-01', '10000', '客户')]).read()
        key = str(uuid.uuid4())

        def upload():
            return inbox.upload(user, key, folder, SimpleUploadedFile('流水.xlsx', data))

        result = upload()
        self.assertEqual(result['posted'], 1)
        self.act(result['id'], 'revert', {'reason': '错账期'})
        self.assertEqual(upload()['status'], 'reverted')
        self.assertFalse(BankMatch.objects.filter(reversal_of=None, reversal=None).exists())

    def test_whole_file_is_reverted_and_can_be_processed_again(self):
        orders = [self.settled_order(amount) for amount in ('120', '230')]
        folder = self.folder(auto=True)
        rows = [('2026-09-01', '10000', '客户'), ('2026-09-02', '-350', '供应商'), ('2026-09-03', '-9', '银行')]
        file = self.put(folder, bank_file(rows))['id']
        self.act(file, 'revert', {}, status=400)
        done = self.act(file, 'revert', {'reason': '对错了账期'})
        self.assertEqual((done['status'], done['posted'], done['waiting']), ('reverted', 0, 3))
        self.assertEqual([finance.balance(order.entry) for order in orders], [120, 230])
        self.assertEqual(finance.balance(self.receivable()), 10000)
        self.assertEqual({banking.remaining(bank) for bank in BankRecord.objects.all()}, {10000, 350, 9})
        self.assertFalse(BankMatch.objects.filter(reversal_of=None, reversal=None).exists())
        self.act(file, 'revert', {'reason': '再撤一次'}, status=409)
        # 撤销后的行不会被后面的文件自动重新入账，只有在这份文件上点「重新处理」才会。
        self.put(folder, bank_file([('2026-09-04', '7', '甲')], start='10641'))
        self.assertEqual(finance.balance(self.receivable()), 10000)
        again = self.act(file)
        self.assertEqual((again['status'], again['posted'], again['waiting']), ('done', 1, 2))
        self.assertEqual(finance.balance(self.receivable()), 0)

    def test_revert_can_void_the_bank_rows_and_leaves_manual_matches_alone(self):
        folder = self.folder()
        rows = [('2026-09-01', '3000', '客户'), ('2026-09-02', '-9', '银行')]
        file = self.put(folder, bank_file(rows))['id']
        income = BankRecord.objects.get(amount=3000)
        entry = self.receivable()
        self.post('finance', f'bank-records/{income.pk}/allocate/', {'entry': entry.pk, 'amount': '3000'})
        done = self.act(file, 'revert', {'reason': '传错账户', 'void_records': True})
        # 人工认领过的那一行不动，并说明原因；其余流水作废。
        self.assertEqual((done['status'], finance.balance(entry)), ('done', 7000))
        self.assertIn('有 1 行没能撤销', done['message'])
        income.refresh_from_db()
        self.assertEqual(income.void_reason, '')
        self.assertEqual(BankRecord.objects.get(amount=-9).void_reason, '传错账户')

    def test_rows_finished_on_the_bank_page_leave_the_list(self):
        folder = self.folder()
        file = self.put(folder, bank_file([('2026-09-01', '3000', '客户'), ('2026-09-02', '-9', '银行')]))['id']
        self.assertEqual(self.counts(file), (0, 0, 2))
        income = BankRecord.objects.get(amount=3000)
        body = {'entry': self.receivable().pk, 'amount': '3000'}
        self.post('finance', f'bank-records/{income.pk}/allocate/', body)
        self.assertEqual(self.counts(file), (0, 0, 1))
        labels = {row['row']: row['status_label'] for row in self.entries(file=file, view='all')}
        self.assertEqual(labels, {3: '已由人工处理', 4: '要人处理'})
        # 手续费这类不用对账的标为不用处理，也能恢复；流水本身不变。
        fee = next(row['id'] for row in self.entries())
        self.post('finance', 'inbox/entries/dismiss/', {'ids': [fee]}, status=400)
        self.post('purchaser', 'inbox/entries/dismiss/', {'ids': [fee], 'reason': '手续费'}, status=403)
        self.post('finance', 'inbox/entries/dismiss/', {'ids': [fee], 'reason': '手续费'})
        self.assertEqual((self.entries(), self.counts(file)), ([], (0, 0, 0)))
        self.assertEqual(banking.remaining(BankRecord.objects.get(amount=-9)), 9)
        self.post('finance', 'inbox/entries/dismiss/', {'ids': [fee], 'undo': True})
        self.assertEqual(len(self.entries()), 1)

    def test_long_files_continue_from_where_they_stopped(self):
        folder = self.folder()
        rows = [(f'2026-09-0{day}', '10', '甲') for day in range(1, 6)]
        with patch.object(inbox, 'BUDGET', -1):
            result = self.put(folder, bank_file(rows))
            calls = 1
            while result['more']:
                result = self.act(result['id'], data={'since': result['since']})
                calls += 1
        self.assertEqual((calls, result['waiting']), (5, 5))
        self.assertTrue(all(row['note'] for row in self.entries()))
        self.assertTrue(InboxFile.objects.get().processed_at)

    def test_missing_own_account_can_be_filled_or_come_from_the_folder(self):
        rows = [('2026-09-01', '100', '甲')]
        folder = self.folder()
        result = self.put(folder, bank_file(rows, account=''))
        self.assertEqual((result['status'], result['account_required']), ('rejected', True))
        self.assertIn('未包含本方账号', result['message'])
        self.act(result['id'], data={'account': '不是账号'}, status=400)
        self.assertEqual(self.act(result['id'], data={'account': ACCOUNT})['status'], 'done')
        bound = self.folder(account='999988887777')
        self.assertEqual(self.put(bound, bank_file([('2026-09-02', '5', '乙')], account=''))['status'], 'done')
        self.assertEqual(BankRecord.objects.get(amount=5).account, '999988887777')
        # 目录绑定了账号，放进另一个账户的流水会被拦下。
        other = self.put(bound, bank_file([('2026-09-03', '6', '丙')], start='1005'))
        self.assertEqual(other['status'], 'rejected')
        self.assertIn('不一致', other['message'])

    def test_busy_folder_and_altered_original_are_not_processed(self):
        folder = self.folder()
        other = connection.copy()
        try:
            with other.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_lock(%s, %s)', [inbox.LOCK, folder])
            message = str(self.put(folder, bank_file([('2026-09-01', '100', '甲')]), status=409))
        finally:
            other.close()
        self.assertIn('正在处理另一份文件', message)
        # 文件已经收下，等目录空下来再处理。
        file = InboxFile.objects.get()
        self.assertEqual((file.status, BankRecord.objects.count()), ('pending', 0))
        path = Path(file.file.path)
        original = path.read_bytes()
        path.write_bytes(bank_file([('2026-09-01', '99999', '甲')]).read())
        self.assertIn('原件和上传时不一致', str(self.act(file.pk, status=409)))
        path.write_bytes(original)
        self.assertEqual(self.act(file.pk)['status'], 'done')

    def test_others_are_reminded_once_when_something_is_left(self):
        folder = self.folder(name='工行流水')
        other = type(self.users['finance']).objects.create_user(username='f2', role='finance', wecom_userid='F2')
        with patch.object(inbox, 'notify_on_commit') as notify:
            file = self.put(folder, bank_file([('2026-09-01', '10000', '客户'), ('2026-09-02', '-9', '银行')]))['id']
            self.act(file)
            self.assertEqual(notify.call_count, 1)
            users, title, description, path = notify.call_args.args
            self.assertEqual((users, title), ([other.pk], '收件目录「工行流水」有文件要处理'))
            self.assertIn('1 笔等确认入账，1 笔要人处理', description)
            self.assertEqual(path, f'/inbox?file={file}')
            # 全部对上的文件不打扰人。
            notify.reset_mock()
            self.act(file, data={'post': True})
            notify.assert_not_called()

    def test_trial_numbers_count_confirmed_and_undone_suggestions(self):
        folder = self.folder()
        self.put(folder, bank_file([('2026-09-01', '10000', '客户')]))
        bank = BankRecord.objects.get()
        self.post('finance', 'bank-records/confirm-suggestions/', {'ids': [bank.pk]})
        trial = self.get('admin', 'inbox/folders/')['trial']
        self.assertEqual((trial['accepted'], trial['undone']), (1, 0))
        match = BankMatch.objects.get().pk
        self.post('finance', f'bank-records/{bank.pk}/unmatch/', {'match': match, 'reason': '对错了'})
        self.assertEqual(self.get('admin', 'inbox/folders/')['trial']['undone'], 1)

    def test_original_file_downloads_only_for_the_folder_roles(self):
        file = bank_file([('2026-09-01', '100', '甲')], name='九月.xlsx')
        content = file.read()
        file.seek(0)
        pk = self.put(self.folder(), file)['id']
        url = f'/api/business/inbox/files/{pk}/download/'
        response = self.clients['finance'].get(url)
        self.assertEqual(b''.join(response.streaming_content), content)
        self.assertEqual(self.clients['purchaser'].get(url).status_code, 403)
        InboxFolder.objects.update(roles=[])
        self.assertEqual(self.clients['finance'].get(url).status_code, 403)


class InboxBillTests(InboxFixtures, TestCase):
    number = '531065300001720250425001576422'

    def setUp(self):
        super().setUp()
        from .test_bills import enable_bill_account

        self.account = enable_bill_account()

    def test_inconsistent_bank_evidence_or_rounded_number_is_not_registered(self):
        from .test_bills import BANK_RAW_HEADERS, _bank_raw_row, _xlsx_upload

        folder = self.folder('bills', auto=True)
        mismatch = self.put(folder, self.raw({'amount': '92000.01'}))
        self.assertIn('子票区间', mismatch['message'])
        self.assertEqual(mismatch['status'], 'pending')
        row = _bank_raw_row(trade_date='2026-09-12')
        row[-1] = '已撤回'
        abnormal = self.put(folder, _xlsx_upload(BANK_RAW_HEADERS, [row]))
        self.assertIn('历史状态', abnormal['message'])
        self.assertEqual(abnormal['status'], 'pending')
        row[0] = int(self.number)
        rounded = self.put(folder, _xlsx_upload(BANK_RAW_HEADERS, [row]))
        self.assertEqual(rounded['status'], 'rejected')
        self.assertIn('丢失精度', rounded['message'])
        self.assertFalse(AcceptanceBill.objects.exists())
        self.assertFalse(Payment.objects.exists())

    def test_unknown_or_changed_account_requires_new_review(self):
        folder = self.folder('bills', auto=True)
        self.account.is_active = False
        self.account.save()
        pending = self.put(folder, self.raw({}))
        self.assertEqual(pending['status'], 'pending')
        self.assertIn('本方账号', pending['message'])
        self.account.is_active = True
        self.account.save()
        self.act(pending['id'], data={'post': True, 'review_id': pending['review_id']}, status=409)
        Company.objects.filter(pk=1).update(name='另一家公司')
        mismatch = self.put(folder, self.raw({'note': '再次导出'}))
        self.assertIn('机构名称', mismatch['message'])
        self.assertEqual(mismatch['status'], 'pending')
        self.assertFalse(AcceptanceBill.objects.exists())
        self.assertFalse(Payment.objects.exists())

    def test_review_shows_last_bill_after_two_hundred_rows(self):
        rows = [{'bill_no': str(10**29 + i)} for i in range(201)]
        rows[-1]['note'] = '附' * 120
        pending = self.put(self.folder('bills'), self.raw(*rows))
        sample = InboxFile.objects.get(pk=pending['id']).summary['sample']
        self.assertEqual(len(sample['rows']), 201)
        self.assertIn(rows[-1]['note'], sample['rows'][-1]['values'])
        self.assertIn('处理结果', sample['columns'])
        self.assertFalse(AcceptanceBill.objects.exists())

    def raw(self, *rows):
        from .test_bills import BANK_RAW_HEADERS, _bank_raw_row, _csv_upload

        return _csv_upload(
            BANK_RAW_HEADERS,
            [_bank_raw_row(**{'trade_date': '2026-09-12', 'counterparty': self.customer.name, **row}) for row in rows],
            '电票清单.csv',
        )

    def test_trial_manual_and_receipt_do_not_record_a_second_payment(self):
        self.folder('bills', roles=['warehouse'], status=400)
        folder = self.folder('bills')
        self.put(folder, self.raw({}), role='warehouse', status=403)
        trial = self.put(folder, self.raw({}), trial='1', status=200)
        self.assertIn(self.number, trial['sample'][0])
        self.assertFalse(InboxFile.objects.exists())
        self.assertFalse(AcceptanceBill.objects.exists())
        entry = self.project.entries.get(kind='receivable')
        self.post(
            'finance',
            f'entries/{entry.pk}/pay/',
            {
                'amount': '500',
                'date': '2026-09-12',
                'method': 'bank_acceptance',
                'reference': self.number,
            },
        )
        preview = self.put(folder, self.raw({'amount': '500', 'sub_range': ''}))
        self.assertEqual((preview['status'], preview['ready']), ('pending', 1))
        pk = preview['id']
        self.assertFalse(AcceptanceBill.objects.exists())
        self.act(pk, data={'post': True, 'review_id': 'stale'}, status=409)
        body = {'post': True, 'review_id': preview['review_id']}
        self.act(pk, data=body, role='warehouse', status=403)
        self.assertEqual(self.act(pk, data=body)['posted'], 1)
        self.act(pk, data=body, status=409)
        self.act(pk, 'revert', {'reason': '不能整份撤销'}, status=409)
        bill = AcceptanceBill.objects.get()
        self.assertEqual(bill.source['file_sha256'], InboxFile.objects.get().sha256)
        for n in (1, 0):
            self.assertEqual(self.post('finance', 'acceptance-bills/auto-apply/', {'ids': [bill.pk]})['count'], n)
        self.assertEqual(BillMatch.objects.get().payment, Payment.objects.get())

    def test_bank_only_successful_rows_are_automatic_and_history_is_preserved(self):
        folder = self.folder('bills', auto=True)
        rows = [{}, {'result': '票交所处理未成功'}, {'result': '票交所处理成功，对方拒绝签收'}, {'result': '处理中'}]
        data = self.put(folder, self.raw(*rows))
        self.assertEqual((data['status'], data['posted'], data['invalid']), ('done', 1, 3))
        self.put(folder, self.raw(*rows), status=409)
        other = self.put(folder, self.raw({'note': '再导出'}, {'sub_range': '1-3000', 'amount': '30'}))
        self.assertEqual((other['known'], other['posted']), (1, 1))
        for changed in (
            {'trade_date': '2026-09-13'},
            {'counterparty': '不同单位'},
            {'sub_range': '1-8000'},
            {'sub_range': ''},
        ):
            result = self.put(folder, self.raw({'bill_no': 'OTHER-123'}, changed))
            self.assertEqual(result['status'], 'rejected', result)
        self.assertEqual(AcceptanceBill.objects.count(), 2)
        self.assertFalse(Payment.objects.exists())

    def test_void_or_sibling_registration_invalidates_old_batch(self):
        folder = self.folder('bills')
        pending = self.put(folder, self.raw({}))
        other = self.folder('bills', auto=True)
        self.put(other, self.raw({}))
        self.act(pending['id'], data={'post': True, 'review_id': pending['review_id']}, status=409)
        bill = AcceptanceBill.objects.get()
        self.post('finance', f'acceptance-bills/{bill.pk}/void/', {'reason': '重复上传'})
        result = self.act(pending['id'])
        self.assertEqual(result['status'], 'rejected')
        self.assertIn('作废', result['message'])
        self.assertEqual(AcceptanceBill.objects.count(), 1)

    def test_missing_receipt_evidence_and_mail_require_review(self):
        from apps.business.services import inbox_drop

        pk = self.folder('bills', auto=True, drop_user=self.users['finance'].pk, mail_from=['bank@example.com'])
        folder = InboxFolder.objects.get(pk=pk)
        inbox_drop.receive(folder, '银行清单.csv', self.raw({}).read(), mailed_from='bank@example.com')
        file = InboxFile.objects.get()
        self.assertEqual(file.status, 'pending')
        self.assertEqual(self.act(file.pk)['ready'], 1)
        for row in ({'op_type': '申请'}, {'result': ''}):
            data = self.put(pk, self.raw(row))
            self.assertTrue(data['review'])
            self.assertEqual(data['status'], 'pending')
        self.assertFalse(AcceptanceBill.objects.exists())
        self.assertFalse(Payment.objects.exists())


class InboxInvoiceTests(InboxFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(freeze_today('2026-12-01'))
        Company.objects.update_or_create(pk=1, defaults={'name': OWN[1], 'tax_id': OWN[0]})
        self.buyer = Partner.objects.create(code='TAX-C', name=BUYER[1], kind='customer', tax_id=BUYER[0])

    def tax_file(self, *rows, name='发票.xlsx'):
        return SimpleUploadedFile(name, workbook(list(rows)))

    def test_review_of_existing_invoices_creates_no_new_documents(self):
        folder = self.folder('invoice', auto=True)
        self.put(folder, self.tax_file(invoice(1)))
        for _ in range(2):
            review = self.get('finance', 'agents/suggestions/', {'review': 1})
            self.assertIn('发票关联复核', str(review['checks']))
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertNotIn('财务助手', str(self.get('purchaser', 'agents/suggestions/', {'review': 1})['checks']))

    def test_auto_post_setting_checked_again_after_recognition(self):
        folder = self.folder('invoice', auto=True)
        original = transfers.preview

        def changed(*args, **kwargs):
            result = original(*args, **kwargs)
            InboxFolder.objects.filter(pk=folder).update(auto_post=False)
            return result

        with patch.object(transfers, 'preview', side_effect=changed):
            result = self.put(folder, self.tax_file(invoice(1)))
        self.assertEqual(result['status'], 'rejected')
        self.assertFalse(Invoice.objects.exists())

    def test_dismissed_invoice_is_not_imported_with_another_row(self):
        folder = self.folder('invoice')
        self.put(folder, self.tax_file(invoice(1)))
        entry = self.entries()[0]
        self.post('finance', 'inbox/entries/dismiss/', {'ids': [entry['id']], 'reason': '仅作留档'})
        InboxFolder.objects.filter(pk=folder).update(auto_post=True)
        self.put(folder, self.tax_file(invoice(1), invoice(2)))
        self.assertEqual(Invoice.objects.get().invoice_number, number(2))

    def test_click_registers_and_exceptions_say_why(self):
        folder = self.folder('invoice')
        rows = [
            invoice(1),
            invoice(2, seller=SELLER, buyer=OWN),
            invoice(3, 发票状态='作废'),
            invoice(4, net=-1000, tax=-130, 是否正数发票='否', 备注=f'被红冲蓝字数电发票号码：{number(9)}'),
        ]
        result = self.put(folder, self.tax_file(*rows))
        self.assertEqual((result['status'], result['ready'], result['waiting']), ('done', 1, 2))
        self.assertEqual(Invoice.objects.count(), 0)
        notes = {row['number']: row['note'] for row in self.entries()}
        self.assertEqual(set(notes), {number(1), number(2), number(4)})
        self.assertIn('请先在基础资料建档', notes[number(2)])
        self.assertIn('红字发票不自动登记', notes[number(4)])
        done = self.act(result['id'], data={'post': True})
        self.assertEqual((done['posted'], done['ready'], done['waiting']), (1, 0, 2))
        self.assertEqual(Invoice.objects.get().invoice_number, number(1))
        # 供应商建档后重新处理，同一份文件里那一张就能登记。
        Partner.objects.create(code='TAX-S', name=SELLER[1], kind='supplier', tax_id=SELLER[0])
        again = self.act(result['id'], data={'post': True})
        self.assertEqual((again['posted'], again['waiting']), (2, 1))
        self.assertEqual(Invoice.objects.count(), 2)

    def test_purchase_reference_keeps_new_and_legacy_unlinked_input_pending_without_reimport(self):
        folder = self.folder('invoice', auto=True)
        Partner.objects.create(code='TAX-GAP', name=SELLER[1], kind='supplier', tax_id=SELLER[0])
        result = self.put(folder, self.tax_file(invoice(6, seller=SELLER, buyer=OWN, 备注='ＰＯ２６０３０９１１')))
        self.assertEqual((result['posted'], result['waiting']), (0, 1), result)
        self.assertIn('PO26030911', self.entries()[0]['note'])
        InboxEntry.objects.filter(file_id=result['id']).update(state='posted', note='不用关联')
        row = self.entries()[0]
        self.assertEqual((row['status'], row['status_label']), ('link', InboxEntry.State.LINK.label))
        self.assertIn('PO26030911', row['note'])
        self.assertEqual(self.counts(result['id']), (0, 0, 1))
        self.post('finance', 'inbox/entries/dismiss/', {'ids': [row['id']], 'reason': '留台账待核'})
        self.assertEqual(self.entries(), [])
        self.assertEqual(Invoice.objects.count(), 1)

    def test_auto_registration_asks_only_when_an_order_could_own_it(self):
        folder = self.folder('invoice', auto=True)
        first = self.put(folder, self.tax_file(invoice(1)))
        self.assertEqual((first['posted'], first['waiting']), (1, 0))
        self.assertIn('没有待开票的单据，不用关联', self.entries(view='all')[0]['note'])
        # 该客户还有两张没开完票的合同，金额也对不上：登记后请人确认属于哪一张。
        self.customer.name, self.customer.tax_id = '客户甲', '91110000TESTCUS01X'
        self.customer.save()
        self.active_project()
        second = self.put(folder, self.tax_file(invoice(2, buyer=(self.customer.tax_id, '客户甲'))))
        self.assertEqual((second['posted'], second['waiting']), (0, 1))
        row = self.entries()[0]
        self.assertIn('还有 2 张合同没开完票', row['note'])
        self.assertEqual(row['status_label'], '已登记，待确认属于哪张单')
        sale = self.project.sale
        links = [{'invoice': row['invoice'], 'sale': sale.pk}]
        self.post('finance', 'invoices/match/', {'links': links})
        self.assertEqual(self.entries(), [])

    def test_overlapping_exports_ask_about_the_same_invoice_once(self):
        folder = self.folder('invoice', auto=True)
        red = invoice(4, net=-1000, tax=-130, 是否正数发票='否')
        stranger = invoice(2, seller=SELLER, buyer=OWN)
        first = self.put(folder, self.tax_file(invoice(1), red, stranger))
        self.assertEqual(first['waiting'], 2)
        entry = next(row['id'] for row in self.entries() if row['number'] == number(4))
        self.post('finance', 'inbox/entries/dismiss/', {'ids': [entry], 'reason': '蓝字发票已作废重开'})
        second = self.put(folder, self.tax_file(invoice(1), red, stranger, invoice(5)))
        # 已登记的跳过，标过不用处理的不再问，还没解决的只在新文件里算一次。
        self.assertEqual((second['known'], second['posted'], second['waiting']), (1, 1, 1))
        self.assertEqual(self.counts(first['id']), (1, 0, 0))
        self.assertEqual([row['number'] for row in self.entries()], [number(2)])

    def test_voided_at_the_tax_bureau_but_live_here_is_flagged(self):
        folder = self.folder('invoice', auto=True)
        self.put(folder, self.tax_file(invoice(1)))
        result = self.put(folder, self.tax_file(invoice(1, 发票状态='作废')))
        self.assertEqual(result['waiting'], 1)
        self.assertIn('台账中该发票仍有效', self.entries()[0]['note'])
        self.post('finance', f'invoices/{Invoice.objects.get().pk}/void/', {'reason': '税务已作废'})
        self.assertEqual(self.entries(), [])

    def test_revert_voids_invoices_and_processing_again_registers_them(self):
        folder = self.folder('invoice', auto=True)
        file = self.put(folder, self.tax_file(invoice(1), invoice(2)))['id']
        done = self.act(file, 'revert', {'reason': '传错了公司'})
        self.assertEqual((done['status'], done['posted'], done['waiting']), ('reverted', 0, 0))
        self.assertEqual(set(Invoice.objects.values_list('void_reason', flat=True)), {'传错了公司'})
        again = self.act(file)
        self.assertEqual((again['status'], again['posted']), ('done', 2))
        self.assertEqual(Invoice.objects.filter(void_reason='').count(), 2)

    def test_missing_company_details_reject_the_file_with_the_fix(self):
        Company.objects.update(name='', tax_id='')
        result = self.put(self.folder('invoice'), self.tax_file(invoice(1)))
        self.assertEqual(result['status'], 'rejected')
        self.assertIn('公司资料', result['message'])


class BankBalanceTests(SimpleTestCase):
    def steps(self, values, start=1000, stamps=None):
        rows, balance = [], Decimal(start)
        for index, value in enumerate(values):
            source = {'balance': str(balance + value), 'timestamp': f'2026-09-0{(stamps or [1] * 9)[index]} 10:00:00'}
            rows.append(bank_balance._step(value, source, index + 1))
            balance += value
        return rows

    def test_order_does_not_matter_but_every_step_must_connect(self):
        rows = self.steps([100, -30, 50, -7])
        for order in ([0, 1, 2, 3], [3, 2, 1, 0], [2, 0, 3, 1]):
            self.assertEqual(bank_balance._chain([rows[i] for i in order]), (1000, 1113))
        self.assertIsNone(bank_balance._chain([rows[0], rows[2], rows[3]]))
        # 两段各自连贯但互不相接，也不算。
        self.assertIsNone(bank_balance._chain([*rows, *self.steps([5, -5], start=9)]))

    def test_rows_that_cancel_out_start_from_the_earliest_one(self):
        rows = self.steps([100, -100], stamps=[1, 2])
        self.assertEqual(bank_balance._chain(rows), (1000, 1000))
        self.assertEqual(bank_balance._chain(rows[::-1]), (1000, 1000))

    def test_break_is_reported_where_the_better_direction_stops(self):
        rows = self.steps([1, 2, 3, 4])
        rows[2] = rows[2]._replace(closing=rows[2].closing + 9)
        self.assertEqual(bank_balance._first_break(rows).row, 4)


# 测试中引用的固定日期须早于冻结的今天，避免用例随真实日期失效。
assert TODAY < '2026-09-30'


class InboxTableTests(InboxFixtures, TestCase):
    """物料等业务表格走原有的表格导入：整份通过才导入，导入一次，不能整份撤销。"""

    def items(self, *names, bad=False):
        labels = [label for label, _ in transfers.SCHEMAS['items'][1]]
        book = Workbook()
        book.active.append(labels)
        for name in names:
            values = {'物料名称': name, '规格': f'{name}-1', '单位': '件', '物料类别': '不存在' if bad else '标准件'}
            values['产品编码类别'] = '标准件'
            book.active.append([values.get(label, '') for label in labels])
        stream = io.BytesIO()
        book.save(stream)
        return SimpleUploadedFile('物料.xlsx', stream.getvalue())

    def test_waits_for_a_person_then_imports_once(self):
        folder = self.folder('items', roles=['purchaser'])
        result = self.put(folder, self.items('甲阀', '乙阀'), role='purchaser')
        self.assertEqual((result['status'], result['ready'], result['table']), ('pending', 2, True), result)
        self.assertFalse(Item.objects.filter(name='甲阀').exists())
        sample = self.get('purchaser', 'inbox/files/', {'file': result['id']})['results'][0]['sample']
        self.assertIn('甲阀', sample['rows'][0]['values'])
        self.assertNotIn('sample', self.get('purchaser', 'inbox/files/')['results'][0])
        self.act(result['id'], role='finance', status=403)
        done = self.act(result['id'], data={'post': True}, role='purchaser')
        self.assertEqual((done['status'], done['posted'], done['ready']), ('done', 2, 0), done)
        self.assertEqual(Item.objects.filter(name__in=['甲阀', '乙阀']).count(), 2)
        self.act(result['id'], data={'post': True}, role='purchaser', status=409)
        self.act(result['id'], 'revert', {'reason': '错'}, role='purchaser', status=409)

    def test_automatic_folder_imports_and_one_bad_row_stops_the_whole_file(self):
        folder = self.folder('items', roles=['purchaser'], auto=True)
        self.assertEqual(self.put(folder, self.items('丙阀'), role='purchaser')['posted'], 1)
        bad = self.put(folder, self.items('丁阀', bad=True), role='purchaser')
        self.assertEqual(bad['status'], 'rejected', bad)
        self.assertIn('第 2 行', bad['message'])
        self.assertFalse(Item.objects.filter(name='丁阀').exists())
        self.act(bad['id'], 'remove', role='purchaser')

    def test_roles_follow_the_import_and_other_folders_stay_hidden(self):
        self.folder('items', roles=['finance'], status=400)
        self.folder('payments', roles=['finance'], status=400)
        self.folder('bank')
        view = self.get('purchaser', 'inbox/folders/')
        self.assertEqual((view['folders'], view['trial']), ([], None))
        # 报销票据人人能放，所以都能打开收件目录，但看不到别的岗位的目录。
        self.assertEqual(self.get('warehouse', 'inbox/folders/')['folders'], [])
