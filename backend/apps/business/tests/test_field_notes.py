"""现场速记：AI 只拆条和照抄，项目、人员、日期、时长由程序对应；保存仍走原接口。数据均为虚构。"""

from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase, TestCase

from apps.business.models import Delivery, DeliveryPunchItem, Project, Task, TimeDraft
from apps.business.services.field_notes import relative_day, spoken_hours
from apps.core.tests.ai_server import configure

from .test_layouts import RecognitionFixtures
from .test_paper_reading import photo


def item(kind, excerpt, **values):
    empty = dict.fromkeys(('title', 'detail', 'project', 'person', 'task', 'delivery', 'date', 'hours'), '')
    return {**empty, 'task_kind': '', 'stage': '', 'kind': kind, 'excerpt': excerpt, **values}


class SpokenTests(SimpleTestCase):
    today = date(2026, 9, 30)  # 周三

    def test_relative_days_are_computed_by_the_program(self):
        for phrase, future, expected in (
            ('昨天', False, date(2026, 9, 29)),
            ('大前天', False, date(2026, 9, 27)),
            ('下周三', True, date(2026, 10, 7)),
            ('上周五', False, date(2026, 9, 25)),
            ('周五', True, date(2026, 10, 2)),
            ('周五', False, date(2026, 9, 25)),
            ('三天后', True, date(2026, 10, 3)),
            ('10月8号', True, date(2026, 10, 8)),
            ('5号', True, date(2026, 10, 5)),
            ('5号', False, date(2026, 9, 5)),
            ('月底', True, date(2026, 9, 30)),
            ('下周', True, None),
            ('昨天或前天', False, None),
            ('2月30日', True, None),
            ('过几天', True, None),
        ):
            with self.subTest(phrase=phrase, future=future):
                self.assertEqual(relative_day(phrase, self.today, future=future), expected)

    def test_hours(self):
        for phrase, expected in (
            ('三个半小时', Decimal('3.5')),
            ('2小时半', Decimal('2.5')),
            ('半个小时', Decimal('0.5')),
            ('十二个小时', Decimal(12)),
            ('半天', Decimal(4)),
            ('三四个小时', None),
            ('2小时加3小时', None),
            ('一会儿', None),
        ):
            with self.subTest(phrase=phrase):
                self.assertEqual(spoken_hours(phrase)[0], expected)


class FieldNoteTests(RecognitionFixtures, TestCase):
    note = '自动装配线昨天我接线干了三个半小时。下周三让member复查护罩。客户说护罩有毛刺要整改。'

    def setUp(self):
        super().setUp()
        self.project.members.add(self.users['production_manager'])
        self.task = Task.objects.create(
            project=self.project, kind='assembly', title='接线', assignee=self.users['member']
        )
        self.delivery = Delivery.objects.create(
            code='DEL1', project=self.project, quantity=1, shipped_date=date(2026, 9, 1)
        )

    def read(self, *items, note=None, role='member', status=200):
        self.answer = {'items': list(items)}
        return self.post(role, 'field-notes/', {'text': note or self.note}, status=status)

    def three(self):
        return (
            item(
                'time', '昨天我接线干了三个半小时', project='自动装配线', person='我', task='接线',
                date='昨天', hours='三个半小时',
            ),
            item('task', '下周三让member复查护罩', title='复查护罩', project='自动装配线', person='member', date='下周三'),
            item('punch', '客户说护罩有毛刺要整改', title='护罩有毛刺', project='自动装配线', stage='sat'),
        )  # fmt: skip

    def test_items_are_matched_by_the_program_and_saved_through_existing_endpoints(self):
        result = self.read(*self.three(), role='production_manager')
        time, task, punch = result['items']
        self.assertEqual((time['project'], time['task'], time['date'], time['hours']),
                         (self.project.pk, self.task.pk, '2026-09-29', '3.5'))  # fmt: skip
        self.assertEqual((task['assignee'], task['date']), (self.users['member'].pk, '2026-10-07'))
        self.assertEqual((punch['delivery'], punch['stage']), (self.delivery.pk, 'sat'))
        rights = next(row for row in result['projects'] if row['id'] == self.project.pk)
        self.assertTrue(rights['punch'])
        self.assertIn('assembly', rights['task_kinds'])
        self.assertNotIn('design', rights['task_kinds'])
        # 读取本身不写任何业务数据。
        self.assertEqual(
            (TimeDraft.objects.count(), DeliveryPunchItem.objects.count(), Task.objects.count()), (0, 0, 1)
        )
        data = {'task': time['task'], 'date': time['date'], 'hours': time['hours'], 'reason': '接线'}
        first = self.post('member', 'time/self-drafts/', data, key='card-1', status=201)
        again = self.post('member', 'time/self-drafts/', data, key='card-1', status=201)
        self.assertEqual((first, TimeDraft.objects.count()), (again, 1))
        url = f'deliveries/{punch["delivery"]}/punch-items/'
        body = {'title': punch['title'], 'stage': punch['stage']}
        self.post('member', url, body, status=403)
        for _ in range(2):
            self.post('production_manager', url, body, key='card-2', status=201)
        self.assertEqual(DeliveryPunchItem.objects.count(), 1)
        repeated = self.read(*self.three(), role='production_manager')
        self.assertIn('同名记录', '；'.join(repeated['items'][2]['warnings']))

    def test_no_create_right_is_reported_and_only_the_note_is_sent(self):
        self.customer.name = '某某精机'
        self.customer.save()
        result = self.read(*self.three())
        rights = next(row for row in result['projects'] if row['id'] == self.project.pk)
        self.assertEqual((rights['task_kinds'], rights['punch']), ([], False))
        self.assertEqual(rights['manager_name'], 'manager')
        sent = self.sent()
        self.assertIn(self.note, sent)
        for secret in (self.project.code, self.customer.name, '10000.00'):
            self.assertNotIn(secret, sent.replace(self.note, ''))

    def test_other_peoples_hours_and_unreasonable_hours(self):
        note = '自动装配线今天张三接线干了8小时，我接线干了30小时，昨天我接线干了13小时'
        other, huge, long = self.read(
            item('time', '张三接线', project='自动装配线', person='张三', task='接线', date='今天', hours='8小时'),
            item('time', '我接线', project='自动装配线', task='接线', date='今天', hours='30小时'),
            item('time', '昨天我接线', project='自动装配线', task='接线', date='昨天', hours='13小时'),
            note=note,
        )['items']  # fmt: skip
        self.assertEqual(other['other_person'], '张三')
        self.assertIn('只能填报自己的工时', '；'.join(other['warnings']))
        self.assertEqual(huge['hours'], '')
        self.assertEqual(long['hours'], '13')
        self.assertIn('超过一天的合理工时', '；'.join(long['warnings']))

    def test_ambiguous_or_invented_values_are_left_blank(self):
        second = Project.objects.create(
            code='PRJ-X', name='自动装配线二期', manager=self.users['manager'], status='active', project_type='research'
        )
        second.members.add(self.users['member'])
        hidden = Project.objects.create(
            code='PRJ-H', name='保密线', manager=self.users['manager'], status='active', project_type='research'
        )
        first, invented, unseen = self.read(
            item('task', '装配线那边要换气管', title='换气管', project='装配线'),
            # 原话里没有的项目和日期一律不认。
            item('task', '装配线那边要换气管', title='换气管', project='自动装配线二期', date='2026-10-01'),
            item('task', '保密线要换气管', title='换气管', project='保密线'),
            note='装配线那边要换气管；保密线要换气管',
        )['items']
        self.assertIsNone(first['project'])
        self.assertEqual(sorted(first['project_candidates']), sorted([self.project.pk, second.pk]))
        self.assertEqual((invented['project'], invented['date']), (None, ''))
        self.assertIsNone(unseen['project'])
        self.assertNotIn(
            hidden.pk, [row['id'] for row in self.read(item('other', '保密线'), note='保密线')['projects']]
        )
        self.get('member', 'field-notes/', {'project': hidden.pk}, status=403)

    def test_me_means_the_speaker_only_when_on_the_project(self):
        note = '自动装配线我明天去换气管'
        row = item('task', note, title='换气管', project='自动装配线', person='我', date='明天')
        self.assertEqual(self.read(row, note=note)['items'][0]['assignee'], self.users['member'].pk)
        outsider = self.read(row, note=note, role='warehouse')['items'][0]
        self.assertIsNone(outsider['assignee'])

    def test_bad_answers_limits_roles_and_photo_permission(self):
        self.answer = {'items': [item('pay', '付款给供应商')]}
        self.post('member', 'field-notes/', {'text': '付款'}, status=400)
        self.read(status=400)
        self.post('member', 'field-notes/', {'text': '长' * 2001}, status=400)
        for role in ('sales_manager', 'hr_admin'):
            self.read(*self.three(), role=role, status=403)
        configure(self.ai.url, documents=False)
        self.upload('field-notes/', photo(), role='member', status=400)
        self.assertEqual(Task.objects.count(), 1)

    def test_photo_is_read(self):
        self.answer = {'items': [item('task', '换气管', title='换气管', project='自动装配线')]}
        result = self.upload('field-notes/', photo(), role='member')
        self.assertEqual(result['items'][0]['project'], self.project.pk)
        self.assertIn('没有原话可核对', result['notices'][0])
