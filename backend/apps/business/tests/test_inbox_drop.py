"""服务器文件夹：以指定的人收下、只收一次、收不了的退回并写明原因。数据均为虚构。"""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings

from apps.business.models import BankRecord, InboxFile, InboxFolder
from apps.business.services import inbox, inbox_drop

from .test_inbox import InboxFixtures, bank_file

ROWS = [('2026-09-01', '100', '测试客户', '货款')]


class InboxDropTests(InboxFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(INBOX_DROP_ROOT=str(self.root)))
        self.enterContext(patch.object(inbox_drop, 'SETTLE', 0))

    def shared(self, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            folder = self.folder(name='工行/流水', drop_user=self.users['finance'].pk, **extra)
        return folder, self.root / f'{folder}-工行_流水'

    def test_drop_user_is_rechecked_after_scan(self):
        pk, _ = self.shared()
        folder = InboxFolder.objects.select_related('drop_user').get(pk=pk)
        InboxFolder.objects.filter(pk=pk).update(drop_user=None)
        self.assertTrue(inbox_drop.receive(folder, '测试.xlsx', bank_file(ROWS).read()))
        self.assertFalse(InboxFile.objects.exists())
        self.assertIn('未指定', self.get('admin', 'inbox/folders/')['folders'][0]['intake'])
        self.assertFalse(self.get('finance', 'inbox/folders/')['folders'][0]['intake'])

    def test_bank_bill_shared_folder_feeds_automatic_reconciliation_only_once(self):
        from apps.business.models import AcceptanceBill, AgentSetting, BillMatch, Payment

        from .test_bills import BANK_RAW_HEADERS, _bank_raw_row, _csv_upload, enable_bill_account

        enable_bill_account()
        _, place = self.shared(flow='bills', auto=True)
        row = _bank_raw_row(
            counterparty=self.customer.name, trade_date='2026-09-12', amount='10000.00', sub_range='1-1000000'
        )
        content = _csv_upload(BANK_RAW_HEADERS, [row]).read()
        (place / '电票清单.csv').write_bytes(content)
        self.assertEqual(inbox_drop.scan(), 1)
        bill = AcceptanceBill.objects.get()
        self.assertEqual(bill.created_by, self.users['finance'])
        self.assertFalse(Payment.objects.exists())
        self.post('admin', 'agents/settings/finance/', {'enabled': True, 'auto': True})
        AgentSetting.objects.filter(name='finance').update(owner=self.users['finance'])
        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                self.post('finance', 'agents/check/', {})
        self.assertEqual(BillMatch.objects.get(bill=bill).payment, Payment.objects.get())
        self.assertEqual(Payment.objects.get().entry.project, self.project)
        (place / '重复清单.csv').write_bytes(content)
        inbox_drop.scan()
        self.assertEqual(AcceptanceBill.objects.count(), 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_file_is_taken_in_the_chosen_persons_name_and_only_once(self):
        folder, place = self.shared()
        self.assertTrue(place.is_dir())
        self.assertEqual(self.get('admin', 'inbox/folders/')['folders'][0]['drop_place'], place.name)
        content = bank_file(ROWS).read()
        (place / '流水.xlsx').write_bytes(content)
        self.assertEqual(inbox_drop.scan(), 1)
        file = InboxFile.objects.get()
        self.assertEqual((file.created_by, file.status), (self.users['finance'], 'done'))
        self.assertEqual(BankRecord.objects.count(), 1)
        (place / '又一份.xlsx').write_bytes(content)
        inbox_drop.scan()
        self.assertEqual(InboxFile.objects.count(), 1)
        self.assertEqual([path.name for path in place.iterdir()], ['已收'])
        self.assertEqual(sorted(path.name for path in (place / '已收').rglob('*.xlsx')), ['又一份.xlsx', '流水.xlsx'])
        self.assertEqual(inbox_drop.scan(), 0)

    def test_person_is_told_when_the_file_needs_attention(self):
        _, place = self.shared()
        # 没有开自动入账，读出来的流水等人确认。
        self.settled_order('100')
        (place / '流水.xlsx').write_bytes(bank_file([('2026-09-01', '-100', '供应商', '货款')]).read())
        with patch.object(inbox, 'notify_on_commit') as notify:
            inbox_drop.scan()
        self.assertIn(self.users['finance'].pk, notify.call_args.args[0])

    def test_unusable_files_are_put_aside_with_the_reason(self):
        _, place = self.shared()
        (place / '图纸.dwg').write_bytes(b'x')
        (place / '~$流水.xlsx').write_bytes(b'x')
        (place / '下载中.xlsx.part').write_bytes(b'x')
        outside = self.root / '机密.xlsx'
        outside.write_bytes(bank_file(ROWS).read())
        os.symlink(outside, place / '链接.xlsx')
        inbox_drop.scan()
        self.assertFalse(InboxFile.objects.exists())
        self.assertIn('只收', (place / '未收' / '图纸.dwg.原因.txt').read_text('utf-8'))
        self.assertTrue((place / '链接.xlsx').is_symlink())
        self.assertTrue((place / '~$流水.xlsx').exists())

    def test_file_still_being_copied_waits_for_the_next_round(self):
        _, place = self.shared()
        target = place / '流水.xlsx'
        target.write_bytes(b'half')
        with patch.object(inbox_drop.time, 'sleep', side_effect=lambda _: target.write_bytes(b'half and more')):
            self.assertEqual(inbox_drop.scan(), 0)
        self.assertTrue(target.exists())

    def test_interrupted_file_is_finished_next_time(self):
        _, place = self.shared()
        (place / '流水.xlsx').write_bytes(bank_file(ROWS).read())
        with patch.object(inbox, 'process', side_effect=inbox.Conflict('正忙')):
            inbox_drop.scan()
        self.assertTrue((place / '流水.xlsx').exists())
        self.assertFalse(BankRecord.objects.exists())
        inbox_drop.scan()
        self.assertEqual((InboxFile.objects.count(), BankRecord.objects.count()), (1, 1))
        self.assertFalse((place / '流水.xlsx').exists())

    def test_person_must_be_allowed_and_tickets_are_never_taken_for_others(self):
        self.folder(drop_user=self.users['purchaser'].pk, status=400)
        self.folder(flow='ticket', roles=['member'], drop_user=self.users['member'].pk, status=400)
        folder, place = self.shared()
        (place / '流水.xlsx').write_bytes(bank_file(ROWS).read())
        # 换了岗位的人名下不再收。
        InboxFolder.objects.filter(pk=folder).update(roles=[])
        inbox_drop.scan()
        self.assertFalse(InboxFile.objects.exists())

    def test_renamed_folder_keeps_its_place_and_others_do_not_see_the_setting(self):
        folder, place = self.shared()
        InboxFolder.objects.filter(pk=folder).update(name='改名')
        inbox_drop.scan()
        self.assertEqual([path.name for path in self.root.iterdir()], [place.name])
        view = self.get('finance', 'inbox/folders/')
        self.assertEqual((view['drop'], view['folders'][0]['drop_user']), (None, None))

    def test_without_a_shared_folder_nothing_happens(self):
        with override_settings(INBOX_DROP_ROOT=''):
            self.folder(drop_user=self.users['finance'].pk)
            self.assertEqual(inbox_drop.scan(), 0)
            self.assertIn('没有配置', self.get('admin', 'inbox/folders/')['drop']['problem'])
