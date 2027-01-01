"""数据自己进来：指定邮箱的附件进收件目录，考勤从企业微信打卡月报取。数据均为虚构，不连真实服务。"""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from apps.accounts.models import User
from apps.business.models import (
    BankMatch,
    BankRecord,
    HRAttendanceRecord,
    InboxFile,
    InboxFolder,
    MailMessage,
)
from apps.business.services import bank_suggest, mailroom
from apps.core.models import Company
from apps.core.tests.imap_server import letter

from .test_autopilot import RuleFixtures
from .test_commercial_chain import freeze_today
from .test_inbox import InboxFixtures, bank_file
from .test_mailroom import SUPPLIER, MailFixtures

BANK = 'statement@bank.example.com'
WECOM = 'apps.core.wecom.'


class MailFolderTests(MailFixtures, InboxFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.receive()
        self.finance = self.users['finance'].pk

    def send(self, *files, sender=BANK, number='<m1@bank>'):
        self.box.put(letter(sender, '电子对账单', number=number, files=list(files)))
        with self.captureOnCommitCallbacks(execute=True):
            mailroom.collect()

    def statement(self):
        return bank_file([('2026-09-01', '100', '测试客户', '货款')]).read()

    def test_only_bank_and_invoice_folders_take_mail_and_one_address_has_one_folder(self):
        self.folder(mail_from=[BANK], status=400)  # 没选以谁的名义
        self.folder(mail_from=['不是邮箱'], drop_user=self.finance, status=400)
        self.folder('delivery', roles=['warehouse'], mail_from=[BANK], drop_user=self.users['warehouse'].pk, status=400)
        first = self.folder(mail_from=[f' {BANK.upper()} '], drop_user=self.finance)
        self.assertEqual(InboxFolder.objects.get(pk=first).mail_from, [BANK])
        self.folder(mail_from=[BANK], drop_user=self.finance, status=400)
        shown = {row['id']: row for row in self.get('finance', 'inbox/folders/')['folders']}
        self.assertEqual(shown[first]['mail_from'], [])

    def test_statement_is_registered_once_but_never_posted_without_a_person(self):
        folder = self.folder(auto=True, mail_from=[BANK], drop_user=self.finance)
        content = self.statement()  # 重新生成一次，文件里的时间会变
        self.send(('流水.xlsx', content))
        file = InboxFile.objects.get()
        self.assertEqual((file.folder_id, file.mailed_from, file.created_by_id), (folder, BANK, self.finance))
        self.assertEqual(file.status, 'done')
        self.assertEqual(BankRecord.objects.count(), 1)
        self.assertFalse(BankMatch.objects.exists())
        self.assertTrue(BankRecord.objects.filter(bank_suggest.by_hand()).exists())
        # 重新处理也不会自动入账，只有点「入账」才会。
        self.act(file.pk)
        self.assertFalse(BankMatch.objects.exists())
        self.assertIsNotNone(MailMessage.objects.get().handled_at)
        # 银行重发同一份：不再登记，也不报错。
        self.send(('流水.xlsx', content), number='<m2@bank>')
        self.assertEqual((InboxFile.objects.count(), BankRecord.objects.count()), (1, 1))
        self.assertFalse(self.mail('admin'))

    def test_other_senders_and_stopped_folders_are_ignored(self):
        self.folder(mail_from=[BANK], drop_user=self.finance)
        self.send(('流水.xlsx', self.statement()), sender='x@other.example.com')
        self.assertFalse(MailMessage.objects.exists())
        InboxFolder.objects.update(is_active=False)
        self.send(('流水.xlsx', self.statement()), number='<m2@bank>')
        self.assertFalse(MailMessage.objects.exists())

    def test_supplier_letters_are_still_read_as_letters(self):
        self.folder(mail_from=[BANK], drop_user=self.finance)
        self.send(('流水.xlsx', self.statement()), sender=SUPPLIER)
        self.assertEqual(MailMessage.objects.get().partner, self.supplier)
        self.assertFalse(InboxFile.objects.exists())

    def test_archives_are_reported_once(self):
        self.folder(mail_from=[BANK], drop_user=self.finance)
        with patch('apps.business.services.mailroom.notify_on_commit') as notify:
            self.send(('对账单.zip', b'PK'), ('logo.png', b'png'))
            mailroom.collect()
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(notify.call_args.args[0], [self.users['finance']])
        self.assertIn('对账单.zip', notify.call_args.args[2])
        self.assertNotIn('logo.png', notify.call_args.args[2])


def month_data(account, **values):
    """接口文档里的结构：时长都是秒。"""
    return {
        'base_info': {'record_type': 1, 'name': account, 'departs_name': '装配部', 'acctid': account},
        'summary_info': {'work_days': 20, 'standard_work_sec': 20 * 8 * 3600} | values.pop('summary', {}),
        'exception_infos': values.pop('exceptions', []),
        'sp_items': values.pop('items', []),
        'overwork_info': values.pop('overtime', {}),
    }


class CheckinTests(RuleFixtures, InboxFixtures, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.enterContext(freeze_today('2026-10-05'))
        User.objects.update(wecom_userid='', is_active=True)
        self.worker, self.boss = self.users['member'], self.users['manager']
        for user, account in ((self.worker, 'ZhangSan'), (self.boss, 'LiSi')):
            User.objects.filter(pk=user.pk).update(wecom_userid=account)
        self.datas = [month_data('zhangsan'), month_data('LiSi')]
        self.answer = {'errcode': 0}
        self.calls = []
        company, _ = Company.objects.get_or_create(pk=1, defaults={'name': '测试公司'})
        company.wecom_enabled, company.wecom_corp_id, company.wecom_agent_id = True, 'corp', '1000002'
        company.save()
        self.enterContext(patch(f'{WECOM}_is_ready', return_value=True))
        self.enterContext(patch(f'{WECOM}get_access_token', return_value='token'))
        self.enterContext(patch(f'{WECOM}_http_json', self.http))

    def http(self, url, payload=None, *, timeout=5):
        self.calls.append((url, payload))
        return {'datas': self.datas} | self.answer

    def fetch(self, month='2026-09', role='admin', status=200):
        return self.post(role, 'hr-attendance/fetch/', {'month': month}, status=status)

    def row(self, found, user):
        return next(row for row in found['rows'] if row['employee'] == user.pk)

    def test_month_is_turned_into_attendance_and_confirmed_like_a_file(self):
        self.datas[0] = month_data(
            'zhangsan',
            exceptions=[
                {'exception': 1, 'count': 2, 'duration': 900},
                {'exception': 3, 'count': 1, 'duration': 0},
            ],
            items=[
                {'type': 1, 'name': '年假', 'time_type': 0, 'duration': 86400, 'count': 1},
                {'type': 1, 'name': '事假', 'time_type': 1, 'duration': 4 * 3600, 'count': 1},
                {'type': 3, 'name': '出差', 'time_type': 0, 'duration': 2 * 86400, 'count': 1},
                {'type': 100, 'name': '外勤次数', 'time_type': 0, 'duration': 0, 'count': 3},
            ],
            overtime={
                'workday_over_sec': 7200,
                'workdays_over_as_money': 7200,
                'restdays_over_sec': 28800,
                'restdays_over_as_vacation': 28800,
            },
        )
        found = self.fetch()
        url, payload = self.calls[0]
        self.assertIn('/checkin/getcheckin_monthdata?access_token=token', url)
        # 2026-09-01 和 2026-09-30 北京时间零点。
        self.assertEqual((payload['starttime'], payload['endtime']), (1788192000, 1790697600))
        self.assertEqual(sorted(payload['useridlist']), ['LiSi', 'ZhangSan'])
        row = self.row(found, self.worker)
        expected = {
            'scheduled_days': '20.0',
            'actual_days': '18.5',
            'late_count': 2,
            'late_minutes': 15,
            'missing_card_count': 1,
            'annual_leave_days': '1.0',
            'personal_leave_days': '0.5',
            'business_trip_days': '2.0',
            'overtime_workday_hours': '2.0',
            'overtime_weekend_hours': '0.0',
            'overtime_comp_hours': '8.0',
        }
        self.assertEqual({name: row[name] for name in expected}, expected)
        self.assertTrue(any('没有绑定企业微信' in text for text in found['missing']))
        self.assertFalse(HRAttendanceRecord.objects.exists())
        self.post('admin', 'hr-attendance/confirm/', {'preview_token': found['preview_token']})
        self.assertEqual(HRAttendanceRecord.objects.count(), 2)

    def test_unknown_leave_and_undecided_overtime_wait_for_a_person(self):
        self.datas[0] = month_data(
            'zhangsan',
            items=[{'type': 1, 'name': '福利假', 'time_type': 0, 'duration': 86400, 'count': 1}],
            overtime={'workday_over_sec': 7200},
        )
        row = self.row(self.fetch(), self.worker)
        self.assertEqual(row['review_status'], 'pending_review')
        self.assertIn('福利假', row['auto_findings'][0])
        self.assertIn('2.0 小时', row['auto_findings'][1])
        self.assertEqual(row['overtime_workday_hours'], '0.0')

    def test_refusals_are_explained_and_running_month_is_not_taken(self):
        self.fetch('2026-10', status=400)
        self.assertFalse(self.calls)
        self.fetch(role='member', status=403)
        self.answer = {'errcode': 48002, 'errmsg': 'api forbidden'}
        self.assertIn('可调用接口的应用', str(self.fetch(status=400)))

    def test_expired_token_is_renewed_once(self):
        self.answer = {'errcode': 42001}
        self.fetch(status=400)
        self.assertEqual(len(self.calls), 2)

    def test_rule_takes_last_month_once_and_never_overwrites(self):
        self.rule('attendance', 'admin', day=6)
        self.run_rules()
        self.assertFalse(self.calls)
        self.rule('attendance', 'admin', day=3)
        self.run_rules()
        self.assertEqual(HRAttendanceRecord.objects.filter(period__month='2026-09').count(), 2)
        self.assertIn('已导入 2 人', self.record(rule='attendance').detail)
        record = HRAttendanceRecord.objects.get(employee=self.worker)
        self.post('admin', f'hr-attendance/{record.pk}/resolve/', {'actual_days': '19', 'resolution_note': '已核对'})
        cache.clear()
        self.run_rules()
        record.refresh_from_db()
        self.assertEqual((str(record.actual_days), len(self.calls)), ('19.0', 1))

    def test_rule_says_why_and_does_not_hammer_the_service(self):
        self.answer = {'errcode': 48002}
        self.rule('attendance', 'admin')
        self.run_rules()
        self.run_rules()
        self.assertEqual(len(self.calls), 1)
        row = self.record(rule='attendance')
        self.assertFalse(row.done)
        self.assertIn('没有取到', row.detail)
        self.answer = {'errcode': 0}
        cache.clear()
        self.run_rules()
        self.assertTrue(HRAttendanceRecord.objects.exists())
