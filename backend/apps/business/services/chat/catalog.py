"""内置技能：每条写明什么时候用、哪些岗位、可以怎么说、去哪个页面，步骤直接引用使用手册的章节。

步骤不在这里另写一份，手册改了技能就跟着改；引用的章节名、页面和 does 对应的动作由测试核对。
"""

from dataclasses import dataclass

SALES = ('sales_manager', 'general_manager', 'admin')
PROJECT = ('manager', 'general_manager', 'admin')
ENGINEER = ('mechanical_engineer', 'electrical_engineer', 'manager', 'general_manager', 'admin')
BUY = ('purchaser', 'purchase_manager', 'manager', 'general_manager', 'admin')
STORE = ('warehouse', 'admin')
MONEY = ('finance', 'admin')
BOSS = ('general_manager', 'admin')
PEOPLE = ('hr_admin', 'admin')
ALL = ()


@dataclass(frozen=True)
class Skill:
    title: str
    when: str  # 什么情况下用，写员工会说的词
    manual: tuple[str, ...]  # 使用手册里的章节名
    roles: tuple[str, ...] = ALL  # 空的所有岗位可用
    say: str = ''  # 可以直接对助手说的话，说了就出卡片
    does: str = ''  # 对应 talk.KINDS 里的动作；空的只讲怎么操作
    link: str = ''


SKILLS = (
    # 每个人都用得到
    Skill('登记工时', '记工时、填工时、今天干了几个小时、补前几天的工时', ('在企业微信里办事', '查看已经登记的工时', '现场速记'), say='今天 A 项目接线 5 小时', does='record', link='/projects?section=time'),
    Skill('报告任务做完了', '任务完成、做完了、还差一点没做完、改期', ('在企业微信里办事', '专业主管统一跟进任务', '开始任务与自动计算天数', '任务计划与实际完成日期'), say='A 项目的机械装配做完了', does='done', link='/projects?section=tasks'),
    Skill('请假、出差、外出、加班', '请假、调休、年假、病假、出差申请、加班申请、找谁审批', ('在企业微信里办事', '审批进度'), say='明天下午请半天事假，家里有事', does='leave', link='/hr?section=my'),
    Skill('报销费用', '报销、垫付、车票、餐费、住宿、发票拍照、差旅费', ('拍票报销', '报销单自动带出项目'), say='把发票照片发给我，写一句‘请客户吃饭’', link='/hr?section=claims'),
    Skill('用一句话查数据', '查库存、查采购、查欠款、查工时、统计、合计、有多少、哪些', ('问数据',), say='还没到货的采购明细，按交期排', does='query', link='/workbench'),
    Skill('看审批到哪一步', '审批进度、谁在批、卡在谁那里、什么时候批、催审批', ('审批进度',)),
    Skill('在企业微信里办事', '企业微信机器人、聊天助手、绑定、收不到卡片', ('在企业微信里办事',)),
    Skill('使用收件目录', '上传文件自动识别、把文件放进目录、批量丢文件、系统自己登记', ('收件目录：把文件放进去，系统自己登记', '格式不一样的文件（AI 识别）'), link='/inbox'),
    Skill('批量导入和下载模板', '导入 Excel、下载模板、导入报错、表头、CSV', ('提交前检查', '模板一览', '重复导入与结果核对')),
    # 销售
    Skill('整理客户技术要求', '技术协议、需求说明、客户要求、找类似项目、要问客户的问题', ('整理客户技术要求、找类似项目',), SALES, say='把客户的技术要求发给我', link='/sales?search='),
    Skill('给客户报价', '报价、报价单、改报价、多少钱、报价跟进', ('在企业微信里办事', '日常操作'), SALES, say='拧紧工作站报价 58 万', does='quote', link='/sales?search='),
    Skill('签约并建立项目', '合同签约、上传合同、签合同、收款节点、售前转正式', ('上传合同签约', '项目经理先关联，销售再签约', '内部立项和售前转正式'), SALES, link='/sales?search='),
    Skill('更正已签的合同', '合同填错、改合同金额、撤销签约、补充协议、退回修改', ('更正合同（签约后填错）', '销售合同、人事申请、报销审批后发现填错（退回修改）', '合同变更记录与需求说明'), SALES, link='/sales?search='),
    Skill('调整合同交期', '客户要求延期、交期推迟、工期调整、改交货日期', ('调整合同交期',), SALES + ('manager',), link='/sales?search='),
    Skill('登记新客户', '新客户、建客户档案、联系人、客户电话、往来单位', ('在企业微信里办事', '往来单位的可见范围'), SALES + ('manager',), say='登记新客户某某精机，联系人王工 13800000000', link='/masterdata?section=partners'),
    Skill('处理客户和供应商来信', '邮件、回信、来信没人看、收件箱', ('客户和供应商来信',)),
    # 项目
    Skill('建立项目计划', '里程碑、六阶段、排计划、安排任务、项目排期', ('六阶段项目里程碑', '任务计划与实际完成日期', '开始任务与自动计算天数', '项目排期与合同日期'), PROJECT + ('production_manager',), link='/projects?section=projects'),
    Skill('安排任务、登记整改', '派任务、让谁去做、整改、现场问题、预验收问题', ('现场速记', '在企业微信里办事'), PROJECT + ('production_manager',), say='让张三明天去 A 项目换传感器', does='record', link='/projects?section=tasks'),
    Skill('指定专业主管、解决找不到人', '找不到人员、项目成员、专业主管、派工选不到人', ('安装派工时找不到人员', '专业主管统一跟进任务'), PROJECT + ('production_manager',)),
    Skill('清理填错的任务', '任务建错、删任务、取消任务、重复任务', ('项目经理清理填错的任务',), PROJECT + ('production_manager',), link='/projects?section=tasks'),
    Skill('登记发货', '发货、出货、物流单号、发几台、安装、质保日期', ('发货时三个日期怎么填', '在企业微信里办事'), PROJECT, say='A 项目今天发货 1 台，顺丰 SF123', does='ship', link='/projects?section=projects'),
    Skill('更正发货日期', '发货日期填错、改发货日期、收款到期日重算', ('发货日期填错',), PROJECT, link='/projects?section=projects'),
    Skill('做客户送货单', '送货单、收货地址、收货人、打印送货单', ('客户送货单',), PROJECT + ('production_manager', 'sales_manager', 'warehouse'), say='A 项目的送货单', does='slip', link='/inventory?section=delivery-notes'),
    Skill('看项目成本和预算', '成本、预算、超预算、毛利、BOM 单元预算、进度与成本', ('项目进度与成本表现', 'BOM 单元预算', '日常操作'), PROJECT + ('finance',), link='/projects?section=projects'),
    Skill('按变更原因分材料成本', '变更原因、采购物料、设计更改、客户更改、生产丢失、损坏、成本分类统计', ('材料成本按变更原因看',), PROJECT + BUY + ('finance',)),
    Skill('出日报、周报、月报', '日报、周报、月报、报表、经营情况、汇报', ('周报', '在企业微信里办事'), PROJECT + ('finance',), say='上个月月报', does='report', link='/reports'),
    # 设计
    Skill('维护和导入 BOM', 'BOM、物料清单、导入 BOM、备注、用料', ('BOM 行备注', '日常操作', '编号、列表与批量操作'), ENGINEER + BUY + STORE, say='把 BOM 表发给我，文件名写上项目', link='/bom'),
    Skill('改图换版', '改图、换版、旧版零件、非标件升版、图纸变更', ('非标件改图（换版）',), ENGINEER, link='/bom'),
    Skill('识别图纸标题栏', '图纸、标题栏、图号、读图建料', ('识别图纸标题栏',), ENGINEER, link='/bom'),
    Skill('物料编码规则', '编码、物料分类、有图无图、机加、钣金、标准件编号', ('物料分类规则', '编号、列表与批量操作'), ENGINEER + BUY + STORE, link='/masterdata?section=items'),
    Skill('查疑似重复物料', '重复物料、相同型号、一物多码', ('查疑似重复物料',), ENGINEER + BUY, link='/masterdata?section=items'),
    # 采购
    Skill('按缺料下采购单', '缺料、下单、从 BOM 多选下单、采购草稿、提交采购', ('日常操作', '编号、列表与批量操作', '采购周期与最晚下单日'), BUY, link='/purchases?project=all'),
    Skill('同一个 PO 买多个项目的料', '跨项目采购、一张 PO 多个项目、合单', ('同一个 PO 分批导入多个项目',), BUY, link='/purchases?project=all'),
    Skill('更正采购单', '采购单填错、反审、改单价、补充说明、作废采购', ('采购单批准后发现填错（反审）', '采购单批准后改单价、补充说明（不用反审）'), BUY + STORE, link='/purchases?project=all'),
    Skill('修改采购合同', '采购合同、合同号、下单日期、联系人、合同打印', ('修改采购合同信息（合同号、下单日期、项目号、双方联系方式）',), BUY, link='/purchases?project=all'),
    Skill('改供应商交期、催货', '供应商延期、催货、什么时候到、改到货日期、供应商回复', ('粘贴供应商回复', '在企业微信里办事'), BUY, say='PO123 改到 1 月 5 日到', does='due', link='/purchases?section=expedite'),
    Skill('询价和比价', '询价、比价、供应商报价单、选供应商、协议价', ('询价比价', '识别供应商报价单', '供应商评价与协议价'), BUY, link='/purchases?section=inquiries'),
    Skill('和供应商对账', '对账单、月度对账、对账差异、退货冲减', ('供应商月度对账', '比对供应商对账单'), BUY + ('finance',), link='/purchases?section=monthly'),
    Skill('更换供应商收款账号', '供应商换银行账号、收款账户、改开户行', ('供应商改了收款账号', '收件目录与供应商收款账号'), BUY + ('finance',)),
    Skill('跟踪物料到哪了', '料到了没有、物料状态、缺什么料、跨项目看料', ('物料跟踪：跨项目查看全部物料状态',), link='/tracking'),
    # 仓库
    Skill('采购收货', '收货、入库、送货单拍照、分批到货、新库位', ('拍送货单收货', '一张采购单分几次送货', '日常操作'), STORE, say='把供应商的送货单拍给我', link='/inventory?section=receipts&project=all'),
    Skill('项目领料', '领料、出库、按 BOM 领料、领料单、批量领料', ('日常操作', '在企业微信里办事'), say='给 A 项目领 3 个气缸', does='issue', link='/inventory?section=stocks'),
    Skill('退料回仓库', '退料、多领了、用不完退回', ('在企业微信里办事',), say='A 项目退 2 个气缸', does='return', link='/inventory?section=moves'),
    Skill('更正收货和领料', '收货填错、领料填错、反审入库、反审领料单、红冲', ('收货或领料填错（反审入库、反审领料单）',), STORE + BUY, link='/inventory?section=moves'),
    Skill('补录以前的收货和领料', '补录、历史收货、去年的领料、补登日期', ('补录以前的收货和领料',), STORE + BUY),
    Skill('登记现有库存', '期初库存、库房有货但显示缺料、登记库存', ('库房有货但 BOM 仍显示缺料（登记现有库存）',), STORE + BUY, link='/inventory?section=stocks'),
    Skill('盘点仓库', '盘点、实盘、账实不符、盘点表', ('在企业微信里办事',), STORE + ('general_manager',), say='盘点 A-01', does='stocktake', link='/inventory?section=stocktake'),
    Skill('看收发存汇总', '收发存、期初期末、库存报表', ('库存收发存汇总',), STORE + BUY + ('finance',), link='/inventory?section=summary'),
    # 财务
    Skill('导入和核对银行流水', '银行流水、网银、流水匹配、认领、对不上', ('网银原始文件', '其他银行和其他格式（AI 识别）', '从收件目录导入', '银行流水、承兑汇票自动对到合同、采购单和项目'), MONEY, link='/finance?section=bank'),
    Skill('自动收流水和发票', '邮件收流水、服务器文件夹、自动收文件', ('从邮件自动收银行流水和发票', '从服务器文件夹自动收'), MONEY, link='/inbox'),
    Skill('登记公司银行账户', '本公司账户、开户行、银行账号', ('本公司银行账户',), MONEY),
    Skill('导入发票', '发票清单、税务系统、进项、销项、发票台账', ('导入税务系统的发票清单',), MONEY, link='/finance?section=invoices'),
    Skill('导出凭证', '凭证、金蝶、用友、记账', ('凭证导出（金蝶 / 用友）',), MONEY, link='/finance?section=vouchers'),
    Skill('查关联单据', '上查、下查、这笔款对应哪张单、单据关系', ('关联单据（上查 / 下查）',)),
    # 审批、人事、管理员
    Skill('总经理审批和金额', '总经理审批、审批金额、2000 元、大额付款、老板批', ('总经理审批', '重要改动'), link='/settings?section=rules'),
    Skill('采购管控规则', '审批分级、发票校验、长周期件、管控规则', ('采购管控：审批分级、发票校验、长周期件预留',), BUY + ('finance',), link='/settings?section=rules'),
    Skill('取考勤和算工资', '考勤、打卡、企业微信考勤、工资、薪资、假期额度', ('从企业微信自动取考勤', '人力行政、考勤额度与薪资审批'), PEOPLE + ('finance',), link='/hr?section=attendance'),
    Skill('启用岗位助手和自动办理', '岗位助手、一键启用、自动办理规则、自动批准、自动催货', ('岗位助手', '自动办理规则'), BOSS, link='/settings?section=agents'),
    Skill('岗位和权限说明', '谁能做什么、权限、岗位职责、兼岗、看不到菜单', ('自动化设备 ERP 岗位职责', '兼岗与总经理', '往来单位的可见范围')),
    Skill('列表搜索和批量操作', '搜索、筛选、批量删除、导出、分页、序号', ('列表搜索与筛选', '编号、列表与批量操作', '少点几步的快捷办理')),
)  # fmt: skip
