"""收件目录：目录设置、收到的文件，以及文件里每一行最后变成了哪条业务记录。"""

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel
from apps.core.workflow import StatusFlow


class InboxFolder(BaseModel):
    """一个收件目录只绑定一种处理流程；放错目录的文件整份不处理，不猜它该走哪个流程。"""

    class Flow(models.TextChoices):
        BANK = 'bank', '银行流水'
        INVOICE = 'invoice', '发票'
        BILLS = 'bills', '承兑汇票'
        # 以下取值与表格导入的资源名一致：读出明细后走各自原有的导入。
        ITEMS = 'items', '物料档案'
        PARTNERS = 'partners', '客户与供应商'
        SALES = 'sales', '销售单'
        PROJECTS = 'projects', '项目'
        PURCHASES = 'purchases', '采购单（草稿）'
        TASKS = 'tasks', '项目任务'
        ENTRIES = 'entries', '项目费用'
        # 单据类：读出内容、找到对应的单据，由人在原来的页面核对后保存。
        CONTRACT = 'contract', '销售合同'
        QUOTE = 'quote', '供应商报价单'
        STATEMENT = 'statement', '供应商对账单'
        DELIVERY = 'delivery', '送货单'
        TICKET = 'ticket', '报销票据'

    name = models.CharField(max_length=50)
    flow = models.CharField(max_length=20, choices=Flow.choices)
    # 可以放文件的岗位，只能从该流程本来就有录入权限的岗位里选；管理员始终可以。
    roles = ArrayField(models.CharField(max_length=20), default=list, blank=True)
    # 选填：银行文件里没有本方账号时用它；文件里写了账号但和它不一致，整份不处理。
    account = models.CharField(max_length=40, blank=True, default='')
    # 关闭时只读取文件、给出建议，由财务点一下入账；打开后能确定的直接入账。
    auto_post = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    # 服务器文件夹里的文件以谁的名义收下；为空表示这个目录只能在网页上传。
    drop_user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name='+')
    # 这些邮箱发到公司邮箱的附件自动放进来，如银行的对账单邮箱、开票平台；以 drop_user 的名义收下。
    mail_from = ArrayField(models.CharField(max_length=254), default=list, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_inbox_folder'
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(fields=['name'], condition=Q(is_deleted=False), name='lean_inbox_folder_name')
        ]


class InboxFile(StatusFlow, BaseModel):
    """收到的一份原始文件。原件保留在附件存储里，只能登录后下载。"""

    class Status(models.TextChoices):
        PENDING = 'pending', '待处理'
        DONE = 'done', '已处理'
        REJECTED = 'rejected', '整份未处理'
        REVERTED = 'reverted', '已撤销入账'

    STATUS_FLOW_LABEL = '收件文件'
    STATUS_FLOW = {
        'pending': {'done', 'rejected'},
        # 缺账号、余额接不上等原因整份没处理的，补齐或核对后可以重新处理。
        # 表格类核对过列、还等人点「导入」的，回到待处理。
        'rejected': {'done', 'pending'},
        'done': {'reverted'},
        # 撤销后由人点「重新处理」才会再次入账。
        'reverted': {'done'},
    }

    folder = models.ForeignKey(InboxFolder, models.PROTECT, related_name='files')
    file = models.FileField(upload_to='protected/inbox/%Y/%m/')
    original_name = models.CharField(max_length=250)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField()
    # 银行原文件里没有本方账号时由上传人补填。
    account = models.CharField(max_length=40, blank=True, default='')
    # 从邮件收下的写发件人。发件人可以伪造，所以这类文件不自动入账，要人点「入账」。
    mailed_from = models.CharField(max_length=254, blank=True, default='')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    # 整份未处理的原因，或处理后需要让人知道的话。
    message = models.CharField(max_length=1000, blank=True, default='')
    # 余额接不上时由人核对后仍导入：写明的依据。
    gap_reason = models.CharField(max_length=500, blank=True, default='')
    # 读取结果：文件行数、之前已登记的行数、余额核对结论等，只用于显示。
    summary = models.JSONField(default=dict, blank=True)
    # 第一次处理完的时间；同一份文件只在这时提醒一次。
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = 'lean_inbox_file'
        constraints = [
            # 同一份内容在一个目录里只收一次；要再处理就在原来那一份上点「重新处理」。
            models.UniqueConstraint(
                fields=['folder', 'sha256'], condition=Q(is_deleted=False), name='lean_inbox_file_content'
            )
        ]


class InboxEntry(BaseModel):
    """文件里的一行：登记成了哪条银行流水或发票、入账没有、没有入账是因为什么。

    是否还要人处理按业务记录的现状判断（见 services.inbox.waiting），不看这里当时的结论：
    在银行流水、发票台账里办完的，待处理清单随之减少。
    """

    class State(models.TextChoices):
        OPEN = 'open', '要人处理'
        READY = 'ready', '等确认入账'
        POSTED = 'posted', '已入账'
        LINK = 'link', '已登记，待确认属于哪张单'
        RECHECK = 'recheck', '台账里已有的那张要核对'
        # 入账后整份撤销：不再自动重试，由人处理。
        HELD = 'held', '已撤销'

    file = models.ForeignKey(InboxFile, models.PROTECT, related_name='entries')
    row = models.PositiveIntegerField()
    bank = models.ForeignKey('BankRecord', models.PROTECT, null=True, blank=True, related_name='inbox_entries')
    invoice = models.ForeignKey('Invoice', models.PROTECT, null=True, blank=True, related_name='inbox_entries')
    # 发票号码：用来判断同一张发票是否已由别的途径登记。
    number = models.CharField(max_length=64, blank=True, default='')
    state = models.CharField(max_length=10, choices=State.choices, default=State.OPEN)
    # 入账产生的 [银行匹配编号, 收付款编号]；匹配的是原来就登记过的收付款时后者为空。撤销时只冲回这些。
    matches = models.JSONField(default=list, blank=True)
    # 入账到了哪里，或为什么没有入账。
    note = models.CharField(max_length=1000, blank=True, default='')
    # 发票行的日期、对方、金额，还没登记成发票时列表靠这里显示。
    detail = models.JSONField(default=dict, blank=True)
    # 人工确认不用处理的说明；填写后不再计入待处理。
    dismissed = models.CharField(max_length=500, blank=True, default='')
    # 每撤销一次加一，使重新入账用新的操作标识，不会取回撤销前的结果。
    round = models.PositiveSmallIntegerField(default=0)

    class Meta(BaseModel.Meta):
        db_table = 'lean_inbox_entry'
        ordering = ['-file', 'row']
        constraints = [
            models.UniqueConstraint(fields=['file', 'row'], name='lean_inbox_entry_row'),
            models.CheckConstraint(
                condition=Q(bank__isnull=True) | Q(invoice__isnull=True), name='lean_inbox_entry_one_record'
            ),
        ]
        indexes = [models.Index(fields=['number'], condition=~Q(number=''), name='lean_inbox_entry_number')]
