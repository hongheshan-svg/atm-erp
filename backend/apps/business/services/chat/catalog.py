"""内置技能：每条写明什么时候用、哪些岗位、可以怎么说、去哪个页面，步骤直接引用使用手册的章节。

步骤不在这里另写一份，手册改了技能就跟着改；引用的章节名、页面和 does 对应的动作由测试核对。
"""

from dataclasses import dataclass

SALES = ('sales_manager', 'general_manager', 'admin')
PROJECT = ('manager', 'general_manager', 'admin')
ENGINEER = ('mechanical_engineer', 'electrical_engineer', 'manager', 'general_manager', 'admin')
BUY = ('purchaser', 'standard_purchaser', 'custom_purchaser', 'purchase_manager', 'manager', 'general_manager', 'admin')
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
    Skill('报销费用', '报销、垫付、车票、餐费、住宿、发票拍照、差旅费、撤销核付', ('拍票报销', '报销单自动带出项目'), say='把发票照片发给我，写一句‘请客户吃饭’', link='/hr?section=claims'),
    Skill('用一句话查数据', '查库存、查采购、查欠款、查工时、统计、合计、有多少、哪些', ('问数据',), say='还没到货的采购明细，按交期排', does='query', link='/workbench'),
    Skill('看审批到哪一步', '审批进度、谁在批、卡在谁那里、什么时候批、催审批', ('审批进度',)),
    Skill('批等我处理的单据', '批准、同意、不同意、驳回、待办、等我处理', ('网页上的小岗（对话、查手册、技能）', '审批进度'), say='小陈的请假我要批', does='card', link='/workbench'),
    Skill('查单据和项目卡在哪', '为什么发不了货、为什么不能验收、为什么结不了项、采购单走到哪、报销卡在谁那里、还差什么', ('卡在哪、还差什么',), say='A 项目为什么发不了货', does='why'),
    Skill('检查项目风险', '项目风险、项目体检、缺料、交期、成本、售后', ('卡在哪、还差什么',), PROJECT, say='项目风险', does='risk', link='/projects'),
    Skill('核查重复付款', '付款风险、核对付款、疑似已付、银行支出', ('卡在哪、还差什么',), MONEY, say='付款风险', does='risk', link='/finance?section=bank'),
    Skill('联查采购单', '联查、追溯、核对采购收货', ('卡在哪、还差什么',), BUY + MONEY + STORE, say='联查 PO26010101 PO26010102', does='risk', link='/purchases'),
    Skill('改填错的单据', '填错了、登记错了、录错了、想撤销、想改回来', ('填错了怎么改（对照表）',)),
    Skill('一次批完日常单据', '全部批准、批量审批、一起批、批量批准', ('一起批准日常单据',), PROJECT + BUY + MONEY + PEOPLE, say='日常单据全部批准', does='card', link='/workbench'),
    Skill('到时候提醒我', '提醒我、定个提醒、别忘了、到点叫我', ('网页上的小岗（对话、查手册、技能）',), say='提醒我周五上午 10 点给客户回电话', does='remind'),
    Skill('办本岗位的其他事', '改计划日期、作废、结项、下采购单、登记费用、核销、改资料、新建、修改、撤销', ('网页上的小岗（对话、查手册、技能）', '日常操作'), say='把 PO123 的到货日期改到下周三', does='do'),
    Skill('打开项目或页面', '打开、进入、去哪个页面、在哪个菜单', ('网页上的小岗（对话、查手册、技能）', '列表搜索与筛选'), say='打开 A 项目', does='open'),
    Skill('在企业微信里办事', '企业微信机器人、聊天助手、绑定、收不到卡片、我的权限、我有什么权限、跨模块分析、连续追问、资金风险提醒', ('在企业微信里办事',)),
    Skill('使用收件目录', '混合文件智能分拣、上传文件自动识别、把文件放进目录、批量丢文件、系统自己登记', ('收件目录：把文件放进去，系统自己登记', '格式不一样的文件（AI 识别）'), link='/inbox'),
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
    Skill('撤销登错的发货和验收', '发货登记错了、验收登记错了、撤销验收、撤销发货、取消全部发完、整改项登错', ('发货、验收、整改项登记错了',), PROJECT, say='A 项目发货登错了，撤销', does='undo', link='/projects?section=projects'),
    Skill('带遗留问题先发货', '带遗留发货、物料没齐先发、小问题到现场改、调试没做完要发货', ('带遗留问题先发货',), PROJECT, say='A 项目今天带遗留发货', does='ship', link='/projects?section=projects'),
    Skill('办代采购项目', '代采购、代购、只买不做、供应商直发、客户签收单、不走研发', ('代采购项目',), PROJECT + SALES + BUY, say='把客户签收单拍给我', link='/projects?section=projects'),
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
    Skill('标准件和非标件谁来买', '采购分工、标准采购员、非标采购员、这个料归谁买、看不到采购单、拆成两张采购单', ('采购分工：标准采购员和非标采购员',), BUY + STORE + ('finance',), link='/purchases?project=all'),
    Skill('同一个 PO 买多个项目的料', '跨项目采购、一张 PO 多个项目、合单', ('同一个 PO 分批导入多个项目',), BUY, link='/purchases?project=all'),
    Skill('更正采购单', '采购单填错、反审、改单价、补充说明、作废采购', ('采购单批准后发现填错（反审）', '采购单批准后改单价、补充说明（不用反审）'), BUY + STORE, link='/purchases?project=all'),
    Skill('修改采购合同', '采购合同、合同号、下单日期、联系人、合同打印', ('修改采购合同信息（合同号、下单日期、项目号、双方联系方式）',), BUY, link='/purchases?project=all'),
    Skill('改供应商交期、催货', '供应商延期、催货、什么时候到、改到货日期、供应商回复', ('粘贴供应商回复', '在企业微信里办事'), BUY, say='PO123 改到 1 月 5 日到', does='due', link='/purchases?section=expedite'),
    Skill('询价和比价', '询价、比价、供应商报价单、选供应商、协议价', ('询价比价', '识别供应商报价单', '供应商评价与协议价'), BUY, link='/purchases?section=inquiries'),
    Skill('保修期内补买物料', '往年项目保修、售后换件、保内补买、保修物料导入、售后领料', ('往年发货的设备还在保修期，后来补买的物料放在哪里？',), BUY + STORE, link='/purchases?project=all'),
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
    Skill('一键自动匹配流水和票据', '一键自动匹配、自动匹配银行流水、自动匹配承兑汇票、确定流水自动入账、批量自动核销、联合结算、流水加承兑', ('银行流水、承兑汇票自动对到合同、采购单和项目', '在企业微信里办事'), MONEY, say='把确定的银行流水自动匹配了', does='reconcile', link='/finance?section=bank'),
    Skill('AI 智能对账', 'AI 智能对账、AI 对账、智能对账、代付识别、简称匹配、部分回款拆分、承兑背书识别', ('银行流水、承兑汇票自动对到合同、采购单和项目', '在企业微信里办事'), MONEY, say='用 AI 智能对账', does='ai_reconcile', link='/finance?section=bank'),
    Skill('批量匹配发票', '报销查发票、核对报销发票、发票查采购单、发票查账期、发票缺单、发票查流水、发票待核清单、发票额度不足、匹配历史发票、用 AI 匹配发票、发票归属、关联原票、拆单分摊', ('导入税务系统的发票清单', '在企业微信里办事'), MONEY, say='用 AI 匹配发票', does='invoice_link', link='/finance?section=invoices'),
    Skill('自动收流水和发票', '邮件收流水、服务器文件夹、自动收文件', ('从邮件自动收银行流水和发票', '从服务器文件夹自动收'), MONEY, link='/inbox'),
    Skill('登记公司银行账户', '本公司账户、开户行、银行账号', ('本公司银行账户',), MONEY),
    Skill('导入发票', '发票清单、税务系统、进项、销项、发票台账', ('导入税务系统的发票清单',), MONEY, link='/finance?section=invoices'),
    Skill('导出凭证', '凭证、金蝶、用友、记账', ('凭证导出（金蝶 / 用友）',), MONEY, link='/finance?section=vouchers'),
    Skill('查关联单据', '上查、下查、这笔款对应哪张单、单据关系', ('关联单据（上查 / 下查）',)),
    # 审批、人事、管理员
    Skill('总经理审批和金额', '总经理审批、审批金额、2000 元、大额付款、老板批', ('总经理审批', '重要改动'), link='/settings?section=rules'),
    Skill('采购管控规则', '审批分级、发票校验、长周期件、管控规则', ('采购管控：审批分级、发票校验、长周期件预留',), BUY + ('finance',), link='/settings?section=rules'),
    Skill('取考勤和算工资', '考勤、打卡、企业微信考勤、工资、薪资、假期额度', ('从企业微信自动取考勤', '人力行政、考勤额度与薪资审批'), PEOPLE + ('finance',), link='/hr?section=attendance'),
    Skill('启用岗位助手和自动办理', 'AI 与助手、岗位助手、一键启用、自动办理规则、自动批准、自动催货、发票自动归单、同单多票、分次开票、历史发票试算、每日 AI 资金对账', ('岗位助手', '自动办理规则'), BOSS, link='/settings?section=ai&sub=agents'),
    Skill('岗位和权限说明', '谁能做什么、权限、岗位职责、兼岗、看不到菜单', ('自动化设备 ERP 岗位职责', '兼岗与总经理', '往来单位的可见范围')),
    Skill('列表搜索和批量操作', '搜索、筛选、批量删除、导出、分页、序号', ('列表搜索与筛选', '编号、列表与批量操作', '少点几步的快捷办理')),
    # 系统里每一种操作都有一条：说出来就打开对应的表单（页面 src/doing.ts 的操作名，前端测试核对没有遗漏）
    Skill('改销售单、取消销售', '编辑销售、取消销售、转交负责人、修改需求说明、查看明细', ('合同变更记录与需求说明', '日常操作'), SALES, say='把那张销售单的需求说明改一下', does='do', link='/sales?search='),
    Skill('签补充协议、调整工期', '签订补充协议、补充协议记录、调整工期、工期调整记录、增项', ('合同变更记录与需求说明', '调整合同交期'), SALES + ('manager',), say='给 A 项目签一份补充协议，增加 5 万', does='do', link='/sales?search='),
    Skill('看交付与回款', '交付与回款、收了多少钱、还差多少尾款、打印报价单、附件', ('工程资料与协作', '关联单据（上查 / 下查）'), SALES + ('manager', 'finance'), link='/sales?search='),
    Skill('改项目资料和项目号', '编辑项目、修改项目号、设备名称、项目负责人、项目成员', ('设备名称与项目编号的执行口径', '日常操作'), PROJECT, say='把 A 项目的负责人改成张三', does='do', link='/projects?section=projects'),
    Skill('售前项目关联销售单', '关联待签销售单、解除待签关联、售前立项', ('项目经理先关联，销售再签约', '内部立项和售前转正式'), PROJECT, does='do', link='/projects?section=projects'),
    Skill('结项、取消、重新打开项目', '结项、取消项目、重新打开、项目关闭', ('重要改动', '日常操作'), PROJECT, say='A 项目可以结项了', does='do', link='/projects?section=projects'),
    Skill('接续历史质保', '历史设备补发货验收凭证、已交付设备质保接续', ('接续历史质保',), ('admin',), does='do', link='/projects?section=projects'),
    Skill('核实采购明细归属', '补关联 BOM、关联售后任务、补录历史采购行对应的单元', ('核实采购明细归属',), PROJECT, does='do', link='/purchases?project=all'),
    Skill('登记和处理售后', '登记售后、售后派工、质保期内维修、客户报修', ('生产、测试与设备售后', '安装派工时找不到人员'), PROJECT + ('production_manager',), say='A 项目客户报修，气缸漏气', does='do', link='/projects?section=projects'),
    Skill('改任务日期和执行人', '改计划日期、重新分配、编辑任务、换人做、任务延期', ('任务计划与实际完成日期', '专业主管统一跟进任务'), PROJECT + ('production_manager',), say='把 A 项目的接线任务改到下周三', does='do', link='/projects?section=tasks'),
    Skill('更正任务实际日期、重开任务', '开始任务、完成任务、更正开始日期、补录开始日期、更正完成日期、补录完成日期、重开任务、删除任务', ('任务计划与实际完成日期', '开始任务与自动计算天数'), say='接线任务的完成日期应该是昨天', does='do', link='/projects?section=tasks'),
    Skill('更正填错的工时', '更正工时、工时填错、查看工时、连续几天的工时', ('查看已经登记的工时', '连续多天的工时与项目图表'), say='我昨天的工时应该是 6 小时', does='do', link='/projects?section=time'),
    Skill('验收和交付资料', '验收、维护交付资料、查看配套清单、打印发货/验收单、整改与遗留清单、终验收', ('生产、测试与设备售后', '发货时三个日期怎么填'), PROJECT + ('production_manager',), say='A 项目客户验收通过了', does='do', link='/projects?section=projects'),
    Skill('改 BOM 里的一行', '维护 BOM、修改此行、替换物料、移除、加料、改数量、变更原因', ('日常操作', '非标件改图（换版）'), ENGINEER, say='A 项目的气缸改成 4 个', does='do', link='/bom'),
    Skill('BOM 表各列怎么填', '产品编码、零件类型、需求日期、申请人、备注1、备注2、原表字段', ('原表字段归属', 'BOM 与产品编码规范适配', '模板与兼容', '文件核对'), ENGINEER + BUY + STORE, link='/bom'),
    Skill('审批采购单', '批准采购、退回修改、采购审批、处理修改申请、超预算采购', ('采购审核与金额', '审批进度'), ('purchase_manager', 'manager', 'general_manager', 'admin'), say='把 PO123 批了', does='card', link='/purchases?project=all'),
    Skill('采购单申请修改', '申请修改、查看修改申请、修改采购、提交采购、撤回重提', ('采购审核与金额', '采购单批准后发现填错（反审）'), BUY, say='PO123 要申请修改数量', does='do', link='/purchases?project=all'),
    Skill('更新到货计划、取消未收余量', '更新到货计划、取消未收余量、整单取消未收余量、不要了、尾数不送了', ('粘贴供应商回复', '一张采购单分几次送货'), BUY, say='PO123 剩下没到的不要了', does='do', link='/purchases?project=all'),
    Skill('采购变更单价', '变更单价、供应商涨价、降价、确认换版改单', ('采购单批准后改单价、补充说明（不用反审）', '非标件改图（换版）'), BUY, say='PO123 的导轨改成 85 块', does='do', link='/purchases?project=all'),
    Skill('处理来料不合格', '隔离品合格入库、隔离品退回供应商、质检不合格、来料问题、采购退货、撤销采购退货', ('日常操作', '收货或领料填错（反审入库、反审领料单）'), STORE + BUY, say='PO123 的隔离品退回供应商', does='do', link='/inventory?section=receipts&project=all'),
    Skill('采购件质保', '登记采购质保、处理采购质保、质保记录、保修期、坏了找供应商换', ('生产、测试与设备售后', '日常操作'), BUY + STORE, say='PO123 的伺服电机坏了，走质保', does='do', link='/purchases?project=all'),
    Skill('采购合同和图纸打包', '修改合同信息、预览采购合同、打印入库单、下载图纸包、附件、图纸发给供应商', ('修改采购合同信息（合同号、下单日期、项目号、双方联系方式）', '工程资料与协作'), BUY + STORE, does='do', link='/purchases?project=all'),
    Skill('申请反审收货', '申请反审入库、申请整单反审、处理反审申请、查看反审申请、处理记录', ('收货或领料填错（反审入库、反审领料单）', '采购单批准后发现填错（反审）'), STORE + BUY, say='PO123 收多了，申请反审入库', does='do', link='/inventory?section=receipts&project=all'),
    Skill('批准挪用别的项目的料', '批准挪用、借料、占用别的项目的库存', ('日常操作', '物料跟踪：跨项目查看全部物料状态'), STORE + PROJECT, does='do', link='/inventory?section=stocks'),
    Skill('打印和重开领料单', '查看 / 打印、重新领料、领料单打印', ('收货或领料填错（反审入库、反审领料单）', '日常操作'), STORE + PROJECT, does='do', link='/inventory?section=slips'),
    Skill('登记收款和付款', '登记收付款、查看收付流水、收到客户的钱、付给供应商、部分付款、退款', ('日常操作', '供应商月度对账'), MONEY, say='登记 A 项目收到进度款 10 万', does='do', link='/finance?section=entries'),
    Skill('改款项到期日、登记费用', '调整到期日、查看到期明细、登记费用、取消费用、项目费用', ('日常操作', '重要改动'), MONEY, say='登记 A 项目运费 800 元', does='do', link='/finance?section=entries'),
    Skill('申请预付款', '申请预付款核准、预付、定金', ('总经理审批', '供应商月度对账'), MONEY + BUY, does='do', link='/finance?section=entries'),
    Skill('付款凭证和冲销', '查看凭证、预览凭证、下载凭证、补录凭证、冲销付款、付错了', ('重要改动', '日常操作'), MONEY, say='那笔付款付错了，要冲销', does='do', link='/finance?section=payments'),
    Skill('做对账单', '生成对账单、发起供应商对账、采购经理复核通过、退回对账、撤回对账、查看对账明细、确认对账、作废对账', ('供应商月度对账', '比对供应商对账单'), MONEY + BUY, say='确认这个月的对账单', does='do', link='/finance?section=reconciliations'),
    Skill('历史接续', '已导入的往来、负结余、补登记历史收付款、核对旧账、避免重复入账', ('接续已导入的往来并核实负结余',), MONEY, link='/finance?section=history'),
    Skill('认领到账、核销银行流水', '认领到账、确认匹配建议、匹配已有收付款、按原 PO 付款核销、批量核销多笔应付、调整归属项目、核实对方户名', ('银行流水、承兑汇票自动对到合同、采购单和项目', '日常操作'), MONEY, say='那笔 5 万的到账是 A 项目的', does='do', link='/finance?section=bank'),
    Skill('核销工资、公司费用和内部转账', '核销月度工资、核销公司费用、内部账户互转、非经营 / 往来核销、关联未认领款退回', ('银行流水、承兑汇票自动对到合同、采购单和项目', '本公司银行账户'), MONEY, does='do', link='/finance?section=bank'),
    Skill('撤销报销核付', '核付登错、付款日期写错、报销付错了、退回已付的报销', ('销售合同、人事申请、报销审批后发现填错（退回修改）',), MONEY, say='把 BX001 的核付撤销', does='do', link='/hr?section=claims'),
    Skill('撤回批错的总经理审批', '总经理批错了、撤回批准、批早了、手滑批了', ('总经理审批',), BOSS, does='do', link='/finance?section=approvals'),
    Skill('撤回已发放的工资表更正', '工资算错、工资表发放后要改、撤回工资表', ('销售合同、人事申请、报销审批后发现填错（退回修改）',), BOSS, link='/hr?section=payroll'),
    Skill('撤销流水匹配', '撤销退回关联、撤销内部互转、撤销银行匹配、作废误录银行记录、查看银行明细、匹配错了', ('银行流水、承兑汇票自动对到合同、采购单和项目', '重要改动'), MONEY, does='do', link='/finance?section=bank'),
    Skill('处理承兑汇票', '承兑、网银电票、承兑清单、票据、查看票据明细、撤销票据核销、作废误录票据、票据到期、关联到期兑付、登记背书、关联已有背书', ('处理承兑汇票', '收件目录：把文件放进去，系统自己登记', '银行流水、承兑汇票自动对到合同、采购单和项目'), MONEY, does='do', link='/finance?section=bills'),
    Skill('改物料资料', '编辑物料、版本记录、图纸附件、新增物料、改规格、改品牌', ('物料分类规则', '工程资料与协作'), ENGINEER + BUY + STORE, say='新增物料 SMC 气缸 CDQ2B32', does='do', link='/masterdata?section=items'),
    Skill('改客户和供应商资料', '编辑往来单位、改电话、改地址、改邮箱、停用供应商、改账期', ('往来单位的可见范围', '日常操作'), BUY + ('sales_manager', 'finance'), say='把某某精机的联系人改成王工', does='do', link='/masterdata?section=partners'),
    Skill('管理员工账号', '新增用户、编辑岗位、解除登录锁定、忘记密码、员工离职停用', ('兼岗与总经理', '自动化设备 ERP 岗位职责'), ('admin',), say='新来的仓管小刘，开个账号', does='do', link='/settings?section=users'),
    Skill('公司资料、编号规则和锁账', '公司资料、应用项目规范、锁账与重开、编号规则、月结锁账', ('编号、列表与批量操作', '设备名称与项目编号的执行口径'), ('admin',), does='do', link='/settings?section=company'),
    Skill('找和管理附件', '预览附件、删除附件、下载、上传图纸、上传附件', ('工程资料与协作', '关联单据（上查 / 下查）'), does='do'),
    Skill('教助手公司的规定和叫法', 'AI 与助手、助手技能、公司制度、作业指导、让 AI 学、叫法、简称', ('助手技能',), ('admin',), link='/settings?section=ai&sub=skills'),
    Skill('上传生产辅料、分摊到项目', '辅料、扎带、胶水、耗材、分摊、摊到项目', ('生产辅料分摊到项目',), BUY + MONEY, link='/purchases?section=auxiliary'),
    Skill('登记快递和物流费', '快递费、物流费、运费、顺丰月结、德邦、货运、寄件', ('自动化设备 ERP 岗位职责',), BUY + MONEY, link='/purchases?section=logistics'),
    Skill('导入模板怎么填', '填写说明、模板在哪、必填、下拉、红色表头', ('导入模板填写说明', '说明在哪里', '提交前检查')),
)  # fmt: skip
