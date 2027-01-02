"""网页右下角的助手：不绑定企业微信也能说话、发文件、点卡片，并按使用手册回答操作问题。数据均为虚构。"""

import base64
import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.business.models import (
    AssistantSkill,
    BOMLine,
    ChatItem,
    ChatMessage,
    ChatReminder,
    Partner,
    Stock,
    StockMove,
    Task,
    TimeDraft,
)
from apps.business.services import field_notes, transfers
from apps.business.services.chat import actions, guide, items, outgoing, papers, reminders, skills, talk, terms, watch
from apps.business.services.chat.catalog import SKILLS
from apps.business.services.chat.items import offer
from apps.core import ai
from apps.core.models import AuditLog, Company
from apps.core.permissions import ALL_ROLES

from .test_ask_data import plan
from .test_chat import PNG, ChatFixtures, noted
from .test_chat import said as row
from .test_commercial_chain import SUPPLIER_DETAILS
from .test_layouts import configure


def said(kind, **values):
    return {'items': [row(kind, **values)]}


class GuideTests(SimpleTestCase):
    def test_questions_lead_to_the_right_chapter(self):
        for question, title in {
            '发货日期填错了怎么改': '发货日期填错',
            '收货填错了怎么改': '收货或领料填错（反审入库、反审领料单）',
            '非标件改图怎么换版': '非标件改图（换版）',
            '怎么取企业微信考勤': '从企业微信自动取考勤',
            '岗位助手怎么启用': '岗位助手',
            '变更原因是什么': '材料成本按变更原因看',
        }.items():
            self.assertEqual(guide.find(question)[0].title, title, question)
        self.assertEqual(guide.find('zzz qqq'), [])

    def test_excerpt_reads_like_text_and_names_its_source(self):
        with patch.object(skills, '_own', return_value=[]):
            text = guide.excerpt(get_user_model()(role='manager'), '发货日期填错了怎么改')
        self.assertIn('更正发货日期', text)
        self.assertIn('来自使用手册：「发货日期填错」', text)
        table = guide.plain('| 甲 | 乙 |\n| --- | --- |\n| [一](x.md) | `二` |')
        self.assertEqual(table, '• 甲｜乙\n• 一｜二')


def tool_reply(*tools):
    calls = [
        {
            'id': 'call_' + uuid.uuid4().hex,
            'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(args, ensure_ascii=False)},
        }
        for name, args in tools
    ]
    return 200, {
        'choices': [
            {'message': {'role': 'assistant', 'content': None, 'tool_calls': calls}, 'finish_reason': 'tool_calls'}
        ],
        'usage': {'prompt_tokens': 43, 'completion_tokens': 12},
    }


def query_tool(dataset, **kwargs):
    return 'query_data', {
        k: v for k, v in plan(dataset, **kwargs).items() if k not in ('title', 'reason', 'answerable')
    }


class AnalysisTests(ChatFixtures, TestCase):
    def setUp(self):
        super().setUp()
        configure(self.ai.url, provider='deepseek', model='deepseek-flash')

    def test_bot_uses_native_tools_and_returns_only_computed_evidence(self):
        self.active_project()
        answer = self.say(
            'general_manager',
            '综合分析近期业务情况',
            said('query'),
            tool_reply(('cashflow', {'days': 30}), query_tool('projects', columns=['code'])),
            tool_reply(('project_risk', {'code': ''})),
            tool_reply(('finish', {'order': [1, 3, 2], 'action': 'cash'})),
        )
        self.assertIn('资金预测', answer)
        self.assertIn('在办及质保项目', answer)
        self.assertIn('项目**', answer)
        self.assertIn('按周核对', answer)
        bodies = [r['body'] for r in self.ai.requests if r['body'].get('tools')]
        self.assertEqual(len(bodies), 3)
        self.assertEqual(bodies[0]['thinking'], {'type': 'disabled'})
        self.assertEqual([m['role'] for m in bodies[1]['messages'][-3:]], ['assistant', 'tool', 'tool'])
        self.assertEqual(bodies[1]['messages'][-2]['tool_call_id'], bodies[1]['messages'][-3]['tool_calls'][0]['id'])
        self.assertNotIn('期初可用', str(bodies))
        logs = AuditLog.objects.filter(resource='ai:business-tools').order_by('pk')
        self.assertEqual(logs.count(), 3)
        self.assertEqual(logs.first().detail['tools'], ['cashflow', 'query_data'])
        self.assertEqual(logs.first().detail['tokens_in'], 43)
        self.assertNotIn('资金预测', ChatMessage.objects.latest('id').reply)

    def test_three_turns_finish_locally_without_fourth_request(self):
        self.active_project()
        answer = self.say(
            'general_manager',
            '综合分析近期业务情况',
            said('query'),
            tool_reply(('my_access', {})),
            tool_reply(('cashflow', {'days': 30})),
            tool_reply(('project_risk', {'code': ''})),
        )
        self.assertIn('查询上限', answer)
        self.assertEqual(len([r for r in self.ai.requests if r['body'].get('tools')]), 3)
        self.assertEqual(
            AuditLog.objects.filter(operation='ai.analysis').latest('id').detail,
            {'outcome': 'bounded', 'reads': 3, 'reason': 'limit'},
        )

    def test_six_reads_finish_without_extra_turn(self):
        answer = self.say(
            'general_manager',
            '综合分析近期业务情况',
            said('query'),
            tool_reply(('my_access', {}), ('my_work', {}), ('cashflow', {'days': 30})),
            tool_reply(('cashflow', {'days': 60}), ('cashflow', {'days': 90}), ('project_risk', {'code': ''})),
        )
        self.assertIn('查询上限', answer)
        self.assertEqual(len([r for r in self.ai.requests if r['body'].get('tools')]), 2)
        self.assertEqual(AuditLog.objects.filter(operation='ai.analysis').latest('id').detail['reads'], 6)

    def test_query_handles_scoped_column_labels_and_per_turn_ids_but_not_invalid_filters(self):
        self.active_project()
        first = tool_reply(('project_risk', {'code': ''}), ('erp_review', {}))
        next_call = tool_reply(query_tool('projects', columns=['项目编号'], sort_by='项目编号'))
        for reply in (first, next_call):
            reply[1]['choices'][0]['message']['tool_calls'][0]['id'] = 'call_0'
        result = self.say(
            'general_manager',
            '综合分析近期业务情况',
            said('query'),
            first,
            next_call,
            tool_reply(('finish', {'order': [3, 2, 1], 'action': 'none'})),
        )
        self.assertIn('项目编号', result)
        self.assertEqual(
            AuditLog.objects.filter(operation='ai.analysis').latest('id').detail,
            {'outcome': 'complete', 'reads': 3, 'reason': 'finish'},
        )
        messages = [r['body'] for r in self.ai.requests if r['body'].get('tools')][-1]['messages']
        ids = [item['tool_call_id'] for item in messages if item['role'] == 'tool']
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[-1], messages[-2]['tool_calls'][0]['id'])
        with patch('apps.business.services.ask_data._run') as run:
            bad = query_tool(
                'projects', columns=['项目编号'], filters=[{'field': '项目编号', 'op': 'eq', 'values': ['forged999']}]
            )
            self.say('general_manager', '综合分析近期业务情况', said('query'), tool_reply(bad))
            run.assert_not_called()
        detail = AuditLog.objects.filter(operation='ai.analysis').latest('id').detail
        self.assertEqual(detail.get('query_issue'), 'fields_or_conditions')
        self.assertNotIn('forged999', str(detail))

    def test_review_is_scoped_and_invalid_followup_is_counted(self):
        answer = self.say(
            'member',
            '综合分析近期业务情况',
            said('query'),
            tool_reply(('erp_review', {})),
            tool_reply(('payment_risk', {})),
        )
        self.assertIn('存量业务巡检', answer)
        self.assertNotIn('财务助手', answer)
        self.assertIn('只展示已核实', answer)
        row = AuditLog.objects.filter(operation='ai.analysis').latest('id')
        self.assertEqual(row.detail, {'outcome': 'partial', 'reads': 1, 'reason': 'invalid_tool'})

    def test_previous_project_order_requires_current_membership(self):
        project = self.active_project()
        code = project.code
        finish = tool_reply(('finish', {'order': [1], 'action': 'none'}))
        for still_member in (True, False):
            reply = self.say(
                'member',
                '请列出参与的业务清单',
                said('query'),
                tool_reply(query_tool('projects', columns=['code'], sort_by='code', descending=True, limit=1)),
                finish,
            )
            self.assertIn(code, reply)
            if not still_member:
                project.members.clear()
            response = self.say(
                'member',
                '刚才排第一的那条呢',
                said('query'),
                tool_reply(
                    query_tool('projects', columns=['code'], filters=[{'field': 'code', 'op': 'eq', 'values': [code]}])
                ),
                finish,
            )
            prompt = [r['body'] for r in self.ai.requests if r['body'].get('tools')][-1]['messages'][1]['content']
            self.assertEqual(json.loads(prompt)['上次项目顺序'], [code] if still_member else [])
            self.assertEqual(code in response, still_member)

    def test_unauthorized_tools_and_forged_fields_never_execute(self):
        for call in [
            ('cashflow', {'days': 30}),
            ('change_bank_account', {}),
            query_tool('purchases', columns=['amount']),
            ('query_data', {'dataset': 'projects'}),
            ('my_work', {'user': 'admin'}),
        ]:
            with patch('apps.business.services.ask_data._run') as run:
                reply = self.say('warehouse', '帮我综合分析一下', said('query'), tool_reply(call))
                self.assertIn('没有取得可核验', reply)
                run.assert_not_called()
        offered = self.ai.requests[-1]['body']['tools']
        self.assertFalse({'cashflow', 'project_risk', 'payment_risk'} & {r['function']['name'] for r in offered})
        self.assertFalse(ChatItem.objects.exists())

    def test_no_model_free_text_or_repeated_execution(self):
        response = self.say('member', '概括一下情况', said('query'), {'text': '虚构合计999999'})
        self.assertNotIn('999999', response)
        call = tool_reply(('my_access', {}))
        response = self.say('member', '说说我的岗位范围', said('query'), call, call)
        self.assertIn('只展示已核实', response)
        self.assertEqual(response.count('普通成员'), 1)

    def test_revoke_during_model_turn(self):
        from rest_framework.exceptions import PermissionDenied

        from apps.business.services.chat import analysis

        user = self.users['general_manager']

        def revoked(*args, **kwargs):
            get_user_model().objects.filter(pk=user.pk).update(role='member')
            return [tool_reply(('cashflow', {'days': 30}))[1]['choices'][0]['message']['tool_calls']]

        with patch.object(ai, 'ask', side_effect=revoked), patch.object(analysis, '_read') as read:
            with self.assertRaises(PermissionDenied):
                analysis.answer(user, '资金', [], ai.current())
            read.assert_not_called()

    def test_proactive_cash_notice_is_opt_in_and_rechecks_scope(self):
        from apps.business.services.chat import briefing

        user = self.users['general_manager']
        now = datetime(2026, 12, 21, 10)
        with (
            patch.object(briefing, 'cash_review', return_value=('当日实时数据', ['有风险'])),
            patch.object(briefing.timezone, 'localdate', return_value=now.date()),
        ):
            briefing.cash_ready(user, now)
            self.assertFalse(ChatItem.objects.exists())
            self.enable('finance', 'finance')
            briefing.cash_ready(user, now)
            briefing.cash_ready(user, now)
            briefing.cash_ready(self.users['warehouse'], now)
            card = ChatItem.objects.get(kind='cash_risk')
            self.assertEqual(card.user, user)
            self.assertNotIn('当日实时数据', card.detail)
            user.role = 'member'
            user.save()
            self.assertNotIn('当日实时数据', str(items.press(user, card.pk, 'check')))


class WebTests(ChatFixtures, TestCase):
    def setUp(self):
        super().setUp()
        # 网页上不需要绑定企业微信。
        for user in self.users.values():
            user.wecom_userid = ''
            user.save()

    def talk(self, role, text='', *answers, file=None, key=None, status=200):
        self.script(*answers)
        data = {'text': text, **({'file': file} if file else {})}
        response = self.clients[role].post(
            '/api/business/assistant/say/',
            data,
            format='multipart' if file else 'json',
            HTTP_IDEMPOTENCY_KEY=key or str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def click(self, role, card, button='ok', status=200):
        data = {'item': card['id'], 'round': card['round'], 'button': button}
        return self.post(role, 'assistant/press/', data, status=status)

    def open(self, role):
        return self.post(role, 'assistant/open/')

    def test_finance_invoice_model_round_trip_and_explicit_confirmation(self):
        from apps.business.models import Invoice, Payment

        self.active_project()
        inv = Invoice.objects.create(
            direction='output',
            invoice_date=self.today(),
            invoice_number='WEB-AMB',
            partner=self.customer,
            amount=Decimal('600.00'),
            note='按完成工装归属',
        )
        answer = {
            'results': [
                {
                    'invoice_id': inv.pk,
                    'action': 'link_sale',
                    'target_id': self.project.sale.pk,
                    'entry_id': None,
                    'allocations': [],
                    'expense_category': '',
                    'confidence': 'medium',
                    'reason': '核对设备简称',
                }
            ]
        }
        state = self.talk('finance', '用 AI 匹配发票', answer)
        self.assertIn('用 AI 匹配发票', state['ideas'])
        self.assertIn('按完成工装归属', self.sent())
        self.assertEqual(
            AuditLog.objects.filter(
                actor=self.users['finance'], operation='ai.ask', resource='ai:invoice-match'
            ).count(),
            1,
        )
        [card] = [c for c in state['cards'] if '发票归属核对' in c['title']]
        self.assertIn('核对设备简称', card['detail'])
        inv.refresh_from_db()
        self.assertIsNone(inv.sale_id)
        self.assertIn('不是发给你的', self.click('warehouse', card)['reply'])
        confirmed = self.click('finance', card)
        self.assertIn('已关联 1 张', confirmed['reply'])
        self.click('finance', card)
        inv.refresh_from_db()
        self.assertEqual(inv.sale_id, self.project.sale.pk)
        self.assertEqual(AuditLog.objects.filter(operation='invoice.link').count(), 1)
        self.assertFalse(Payment.objects.exists())

    def test_role_change_hides_reconciliation_cards_before_next_refresh(self):
        from apps.business.services.chat import web

        user = self.users['finance']
        for kind in ('invoice_link', 'reconcile', 'ai_reconcile'):
            offer(user, kind, 'test-' + kind, '财务核对明细')
        self.assertEqual(web.waiting(user)['waiting'], 3)
        user.role = 'member'
        user.additional_roles = []
        user.save()
        self.assertEqual(web.waiting(user)['waiting'], 0)
        self.assertNotIn('财务核对明细', str(web._state(user)['cards']))

    def test_risk_lookup_is_read_only_and_does_not_replay_private_details(self):
        self.order(self.active_project(), code='PO202679')
        key = str(uuid.uuid4())
        words = '联查 PO202679'
        reply = self.talk('warehouse', words, key=key)
        self.assertIn('净收货', reply['reply'])
        self.assertNotIn('净收货', str(self.open('warehouse')['messages']))
        self.assertNotIn('净收货', self.talk('warehouse', words, key=key)['reply'])
        result = self.talk('member', '这笔生意有没有隐患', said('risk', excerpt='PO202679', project='A2601'))
        self.assertNotIn('PO202679', result['reply'])
        self.assertIn('准确项目编号', result['reply'])
        self.assertIn('付款风险', self.open('finance')['ideas'])

    def test_deepseek_skills_and_followup_are_scoped_by_user_and_channel(self):
        configure(self.ai.url, provider='deepseek', model='deepseek-flash')
        allowed = AssistantSkill.objects.create(
            title='试制件处置', when='试制件', body='通知试制主管', roles=['member']
        )
        AssistantSkill.objects.create(title='隐藏制度', when='工资', body='受限资料', roles=['finance'])
        ChatMessage.objects.create(user=self.users['member'], msgid='wecom-only', text='不同会话')
        answer = self.talk(
            'member',
            '试制件咋办',
            said('howto'),
            tool_reply(('read_skill', {'key': f'company_{allowed.pk}'})),
            tool_reply(('finish', {'order': [1], 'action': 'none'})),
        )
        self.assertIn('通知试制主管', answer['reply'])
        self.assertNotIn('通知试制主管', str(answer['messages']))
        reply = self.talk(
            'member',
            '刚才那个有哪些要求',
            said('query'),
            tool_reply(('read_skill', {'key': 'builtin_0'})),
            tool_reply(('finish', {'order': [1], 'action': 'none'})),
        )
        self.assertIn('来自使用手册', reply['reply'])
        prompt = str(self.ai.requests[-1]['body']['messages'])
        self.assertIn('试制件咋办', prompt)
        for hidden in ('隐藏制度', '不同会话', '通知试制主管'):
            self.assertNotIn(hidden, prompt)

    def test_permission_and_inbox_questions_do_not_need_ai_or_wecom(self):
        reply = self.talk('general_manager', '我有什么权限？')['reply']
        self.assertIn('总经理', reply)
        self.assertIn('经营报表', reply)
        reply = self.talk('member', '我的权限')['reply']
        self.assertIn('普通成员', reply)
        self.assertNotIn('经营报表', reply)
        self.assertNotIn('项目成本与毛利', reply)
        self.assertIn('等你处理', self.talk('member', '今天有我需要处理的事情吗？')['reply'])
        self.assertFalse(self.ai.requests)

    def test_say_then_press_saves_hours_with_own_account(self):
        project = self.active_project()
        self.project = project
        task = self.task('机械装配')
        words = f'今天 {project.name} 机械装配 5 小时'
        found = noted(
            excerpt=words, title='机械装配', project=project.name, task='机械装配', date='今天', hours='5 小时'
        )
        key = str(uuid.uuid4())
        state = self.talk('member', words, said('record', excerpt=words), {'items': [found]}, key=key)
        [card] = [one for one in state['cards'] if one['title'].startswith('填工时')]
        self.assertFalse(TimeDraft.objects.exists())
        # 同一次发送重试不再问 AI，也不出第二张卡片。
        again = self.talk('member', words, key=key)
        self.assertEqual((again['reply'], len(again['cards'])), (state['reply'], len(state['cards'])))
        self.assertEqual(self.clients['finance'].get('/api/business/assistant/').data, {'waiting': 0})
        self.assertIn('不是发给你的', self.click('finance', card)['reply'])
        done = self.click('member', card)
        self.assertTrue(done['finished'])
        self.assertEqual(TimeDraft.objects.get().task_id, task.pk)
        # 再点一次只说已经办过。
        self.click('member', card)
        self.assertEqual(TimeDraft.objects.count(), 1)
        self.assertEqual(self.open('member')['messages'][-1]['text'], words)

    def test_operation_questions_are_answered_from_the_manual(self):
        question = '发货日期填错了怎么改'
        state = self.talk(
            'manager',
            question,
            said('howto', excerpt=question),
            {'found': True, 'sections': [1, 99], 'answer': '在该批次点「更正发货日期」。'},
        )
        self.assertIn('更正发货日期', state['reply'])
        self.assertIn('来自使用手册：「发货日期填错」', state['reply'])
        self.assertIn('不能早于签约日期', self.sent())
        # 手册没写到的不编。
        state = self.talk(
            'manager', question, said('howto', excerpt=question), {'found': False, 'sections': [], 'answer': '随便编的'}
        )
        self.assertEqual(state['reply'], guide.NOT_FOUND)

    def test_without_ai_the_manual_and_cards_still_work(self):
        Company.objects.update(ai_settings={})
        self.assertFalse(ai.status()['ready'])
        self.assertIn('还没有启用 AI', self.open('purchaser')['intro'])
        self.assertIn('来自使用手册', self.talk('manager', '发货日期填错了怎么改')['reply'])
        self.assertIn('还没有启用 AI', self.talk('member', '明天下午请半天事假')['reply'])
        self.assertIn('现在没有', self.talk('finance', '待办')['reply'])
        self.assertIn('采购助手', self.talk('purchaser', '你能帮我做什么？')['reply'])

    def test_files_are_kept_and_sorted_like_in_wecom(self):
        photo = SimpleUploadedFile('IMG_1.png', PNG, content_type='image/png')
        state = self.talk('member', '', {'kind': 'other'}, file=photo)
        self.assertEqual(state['cards'][0]['title'], '这是什么文件？')
        message = ChatMessage.objects.get()
        self.assertEqual((message.filename, message.user_id), ('IMG_1.png', self.users['member'].pk))
        self.talk('member', '', file=SimpleUploadedFile('x.gif', b'GIF89a123'), status=400)
        self.talk('member', '', status=400)
        self.assertEqual(ChatMessage.objects.count(), 1)

    def test_report_file_comes_back_in_the_reply(self):
        self.talk('manager', '日报')
        card = next(one for one in self.open('manager')['cards'] if '日报' in one['title'])
        self.assertTrue(card['info'])
        self.assertEqual(self.clients['manager'].get('/api/business/assistant/').data['waiting'], 0)
        button = next(one['key'] for one in card['buttons'] if 'Excel' in one['text'])
        file = self.click('manager', card, button)['file']
        self.assertTrue(file['name'].endswith('.xlsx'))
        self.assertTrue(base64.b64decode(file['data']).startswith(b'PK'))

    def test_reason_asked_by_a_button_is_the_next_sentence(self):
        project = self.project
        self.stocked(project)
        self.talk('warehouse', '你好')
        words = f'给 {project.name} 领 1 个 {self.item.name}'
        told = self.talk(
            'member', words, said('issue', excerpt=words, project=project.name, item=self.item.name, count='1 个')
        )
        self.assertIn('已发给仓库', told['reply'])
        # 仓管用过网页助手，没绑企业微信也收得到。
        card = self.open('warehouse')['cards'][0]
        asked = self.click('warehouse', card, 'no')
        self.assertFalse(asked['finished'])
        self.assertIn('原因', asked['reply'])
        self.talk('warehouse', '货架上找不到')
        self.assertFalse(StockMove.objects.filter(kind='issue').exists())
        self.assertIn('货架上找不到', self.open('member')['cards'][0]['detail'])

    def stocked(self, project):
        BOMLine.objects.create(project=project, item=self.item, quantity=Decimal('3'), required_date=self.today())
        Stock.objects.create(item=self.item, location='主仓', quantity=Decimal('5'), value=Decimal('50'))

    def test_web_talk_does_not_count_as_wecom_contact(self):
        user = self.users['member']
        user.wecom_userid = 'wx-member'
        user.save()
        self.assertFalse(actions.reachable().filter(pk=user.pk).exists())
        self.talk('member', '帮助')
        self.assertTrue(actions.reachable().filter(pk=user.pk).exists())
        self.assertNotIn(user.pk, watch.talking())
        # 网页上说出来的卡片不再往企业微信发一遍；系统主动找人的照常发。
        with patch('apps.business.services.chat.inbound.respond') as respond:
            respond.side_effect = lambda person, message: offer(person, 'news', 'web', '网页上说的') and '好'
            self.talk('member', '随便说一句')
        offer(user, 'news', 'watch', '主动通知')
        outgoing.flush(self.bot)
        self.assertEqual([card['main_title']['title'] for _, card in self.bot.cards], ['主动通知'])

    def test_only_signed_in_staff_and_bad_input_is_refused(self):
        from rest_framework.test import APIClient

        self.assertEqual(APIClient().get('/api/business/assistant/').status_code, 401)
        self.post('member', 'assistant/press/', {'item': 'x', 'round': 1, 'button': 'ok'}, status=400)
        self.assertFalse(Task.objects.filter(title='x').exists() or ChatItem.objects.exists())


class SkillTests(ChatFixtures, TestCase):
    talk = WebTests.talk

    def store(self, pk=None, role='admin', status=None, **values):
        data = {
            'title': '出差住宿标准',
            'when': '住宿能报多少、酒店标准',
            'body': '一线城市每晚 450 元，其他 300 元。',
            **values,
        }
        path = f'assistant/skills/{pk}/' if pk else 'assistant/skills/'
        return self.post(role, path, data, status=status or (200 if pk else 201))

    def test_every_built_in_skill_points_to_real_chapters_and_actions(self):
        titles = {section.title for section in guide.sections()}
        self.assertEqual([(s.title, name) for s in SKILLS for name in s.manual if name not in titles], [])
        # 手册每一节都有技能引用，助手才找得全；目录页不算。
        self.assertEqual(titles - {name for s in SKILLS for name in s.manual} - {'Lean ERP 日常使用'}, set())
        self.assertEqual(set(talk.KINDS) - {skill.does for skill in SKILLS}, {'howto', 'other'})
        self.assertEqual({skill.does for skill in SKILLS} - {''} - set(talk.KINDS), set())
        self.assertEqual(len({skill.title for skill in SKILLS}), len(SKILLS))
        self.assertEqual({role for skill in SKILLS for role in skill.roles} - ALL_ROLES, set())

    def test_asking_for_a_skill_opens_its_own_chapter(self):
        # 助手面板里点一条技能就是问“怎么……”，没启用 AI 也要翻到对的章节。
        for skill in SKILLS:
            question = f'怎么{skill.title}'
            _, found = skills.match(self.users['admin'], question)
            self.assertEqual(found[0].title, skill.title)
            self.assertIn(guide.find(question, 1, found)[0].title, skill.manual, skill.title)
        self.assertIn('退', guide.excerpt(self.users['member'], '怎么退料回仓库'))
        self.assertLess(len(guide.excerpt(self.users['admin'], '怎么盘点仓库')), 1200)

    def test_assistant_stays_within_the_role(self):
        Company.objects.update(ai_settings={})
        # 别的岗位的事：说明该找谁，不把那一章念给他。
        reply = self.talk('member', '考勤和工资怎么算？')['reply']
        self.assertIn('由人事行政、财务办理', reply)
        self.assertIn('来自使用手册', self.talk('finance', '考勤和工资怎么算？')['reply'])
        shut = skills.closed(self.users['member'])
        self.assertIn('供应商改了收款账号', shut)
        self.assertNotIn('审批进度', shut)
        self.assertEqual(skills.closed(self.users['admin']), set())
        # AI 也只拿得到本岗位的章节。
        configure(self.ai.url)
        self.talk(
            'member',
            '审批进度',
            said('howto', excerpt='供应商收款账号和审批进度在哪看'),
            {'found': False, 'sections': [], 'answer': ''},
        )
        self.assertNotIn('】供应商改了收款账号', self.sent())
        titles = [row['title'] for row in self.get('member', 'assistant/skills/')['built_in']]
        self.assertIn('报销费用', titles)
        self.assertNotIn('导入和核对银行流水', titles)
        self.assertNotIn('报价', talk.help_for(self.users['member']))
        self.assertIn('报价', talk.help_for(self.users['sales_manager']))
        # 直接说也一样，按本人岗位拦下，不出卡片。
        for request in (
            said('stocktake', place='A-01'),
            said('quote', project='X', count='58万'),
            said('ship', project='A'),
        ):
            self.talk('member', '帮我办', request)
        self.assertFalse(ChatItem.objects.filter(user=self.users['member']).exists())

    def test_company_rule_is_answered_first_and_only_to_its_roles(self):
        Company.objects.update(ai_settings={})
        row = self.store(roles=['sales_manager'])
        self.assertIn('每晚 450 元', self.talk('sales_manager', '出差住宿标准是什么？')['reply'])
        self.assertNotIn('450', self.talk('member', '出差住宿标准是什么？')['reply'])
        self.assertEqual(self.get('member', 'assistant/skills/')['company'], [])
        self.assertNotIn('unanswered', self.get('member', 'assistant/skills/'))
        changed = self.store(row['id'], body='统一每晚 400 元。', roles=[], updated_at=row['updated_at'])
        self.assertIn('400', self.talk('member', '出差住宿标准是什么？')['reply'])
        # 别人改过的不覆盖；停用和删除后不再回答。
        self.store(row['id'], body='旧的', updated_at=row['updated_at'], status=409)
        self.store(row['id'], enabled=False, updated_at=changed['updated_at'])
        self.assertNotIn('450', self.talk('member', '出差住宿标准是什么？')['reply'])
        self.post('admin', f'assistant/skills/{row["id"]}/delete/')
        self.assertEqual(self.get('admin', 'assistant/skills/')['company'], [])
        self.store()

    def test_only_admin_maintains_and_bad_values_are_refused(self):
        self.store(role='general_manager', status=403)
        self.post('manager', 'assistant/skills/draft/', {'text': '制度'}, status=403)
        self.store(title='', status=400)
        self.store(roles=['nobody'], status=400)
        self.store()
        self.store(status=409)

    def test_spoken_question_lets_ai_choose_a_skill(self):
        question = '老板多少钱以上要批'
        self.assertEqual(skills.match(self.users['purchaser'], question), ([], []))
        usable = [skill.title for skill in SKILLS if skills._usable(self.users['purchaser'], skill.roles)]
        number = usable.index('总经理审批和金额') + 1
        state = self.talk(
            'purchaser',
            question,
            said('howto', excerpt=question),
            {'numbers': [number, 999]},
            {'found': True, 'sections': [1], 'answer': '超过设置的金额要总经理批。'},
        )
        self.assertIn('来自使用手册：「总经理审批」', state['reply'])
        self.assertNotIn('启用岗位助手和自动办理', self.sent())

    def test_unanswered_questions_are_listed_and_drafts_are_not_saved(self):
        Company.objects.update(ai_settings={})
        with patch.object(guide, 'excerpt', return_value=guide.NOT_FOUND):
            self.talk('member', '食堂几点开饭？')
        self.assertEqual(self.get('admin', 'assistant/skills/')['unanswered'], [{'text': '食堂几点开饭？', 'count': 1}])
        configure(self.ai.url)
        self.script(
            {
                'skills': [
                    {'title': '午餐时间', 'when': '食堂', 'body': '12:00 开饭。'},
                    {'title': '空的', 'when': '', 'body': ' '},
                ]
            }
        )
        drafts = self.post('admin', 'assistant/skills/draft/', {'text': '食堂 12:00 开饭。'})['skills']
        self.assertEqual([(row['title'], row['exists']) for row in drafts], [('午餐时间', False)])
        self.assertFalse(AssistantSkill.objects.exists())
        self.script({'skills': [{'title': '住宿标准', 'when': '住宿', 'body': '每晚 300 元。'}]})
        with patch('apps.core.ai.status', return_value={'ready': True, 'documents': True}):
            response = self.clients['admin'].post(
                '/api/business/assistant/skills/draft/',
                {'file': SimpleUploadedFile('制度.csv', '项目,标准\n住宿,每晚 300 元'.encode())},
                format='multipart',
                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            )
        self.assertEqual(response.data['skills'][0]['title'], '住宿标准', response.data)
        self.assertIn('每晚 300 元', self.sent())


class IntentTests(ChatFixtures, TestCase):
    """说一句话就办：接着上一句、找卡片、开页面、设提醒。"""

    talk = WebTests.talk

    def test_next_sentence_continues_the_last_and_replaces_its_card(self):
        cylinder = said('issue', project='P1', item='气缸', count='3个')
        with patch('apps.business.services.chat.materials.request', return_value='请核对'):
            self.talk('member', 'P1 项目领气缸 3个', cylinder)
        self.assertNotIn('前面说过：', self.sent())
        old = items.offer(self.users['member'], 'issue', 'old', '领料：气缸 3 个')
        rows = []

        def request(user, wanted):
            rows.extend(wanted)
            items.offer(user, 'issue', 'new', '领料：气缸 5 个')
            return '请核对'

        with patch('apps.business.services.chat.materials.request', request):
            self.talk('member', '改成 5个', said('issue', project='P1', item='气缸', count='5个'))
        self.assertIn('前面说过：', self.sent())
        self.assertEqual((rows[0]['project'], rows[0]['item'], rows[0]['count']), ('P1', '气缸', '5个'))
        old.refresh_from_db()
        self.assertEqual(old.status, 'closed')
        # 数量不能从前面接过来，这一句没说就当没说。
        rows.clear()
        with patch('apps.business.services.chat.materials.request', request):
            self.talk('member', '再领一次', said('issue', project='P1', item='气缸', count='3个'))
        self.assertEqual(rows[0]['count'], '')

    def test_naming_a_card_brings_it_up_but_never_presses_it(self):
        boss = self.users['general_manager']
        # 只验证按标题定位，不伪造缺少原单和审批人的审批卡。
        leave = items.offer(boss, 'leave', 'a', '请假：小陈', '明天半天')
        other = items.offer(boss, 'task', 'b', '采购 PO000123', '供应商甲')
        state = self.talk('general_manager', '小陈的请假我批准', said('card', task='请假', place='小陈'))
        self.assertIn('找到了：**请假：小陈**', state['reply'])
        self.assertEqual(state['cards'][0]['id'], leave.pk)
        state = self.talk('general_manager', 'PO000123 不同意，太贵', said('card', task='PO000123', reason='太贵'))
        self.assertEqual(state['cards'][0]['id'], other.pk)
        self.assertIn('太贵', state['reply'])
        self.assertIn(
            '没有找到', self.talk('general_manager', '批小王的请假', said('card', task='请假', place='小王'))['reply']
        )
        self.assertEqual(ChatItem.objects.filter(user=boss, status='open').count(), 2)

    def test_opens_only_what_the_person_can_reach(self):
        reply = self.talk('manager', f'打开{self.project.name}', said('open', project=self.project.name))['reply']
        self.assertIn(f'](/projects/{self.project.pk})', reply)
        self.assertIn(
            '/finance?section=vouchers', self.talk('finance', '去导出凭证', said('open', task='导出凭证'))['reply']
        )
        self.assertNotIn('/finance', self.talk('member', '去导出凭证', said('open', task='导出凭证'))['reply'])
        self.assertEqual(items.linked('看 [甲](/projects/1)'), '看 甲')
        Company.objects.update(wecom_base_url='https://erp.test/erp')
        self.assertEqual(items.linked('看 [甲](/projects/1)'), '看 [甲](https://erp.test/erp/projects/1)')

    def test_reminder_comes_back_on_time_only_to_its_owner(self):
        words = '两小时后提醒我催货'
        reply = self.talk('purchaser', words, said('remind', task='催货', start='两小时后'))['reply']
        self.assertIn('提醒你：催货', reply)
        row = ChatReminder.objects.get()
        self.assertFalse(ChatItem.objects.filter(kind='remind').exists())
        ChatReminder.objects.update(due_at=timezone.now() - timedelta(minutes=1))
        reminders.ready(self.users['finance'], timezone.localtime())
        reminders.ready(self.users['purchaser'], timezone.localtime())
        reminders.ready(self.users['purchaser'], timezone.localtime())
        card = ChatItem.objects.get(kind='remind')
        self.assertEqual((card.user, card.title), (self.users['purchaser'], '到时间了：催货'))
        items.press(self.users['purchaser'], card.pk, 'later')
        self.assertEqual(ChatReminder.objects.filter(done=False, text='催货').exclude(pk=row.pk).count(), 1)
        self.assertIn('什么时候', self.talk('purchaser', '提醒我开会', said('remind', task='开会'))['reply'])

    def test_reminder_times(self):
        now = datetime(2026, 12, 25, 15, 0, tzinfo=timezone.get_current_timezone())  # 周五
        for phrase, expected in (
            ('明天上午10点', '12-26 10:00'),
            ('明天', '12-26 09:00'),
            ('下午四点半', '12-25 16:30'),
            ('今晚8点', '12-25 20:00'),
            ('半小时后', '12-25 15:30'),
            ('20分钟后', '12-25 15:20'),
            ('明天下午', '12-26 14:00'),
        ):
            with self.subTest(phrase):
                self.assertEqual(f'{reminders.moment(phrase, now):%m-%d %H:%M}', expected)
        for phrase in ('上午9点', '有空的时候', ''):
            self.assertIsNone(reminders.moment(phrase, now), phrase)

    def test_unclear_words_get_a_guess_not_an_action(self):
        state = self.talk('manager', '登记发货的事', said('other'))
        self.assertIn('没有完全听懂', state['reply'])
        self.assertIn('登记发货', state['reply'])
        self.assertEqual([card for card in state['cards'] if not card['info']], [])

    def test_work_with_a_form_is_handed_to_the_page(self):
        words = '把 P1 的接线改到周五'
        state = self.talk('manager', words, said('do', task='改计划日期'))
        self.assertEqual((state['form'], state['reply']), (words, '我来打开对应的表单。'))
        reply = talk._form('甲&乙')
        self.assertIn('/workbench?ask=%E7%94%B2%26%E4%B9%99', reply)

    def fill(self, text, answer, fields, role='manager'):
        with patch('apps.core.ai.ask', return_value=[answer]):
            return self.clients[role].post(
                '/api/business/assistant/fill/', {'text': text, 'title': '表单', 'fields': fields}, format='json'
            )

    def test_fill_only_takes_what_was_said(self):
        fields = [
            {'key': 'name', 'label': '名称', 'type': 'text'},
            {'key': 'amount', 'label': '金额', 'type': 'number'},
            {'key': 'due_date', 'label': '付款到期日', 'type': 'date'},
            {'key': 'kind', 'label': '类别', 'type': 'select', 'options': ['运费', '差旅']},
            {'key': 'paid', 'label': '已付', 'type': 'boolean'},
            {'key': 'lines', 'label': '明细', 'type': 'rows', 'lines': ['气缸', '导轨'],
             'fields': [{'key': 'quantity', 'label': '数量', 'type': 'number'}]},
        ]  # fmt: skip
        answer = {'name': '顺丰', 'amount': '1.2万', 'due_date': '明天', 'kind': '运费', 'paid': '是',
                  'lines': [{'row': '2', 'quantity': '3根'}, {'row': '9', 'quantity': '3根'}]}  # fmt: skip
        response = self.fill('顺丰运费1.2万，明天到期，已经付了，导轨3根', answer, fields)
        self.assertEqual(response.status_code, 200, response.data)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.assertEqual(
            response.data['values'],
            {'name': '顺丰', 'amount': '12000', 'due_date': tomorrow, 'kind': '运费', 'paid': True,
             'lines': [{'quantity': '3', 'row': 2}]},
        )  # fmt: skip
        made_up = {'name': '德邦', 'amount': '500', 'due_date': '后天', 'kind': '别的', 'paid': '', 'lines': []}
        self.assertEqual(self.fill('记一笔费用', made_up, fields).data['values'], {})

    def test_fill_refuses_odd_requests(self):
        good = {'key': 'a', 'label': '甲', 'type': 'text'}
        for fields in ([], 'x', [good] * 61, [{**good, 'key': '甲'}], [{**good, 'type': 'file'}],
                       [{**good, 'type': 'select', 'options': ['x'] * 201}]):  # fmt: skip
            self.assertEqual(self.fill('做事', {}, fields).status_code, 400)
        self.assertEqual(self.fill('', {}, [good]).status_code, 400)

    def test_company_names_are_learned_once_and_stay_within_what_one_can_see(self):
        path = '/business/projects/'
        data = {'path': path, 'phrase': '老厂那条线', 'id': self.project.pk}
        self.post('admin', 'assistant/terms/', data)
        self.assertEqual(terms.lookup(path, '老厂那条线'), self.project.pk)
        found = field_notes._match_project('老厂那条线', field_notes._visible_projects(self.users['admin']))
        self.assertEqual(found[0], self.project)
        # 看不到这个项目的人，说出叫法也对不上，更不能教。
        self.assertIsNone(field_notes._match_project('老厂那条线', [])[0])
        self.project.members.clear()
        self.post('member', 'assistant/terms/', data, status=404)
        for bad in ({'path': '/business/users/'}, {'phrase': '1'}, {'phrase': '12345'}, {'id': '1'}):
            self.post('admin', 'assistant/terms/', {**data, **bad}, status=400)
        field = {'key': 'project', 'label': '项目', 'type': 'text', 'path': path}
        response = self.fill('老厂那条线加一笔运费', {'project': '老厂那条线'}, [field])
        self.assertEqual(response.data['known'], {f'{path}|老厂那条线': self.project.pk})
        row = self.get('admin', 'assistant/skills/')['terms'][0]
        self.assertIn(self.project.name, row['label'])
        self.post('manager', f'assistant/terms/{row["id"]}/delete/', {}, status=403)
        self.post('admin', f'assistant/terms/{row["id"]}/delete/', {})
        self.assertIsNone(terms.lookup(path, '老厂那条线'))


class ImportTests(ChatFixtures, TestCase):
    """丢给助手的普通表格：认出是什么、整份预览、点了才导入。"""

    talk, click, post = WebTests.talk, WebTests.click, WebTests.post

    def sheet(self, resource, *rows, name='数据.csv'):
        columns = transfers.SCHEMAS[resource][1]
        lines = [[label for label, _ in columns], *([row.get(key, '') for _, key in columns] for row in rows)]
        return SimpleUploadedFile(name, '\n'.join(','.join(line) for line in lines).encode('utf-8-sig'))

    def test_bill_headings_offer_only_to_finance_and_never_auto_post_chat_files(self):
        from apps.business.models import AcceptanceBill, InboxFolder, Payment
        from apps.business.services.chat import web

        from .test_bills import BANK_RAW_HEADERS, _bank_raw_row, _csv_upload, enable_bill_account

        enable_bill_account()
        Company.objects.update(ai_settings={})
        folder = self.folder('bills', auto=True)
        file = _csv_upload(BANK_RAW_HEADERS, [_bank_raw_row(trade_date='2026-09-12')], '明细.csv')
        result = self.talk('finance', file=file)
        [card] = [row for row in result['cards'] if '承兑汇票待登记' in row['title']]
        self.assertIn('92000.00', card['detail'])
        self.assertIn('49500001-58700000', card['detail'])
        self.assertFalse(AcceptanceBill.objects.exists())
        self.assertIn('不是发给你的', self.click('member', card)['reply'])
        InboxFolder.objects.filter(pk=folder).update(roles=[])
        self.assertNotIn('承兑汇票待登记', str(web._state(self.users['finance'])['cards']))
        self.assertIn('权限', self.click('finance', card)['reply'])
        self.assertFalse(AcceptanceBill.objects.exists())
        InboxFolder.objects.filter(pk=folder).update(roles=['finance'])
        self.assertIn('已登记 1 笔', self.click('finance', card)['reply'])
        self.click('finance', card)
        self.assertEqual(AcceptanceBill.objects.count(), 1)
        self.assertFalse(Payment.objects.exists())

    def test_wecom_bill_confirm_and_oversize_preview(self):
        from apps.business.models import AcceptanceBill

        from .test_bills import BANK_RAW_HEADERS, _bank_raw_row, _csv_upload, enable_bill_account

        enable_bill_account()
        self.folder('bills', auto=True)
        first = _bank_raw_row(trade_date='2026-09-12')
        reply = self.photo(
            'finance', name='银行电票交易明细.csv', content=_csv_upload(BANK_RAW_HEADERS, [first]).read()
        )
        self.assertIn('票号', reply)
        self.assertFalse(AcceptanceBill.objects.exists())
        item = self.pending('finance', kind='bill_import')
        self.press('finance', item)
        self.assertEqual(AcceptanceBill.objects.count(), 1)
        rows = [_bank_raw_row(bill_no=str(10**29 + i), trade_date='2026-09-13') for i in range(11)]
        more = self.photo('finance', name='电票.csv', content=_csv_upload(BANK_RAW_HEADERS, rows).read())
        self.assertIn('收件目录', more)
        self.assertFalse(ChatItem.objects.filter(kind='bill_import', status='open').exists())
        self.assertEqual(AcceptanceBill.objects.count(), 1)

    def test_template_is_recognised_by_its_headings_and_saved_only_after_the_press(self):
        Company.objects.update(ai_settings={})
        file = self.sheet(
            'partners',
            {**SUPPLIER_DETAILS, 'name': '丙供应商', 'kind': '供应商'},
            {**SUPPLIER_DETAILS, 'name': '丁供应商', 'kind': '供应商'},
        )
        state = self.talk('purchaser', '', file=file)
        [card] = [card for card in state['cards'] if card['title'].startswith('导入客户、供应商资料')]
        self.assertIn('丙供应商', card['detail'])
        self.assertFalse(Partner.objects.filter(name='丙供应商').exists())
        self.assertIn('已导入 2 条', self.click('purchaser', card)['reply'])
        self.assertEqual(Partner.objects.filter(name__in=['丙供应商', '丁供应商']).count(), 2)

    def test_wrong_rows_are_explained_and_nothing_is_saved(self):
        file = self.sheet('partners', {**SUPPLIER_DETAILS, 'name': '丙供应商', 'kind': '供应商'}, {**SUPPLIER_DETAILS, 'name': '', 'kind': '供应商'}, name='供应商名单.csv')  # fmt: skip
        state = self.talk('purchaser', '', file=file)
        self.assertIn('还不能导入', state['reply'])
        self.assertIn('第 3 行', state['reply'])
        self.assertFalse(Partner.objects.filter(name='丙供应商').exists())

    def test_changed_data_is_not_imported_and_others_are_not_offered(self):
        file = self.sheet('partners', {**SUPPLIER_DETAILS, 'name': '丙供应商', 'kind': '供应商'}, name='供应商名单.csv')
        self.talk('purchaser', '', file=file)
        item = ChatItem.objects.get(kind='sheet')
        item.payload['rows'] = 'x'
        item.save()
        self.assertIn('没有导入', self.click('purchaser', {'id': item.pk, 'round': item.round})['reply'])
        self.assertFalse(Partner.objects.filter(name='丙供应商').exists())
        self.assertNotIn('sheet-partners', papers.choices(self.users['member']))
        self.assertNotIn('sheet-stocks', papers.choices(self.users['purchaser']))

    def test_unclear_file_can_be_named_in_words(self):
        Company.objects.update(ai_settings={})
        file = SimpleUploadedFile('新建.csv', '甲,乙\n1,2'.encode())
        state = self.talk('admin', '', file=file)
        [card] = [card for card in state['cards'] if card['title'] == '这是什么文件？']
        self.assertIn('say', [button['key'] for button in card['buttons']])
        self.assertIn('请回复是什么文件', self.click('admin', card, 'say')['reply'])
        reply = self.talk('admin', '供应商名单')['reply']
        self.assertNotIn('没有听出', reply)
        self.assertIn('新建.csv', ChatItem.objects.get(kind='paper').detail)
