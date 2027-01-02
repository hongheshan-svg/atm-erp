"""用一句话查数据：AI 只写条件、看不到数据；结果按提问人的权限，由程序计算。数据均为虚构。"""

import json

from django.test import TestCase

from apps.business.models import Stock
from apps.business.services import ask_data
from apps.core.models import AuditLog

from .test_layouts import RecognitionFixtures


def plan(dataset, **values):
    return {
        'answerable': True, 'reason': '', 'title': '查询', 'dataset': dataset, 'filters': [], 'columns': [],
        'group_by': [], 'measures': [], 'sort_by': '', 'descending': False, 'limit': 100, **values,
    }  # fmt: skip


def where(field, op, *values):
    return {'field': field, 'op': op, 'values': list(values)}


def measure(field, how='sum'):
    return {'field': field, 'how': how}


class AskTests(RecognitionFixtures, TestCase):
    def ask(self, answer, role='admin', status=200, **data):
        self.answer = answer
        return self.post(role, 'ask/', {'question': '测试问题', **data}, status=status)

    def test_every_dataset_runs_and_no_business_data_is_sent(self):
        type(self.supplier).objects.filter(pk=self.supplier.pk).update(name='华强精工测试厂')
        self.supplier.refresh_from_db()
        type(self.project).objects.filter(pk=self.project.pk).update(name='秘密产线甲')
        self.project.refresh_from_db()
        type(self.item).objects.filter(pk=self.item.pk).update(name='特制夹爪乙')
        self.item.refresh_from_db()
        self.purchase(self.project, qty='5', price='100')
        self.settled_order('80')
        for name, dataset in ask_data.DATASETS.items():
            with self.subTest(name):
                fields = ask_data._fields(dataset)
                result = self.ask(plan(name, columns=list(fields)))
                self.assertTrue(result['answered'], result)
                self.assertEqual(len(result['columns']), min(len(fields), 12))
                numbers = [key for key, (kind, _) in fields.items() if kind in 'nm']
                for key in numbers:
                    self.ask(plan(name, measures=[measure(key)]))
        sent = self.sent()
        for secret in (self.supplier.name, self.project.name, self.item.name):
            self.assertNotIn(secret, sent)
        self.assertNotIn(
            '测试问题', json.dumps(list(AuditLog.objects.values_list('detail', flat=True)), ensure_ascii=False)
        )

    def test_filters_groups_and_totals_are_computed_by_the_program(self):
        self.purchase(self.project, qty='5', price='100')
        self.purchase(self.project, qty='2', price='10.55', over_bom_reason='补')
        rows = self.ask(
            plan(
                'purchases',
                columns=['original_po', 'supplier_name', 'amount'],
                measures=[measure('amount'), measure('', 'count')],
                sort_by='amount',
                filters=[where('status', 'eq', '待收货'), where('supplier_name', 'contains', self.supplier.name[:2])],
            )
        )
        self.assertEqual([row[2] for row in rows['rows']], ['21.10', '500.00'], rows)
        self.assertEqual([item['value'] for item in rows['totals']], ['521.10', '2'])
        self.assertIn('状态等于待收货', rows['conditions'])
        grouped = self.ask(
            plan(
                'purchase_lines',
                group_by=[{'field': 'order_date', 'part': 'month'}],
                measures=[measure('amount'), measure('open_quantity')],
            )
        )
        self.assertEqual(grouped['rows'], [['2026-09', '521.10', '7']])
        none = self.ask(
            plan('purchases', filters=[where('order_date', 'lt', '2020-01-01')], measures=[measure('amount')])
        )
        self.assertEqual((none['matched'], none['totals'][0]['value']), (0, None))
        self.assertIn('没有符合条件', none['notices'][0])

    def test_answers_follow_the_asking_person(self):
        self.purchase(self.project, qty='5', price='100')
        offered = {item['label'] for item in self.get('warehouse', 'ask/')['datasets']}
        self.assertIn('采购单', offered)
        review = self.get('warehouse', 'agents/suggestions/', {'review': 1})
        counts = {row['label']: row['count'] for row in review['sources']}
        self.assertEqual(set(counts), offered)
        self.assertGreater(counts['采购单'], 0)
        self.assertFalse(offered & {'应收应付与费用', '银行流水', '项目成本与毛利', '发票'})
        # 仓库看不到采购价：字段不提供，硬要查也不给。
        refused = self.ask(plan('purchases', measures=[measure('amount')]), role='warehouse')
        self.assertFalse(refused['answered'])
        self.assertNotIn('采购金额', self.sent())
        self.assertFalse(self.ask(plan('bank_records'), role='warehouse')['answered'])
        # 没参与项目的成员查不到该项目的任务。
        everyone = self.ask(plan('projects', measures=[measure('', 'count')]))['matched']
        self.assertGreater(everyone, 0)
        self.project.members.clear()
        self.assertEqual(self.ask(plan('projects', columns=['name']), role='member')['matched'], 0)

    def test_chat_only_returns_scoped_results_and_rechecks_permissions_after_ai(self):
        from unittest.mock import patch

        from rest_framework.exceptions import PermissionDenied

        from apps.business.services import ask_data

        member = self.users['member']
        self.project.members.clear()
        with patch.object(ask_data.ai, 'ask', return_value=[plan('projects', title='虚构金额', columns=['name'])]):
            result = ask_data.ask(member, {'question': '看项目'}, chat=True)
        self.assertEqual((result['title'], result['matched']), ('项目', 0))
        self.assertNotIn(self.project.name, str(result['rows']))
        for attempt, expected in (
            (plan('bank_records'), '查询类别不在本次可用范围'),
            (plan('purchases', columns=['amount']), '查询字段或条件不在当前可用范围'),
            (plan('purchases', answerable=False, reason='虚构金额'), '未识别出具体的业务查询'),
        ):
            with patch.object(ask_data.ai, 'ask', return_value=[attempt]):
                refused = ask_data.ask(self.users['warehouse'], {'question': '采购金额'}, chat=True)
                self.assertFalse(refused['answered'])
                self.assertIn(expected, refused['reason'])
                self.assertNotIn('虚构金额', str(refused))
        with patch.object(ask_data.ai, 'ask', return_value=[plan('projects')]):
            self.assertFalse(
                ask_data.ask(self.users['admin'], {'question': '查库存'}, chat=True, dataset='stocks')['answered']
            )

        def revoke(*args, **kwargs):
            type(member).objects.filter(pk=member.pk).update(is_active=False)
            return [plan('projects')]

        with patch.object(ask_data.ai, 'ask', side_effect=revoke), patch.object(ask_data, '_run') as execute:
            with self.assertRaises(PermissionDenied):
                ask_data.ask(member, {'question': '看项目'}, chat=True)
            execute.assert_not_called()

    def test_wrong_conditions_are_rewritten_once_then_refused(self):
        answers = [
            plan('purchases', filters=[where('status', 'eq', '已完结')]),
            plan('purchases', columns=['original_po']),
        ]
        self.assertTrue(self.ask(lambda body: answers.pop(0))['answered'])
        self.assertIn('值只能是', json.dumps(self.ai.requests[-1]['body'], ensure_ascii=False))
        for bad in (
            plan('没有'),
            plan('purchases', columns=['密码']),
            plan('purchases', filters=[where('order_date', 'gte', '上个月')]),
            plan('purchases', measures=[measure('supplier_name')]),
        ):
            self.assertFalse(self.ask(bad)['answered'])
        self.assertEqual(
            self.ask({**plan(''), 'answerable': False, 'reason': '没有天气数据'})['reason'], '没有天气数据'
        )
        self.ask(plan('purchases'), status=400, question='')

    def test_dates_that_do_not_exist_are_sent_back(self):
        result = self.ask(plan('payments', filters=[where('date', 'lte', '2026-11-31')]))
        self.assertFalse(result['answered'])

    def test_follow_up_carries_the_last_query_and_mixed_units_are_flagged(self):
        first = self.ask(plan('stocks', measures=[measure('quantity')]))
        self.ask(plan('stocks', columns=['item_name']), previous=first['plan'])
        self.assertIn('上一次', json.dumps(self.ai.requests[-1]['body'], ensure_ascii=False))
        other = type(self.item).objects.create(code='U2', name='电缆', unit='米')
        for item in (self.item, other):
            Stock.objects.create(item=item, location='主仓', quantity=1, value=1)
        self.assertIn('2 种单位', self.ask(plan('stocks', measures=[measure('quantity')]))['notices'][0])

    def test_project_code_and_name_queries_work_across_datasets_and_cross_match(self):
        from apps.business.models import Task

        type(self.project).objects.filter(pk=self.project.pk).update(code='A2608-01', name='精密涂装线')
        self.project.refresh_from_db()
        Task.objects.create(project=self.project, title='电气接线', kind='assembly', assignee=self.users['member'])
        # 按项目编号查 projects（含去掉横杠/小写）
        by_code = self.ask(plan('projects', columns=['code', 'name'], filters=[where('code', 'contains', 'a260801')]))
        self.assertEqual(by_code['rows'], [['A2608-01', '精密涂装线']])
        # AI 误把项目编号填进 name 字段时也能命中
        swapped = self.ask(plan('projects', columns=['code', 'name'], filters=[where('name', 'contains', 'A2608-01')]))
        self.assertEqual(swapped['rows'], [['A2608-01', '精密涂装线']])
        # AI 误把项目名称填进 code 字段时也能命中
        swapped_back = self.ask(
            plan('projects', columns=['code', 'name'], filters=[where('code', 'contains', '涂装线')])
        )
        self.assertEqual(swapped_back['rows'], [['A2608-01', '精密涂装线']])
        # 任务、应收等关联数据集也支持按 project_code 与 project_name 双向查询
        task_by_code = self.ask(
            plan('tasks', columns=['project_code', 'title'], filters=[where('project_code', 'contains', 'A2608-01')])
        )
        self.assertIn(['A2608-01', '电气接线'], task_by_code['rows'])
        task_swapped = self.ask(
            plan('tasks', columns=['project_code', 'title'], filters=[where('project_name', 'contains', 'A2608-01')])
        )
        self.assertIn(['A2608-01', '电气接线'], task_swapped['rows'])
