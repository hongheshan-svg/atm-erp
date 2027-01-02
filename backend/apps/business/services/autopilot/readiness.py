"""还差什么才能少用人：没接通的服务、没开的规则、缺的资料，一条说清影响什么、去哪里补。"""

from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from apps.core import ai, mail, mailbox, wecom, wecom_bot
from apps.core.permissions import ADMIN, has_role

from ...models import AgentSetting, AutoRule, BankAccount, BOMLine, InboxFolder, Partner, Project, PurchaseOrder

RECENT = timedelta(days=180)


def _names(rows, limit=5):
    names = [str(row) for row in rows[:limit]]
    return '、'.join(names) + (f' 等 {len(rows)} 个' if len(rows) > limit else '')


def gaps():
    """按影响大小排；都补齐了返回空。"""
    from ..agents.registry import AGENTS
    from .runner import RULES

    company, found = '/settings?section=company', []

    def lack(title, effect, link):
        found.append({'title': title, 'effect': effect, 'link': link})

    status = ai.status()
    if not status['ready']:
        lack('没有接通 AI 服务商', '说话办事、识别票据、送货单和外来表格都用不了', '/settings?section=ai')
    elif not status['documents']:
        lack('没有允许 AI 读取图片', '照片和扫描件不能识别', '/settings?section=ai')
    if status['ready']:
        settings = ai.settings_snapshot()
        link = '/settings?section=ai'
        if not ai.priority_enabled():
            lack('未启用主动风险研判', '工作台只按本地规则排序，可按需开启每日模型研判', link)
        if not ai._priced(settings):
            lack('AI 模型单价未填全', '请补齐主模型与另选模型的输入、输出单价，才能估算费用', link)
        if not settings.get('monthly_limit'):
            lack('AI 月度费用未设上限', '按需设置预算，达到上限后保留本地巡检', link)
    if not wecom.settings_snapshot()['enabled']:
        lack('企业微信自建应用未启用', '考勤和周报通道不可用，机器人连接状态单独检查', company)
    for setting in AgentSetting.objects.filter(enabled=True).select_related('owner'):
        agent = AGENTS.get(setting.name)
        if not agent:
            continue
        if not setting.owner or not setting.owner.is_active or not has_role(setting.owner, set(agent.roles)):
            lack(f'{agent.label}负责人不可用', '请检查在职账号和对应岗位，再核对助手分工', '/settings?section=users')
        elif has_role(setting.owner, ADMIN):
            lack(
                f'{agent.label}负责人兼任管理员',
                '请核实是否确有需要，建议分开管理账号和业务账号',
                '/settings?section=users',
            )
    bot = wecom_bot.settings_snapshot()
    if not bot['enabled']:
        lack('没有启用企业微信聊天助手', '员工办每件事都要登录系统', company)
    elif not bot['connected']:
        lack(f'聊天助手没有连上：{bot["message"] or "正在连接"}', '卡片和提醒都发不出去', company)
    if bot['unbound']:
        lack(
            f'{len(bot["unbound"])} 人没有绑定企业微信：{_names(bot["unbound"])}',
            '这些人收不到提醒，也不能在聊天里办事',
            '/settings?section=users',
        )
    if not mail.ready():
        lack('没有配置公司邮箱', '订单、催货、对账单不能自动收发', company)

    if not mailbox.ready():
        lack('公司邮箱未开启收信', '不能自动收取供应商回复和指定邮箱发来的附件', company)
    today = timezone.localdate()
    missing = Partner.objects.filter(kind__in=['supplier', 'both'], is_active=True).aggregate(
        email=Count('pk', filter=Q(email='')),
        phone=Count('pk', filter=Q(phone='')),
        tax=Count('pk', filter=Q(tax_id='')),
    )
    if any(missing.values()):
        lack(
            f'在用供应商缺邮箱 {missing["email"]} 家、电话 {missing["phone"]} 家、税号 {missing["tax"]} 家',
            '用原编号批量补齐，启用发信前先预览催票清单。各项可能重叠',
            '/masterdata?section=partners',
        )
    ordered = PurchaseOrder.objects.filter(order_date__gte=today - RECENT).exclude(status='cancelled')
    silent = list(
        Partner.objects.filter(pk__in=ordered.values('supplier'), email='', is_active=True).values_list(
            'name', flat=True
        )
    )
    if silent:
        lack(
            f'{len(silent)} 家近半年有采购的供应商没有邮箱：{_names(silent)}',
            '不能自动发订单、催货和认对账单',
            '/masterdata?section=partners',
        )
    running = Project.objects.filter(is_stock_pool=False, status__in=['active', 'delivering'])
    clients = list(
        Partner.objects.filter(pk__in=running.values('customer'), email='', is_active=True).values_list(
            'name', flat=True
        )
    )
    if clients:
        lack(
            f'{len(clients)} 家在执行项目的客户没有邮箱：{_names(clients)}',
            '不能自动发发货通知和验收确认',
            '/masterdata?section=partners',
        )
    slow = (
        BOMLine.objects.filter(project__in=running, item__lead_days=0).values_list('item', flat=True).distinct().count()
    )
    if slow:
        lack(f'{slow} 种在用物料没有填采购周期', '算不出最晚下单日，不能提前提醒', '/masterdata?section=items')

    agents = set(AgentSetting.objects.filter(enabled=True).values_list('name', flat=True))
    asleep = [agent.label for name, agent in AGENTS.items() if name not in agents]
    if asleep:
        lack(f'{len(asleep)} 个岗位助手没有启用：{_names(asleep)}', '这些岗位的日常跟进还要人做', '')
    rules = set(AutoRule.objects.filter(enabled=True).values_list('name', flat=True))
    off = [rule.label for name, rule in RULES.items() if name not in rules]
    if off:
        lack(f'{len(off)} 条自动办理规则没有启用：{_names(off, 20)}', '符合条件的也要人点', '')
    from .. import inbox, inbox_drop

    folders = list(InboxFolder.objects.filter(is_active=True).select_related('drop_user'))
    if not folders:
        lack('没有启用收件目录', '银行流水、发票和对账单要人逐份导入', '/inbox')
    for flow, label in (
        (inbox.BANK, '银行流水'),
        (inbox.BILLS, '承兑汇票'),
        (inbox.INVOICE, '发票'),
        (InboxFolder.Flow.STATEMENT, '供应商对账单'),
    ):
        active = [f for f in folders if f.flow == flow]
        if (
            flow == inbox.BILLS
            and any(f.auto_post for f in active)
            and not BankAccount.objects.filter(is_active=True).exists()
        ):
            lack(
                '承兑自动登记缺少本方账户',
                '在「本公司银行账户」登记并启用账号，否则网银电票需逐份核对',
                '/finance?section=bank',
            )
        if not active:
            lack(f'缺少{label}收件目录', '请管理员添加目录并指定可操作岗位', '/inbox')
            continue
        if flow == InboxFolder.Flow.STATEMENT:
            if len(active) > 1:
                lack('供应商对账单目录不唯一', '来信附件无法自动选择目录，请检查流程设置', '/inbox')
            continue
        for folder in active:
            if not folder.drop_user:
                lack(f'{folder.name} 未设置投递人', '如需自动接收文件，请设置投递人和来源', '/inbox')
            elif not folder.drop_user.is_active or not inbox.can_drop(folder.drop_user, folder):
                lack(f'{folder.name} 投递人无权办理', '请检查账号和目录岗位', '/inbox')
            elif inbox_drop.problem() and not folder.mail_from:
                lack(f'{folder.name} 没有可用的投递来源', '请配置服务器目录或指定来信邮箱', '/inbox')
            if not folder.auto_post and flow == inbox.BILLS:
                lack(
                    f'{folder.name} 需人工确认导入',
                    '仅明确签收成功的网银电票原表可自动登记，核销另看财务助手设置',
                    '/inbox',
                )
            elif not folder.auto_post:
                lack(f'{folder.name} 需人工确认入账', '可先上传样本核对识别结果，未启用自动入账', '/inbox')
    return found
