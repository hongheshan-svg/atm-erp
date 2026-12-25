"""网页右下角的助手：不绑定企业微信也能说话、发文件、点卡片，并按使用手册回答操作问题。数据均为虚构。"""

import base64
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase

from apps.business.models import AssistantSkill, BOMLine, ChatItem, ChatMessage, Stock, StockMove, Task, TimeDraft
from apps.business.services.chat import actions, guide, outgoing, skills, talk, watch
from apps.business.services.chat.catalog import SKILLS
from apps.business.services.chat.items import offer
from apps.core import ai
from apps.core.models import Company
from apps.core.permissions import ALL_ROLES

from .test_chat import PNG, ChatFixtures, noted
from .test_chat import said as row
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
