"""网页右下角的助手：不绑定企业微信也能说话、发文件、点卡片，并按使用手册回答操作问题。数据均为虚构。"""

import base64
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase

from apps.business.models import BOMLine, ChatItem, ChatMessage, Stock, StockMove, Task, TimeDraft
from apps.business.services.chat import actions, guide, outgoing, watch
from apps.business.services.chat.items import offer
from apps.core import ai
from apps.core.models import Company

from .test_chat import PNG, ChatFixtures, noted
from .test_chat import said as row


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
        text = guide.excerpt('发货日期填错了怎么改')
        self.assertIn('更正发货日期', text)
        self.assertIn('来自使用手册：「发货日期填错」', text)
        table = guide.plain('| 甲 | 乙 |\n| --- | --- |\n| [一](x.md) | `二` |')
        self.assertEqual(table, '• 甲｜乙\n• 一｜二')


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
