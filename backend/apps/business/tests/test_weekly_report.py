"""经营周报与项目周报：数字由程序算，AI 只润色且逐行核对。数据均为虚构。"""

import json
import uuid

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.business import reports
from apps.business.models import Delivery, Entry, Partner, Payment, Project
from apps.core.models import AuditLog, Company
from apps.core.tests.ai_server import FakeAI, configure

from .test_commercial_chain import BusinessFixtures, freeze_today


class WeeklyFixtures(BusinessFixtures):
    def setUp(self):
        self.setup_business()
        cache.clear()
        self.enterContext(freeze_today('2026-12-22'))
        self.change = lambda section, lines: lines
        self.ai = self.enterContext(FakeAI(self.answer))
        configure(self.ai.url)
        Partner.objects.filter(pk=self.customer.pk).update(name='秘密客户甲')
        self.customer.refresh_from_db()
        self.mine = self.project('绝密产线一', 'manager', '1200.50')
        self.other = self.project('绝密产线二', 'general_manager', '300')

    def project(self, name, manager, owed):
        project = Project.objects.create(
            code=f'PRJ-{Project.objects.count() + 1}',
            name=name,
            customer=self.customer,
            manager=self.users[manager],
            status='active',
            due_date='2026-12-01',
        )
        Entry.objects.create(project=project, kind='receivable', title='尾款', amount=owed, due_date='2026-11-01')
        return project

    def answer(self, body, path):
        sent = json.loads(body['messages'][-1]['content'])
        return {
            'sections': [
                {'key': section['key'], 'lines': self.change(section['key'], section['lines'])}
                for section in sent['sections']
            ]
        }

    def sent(self):
        return json.dumps([request['body'] for request in self.ai.requests], ensure_ascii=False)

    def switch(self, on=True):
        company = Company.objects.get(pk=1)
        company.ai_settings = {**company.ai_settings, 'report_polish': on}
        company.save(update_fields=['ai_settings'])

    def weekly(self, role='admin', status=200, **params):
        return self.get(role, 'reports/weekly/', {'scope': 'business', **params}, status=status)

    def polish(self, role='admin', status=200, **data):
        return self.post(role, 'reports/weekly/', {'scope': 'business', **data}, status=status)

    def lines(self, report, key):
        return next(section['lines'] for section in report['sections'] if section['key'] == key)


class WeeklyReportTests(WeeklyFixtures, TestCase):
    def test_business_report_uses_report_figures_without_any_ai(self):
        report = self.weekly()
        total = reports.summary({})['summary']['overdue_receivable']
        self.assertEqual(total, '1500.50')
        self.assertIn('逾期应收合计 ¥1,500.50', self.lines(report, 'owed')[0])
        self.assertIn('秘密客户甲：逾期应收 ¥1,500.50。', self.lines(report, 'owed'))
        self.assertIn('绝密产线一：交期 2026-12-01，已过 21 天。', self.lines(report, 'delay'))
        self.assertEqual(
            [section['title'] for section in report['sections']], ['本周变化', '超支', '延期', '欠款', '下周要点']
        )
        self.assertTrue(report['text'].startswith('经营周报（2026-12-16 至 2026-12-22）'))
        self.assertEqual(report['ai'], {'available': False, 'used': False, 'provider': '', 'note': ''})
        self.assertEqual(self.ai.requests, [])

    def test_week_changes_add_up_payments_delivery_and_the_seven_day_window(self):
        entry = Entry.objects.get(project=self.mine)
        for amount, date in (('100', '2026-12-16'), ('23', '2026-12-22'), ('999', '2026-12-15')):
            Payment.objects.create(entry=entry, amount=amount, date=date, reason='测试回款')
        Delivery.objects.create(code='D1', project=self.mine, quantity=2, shipped_date='2026-12-20')
        lines = self.lines(self.weekly(), 'changes')
        self.assertIn('客户回款 ¥123.00，对外付款 ¥0.00。', lines)
        self.assertIn('发货 2 台，终验收 0 批。', lines)
        own = self.lines(self.weekly('manager', scope='project'), 'changes')
        self.assertEqual(own, ['绝密产线一：发货 2 台。'])

    def test_who_may_read_which_report(self):
        for role in ('admin', 'general_manager'):
            self.weekly(role)
        for role in ('manager', 'finance', 'purchaser', 'sales_manager'):
            self.weekly(role, status=403)
        user = self.users['manager']
        user.management_reports = True
        user.save(update_fields=['management_reports'])
        self.weekly('manager')
        for role in ('finance', 'purchaser', 'member'):
            self.weekly(role, status=403, scope='project')
        own = self.weekly('manager', scope='project')
        self.assertIn('绝密产线一', own['text'])
        self.assertNotIn('绝密产线二', own['text'])
        self.assertIn('绝密产线二', self.weekly('general_manager', scope='project')['text'])
        single = self.weekly('manager', scope='project', project=self.mine.pk)
        self.assertEqual(self.lines(single, 'owed'), ['绝密产线一：逾期应收 ¥1,200.50。'])
        self.weekly('manager', status=404, scope='project', project=self.other.pk)
        self.weekly(status=400, scope='other')

    def test_extra_roles_do_not_widen_the_project_report(self):
        user = self.users['manager']
        user.additional_roles = ['purchaser', 'finance']
        user.save(update_fields=['additional_roles'])
        self.assertNotIn('绝密产线二', self.weekly('manager', scope='project')['text'])

    def test_switch_is_off_by_default_and_only_admin_turns_it_on(self):
        self.assertIn('还没有开启', str(self.polish(status=400)))
        self.assertEqual(self.ai.requests, [])

        def save(role, data, status=200):
            client = APIClient()
            client.force_authenticate(self.users[role])
            response = client.post(
                '/api/core/ai/settings/', data, format='json', HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4())
            )
            self.assertEqual(response.status_code, status, response.data)
            return response.data

        save('general_manager', {'report_polish': True}, status=403)
        save('admin', {'report_polish': 'yes'}, status=400)
        self.assertTrue(save('admin', {'report_polish': True})['report_polish'])
        self.assertTrue(save('admin', {'documents': False})['report_polish'])
        self.assertTrue(AuditLog.objects.filter(operation='company.ai', detail__report_polish=True).exists())
        self.assertTrue(self.weekly()['ai']['available'])

    def test_names_are_sent_as_codes_and_restored(self):
        self.switch()
        self.change = lambda key, lines: [f'本周情况：{line}' for line in lines]
        report = self.polish()
        self.assertTrue(report['ai']['used'], report['ai'])
        self.assertIn('本周情况：秘密客户甲：逾期应收 ¥1,500.50。', self.lines(report, 'owed'))
        sent = self.sent()
        for secret in ('秘密客户甲', '绝密产线', 'PRJ-'):
            self.assertNotIn(secret, sent)
        for code in ('〔客户A〕', '〔项目A〕', '1,500.50'):
            self.assertIn(code, sent)
        self.assertTrue(AuditLog.objects.filter(operation='ai.ask', resource='ai:weekly_report').exists())

    def test_an_unfaithful_draft_is_discarded(self):
        self.switch()
        program = self.weekly()['sections']

        def edit(section, change):
            return lambda key, lines: change(list(lines)) if key == section else lines

        cases = {
            '编造数字': edit('owed', lambda lines: [lines[0] + '环比增加 12%。', *lines[1:]]),
            '改金额': edit('owed', lambda lines: [lines[0].replace('1,500.50', '1,600.50'), *lines[1:]]),
            '换单位': edit('owed', lambda lines: [lines[0].replace('¥1,500.50', '21万元'), *lines[1:]]),
            '汉字数字': edit('delay', lambda lines: [lines[0] + '另有三个项目。', *lines[1:]]),
            '张冠李戴': edit('owed', lambda lines: [lines[1], lines[0], *lines[2:]]),
            '丢代号': edit('delay', lambda lines: ['有项目延期。', *lines[1:]]),
            '代号去括号': edit('delay', lambda lines: [lines[0] + '项目Z也要盯。', *lines[1:]]),
            '多一行': edit('next', lambda lines: [*lines, '建议加快回款。']),
            '少一区': lambda key, lines: [] if key == 'changes' else lines,
        }
        for name, change in cases.items():
            with self.subTest(name):
                cache.clear()
                self.change = change
                report = self.polish()
                self.assertFalse(report['ai']['used'])
                self.assertIn('已弃用', report['ai']['note'])
                self.assertEqual(report['sections'], program)

    def test_provider_failure_falls_back_to_the_program_draft(self):
        self.switch()
        self.ai.answer = lambda body, path: (500, {'error': 'x'})
        report = self.polish()
        self.assertFalse(report['ai']['used'])
        self.assertIn('以下是程序生成的原稿', report['ai']['note'])
        self.assertIn('秘密客户甲', report['text'])

    def test_project_report_polish_stays_in_scope(self):
        self.switch()
        report = self.polish('manager', scope='project', project=self.mine.pk)
        self.assertTrue(report['ai']['used'], report['ai'])
        self.assertEqual(timezone.localdate().isoformat(), report['period']['end'])
        self.assertNotIn('300.00', self.sent())
        self.polish('manager', status=404, scope='project', project=self.other.pk)
        self.polish('manager', status=403)
