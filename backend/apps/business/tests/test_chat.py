"""企业微信聊天助手：说话、拍照、点按钮，一直办到业务数据入库。数据均为虚构。"""

import io
import json
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook

from apps.business.models import (
    BOMLine,
    ChatItem,
    ChatMessage,
    ExpenseClaim,
    HRRequest,
    InboxFile,
    Project,
    Stock,
    StockMove,
    Task,
    TimeDraft,
)
from apps.business.services.chat import actions, inbound, items, nodes, outgoing, reports, watch
from apps.core.mail import NotSent
from apps.core.models import AuditLog, Company

from .agent_fixtures import AgentFixtures
from .test_layouts import RecognitionFixtures, book

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64
BLANK = {
    'excerpt': '',
    'item': '',
    'count': '',
    'task': '',
    'project': '',
    'start': '',
    'end': '',
    'length': '',
    'place': '',
    'reason': '',
}


def said(kind, **values):
    return {**BLANK, 'kind': kind, 'leave_kind': '', 'leave_type': '', **values}


def noted(**values):
    blank = {'excerpt': '', 'title': '', 'detail': '', 'project': '', 'person': '', 'task': '', 'delivery': '',
             'date': '', 'hours': '', 'kind': 'time', 'task_kind': '', 'stage': ''}  # fmt: skip
    return {**blank, **values}


class FakeBot:
    def __init__(self):
        self.said, self.cards, self.updated, self.files, self.refuse = [], [], [], [], set()

    def stream(self, number, stream, content, *, finish, card=None):
        if card:
            self.cards.append((number, card))
        if finish:
            self.said.append(content)

    def reply_card(self, number, card, *, welcome=False):
        self.cards.append((number, card))

    def text(self, person, content):
        self.said.append(content)

    def welcome(self, number, content):
        self.said.append(content)

    def card(self, person, card):
        if person in self.refuse:
            raise NotSent('没有会话')
        self.cards.append((person, card))

    def file(self, person, filename, content):
        self.files.append((person, filename, content))

    def update_card(self, number, card):
        self.updated.append(card)


class ChatFixtures(AgentFixtures, RecognitionFixtures):
    def setUp(self):
        super().setUp()
        cache.clear()
        for role, user in self.users.items():
            user.wecom_userid = f'wx-{role}'
            user.save()
        self.bot = FakeBot()

    def frame(self, role, body):
        body = {'msgid': uuid.uuid4().hex, 'chattype': 'single', 'from': {'userid': f'wx-{role}'}, **body}
        return {'cmd': 'aibot_msg_callback', 'headers': {'req_id': uuid.uuid4().hex}, 'body': body}

    def say(self, role, text, *answers):
        """说一句话；answers 是 AI 依次给出的回答。返回最后一句回话。"""
        self.script(*answers)
        inbound.receive(self.bot, self.frame(role, {'msgtype': 'text', 'text': {'content': text}}))
        return self.bot.said[-1]

    def script(self, *answers):
        queue = list(answers)
        self.answer = lambda body: queue.pop(0)

    def photo(self, role, *answers, name='照片.png', text='', content=PNG):
        self.script(*answers)
        part = {'url': 'https://file.example.com/x', 'aeskey': 'k'}
        body = {'msgtype': 'image', 'image': part}
        if text:
            texts = {'msgtype': 'text', 'text': {'content': text}}
            body = {'msgtype': 'mixed', 'mixed': {'msg_item': [texts, {'msgtype': 'image', 'image': part}]}}
        with patch('apps.core.wecom_bot.download', return_value=(content, name)):
            inbound.receive(self.bot, self.frame(role, body))
        return self.bot.said[-1]

    def pending(self, role, **values):
        found = ChatItem.objects.filter(user=self.users[role], status='open', **values)
        self.assertEqual(found.count(), 1, self.bot.said[-1:])
        return found.get()

    def press(self, role, item, button='ok'):
        card = items.card(item)
        event = {'eventtype': 'template_card_event', 'template_card_event': {'task_id': card['task_id'], 'event_key': button}}  # fmt: skip
        body = {'msgid': uuid.uuid4().hex, 'chattype': 'single', 'from': {'userid': f'wx-{role}'}, 'event': event}
        inbound.receive(self.bot, {'cmd': 'aibot_event_callback', 'headers': {'req_id': 'e'}, 'body': body})
        item.refresh_from_db()
        return item

    def task(self, title, role='member', *, days=0, kind='assembly', **values):
        return Task.objects.create(
            project=self.project,
            title=title,
            kind=kind,
            assignee=self.users[role],
            due_date=self.today(days),
            **values,
        )

    def met(self, *roles):
        """和机器人说过话，才会收到主动发的卡片。"""
        for role in roles:
            user = self.users[role]
            ChatMessage.objects.create(msgid=uuid.uuid4().hex, user=user, text='你好')

    def at(self, hour, minute=0, day=None):
        day = day or self.today()
        return timezone.make_aware(datetime(day.year, day.month, day.day, hour, minute))

    def workday(self, weekday=None):
        day = self.today()
        while day.weekday() > 4 or (weekday is not None and day.weekday() != weekday):
            day += timedelta(days=1)
        return day

    def watch(self, hour=9, day=None):
        day = day or datetime(2026, 12, 23)
        now = timezone.make_aware(day.replace(hour=hour, minute=45 if hour == 17 else 0))
        with patch.object(watch.timezone, 'localtime', return_value=now):
            watch.run()


class WhoTests(ChatFixtures, TestCase):
    def test_strangers_groups_and_other_companies_get_nothing(self):
        text = {'msgtype': 'text', 'text': {'content': '本月收了多少钱'}}
        for change, expected in (
            ({'from': {'userid': 'nobody'}}, '还没有绑定'),
            ({'from': {'userid': 'wx-finance', 'corpid': 'other'}}, '本公司'),
            ({'chattype': 'group'}, '单聊'),
        ):
            inbound.receive(self.bot, self.frame('finance', {**text, **change}))
            self.assertIn(expected, self.bot.said[-1])
        self.users['finance'].is_active = False
        self.users['finance'].save()
        inbound.receive(self.bot, self.frame('finance', text))
        self.assertIn('已停用', self.bot.said[-1])
        self.assertFalse(ChatMessage.objects.exists())
        self.assertEqual(self.ai.requests, [])

    def test_repeated_message_is_handled_once(self):
        frame = self.frame('member', {'msgtype': 'text', 'text': {'content': '帮助'}})
        inbound.receive(self.bot, frame)
        inbound.receive(self.bot, frame)
        self.assertEqual(len(self.bot.cards), 1)
        self.assertIn('记工时', self.bot.cards[0][1]['sub_title_text'])
        self.assertEqual(self.bot.cards[0][1]['button_list'][0]['text'], '我的待办')


class DeskTests(ChatFixtures, TestCase):
    def click(self, card, label, role='member', chat='single'):
        key = next(b['key'] for b in card['button_list'] if b['text'] == label)
        event = {'eventtype': 'template_card_event', 'task_id': card['task_id'], 'event_key': key}
        inbound.receive(self.bot, self.frame(role, {'event': event, 'chattype': chat}))

    def test_welcome_inbox_page_detail_and_action_are_private(self):
        member = self.users['member']
        for i in range(4):
            task = self.task(f'机械装配 {i}')
            items.offer(
                member,
                'mytask',
                f'my:{i}',
                task.title,
                '装配工作',
                payload={'task': task.pk},
                buttons=[['ok', '做完了', 1]],
            )
        items.offer(self.users['manager'], 'news', 'else', '他人通知')
        inbound.receive(self.bot, self.frame('member', {'event': {'eventtype': 'enter_chat'}}))
        card = self.bot.cards[-1][1]
        self.click(card, '我的待办', role='manager')
        self.click(card, '我的待办', chat='group')
        self.assertFalse(self.bot.updated)
        with patch.object(watch, 'run_for'):
            self.click(card, '我的待办')
        self.assertIn(member.pk, watch.talking())
        page = self.bot.updated[-1]
        self.assertIn('4 件', page['main_title']['title'])
        self.assertNotIn('他人通知', str(page))
        self.click(page, '下一页')
        self.click(self.bot.updated[-1], '查看第1项')
        detail = self.bot.updated[-1]
        self.assertIn('装配工作', detail['sub_title_text'])
        self.assertEqual(detail['task_id'], card['task_id'])
        self.click(detail, '做完了')
        self.click(detail, '做完了')
        self.assertEqual(ChatItem.objects.filter(kind='mytask', status='done').count(), 1)
        self.assertEqual(AuditLog.objects.filter(operation='chat.press').count(), 1)

    def test_direct_hours_need_confirmation_and_repeated_click_only_saves_once(self):
        self.task('机械装配')
        inbound.receive(self.bot, self.frame('member', {'msgtype': 'text', 'text': {'content': '我的任务'}}))
        self.click(self.bot.cards[-1][1], '第1项报工时')
        self.click(self.bot.updated[-1], '4 小时')
        self.assertFalse(TimeDraft.objects.exists())
        confirm = self.bot.updated[-1]
        self.click(confirm, '确认')
        self.click(confirm, '确认')
        self.assertEqual(TimeDraft.objects.get().hours, 4)

    def test_project_removed_between_time_preview_and_confirmation(self):
        self.task('装配工时')
        inbound.receive(self.bot, self.frame('member', {'msgtype': 'text', 'text': {'content': '我的任务'}}))
        self.click(self.bot.cards[-1][1], '第1项报工时')
        self.click(self.bot.updated[-1], '4 小时')
        card = self.bot.updated[-1]
        self.project.members.clear()
        self.click(card, '确认')
        self.assertFalse(TimeDraft.objects.exists())
        self.assertNotIn('装配工时', str(self.bot.updated[-1]))

    def test_shortcut_query_does_not_accept_a_hidden_dataset_or_other_employee(self):
        from apps.business.services.chat import desk

        card = desk.home(self.users['warehouse'])
        self.click(card, 'AI 查数据', role='warehouse')
        menu = self.bot.updated[-1]
        self.assertNotIn('本月签约', str(menu))
        with patch('apps.business.services.ask_data.ask') as ask:
            event = {'eventtype': 'template_card_event', 'task_id': card['task_id'], 'event_key': 'query_sales'}
            inbound.receive(self.bot, self.frame('warehouse', {'event': event}))
            self.click(menu, '待收货采购', role='manager')
            ask.assert_not_called()
        from .test_ask_data import measure, plan

        self.script(plan('purchases', measures=[measure('amount')]))
        self.click(menu, '待收货采购', role='warehouse')
        self.assertIn('不在当前可用范围', self.bot.updated[-1]['sub_title_text'])
        self.assertNotIn('采购金额', self.sent())

    def test_roles_are_read_from_account_without_ai_or_processing_stream(self):
        member = self.users['member']
        member.additional_roles = ['warehouse']
        member.save()
        with patch.object(self.bot, 'stream') as stream:
            inbound.receive(self.bot, self.frame('member', {'msgtype': 'text', 'text': {'content': '我是什么角色？'}}))
            stream.assert_not_called()
        card = self.bot.cards[-1][1]
        self.assertIn('普通成员', card['sub_title_text'])
        self.assertIn('仓管', card['sub_title_text'])
        self.assertNotIn('总经理', str(card))
        self.click(card, '岗位帮助')
        member.additional_roles = []
        member.save()
        self.click(self.bot.updated[-1], '我的角色')
        self.assertNotIn('仓管', str(self.bot.updated[-1]))
        self.assertFalse(self.ai.requests)

    def test_own_permissions_use_the_live_account_without_ai(self):
        with patch.object(self.bot, 'stream') as stream:
            for question in ('我有什么权限', '请问，我现在有哪些权限？', '查看我的权限', '我能查看哪些数据'):
                frame = self.frame('general_manager', {'msgtype': 'text', 'text': {'content': question}})
                inbound.receive(self.bot, frame)
                detail = self.bot.cards[-1][1]['sub_title_text']
                for expected in ('总经理', '全部项目', '经营报表', '项目成本与毛利'):
                    self.assertIn(expected, detail)
                self.assertLessEqual(len(detail), items.SHORT)
            stream.assert_not_called()
        self.assertEqual(len(self.bot.cards), 4)
        self.assertFalse(self.ai.requests)
        for other in ('他有什么权限', '帮我修改我的权限', '我有权限审批采购单吗', '我有什么权限查看别人的工资'):
            self.assertNotIn(inbound.shortcut(other), inbound.MY_ROLES)

    def test_short_role_answer_falls_back_to_text_when_card_is_rejected(self):
        with patch.object(self.bot, 'reply_card', side_effect=NotSent('拒收')):
            reply = self.say('general_manager', '我是什么角色')
        self.assertIn('总经理', reply)
        self.assertFalse(self.ai.requests)

    def test_disconnected_reply_is_sent_once_and_cancelled_for_a_changed_recipient(self):
        member = self.users['member']
        with patch.object(self.bot, 'stream', side_effect=NotSent('断开')):
            inbound._say(self.bot, 'n', 's', '已处理', member)
            get_user_model().objects.filter(pk=member.pk).update(is_active=False)
            inbound._say(self.bot, 'n', 's', '已经停用', member)
        self.assertEqual(self.bot.said, ['已处理'])

    def test_reassigned_task_and_wrong_approver_are_never_shown(self):
        task = self.task('原任务')
        member = self.users['member']
        item = items.offer(member, 'mytask', 'old', '原任务', payload={'task': task.pk})
        Task.objects.filter(pk=task.pk).update(assignee=self.users['manager'])
        items.offer(
            member, 'purchase', 'wrong', '他人的采购金额', payload={'id': 123, 'at': timezone.now().isoformat()}
        )
        outgoing.flush(self.bot, member)
        self.assertFalse(self.bot.cards)
        self.assertEqual(ChatItem.objects.filter(status='closed').count(), 2)
        self.press('member', item)
        self.assertFalse(AuditLog.objects.filter(operation='chat.press').exists())
        with patch.object(watch, 'run_for'):
            inbound.receive(self.bot, self.frame('member', {'msgtype': 'text', 'text': {'content': '我有哪些待办？'}}))
        self.assertIn('现在没有', self.bot.cards[-1][1]['sub_title_text'])
        self.assertFalse(self.ai.requests)


class BindingTests(ChatFixtures, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.member = self.users['member']
        self.member.wecom_userid, self.member.display_name = '', '王小明'
        self.member.save()

    def test_new_person_says_the_name_and_the_admin_binds_with_one_tap(self):
        self.assertIn('回复你的姓名', self.say('member', '你好'))
        self.assertIn('已转给管理员', self.say('member', '王小明'))
        self.assertFalse(ChatMessage.objects.exists())
        self.get('manager', 'chat/bindings/', status=403)
        row = self.get('admin', 'chat/bindings/')['waiting'][0]
        self.assertEqual((row['account'], row['said'], row['suggested']), ('wx-member', '王小明', self.member.pk))
        data = {'account': 'wx-member', 'user': self.member.pk}
        self.post('manager', 'chat/bindings/', data, status=403)
        self.post('admin', 'chat/bindings/', {**data, 'user': self.users['finance'].pk}, status=409)
        self.post('admin', 'chat/bindings/', {**data, 'account': 'never-knocked'}, status=400)
        self.post('admin', 'chat/bindings/', data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.wecom_userid, 'wx-member')
        self.assertEqual(self.get('admin', 'chat/bindings/')['waiting'], [])
        outgoing.flush(self.bot)
        self.assertEqual(self.bot.cards[-1][0], 'wx-member')
        inbound.receive(self.bot, self.frame('member', {'msgtype': 'text', 'text': {'content': '帮助'}}))
        self.assertIn('记工时', self.bot.cards[-1][1]['sub_title_text'])

    def test_people_with_the_same_name_are_not_preselected(self):
        get_user_model().objects.create_user(username='ming-2', password=uuid.uuid4().hex, display_name='王小明')
        self.say('member', '王小明')
        self.assertIsNone(self.get('admin', 'chat/bindings/')['waiting'][0]['suggested'])


class TalkTests(ChatFixtures, TestCase):
    def test_hours_are_saved_only_after_the_person_confirms(self):
        self.task('电气接线')
        words = '今天电气接线干了5小时'
        record = noted(excerpt=words, title='接线', task='电气接线', date='今天', hours='5小时')
        self.say('member', words, {'items': [said('record', excerpt=words)]}, {'items': [record]})
        self.assertFalse(TimeDraft.objects.exists())
        card = self.bot.cards[-1]
        self.assertNotEqual(card[0], 'wx-member')
        self.assertEqual(len(self.bot.cards), 1)
        self.assertIsNotNone(ChatItem.objects.get(kind='time').sent_at)
        self.assertIn('电气接线', card[1]['sub_title_text'])
        item = self.press('member', self.pending('member'))
        draft = TimeDraft.objects.get()
        self.assertEqual((draft.user, draft.hours, draft.date), (self.users['member'], 5, self.today()))
        self.assertEqual(item.status, 'done')
        self.assertIn('5', self.bot.updated[-1]['sub_title_text'])
        # 卡片再点一次不会多记。
        self.press('member', item)
        self.assertEqual(TimeDraft.objects.count(), 1)

    def test_only_the_owner_can_press_and_cancel_saves_nothing(self):
        self.task('电气接线')
        words = '今天电气接线干了5小时'
        record = noted(excerpt=words, title='接线', task='电气接线', date='今天', hours='5小时')
        self.say('member', words, {'items': [said('record', excerpt=words)]}, {'items': [record]})
        item = self.pending('member')
        self.press('manager', item)
        self.assertFalse(TimeDraft.objects.exists())
        self.press('member', item, 'no')
        self.assertFalse(TimeDraft.objects.exists())

    def test_missing_part_is_asked_and_the_next_sentence_completes_it(self):
        self.task('电气接线')
        words = '今天干了5小时'
        first = noted(excerpt=words, title='干活', date='今天', hours='5小时')
        reply = self.say('member', words, {'items': [said('record', excerpt=words)]}, {'items': [first]})
        self.assertIn('还缺是哪个任务', reply)
        both = f'{words}，电气接线'
        full = noted(excerpt=both, title='接线', task='电气接线', date='今天', hours='5小时')
        self.say('member', '电气接线', {'items': [said('record', excerpt=both)]}, {'items': [full]})
        self.assertIn(both, json.dumps(self.ai.requests[-1]['body'], ensure_ascii=False))
        self.assertEqual(self.pending('member').kind, 'time')

    def test_words_the_person_never_said_are_ignored(self):
        self.say('member', '请假', {'items': [said('leave', leave_kind='leave', start='明天', reason='生病')]})
        self.assertIn('哪天开始', self.bot.said[-1])
        self.assertIn('原因', self.bot.said[-1])
        self.assertFalse(ChatItem.objects.exists())

    def test_leave_is_submitted_and_approved_by_buttons(self):
        words = '明天下午请半天事假，家里有事'
        row = said('leave', excerpt=words, leave_kind='leave', leave_type='personal', start='明天下午', length='半天', reason='家里有事')  # fmt: skip
        self.say('member', words, {'items': [row]})
        item = self.pending('member')
        boss = self.users['manager']
        self.assertIn([f'to:{boss.pk}', boss.display_name or boss.username, 1], item.buttons)
        self.press('member', item, f'to:{boss.pk}')
        request = HRRequest.objects.get()
        self.assertEqual((request.status, request.duration_days, request.start_half), ('pending', Decimal('0.5'), 'pm'))
        self.assertEqual(request.start_date, self.today(1))
        self.met('manager')
        self.watch()
        outgoing.flush(self.bot)
        self.assertEqual(self.bot.cards[-1][0], 'wx-manager')
        self.press('manager', self.pending('manager', kind='hr'))
        request.refresh_from_db()
        self.assertEqual((request.status, request.decided_by), ('approved', boss))
        # 第二次请假直接用上次的审批人。
        self.say('member', words, {'items': [{**row, 'start': '明天下午'}]})
        self.assertEqual(self.pending('member').payload['approver'], boss.pk)

    def test_leave_length_counts_half_days(self):
        words = '明天上午开始出差两天半去苏州验收'
        row = said('leave', excerpt=words, leave_kind='business_trip', start='明天上午', length='两天半', place='苏州', reason='验收')  # fmt: skip
        self.say('member', words, {'items': [row]})
        self.assertEqual(self.bot.said[-1][:2], '请核')
        payload = self.pending('member').payload
        self.assertEqual((payload['end_date'], payload['end_half']), (self.today(3).isoformat(), 'am'))

    def test_worker_reports_done_and_the_supervisor_confirms(self):
        task = self.task('机械装配', days=3)
        words = '机械装配做完了'
        self.say('member', words, {'items': [said('done', excerpt=words, task='机械装配')]})
        self.press('member', self.pending('member'))
        task.refresh_from_db()
        self.assertEqual(task.status, 'open')
        self.press('manager', self.pending('manager', kind='done'))
        task.refresh_from_db()
        self.assertEqual((task.status, task.completed_date), ('done', self.today()))

    def test_saying_done_again_after_not_yet_brings_a_new_card(self):
        self.task('机械装配')
        words = '机械装配做完了'
        answer = {'items': [said('done', excerpt=words, task='机械装配')]}
        self.say('member', words, answer)
        self.press('member', self.pending('member'), 'later')
        self.say('member', '取消')
        self.say('member', words, answer)
        self.press('member', self.pending('member'))
        self.assertTrue(ChatItem.objects.filter(user=self.users['manager'], kind='done').exists())

    def test_supervisor_says_not_done_and_the_worker_is_told(self):
        task = self.task('机械装配')
        words = '机械装配做完了'
        self.say('member', words, {'items': [said('done', excerpt=words, task='机械装配')]})
        self.press('member', self.pending('member'))
        self.press('manager', self.pending('manager', kind='done'), 'no')
        self.assertIn('还差什么', self.bot.said[-1])
        self.say('manager', '护罩还没装')
        task.refresh_from_db()
        self.assertEqual(task.status, 'open')
        self.assertEqual(self.pending('member', kind='news').detail, '护罩还没装')

    def test_question_is_answered_with_own_rights(self):
        words = '有哪些项目'
        plan = {'answered': True, 'title': '项目', 'matched': 1, 'totals': [], 'columns': [{'label': '名称', 'kind': 't'}],
                'rows': [['自动装配线']], 'count': 1, 'conditions': [], 'notices': []}  # fmt: skip
        with patch('apps.business.services.ask_data.ask', return_value=plan) as ask:
            reply = self.say('member', words, {'items': [said('query', excerpt=words)]})
        self.assertEqual(ask.call_args.args[0], self.users['member'])
        self.assertIn('名称 自动装配线', reply)

    def test_task_is_assigned_after_confirmation(self):
        words = '让组员明天去自动装配线换传感器'
        name = self.users['member'].display_name or self.users['member'].username
        words = words.replace('组员', name)
        card = noted(kind='task', excerpt=words, title='换传感器', project='自动装配线', person=name, date='明天', task_kind='assembly')  # fmt: skip
        self.say('manager', words, {'items': [said('record', excerpt=words)]}, {'items': [card]})
        self.press('manager', self.pending('manager'))
        task = Task.objects.get(title='换传感器')
        self.assertEqual((task.assignee, task.due_date), (self.users['member'], self.today(1)))


class ApprovalTests(ChatFixtures, TestCase):
    def submitted(self):
        purchase = self.purchase(self.project, '2', '10.00', approve=False, over_bom_reason='备件')
        self.met('manager', 'purchaser')
        return purchase

    def test_purchase_is_approved_from_the_card(self):
        purchase = self.submitted()
        self.watch()
        item = self.pending('manager', kind='purchase')
        self.assertIn('20.00', item.title)
        self.assertFalse(ChatItem.objects.filter(user=self.users['purchaser']).exists())
        self.watch()
        self.assertEqual(ChatItem.objects.filter(kind='purchase').count(), 1)
        self.press('manager', item)
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'approved')

    def test_purchase_draft_is_submitted_from_the_card_but_not_after_a_return(self):
        purchase = self.purchase(self.project, '2', '10.00', approve=False, over_bom_reason='备件')
        AuditLog.objects.filter(operation='purchase.submit').update(operation='x')
        old = timezone.make_aware(datetime(2026, 12, 23, 9)) - timedelta(hours=1)
        rows = type(purchase).objects.filter(pk=purchase.pk)
        rows.update(status='draft', updated_at=old)
        creator = next(role for role, user in self.users.items() if user.pk == purchase.created_by_id)
        self.met(creator)
        self.watch()
        self.press(creator, self.pending(creator, kind='draft'))
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        rows.update(status='draft', updated_at=old + timedelta(minutes=1))
        self.watch()
        self.assertFalse(ChatItem.objects.filter(kind='draft', status='open').exists())

    def test_changed_order_needs_a_new_card(self):
        purchase = self.submitted()
        self.watch()
        item = self.pending('manager', kind='purchase')
        type(purchase).objects.filter(pk=purchase.pk).update(updated_at=timezone.now())
        self.press('manager', item)
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        self.assertIn('改过', self.bot.said[-1])

    def test_return_needs_a_reason(self):
        purchase = self.submitted()
        self.watch()
        self.press('manager', self.pending('manager', kind='purchase'), 'no')
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'submitted')
        self.say('manager', '单价太高，重新询价')
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'draft')
        self.assertTrue(AuditLog.objects.filter(detail__reason='单价太高，重新询价').exists())

    def test_card_is_closed_when_handled_on_the_web(self):
        purchase = self.submitted()
        self.watch()
        self.post('manager', f'purchases/{purchase.pk}/approve/')
        self.watch()
        self.assertEqual(ChatItem.objects.get(kind='purchase').status, 'closed')

    def test_short_yes_works_only_with_one_card(self):
        purchase = self.submitted()
        self.watch()
        outgoing.flush(self.bot)
        other = self.task('机械装配', 'manager')
        items.offer(self.users['manager'], 'mytask', 'x', '完成了吗', payload={'task': other.pk})
        outgoing.flush(self.bot)
        self.assertIn('几件事', self.say('manager', '同意'))
        ChatItem.objects.filter(key='x').update(status='closed')
        self.say('manager', '同意')
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, 'approved')


class DayTests(ChatFixtures, TestCase):
    def test_due_task_is_asked_and_postponed_with_consent(self):
        task = self.task('机械装配')
        self.met('member')
        self.watch(day=datetime.combine(self.weekday(), datetime.min.time()))
        item = self.pending('member', kind='mytask')
        self.press('member', item, 'later')
        self.say('member', '3天后，等气缸到货')
        task.refresh_from_db()
        self.assertEqual(task.due_date, self.today())
        self.press('manager', self.pending('manager', kind='postpone'))
        task.refresh_from_db()
        self.assertEqual(task.due_date, self.today(3))
        self.assertIn('已同意', self.pending('member', kind='news').title)

    def weekday(self):
        day = self.today()
        while day.weekday() > 4:
            day += timedelta(days=1)
        return day

    def test_hours_are_filled_with_one_tap_at_the_end_of_the_day(self):
        task = self.task('机械装配', days=5)
        self.met('member')
        day = datetime.combine(self.weekday(), datetime.min.time())
        self.watch(hour=15, day=day)
        self.assertFalse(ChatItem.objects.exists())
        self.watch(hour=17, day=day)
        item = self.pending('member', kind='fill')
        item.payload['date'] = self.today().isoformat()
        item.save()
        self.press('member', item, f't:{task.pk}')
        self.assertEqual(TimeDraft.objects.get().hours, 8)

    def test_supervisor_confirms_all_hours_at_once(self):
        task = self.task('机械装配', days=5)
        drafts = [
            TimeDraft.objects.create(task=task, user=self.users['member'], date=self.today(-n), hours=8, reason='装配')
            for n in (1, 2)
        ]
        self.met('manager', 'member')
        self.watch(day=datetime.combine(self.today(), datetime.min.time()))
        self.assertFalse(ChatItem.objects.filter(user=self.users['member'], kind='hours').exists())
        self.press('manager', self.pending('manager', kind='hours'))
        self.assertEqual(set(TimeDraft.objects.values_list('status', flat=True)), {'confirmed'})
        self.assertEqual(len(drafts), 2)

    def test_failed_card_is_not_retried_every_round_and_text_is_not_repeated(self):
        cache.clear()
        items.offer(self.users['member'], 'news', 'long', '今天要跟进', '内容' * 200)
        self.bot.refuse = {'wx-member'}
        with patch.object(self.bot, 'card', side_effect=NotSent('太频繁')) as card:
            for _ in range(3):
                outgoing.flush(self.bot)
            self.assertEqual((card.call_count, len(self.bot.said)), (1, 1))
        self.bot.refuse = set()
        outgoing.flush(self.bot, self.users['member'])
        self.assertEqual((len(self.bot.cards), len(self.bot.said)), (1, 1))

    def test_unconfirmed_card_is_not_marked_sent_or_automatically_retried(self):
        from apps.core.mail import Uncertain

        cache.clear()
        person = self.users['member']
        item = items.offer(person, 'news', 'unsure', '待办')
        with patch.object(self.bot, 'card', side_effect=Uncertain('回执超时')) as send:
            outgoing.flush(self.bot)
            outgoing.flush(self.bot)
            self.assertEqual(send.call_count, 1)
        item.refresh_from_db()
        self.assertIsNone(item.sent_at)
        self.assertEqual(item.delivery_status, 'uncertain')

    def test_many_cards_are_sent_in_batches(self):
        cache.clear()
        for number in range(8):
            items.offer(self.users['member'], 'news', f'n{number}', f'通知 {number}')
        for _ in range(3):
            outgoing.flush(self.bot)
        self.assertEqual(len(self.bot.cards), 5)
        cache.clear()
        outgoing.flush(self.bot)
        self.assertEqual(len(self.bot.cards), 8)

    def test_person_is_told_when_the_boss_cannot_get_the_card(self):
        task = self.task('机械装配')
        self.assertIn('收不到卡片', actions.report_done(self.users['member'], task, self.today(), 'k'))
        self.met('manager')
        self.assertNotIn('收不到卡片', actions.report_done(self.users['member'], task, self.today(), 'k'))

    def test_todo_replies_with_one_card_without_invalidating_original_buttons(self):
        task = self.task('机械装配', days=9)
        items.offer(self.users['member'], 'mytask', 'n', '做完了吗', '内容', payload={'task': task.pk})
        self.bot.refuse = {'wx-member'}
        outgoing.flush(self.bot)
        self.assertIsNone(ChatItem.objects.get().sent_at)
        self.bot.refuse = set()
        outgoing.flush(self.bot, self.users['member'])
        first = self.bot.cards[-1][1]['task_id']
        with patch.object(watch, 'run_for'):
            inbound.receive(self.bot, self.frame('member', {'msgtype': 'text', 'text': {'content': '待办'}}))
        self.assertEqual(len(self.bot.cards), 2)
        self.assertIn('1 件', self.bot.cards[-1][1]['main_title']['title'])
        self.assertEqual(items.card(ChatItem.objects.get())['task_id'], first)


TICKET = {'kind': '电子发票', 'number': '26312000000000000009', 'date': '2026-09-20', 'seller': '某某餐饮店',
          'content': '餐费', 'amount': '88.00', 'amount_words': '', 'category': 'other', 'buyer_name': '', 'buyer_tax_id': ''}  # fmt: skip


class PaperTests(ChatFixtures, TestCase):
    def test_ticket_photo_becomes_a_claim_with_the_original_attached(self):
        self.photo('member', {'tickets': [TICKET]}, text='报销，请客户吃饭')
        item = self.pending('member')
        self.assertIn('88.00', item.title)
        self.assertFalse(ExpenseClaim.objects.exists())
        self.press('member', item)
        claim = ExpenseClaim.objects.get()
        self.assertEqual((claim.status, claim.applicant, claim.amount), ('submitted', self.users['member'], 88))
        self.assertEqual(claim.title, '请客户吃饭')
        self.assertEqual(claim.documents.count(), 1)
        # 同一张票再发一次，直接拦下。
        self.assertIn('报过', self.photo('member', {'tickets': [TICKET]}, text='报销', content=PNG + b'1'))
        self.assertEqual(ExpenseClaim.objects.count(), 1)

    def test_photo_kind_is_recognised_or_asked(self):
        self.photo('member', {'kind': 'ticket'}, {'tickets': [TICKET]})
        self.assertEqual(self.pending('member').kind, 'claim')
        self.photo('finance', {'kind': 'other'}, content=PNG + b'2')
        item = self.pending('finance')
        self.assertEqual(item.kind, 'paper')
        self.script({'tickets': [TICKET]})
        self.press('finance', item, 'ticket')
        self.assertEqual(self.pending('finance').kind, 'claim')

    def test_delivery_note_is_received_after_counting(self):
        order = self.purchase(self.project, '10', '100.00', over_bom_reason='备件')
        line = {'code': '', 'name': self.item.name, 'specification': self.item.specification, 'unit': '',
                'quantity': '4'}  # fmt: skip
        note = {'supplier': self.supplier.name, 'number': 'SH-001', 'order': order.original_po, 'date': '', 'lines': [line]}  # fmt: skip
        self.photo('warehouse', note, name='送货单.png')
        item = self.pending('warehouse')
        self.assertIn('× 4', item.detail)
        self.assertFalse(StockMove.objects.exists())
        self.press('warehouse', item)
        self.assertEqual(StockMove.objects.get(kind='receipt').quantity, 4)
        self.photo('warehouse', {**note, 'lines': [{**line, 'name': '没有的东西', 'code': 'X9'}]}, name='送货单2.png', content=PNG + b'3')  # fmt: skip
        self.assertIn('对不上', self.bot.said[-1])

    def delivery(self, *lines, order='', content=PNG):
        blank = {'code': '', 'specification': '', 'unit': ''}
        note = {'supplier': self.supplier.name, 'number': 'SH-002', 'order': order, 'date': ''}
        return self.photo('warehouse', {**note, 'lines': [{**blank, **line} for line in lines]}, name='送货单.png', content=content)  # fmt: skip

    def test_short_delivery_is_corrected_in_chat_and_the_buyer_is_told(self):
        order = self.purchase(self.project, '10', '100.00', over_bom_reason='备件')
        order.created_by = self.users['purchaser']
        order.save()
        Stock.objects.create(item=self.item, location='A-01', quantity=1, value=100)
        self.delivery({'name': self.item.name, 'quantity': '6'}, {'name': '没有的东西', 'quantity': '2'})
        item = self.pending('warehouse')
        self.assertIn('不会入库：没有的东西 × 2', item.detail)
        for words, answer in (
            ('坏了两个', '没有听懂'),
            ('3 收 5', '没有这一行'),
            ('11', '最多还能收 10'),
            ('0', '实收都是 0'),
        ):
            self.press('warehouse', item, 'fix')
            self.assertIn(answer, self.say('warehouse', words))
        self.press('warehouse', item, 'fix')
        self.assertIn('核对', self.say('warehouse', '第1行收４个，放 a-01'))
        item.refresh_from_db()
        self.assertEqual(item.status, 'done')
        self.assertFalse(StockMove.objects.exists())
        fixed = self.pending('warehouse')
        self.assertIn('× 4 ', fixed.detail)
        self.press('warehouse', fixed)
        move = StockMove.objects.get(kind='receipt')
        self.assertEqual((move.quantity, move.stock.location), (4, 'A-01'))
        told = self.pending('purchaser')
        self.assertIn('送货单 6，实收 4', told.detail)
        self.assertIn('没有的东西', told.detail)

    def test_new_place_is_marked_and_confirmed(self):
        self.purchase(self.project, '10', '100.00', over_bom_reason='备件')
        self.delivery({'name': self.item.name, 'quantity': '5'})
        self.press('warehouse', self.pending('warehouse'), 'fix')
        self.say('warehouse', '放 C-03')
        card = self.pending('warehouse')
        self.assertIn('C-03（新库位', card.detail)
        self.assertEqual(card.buttons[0][1], '建新库位并入库')
        self.press('warehouse', card)
        move = StockMove.objects.get(kind='receipt')
        self.assertEqual((move.quantity, move.stock.location), (5, 'C-03'))

    def test_unread_count_must_be_given_before_receiving(self):
        self.purchase(self.project, '10', '100.00', over_bom_reason='备件')
        self.assertIn('没读准', self.delivery({'name': self.item.name, 'quantity': '?'}))
        item = self.pending('warehouse')
        self.assertNotIn('ok', [name for name, *_ in item.buttons])
        self.press('warehouse', item, 'fix')
        self.say('warehouse', '3')
        self.press('warehouse', self.pending('warehouse'))
        self.assertEqual(StockMove.objects.get(kind='receipt').quantity, 3)
        self.assertFalse(ChatItem.objects.filter(kind='news').exists())

    def test_two_open_orders_are_picked_with_one_tap(self):
        orders = [self.purchase(self.project, '10', '100.00', over_bom_reason='备件') for _ in range(2)]
        self.assertIn('哪一张', self.delivery({'name': self.item.name, 'quantity': '3'}))
        item = self.pending('warehouse')
        self.assertEqual(item.kind, 'receipt_order')
        self.press('warehouse', item, 'p:2')
        self.press('warehouse', self.pending('warehouse'))
        move = StockMove.objects.get(kind='receipt')
        self.assertIn(orders[0].original_po, item.detail.splitlines()[1])
        self.assertIn(orders[1].original_po, item.detail.splitlines()[2])
        self.assertIn('按实物清点', '\n'.join(item.detail.splitlines()[3:]))
        self.assertEqual(move.purchase_line.purchase, orders[1])

    def test_claim_project_is_picked_or_said_in_chat(self):
        label = f'{self.project.code} · {self.project.name}'
        nothing = {'project': None, 'label': '', 'basis': '', 'candidates': [{'id': self.project.pk, 'label': label}]}
        with patch('apps.business.services.expenses.suggest_project', return_value=nothing):
            self.photo('manager', {'tickets': [TICKET]}, text='报销')
            self.press('manager', self.pending('manager'), f'p:{self.project.pk}')
            self.assertEqual(ExpenseClaim.objects.get().project, self.project)
            other = {**TICKET, 'number': '26312000000000000010'}
            self.photo('manager', {'tickets': [other]}, text='报销', content=PNG + b'7')
        self.press('manager', self.pending('manager'), 'say')
        self.assertIn('没有找到', self.say('manager', '不存在的项目'))
        self.press('manager', self.pending('manager'), 'say')
        self.say('manager', self.project.code)
        card = self.pending('manager')
        self.assertIn(label, card.detail)
        self.press('manager', card)
        self.assertEqual(ExpenseClaim.objects.filter(project=self.project).count(), 2)

    def test_file_goes_to_the_matching_folder_or_is_asked(self):
        self.folder('statement', roles=['purchaser'])
        self.sheet = book([['对账单'], ['日期', '金额']]).read()
        with patch('apps.business.services.inbox.process', return_value={'message': '等人核对'}):
            reply = self.photo('purchaser', name='9月对账单.xlsx', content=self.sheet)
        self.assertIn('等人核对', reply)
        self.assertEqual(InboxFile.objects.get().created_by, self.users['purchaser'])
        # 没有放对账单权限的人，按文件名也不会放进去。
        self.photo('member', name='9月对账单.xlsx', content=self.sheet)
        self.assertNotIn('statement', [name for name, *_ in self.pending('member').buttons])


class MaterialTests(ChatFixtures, TestCase):
    def setUp(self):
        super().setUp()
        BOMLine.objects.create(project=self.project, item=self.item, quantity=5)
        self.stock = Stock.objects.create(item=self.item, location='主仓', quantity=10, value=1000)
        self.keeper = self.users['warehouse']
        self.second = get_user_model().objects.create_user(
            username='warehouse-2', password=uuid.uuid4().hex, role='warehouse', wecom_userid='wx-warehouse-2'
        )
        self.users['second'] = self.second
        self.assertIn('直接找仓库', self.ask())
        self.met('warehouse', 'second')

    def ask(self, count='3个', item=None):
        item = item or self.item.name
        words = f'给自动装配线领{count}{item}'
        return self.say('member', words, {'items': [said('issue', excerpt=words, project='自动装配线', item=item, count=count)]})  # fmt: skip

    def test_worker_asks_and_one_storekeeper_issues_once(self):
        self.assertIn('已发给仓库', self.ask())
        first, second = self.pending('warehouse'), self.pending('second')
        self.assertFalse(StockMove.objects.exists())
        self.press('warehouse', first)
        move = StockMove.objects.get(kind='issue')
        self.assertEqual((move.quantity, move.created_by, move.slip.recipient),
                         (-3, self.keeper, self.users['member'].display_name or self.users['member'].username))  # fmt: skip
        self.assertIn('已出库', self.pending('member', kind='news').title)
        inbound.receive(self.bot, {'cmd': 'aibot_event_callback', 'headers': {'req_id': 'e'}, 'body': {
            'msgid': 'z', 'from': {'userid': 'wx-warehouse-2'}, 'event': {
                'eventtype': 'template_card_event', 'event_key': 'ok', 'task_id': items.card(second)['task_id']}}})  # fmt: skip
        self.assertEqual(StockMove.objects.filter(kind='issue').count(), 1)
        items.tidy()
        second.refresh_from_db()
        self.assertEqual(second.status, 'closed')

    def test_more_than_the_bom_or_unknown_material_is_not_requested(self):
        self.assertIn('最多还能领 5', self.ask('6个'))
        self.assertIn('没有可领的', self.ask('1个', '不存在的料'))
        self.assertFalse(ChatItem.objects.exists())


class ReportTests(ChatFixtures, TestCase):
    def test_daily_report_counts_real_business_and_comes_with_excel(self):
        self.project.name = '=危险公式'
        self.project.save()
        order = self.purchase(self.project, '2', '10.00', over_bom_reason='备件')
        order.order_date = self.today()
        order.save()
        self.say('general_manager', '日报')
        item = self.pending('general_manager')
        self.assertIn('采购下单：1 张，¥20.00', item.detail)
        self.assertIn('新签合同', item.detail)
        self.press('general_manager', item, 'file')
        person, name, content = self.bot.files[0]
        self.assertEqual((person, name), ('wx-general_manager', f'经营日报（{self.today()}）.xlsx'))
        book = load_workbook(io.BytesIO(content))
        self.assertEqual(book.sheetnames, ['本期', '项目成本与收付', '逾期款项', '说明'])
        rows = list(book['项目成本与收付'].iter_rows())
        self.assertIn('当前毛利', [cell.value for cell in rows[0]])
        self.assertEqual((rows[1][1].value, rows[1][1].data_type), ('=危险公式', 's'))

    def test_project_manager_gets_only_own_projects_and_no_profit(self):
        other = self.other_project()
        self.say('manager', '月报')
        item = self.pending('manager')
        self.assertIn('项目月报', item.title)
        self.assertNotIn('新签合同', item.detail)
        self.press('manager', item, 'file')
        rows = list(load_workbook(io.BytesIO(self.bot.files[0][2]))['项目成本与收付'].iter_rows(values_only=True))
        self.assertNotIn('当前毛利', rows[0])
        self.assertEqual([row[0] for row in rows[1:]], [self.project.code])
        self.assertNotEqual(other.code, self.project.code)
        self.assertIn('没有查看经营报表', self.say('member', '周报'))

    def other_project(self):
        return Project.objects.create(
            code='P-OTHER', name='别人的项目', manager=self.users['general_manager'], customer=self.project.customer,
            status='active', due_date=self.today(30),
        )  # fmt: skip

    def test_reports_are_sent_on_time_once_after_the_admin_turns_them_on(self):
        boss, friday, new_year = self.users['general_manager'], date(2026, 12, 18), date(2027, 1, 1)
        reports.due(boss, self.at(18, 5, day=friday))
        self.assertFalse(ChatItem.objects.exists())
        Company.objects.update_or_create(pk=1, defaults={'wecom_bot': {'reports': True}})
        with patch.object(reports, 'build', return_value=('报表', '内容')):
            reports.due(boss, self.at(15, day=friday))
            self.assertFalse(ChatItem.objects.exists())
            for _ in range(2):
                reports.due(boss, self.at(18, 5, day=friday))
            self.assertEqual(ChatItem.objects.count(), 2)
            # 月初多一份上月月报。
            reports.due(boss, self.at(18, 5, day=new_year))
            self.assertEqual(ChatItem.objects.filter(key='report:monthly:2026-12').count(), 1)
            reports.due(self.users['member'], self.at(18, 5, day=friday))
        self.assertFalse(ChatItem.objects.filter(user=self.users['member']).exists())

    def test_spoken_request_for_last_month(self):
        words = '把上个月的经营月报发我'
        self.say('general_manager', words, {'items': [said('report', excerpt=words)]})
        last = self.today().replace(day=1) - timedelta(days=1)
        self.assertIn(f'{last.year} 年 {last.month} 月', self.pending('general_manager').title)

    def test_file_failure_is_told(self):
        self.say('general_manager', '日报')
        with patch.object(self.bot, 'file', side_effect=NotSent('x')):
            self.press('general_manager', self.pending('general_manager'), 'file')
        self.assertIn('没有发出去', self.bot.said[-1])


class NodeTests(ChatFixtures, TestCase):
    def test_morning_card_collects_what_to_follow_up(self):
        day = self.workday()
        task = self.task('机械装配')
        task.due_date = day + timedelta(days=2)
        task.save()
        self.project.due_date = day + timedelta(days=3)
        self.project.save()
        order = self.purchase(self.project, '2', '10.00', over_bom_reason='备件')
        order.due_date = day
        order.save()
        now = self.at(9, day=day)
        for role in ('member', 'manager', 'purchaser', 'warehouse', 'finance', 'sales_manager'):
            if role in self.users:
                nodes.morning(self.users[role], now)
                nodes.morning(self.users[role], now)
        self.assertIn('机械装配', self.pending('member').detail)
        self.assertIn('还有 3 天到交期', self.pending('manager').detail)
        self.assertIn(order.original_po, self.pending('warehouse').detail)
        self.assertNotIn('10.00', self.pending('warehouse').detail)
        nodes.morning(self.users['general_manager'], self.at(13, day=day))
        self.assertFalse(ChatItem.objects.filter(user=self.users['general_manager']).exists())

    def test_next_step_is_told_when_the_previous_one_is_finished(self):
        Task.objects.filter(project=self.project).update(status='cancelled')
        design = self.task('3D画图', 'manager', kind='design', milestone='design_3d')
        buying = self.task('电气料', 'purchaser', kind='purchase', milestone='purchase_electrical')
        now = self.at(10)
        nodes.ready(self.users['purchaser'], now)
        self.assertFalse(ChatItem.objects.exists())
        design.status, design.completed_date = 'done', self.today()
        design.save()
        nodes.ready(self.users['purchaser'], now)
        nodes.ready(self.users['purchaser'], now)
        self.assertEqual(self.pending('purchaser').title, f'可以开始了：{buying.title}')

    def test_unanswered_card_is_sent_again_up_to_three_times(self):
        task = self.task('机械装配')
        boss = self.users['manager']
        items.offer(boss, 'done', 'd', '做完了', payload={'task': task.pk, 'day': str(self.today()), 'from': 1})
        items.offer(boss, 'news', 'n', '通知')
        now = self.at(9, day=self.workday())
        for expected in (1, 2, 3, 3):
            ChatItem.objects.update(sent_at=now - timedelta(days=1))
            nodes.remind(now)
            self.assertEqual(ChatItem.objects.get(key='d').reminded, expected)
        self.assertEqual(ChatItem.objects.get(key='n').reminded, 0)

    def test_rejected_completion_can_be_reported_again_the_same_day(self):
        task = self.task('机械装配')
        for _ in range(2):
            actions.report_done(self.users['member'], task, self.today(), 'k')
            self.press('manager', self.pending('manager', kind='done'), 'no')
            self.say('manager', '还差护罩')
        self.assertEqual(ChatItem.objects.filter(kind='done').count(), 1)

    def test_project_lookup_supports_both_project_code_and_name_with_scope_and_money_guards(self):
        Project.objects.filter(pk=self.project.pk).update(code='A2608-01', name='自动装配线')
        self.project.refresh_from_db()
        second = Project.objects.create(
            code='A2608-02',
            name='视觉检测线',
            customer=self.customer,
            manager=self.users['manager'],
            status='closed',
            project_type='research',
        )
        # 无论输完整项目编号、忽略横杠/大小写、部分编号还是项目名称，不用 AI 也能直接查到项目信息。
        with patch('apps.core.ai.status', return_value={'ready': False, 'documents': False}):
            for words in (
                'A2608-01',
                'a260801',
                '查一下项目编号 A2608-01',
                '2608-01 项目信息',
                'A2608-01是什么项目',
                '自动装配线',
                '查一下自动装配线',
                '查项目 装配线',
            ):
                reply = self.say('manager', words)
                self.assertIn('A2608-01 自动装配线', reply, words)
            # 已结项项目按编号和名称都能查到
            self.assertIn('A2608-02 视觉检测线', self.say('manager', 'A2608-02'))
            self.assertIn('A2608-02 视觉检测线', self.say('manager', '查项目 视觉检测线'))
            # 共用编号前缀时列出匹配候选项
            both = self.say('manager', '查项目 A2608')
            self.assertIn('A2608-01', both)
            self.assertIn('A2608-02', both)
            # 仓管可见项目，但不暴露合同金额
            wh = self.say('warehouse', 'A2608-01')
            self.assertIn('A2608-01 自动装配线', wh)
            self.assertNotIn('合同金额', wh)
            # 非本项目成员不能通过编号或名称窥探项目信息
            self.project.members.clear()
            self.assertIn('没有找到', self.say('member', '查项目 A2608-01'))
            self.assertNotIn('自动装配线', self.bot.said[-1])
            self.assertIn('没有找到', self.say('member', '查项目 视觉检测线'))
            self.assertNotIn(second.code, self.bot.said[-1])
        self.assertEqual(self.ai.requests, [])
        # 子领域问句（如任务/缺料）不被项目基本信息直查截走，仍交给 ask_data
        plan = {
            'answered': True,
            'title': '项目任务',
            'matched': 1,
            'totals': [],
            'columns': [{'label': '任务', 'kind': 't'}],
            'rows': [['机械装配']],
            'count': 1,
            'conditions': [],
            'notices': [],
        }
        with patch('apps.business.services.ask_data.ask', return_value=plan) as ask:
            reply = self.say('manager', 'A2608-01 的任务', {'items': [said('query', excerpt='A2608-01 的任务')]})
        ask.assert_called_once()
        self.assertIn('机械装配', reply)

    def test_wecom_detail_keeps_each_invoice_together_before_showing_actions(self):
        from apps.business.services.chat import desk

        first = '1. 发票 12345678 · ¥1200.00\n' + '核对' * 76
        second = '2. 发票 87654321 · ¥1234.56\n→ PO20261215000038 · A2614\n依据：按原单关联'
        user = self.users['member']
        task = self.task('装配')
        row = items.offer(user, 'mytask', 'pages', task.title, first + '\n\n' + second, payload={'task': task.pk})
        start, end = [desk.detail(user, '', row.pk, row.round, n, 0) for n in (0, 1)]
        self.assertEqual((start['sub_title_text'], end['sub_title_text']), (first, second))
        self.assertFalse(any(b['key'].startswith('act_') for b in start['button_list']))
        self.assertTrue(any(b['key'].startswith('act_') for b in end['button_list']))
        self.assertEqual(desk._detail_pages('长' * 201), ['长' * 200, '长'])
        dense = '项目：A2614。' * 21
        row.detail = dense
        self.assertLessEqual(len(dense), items.SHORT)
        self.assertTrue(items.needs_body(row))
        self.assertTrue(all(len(page) <= items.SHORT for page in desk._detail_pages(dense)))

    def test_wecom_desk_cards_keep_two_buttons_per_row_to_prevent_label_truncation(self):
        from apps.business.services.chat import desk

        for role in ('general_manager', 'warehouse', 'member'):
            user = self.users[role]
            self.assertIn(len(desk.home(user)['button_list']), (2, 4))
            self.assertIn(len(desk.questions(user, '')['button_list']), (2, 4))
            self.assertIn(len(desk.menu(user, '', 0)['button_list']), (2, 4))
            self.assertIn(len(desk.menu(user, '', 1)['button_list']), (2, 4))
            self.assertIn(len(desk.inbox(user, '')['button_list']), (2, 4))
            self.assertIn(len(desk._tasks(user, '', 0)['button_list']), (2, 4))
        with patch('apps.core.ai.status', return_value={'ready': False, 'documents': False}):
            self.assertEqual(len(desk.home(self.users['general_manager'])['button_list']), 4)
        for i in range(5):
            task = self.task(f'装配 {i}')
            items.offer(self.users['member'], 'mytask', f'k:{i}', task.title, '说明', payload={'task': task.pk})
        for page in (0, 1, 2):
            self.assertIn(len(desk.inbox(self.users['member'], '', page)['button_list']), (2, 4))
            self.assertIn(len(desk._tasks(self.users['member'], '', page)['button_list']), (2, 4))
        first = ChatItem.objects.filter(user=self.users['member']).first()
        self.assertEqual(len(desk.detail(self.users['member'], '', first.pk, first.round, 0, 0)['button_list']), 4)
        self.assertEqual(len(desk._hours(self.users['member'], '', Task.objects.first().pk, 0)['button_list']), 4)
