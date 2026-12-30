import { codeField, remote, select } from './shared'
import { flowCommand } from './doc-flow'
import { previewAction } from '../document-preview'
import { all, read, download } from '../api'
import { options } from '../catalog'
import { can, deliveryNoteUser, salesAdmin, user, salesOnly, hasRoles } from '../session'
import { today } from '../forms'
import type { Command, Field, Row, Column } from '../types'
import { customer, display } from './shared'
import { money } from '../utils/money'
import { dateTimeText } from '../utils/datetime'
import { fromScaled, MONEY_SCALE, toScaled } from '../utils/decimal'
// 已签约销售关联未参与的项目时，后端按项目金额范围不返回合同额、回款与协议附件（amounts_visible=false）。
const HIDDEN = '无权查看'
const amountsHidden = (row?: Row) => row?.amounts_visible === false
// 列表按 1440px 可视宽度精简：执行项目作为销售单号的副行、客户作为销售名称的副行，实际表头为 4 列。
// 合同编号可直接搜索、报价金额与合同编号都在「查看明细」中，故不再单独占列。
function contractAmountText(row: Row) {
  if (amountsHidden(row)) return HIDDEN
  if (row.status === 'signed' || Number(row.contract_amount) > 0) return money(row.contract_amount)
  return Number(row.quote_amount) > 0 ? `${money(row.quote_amount)} 报价` : '—'
}
export const salesColumns: Column[] = [
  { key: 'code', label: '销售单号' },
  { key: 'name', label: '销售名称' },
  { key: 'customer_name', label: '客户' },
  // 取消项目不改写销售单的签约事实（重新打开要恢复原合同），列表按执行项目状态标注。
  { key: 'status', label: '状态', format: row => row.status === 'signed' && row.project_status === 'cancelled' ? '已签约 · 项目已取消' : display(row.status) },
  // 报价后、签约前合同金额为 0，直接显示 0.00 像没报价：未签约时改显示报价金额并带「报价」标记。
  { key: 'contract_amount', label: '报价 / 合同金额', format: contractAmountText },
  { key: 'project_code', label: '执行项目', format: row => row.pending_project_code ? `待签 · ${row.pending_project_code}` : row.project_code || '—' },
]
export function salesActions(row: Row): string[] {
  const actions = salesBusinessActions(row)
  return actions.length ? [...actions, '附件'] : actions
}
function salesBusinessActions(row: Row): string[] {
  const isOwn = row.manager === user.value?.id
  const canReadAll = can(['admin', 'general_manager', 'manager', 'finance'])
  if (!canReadAll && !(can(['sales_manager']) && isOwn)) return []
  if (row.status === 'signed') {
    return [
      '查看明细',
      '打印报价单',
      ...(deliveryNoteUser() && row.project_code ? ['送货单'] : []),
      '交付与回款',
      '变更记录',
      '关联单据',
      ...(canReadAll ? ['补充协议记录'] : []),
      ...(salesAdmin() || (can(['sales_manager']) && isOwn) ? ['修改需求说明'] : []),
      ...(salesAdmin() && !amountsHidden(row) ? ['签订补充协议'] : []),
      ...(salesAdmin() && row.can_transfer ? ['转交负责人'] : []),
      ...(salesAdmin() && row.can_correct && !amountsHidden(row) ? ['更正合同'] : []),
      ...(row.can_delay ? ['调整工期', '工期调整记录'] : []),
      ...(salesAdmin() && row.can_unsign ? ['撤销签约'] : []),
    ]
  }
  const canOperate = salesAdmin() || (can(['sales_manager']) && isOwn)
  if (!canOperate || !['draft', 'quoted'].includes(row.status)) return row.status === 'quoted' ? ['查看明细', '打印报价单'] : ['查看明细']
  return row.status === 'quoted' ? ['查看明细', '打印报价单', '编辑销售', '报价', '签约', '取消销售'] : ['查看明细', '编辑销售', '报价', '取消销售']
}
// 金额以「分」整数核对，避免浮点；无法解析的输入（含负数）按 0 计，由逐字段校验另行提示。
const cents = (value: unknown) => toScaled(value, MONEY_SCALE, { signed: false }) ?? 0n
const milestoneCents = (rows: Row[] = []) => rows.reduce((sum, item) => sum + cents(item.amount), 0n)
const centsText = (value: bigint) => money(fromScaled(value, MONEY_SCALE))
const ESTIMATE_KEYS = ['estimate_materials', 'estimate_labor', 'estimate_expenses']
const earlyMilestoneReminder = (contractDate?: string): Field => ({
  key: 'early_due_notice', label: '付款期限提醒', type: 'textarea', displayOnly: true, readonly: true,
  initial: '存在早于签约日的收款节点。允许按合同约定保存；已过付款期限的未收金额将计入逾期，请核对客户约定。',
  visibleWhen: data => !!(contractDate || data.date) && (data.milestones || []).some((row: Row) => !row.trigger && row.due_date && row.due_date < (contractDate || data.date)),
})
const reason: Field = { key: 'reason', label: '原因 / 说明' }
// 收款起算事件：与后端 Entry.Trigger 一致；选了事件，到期日 = 事件日期 + 天数，签约时只填预计日期。
const TRIGGERS = [
  { value: '', label: '固定日期' },
  { value: 'signed', label: '签约后' },
  { value: 'first_shipment', label: '首批发货后' },
  { value: 'all_shipped', label: '全部发货后' },
  { value: 'all_accepted', label: '全部终验收后' },
  { value: 'warranty_end', label: '质保期满后' },
]
const milestoneFields = (withSigning: boolean): Field[] => [
  { key: 'title', label: '节点名称' },
  { key: 'amount', label: '金额（元）' },
  { key: 'trigger', label: '起算方式', type: 'select', optional: true, options: withSigning ? TRIGGERS : TRIGGERS.filter(item => item.value !== 'signed') },
  { key: 'trigger_days', label: '事件后天数', optional: true, numeric: { scale: 0, min: 0, max: 365 }, placeholder: '0' },
  { key: 'due_date', label: '收款到期日', type: 'date', hint: '固定日期按合同约定填写；选了起算方式时填预计日期，用于回款预测，事件发生后自动改为「事件日期 + 天数」，起算前不计逾期。' },
]
// 未选起算事件的行不提交天数，免得残留的数字被拒。
const milestoneRows = (rows: Row[] = []) => rows.map(({ trigger, trigger_days, ...item }) => (trigger ? { ...item, trigger, trigger_days: trigger_days === '' || trigger_days == null ? 0 : Number(trigger_days) } : item))
function estimateText(row: Row) {
  if (row.estimate_total == null) return null
  const parts = `材料 ${money(row.estimate_materials)} · 人工 ${money(row.estimate_labor)} · 费用 ${money(row.estimate_expenses)}，合计 ${money(row.estimate_total)} 元`
  return `${parts}${row.estimated_margin != null ? `，测算毛利率 ${row.estimated_margin}%` : ''}${row.estimated_by_name ? `（${row.estimated_by_name}）` : ''}`
}
// 收款节点到期日的展示：起算事件未发生显示「预计」，已起算注明依据。
export function receivableDueText(item: Row) {
  if (!item.due_date) return '—'
  if (!item.trigger_label) return item.due_date
  const rule = `${item.trigger_label}${Number(item.trigger_days) ? ` + ${item.trigger_days} 天` : ''}`
  return item.awaiting_trigger ? `预计 ${item.due_date}（待${rule}）` : `${item.due_date}（${rule}）`
}
export async function salesCommand(row?: Row, action?: string): Promise<Command> {
  const path = '/business/sales/'
  if (row && action === '交付与回款') {
    const data = await read(`${path}${row.id}/progress/`)
    const hidden = amountsHidden(data)
    return { title: '交付与回款', path: '', readonly: true, progressProject: data.progress_project, initial: { ...data, project_status: display(data.project_status), receivables: (data.receivables || []).map((item: Row) => ({ ...item, due_date: receivableDueText(item), balance: money(item.balance, { refund: true }), paid: money(item.paid), amount: money(item.amount), credit_amount: money(item.credit_amount) })), ...(hidden ? { receivables_hidden: `${HIDDEN}：未参与该项目，应收与回款明细仅项目负责人、成员、财务及管理员可见。` } : {}) }, fields: [
      { key: 'project_status', label: '项目状态' },
      { key: 'deliveries', label: '交付批次', type: 'rows', fields: [{ key: 'code', label: '批次' }, { key: 'quantity', label: '数量' }, { key: 'shipped_date', label: '发货日期' }, { key: 'accepted_date', label: '验收日期' }] },
      hidden
        ? { key: 'receivables_hidden', label: '应收与回款' }
        : { key: 'receivables', label: '应收与回款', type: 'rows', fields: [{ key: 'title', label: '款项' }, { key: 'balance', label: '待收 / 待退' }, { key: 'paid', label: '净回款' }, { key: 'amount', label: '原应收' }, { key: 'credit_amount', label: '已抵减' }, { key: 'due_date', label: '到期日' }] },
    ], notice: { type: 'info', text: '复用交付和财务记录；负余额表示待退款。销售经理只读，收款登记与纠错由财务处理。' } }
  }
  if (row && action === '补充协议记录') {
    const records = await read(`${path}${row.id}/amendments/`)
    const describe = (values: Row) => Object.entries(values).map(([key, value]) => `${({ amount: '合同金额', equipment_quantity: '设备数量', warranty_months: '质保月数' } as Record<string, string>)[key] || key}：${key === 'amount' ? money(value) : value}`).join('；')
    const hidden = amountsHidden(row)
    return { title: action, path: '', readonly: true, initial: { lines: records.map((r: Row) => ({ ...r, before_text: describe(r.before), after_text: describe(r.after), document__original_name: r.document ? r.document__original_name : HIDDEN })) }, fields: [{ key: 'lines', label: '补充协议', type: 'rows', fields: [{ key: 'date', label: '日期' }, { key: 'reason', label: '原因' }, { key: 'before_text', label: '变更前' }, { key: 'after_text', label: '变更后' }, { key: 'document__original_name', label: '合同附件' }] }], ...(hidden ? { notice: { type: 'info' as const, text: '未参与该项目：补充协议金额与协议附件不显示，设备数量与质保变更仍可查看。' } } : {}), actions: records.filter((r: Row) => r.document).flatMap((r: Row) => [previewAction(r.document, r.document__original_name), { label: `下载 ${r.document__original_name}`, run: async () => { const doc = await read(`/business/documents/${r.document}/`); await download(doc.download_url, doc.original_name) } }]) }
  }
  if (row && action === '签订补充协议') {
    const [detail, docs, entries] = await Promise.all([read(`${path}${row.id}/`), all('/business/documents/', { project: row.project, category: 'contract' }), all('/business/entries/', { project: row.project, kind: 'receivable' })])
    return { title: action, path: `${path}${row.id}/amend/`, fields: [
      { key: 'amount', label: '变更后合同总额（元）' }, { key: 'equipment_quantity', label: '变更后设备数量' }, { key: 'warranty_months', label: '后续批次质保月数' }, { key: 'date', label: '协议日期', type: 'date', hint: '协议已签署的日期，不能晚于今天，也不能早于签约日期。' }, reason,
      { key: 'document', label: '补充协议附件', type: 'select', upload: { context: { sale: row.id }, category: 'contract' }, options: docs.filter(d => !d.purchase).map(d => ({ value: d.id, label: d.original_name })) },
      { key: 'milestones', label: '增额收款节点（仅增加金额时填写）', type: 'rows', optional: true, fields: milestoneFields(false) },
      earlyMilestoneReminder(detail.contract_date),
      { key: 'credits', label: '原合同款抵减（仅减少金额时填写）', type: 'rows', optional: true, fields: [{ key: 'entry', label: '原合同款', type: 'select', options: entries.filter(e => !e.task && !e.cancelled).map(e => ({ value: e.id, label: `${e.title} · 原金额 ${money(e.amount)} · 已抵减 ${money(e.credit_amount)}` })) }, { key: 'amount', label: '抵减金额' }] },
    ], initial: { amount: detail.contract_amount, equipment_quantity: detail.equipment_quantity, warranty_months: detail.warranty_months, date: today(), milestones: [], credits: [] }, prepare: data => ({ ...data, milestones: milestoneRows(data.milestones), expected_updated_at: detail.updated_at }), notice: { type: 'info', text: '原合同与协议记录保留。增额节点合计或减额抵减合计必须等于差额；已收款抵减后形成待退款。已交付批次质保不变，已发货不能修改设备总数。' } }
  }
  if (row && action === '转交负责人') {
    const users = await all('/auth/directory/')
    return { title: action, path: `${path}${row.id}/transfer/`, fields: [
      { key: 'manager', label: '新销售负责人', type: 'select', searchable: true, options: options(users.filter(u => hasRoles(u, ['sales_manager']) && u.id !== row.manager && u.id !== user.value?.id)) },
      { key: 'reason', label: '转交原因', hint: '必填，最多 500 字，记入操作审计。' },
    ], notice: { type: 'info', text: '只更换销售负责人，不改变合同与回款。原负责人立即失去本人范围内的查看权限，新负责人立即获得。' } }
  }
  if (row && action === '查看明细') return {
    title: '销售明细', path: `${path}${row.id}/`, readonly: true, initial: amountsHidden(row) ? { ...row, quote_amount: HIDDEN, contract_amount: HIDDEN, original_contract_amount: HIDDEN, estimate_text: HIDDEN } : { ...row, quote_amount: money(row.quote_amount), contract_amount: money(row.contract_amount), original_contract_amount: row.original_contract_amount == null ? row.original_contract_amount : money(row.original_contract_amount), estimate_text: estimateText(row) },
    fields: [
      { key: 'code', label: '销售单号' }, { key: 'name', label: '销售名称' },
      { key: 'customer_name', label: '客户' }, { key: 'manager_name', label: '负责人' },
      { key: 'requirements', label: '需求说明', type: 'textarea', optional: true },
      { key: 'due_date', label: '计划交期', optional: true },
      { key: 'equipment_quantity', label: '设备数量' }, { key: 'warranty_months', label: '质保月数' },
      { key: 'quote_amount', label: '报价金额（元）' }, { key: 'contract_amount', label: '合同金额（元）' },
      { key: 'original_contract_amount', label: '原签约金额（元）', optional: true },
      { key: 'contract_date', label: '签约日期', optional: true }, { key: 'project_code', label: '执行项目', optional: true },
      { key: 'contract_number', label: '合同编号', optional: true },
      { key: 'estimate_text', label: '报价测算', optional: true },
    ],
  }
  if (!row || action === '编辑销售') {
    const users = await all('/auth/directory/')
    return {
      title: row ? '编辑销售' : '新建销售',
      path: row ? `${path}${row.id}/edit/` : path,
      initial: row,
      // 需求说明、计划交期清空后也提交空值，否则服务端沿用原值。
      prepare: row ? data => ({ ...data, requirements: data.requirements ?? '', due_date: data.due_date || null, expected_updated_at: row.updated_at }) : undefined,
      fields: [
        ...(!row ? [codeField('销售单号')] : []),
        { key: 'name', label: '销售名称' },
        customer(),
        { key: 'manager', label: '负责人', type: 'select', searchable: true, initial: user.value?.id, options: options(users.filter(u => salesOnly() ? u.id === user.value?.id : hasRoles(u, ['admin', 'general_manager', 'sales_manager']))) },
        { key: 'requirements', label: '需求说明', type: 'textarea', optional: true },
        { key: 'due_date', label: '计划交期', type: 'date', optional: true },
        { key: 'equipment_quantity', label: '设备数量', initial: 1 },
        { key: 'warranty_months', label: '质保月数', initial: 12 },
        // 新建时可直接填报价：填了即为「已报价」，可直接签约，省去再点一次「报价」；测算成本仍在「报价」里补。
        ...(!row ? [{ key: 'quote_amount', label: '报价金额（元）', optional: true, numeric: { scale: 2, min: 0.01 }, placeholder: '已确定报价可直接填写', hint: '选填。填写后保存即为「已报价」，可直接签约；需要测算成本时再点「报价」补充。' }] : []),
        ...(row ? [{ ...reason, hint: '保存修改后需重新报价，旧报价保留在操作审计中。' }] : []),
      ],
    }
  }
  if (action === '报价')
    return {
      title: action,
      path: `${path}${row.id}/quote/`,
      // 未报过价时留空，不预填 0.00：预填的 0 一提交就被拒，像是系统替人填错了。
      fields: [
        { key: 'amount', label: '报价金额（元）', numeric: { scale: 2, min: 0.01 }, placeholder: '例如 380000' },
        { key: 'estimate_materials', label: '测算材料成本（元）', optional: true, numeric: { scale: 2, min: 0 }, placeholder: '按方案 BOM 估算' },
        { key: 'estimate_labor', label: '测算人工成本（元）', optional: true, numeric: { scale: 2, min: 0 }, placeholder: '设计、装配、调试工时' },
        { key: 'estimate_expenses', label: '测算费用（元）', optional: true, numeric: { scale: 2, min: 0 }, placeholder: '差旅、运输、现场安装等' },
        { key: 'reason', label: '报价说明', optional: true },
      ],
      initial: {
        amount: Number(row.quote_amount) > 0 ? row.quote_amount : '',
        estimate_materials: row.estimate_materials ?? '', estimate_labor: row.estimate_labor ?? '', estimate_expenses: row.estimate_expenses ?? '',
      },
      prepare: data => {
        const filled = ESTIMATE_KEYS.filter(key => data[key] !== '' && data[key] != null)
        if (filled.length && filled.length !== ESTIMATE_KEYS.length) throw new Error('报价测算须同时填写材料、人工、费用三项（没有的填 0），或三项都留空。')
        return filled.length ? data : Object.fromEntries(Object.entries(data).filter(([key]) => !ESTIMATE_KEYS.includes(key)))
      },
      notice: { type: 'info', text: '测算成本选填，三项要么都填、要么都不填；不填时保留上次测算。保存后可在「查看明细」看到测算毛利率；签约时测算带入执行项目的首版预算（项目已有预算则不覆盖），项目成本页和经营报表可对照报价测算与实际成本。' },
    }
  if (action === '取消销售')
    return { title: action, path: `${path}${row.id}/cancel/`, fields: [reason] }
  // 合同填错：原地更正合同号、日期、金额和收款节点，已收款、发票、对账留在原节点；只拦低于已发生金额的那一处。
  if (action === '更正合同') {
    const form = await read(`${path}${row.id}/correct/`)
    const factText = (item: Row) => {
      const parts = [['paid', '已收'], ['invoiced', '已开票'], ['reconciled', '已对账']].filter(([key]) => Number(item[key!])).map(([key, label]) => `${label} ${money(item[key!])}`)
      return parts.length ? `${parts.join('，')}；金额不能低于 ${money(item.minimum)} 元，节点不能删除` : '尚无收款、发票或对账，可改可删'
    }
    return {
      title: action,
      path: `${path}${row.id}/correct/`,
      subject: `${row.code} · ${row.name}`,
      notice: { type: 'info', text: form.amended
        ? `本合同已签补充协议：这里可更正${form.can_change_customer ? '客户、' : ''}合同号、签约日期和节点名称、日期；金额变化请继续用补充协议。`
        : `${form.can_change_customer ? '客户（如分公司填错，仅管理员可改）、' : ''}合同号、签约日期、金额和收款节点填错时直接在这里改，合同金额按节点合计自动更新。已收款、已开票、已对账的节点保留原记录，只要求金额不低于已发生金额；新增节点直接加行，未发生任何记录的节点可以移除。整份合同作废才需要「撤销签约」。` },
      fields: [
        ...(form.can_change_customer ? [customer('customer', '客户', { hint: '仅管理员可更正（如销售选错分公司）；将同步更新关联项目的客户，若已开具销项发票需先作废/冲红原发票。' })] : []),
        { key: 'contract_number', label: '合同编号', optional: true },
        { key: 'date', label: '签约日期', type: 'date', hint: '不能晚于已登记的发货日期。' },
        { key: 'milestones', label: '收款节点', type: 'rows', dense: true, fields: [
          { key: 'entry', label: '原节点', hidden: true, optional: true },
          ...milestoneFields(true),
          { key: 'facts', label: '已发生', type: 'textarea', displayOnly: true, readonly: true, visibleWhen: (item: Row) => Boolean(item.entry) },
        ] },
        { key: 'contract_total', label: '更正后合同金额', displayOnly: true, readonly: true, visibleWhen: () => !form.amended },
        { ...reason, label: '更正原因', placeholder: '必填；如：销售选错分公司客户，或合同金额填错' },
      ],
      initial: {
        ...(form.can_change_customer ? { customer: form.customer } : {}),
        contract_number: form.contract_number,
        date: form.date,
        milestones: form.milestones.map((item: Row) => ({ entry: item.entry, title: item.title, amount: item.amount, trigger: item.trigger, trigger_days: item.trigger ? item.trigger_days : '', due_date: item.due_date, facts: factText(item) })),
        contract_total: `${money(form.contract_amount)} 元`,
      },
      onChange: { keys: ['milestones'], run: async data => ({ contract_total: `${centsText(milestoneCents(data.milestones))} 元` }) },
      prepare: data => ({
        ...(form.can_change_customer ? { customer: data.customer } : {}),
        contract_number: data.contract_number,
        date: data.date,
        reason: data.reason,
        expected_updated_at: form.updated_at,
        milestones: milestoneRows((data.milestones || []).map(({ facts: _facts, entry, ...item }: Row) => (entry ? { ...item, entry } : item))),
      }),
    }
  }
  // 项目延误：客户原因由销售负责人或项目经理登记，我方原因只由项目经理登记；未完成任务和未收清的固定日期收款按需顺延。
  if (action === '调整工期') {
    const info = await read(`${path}${row.id}/delay/`)
    const causes = [{ value: 'customer', label: '客户原因（客户推迟、图纸或场地未就绪等）' }, ...(info.can_internal ? [{ value: 'internal', label: '我方原因（设计、采购、装配延误等）' }] : [])]
    return {
      title: action,
      path: `${path}${row.id}/delay/`,
      subject: `${row.code} · ${row.name} · 当前合同交期 ${info.due_date || '未设'}`,
      notice: { type: 'info', text: `累计延误：客户原因 ${info.totals.customer} 天，我方原因 ${info.totals.internal} 天。调整后通知项目经理和销售负责人，每次调整都记入「工期调整记录」。按发货、验收起算的收款节点随实际日期自动计算，不受影响。` },
      fields: [
        { key: 'cause', label: '延误原因', type: 'select', options: causes },
        { key: 'due_date', label: '新的合同交期', type: 'date', hint: '按合同约定填写，项目计划交期保持不变。勾选的任务或收款节点按两次合同交期的差额调整。' },
        { key: 'shift_tasks', label: '未完成任务的计划日期按同样天数顺延', type: 'boolean' },
        { key: 'shift_receivables', label: '未收清的固定日期收款节点一起顺延（避免显示逾期）', type: 'boolean', hint: '客户原因默认顺延；我方原因默认不动合同收款日，确与客户谈妥时再勾选。' },
        { ...reason, label: '延误说明', placeholder: '必填；如：客户厂房改造推迟一个月进场' },
      ],
      initial: { cause: 'customer', due_date: info.due_date || '', shift_tasks: false, shift_receivables: true },
      onChange: { keys: ['cause'], run: async data => ({ shift_receivables: data.cause === 'customer' }) },
    }
  }
  if (row && action === '关联单据') return flowCommand(`${path}${row.id}/flow/`)
  // 合同变更时间线：签约、更正、补充协议各算一版，工期、负责人、需求说明等变更只记录不加版本。
  if (action === '变更记录') {
    const info = await read(`${path}${row.id}/change-history/`)
    const value = (item: unknown) => (item === null || item === undefined || item === '' ? '—' : String(item))
    const lines = [...info.events].reverse().map((event: Row) => ({
      date: dateTimeText(event.date),
      version: event.version ? `第 ${event.version} 版` : '',
      label: event.label,
      changes: (event.changes as Row[]).map(change => `${change.field}：${value(change.before)} → ${value(change.after)}`).join('\n') || '—',
      reason: event.reason || '',
      actor: event.actor,
    }))
    return {
      title: action, path: '', readonly: true, subject: `${row.code} · ${row.name}`,
      notice: { type: 'info', text: `当前为第 ${info.current_version} 版合同（签约、更正合同、补充协议各算一版）。工期、负责人、需求说明等变更只记录、不改变版本。${amountsHidden(row) ? '未参与该项目：金额变化不显示。' : ''}` },
      initial: { lines },
      fields: [{ key: 'lines', label: '变更记录（最新在前）', type: 'rows', fields: [{ key: 'date', label: '时间' }, { key: 'version', label: '版本' }, { key: 'label', label: '变更' }, { key: 'changes', label: '原值 → 新值', type: 'textarea' }, { key: 'reason', label: '原因' }, { key: 'actor', label: '操作人' }] }],
    }
  }
  // 需求说明随时可补充，不影响金额、收款和项目执行，与项目上的需求说明同步。
  if (action === '修改需求说明') {
    const detail = await read(`${path}${row.id}/`)
    return {
      title: action, path: `${path}${row.id}/info/`, subject: `${row.code} · ${row.name}`,
      fields: [{ key: 'requirements', label: '需求说明', type: 'textarea', optional: true }, { key: 'reason', label: '修改说明', optional: true, placeholder: '选填；不填按「修改需求说明」记录' }],
      initial: { requirements: detail.requirements || '' },
      notice: { type: 'info', text: '只改需求说明，不影响合同金额、收款节点和项目任务；项目页的需求说明同步更新，修改记入「变更记录」。' },
      prepare: data => ({ requirements: data.requirements || '', ...(data.reason ? { reason: data.reason } : {}) }),
    }
  }
  if (action === '工期调整记录') {
    const info = await read(`${path}${row.id}/delay/`)
    return {
      title: action, path: '', readonly: true, subject: `${row.code} · ${row.name}`,
      notice: { type: 'info', text: `当前合同交期 ${info.due_date || '未设'}；累计延误：客户原因 ${info.totals.customer} 天，我方原因 ${info.totals.internal} 天。` },
      initial: { lines: info.results.map((item: Row) => ({ ...item, created_at: dateTimeText(item.created_at).slice(0, 10), change: `${item.before || '未设'} → ${item.after}（${item.days > 0 ? '+' : ''}${item.days} 天）`, moved: `任务 ${item.shifted} 项，收款节点 ${item.receivables} 个` })) },
      fields: [{ key: 'lines', label: '调整记录', type: 'rows', fields: [{ key: 'created_at', label: '日期' }, { key: 'cause_label', label: '原因归属' }, { key: 'change', label: '交期变化' }, { key: 'moved', label: '一并顺延' }, { key: 'reason', label: '说明' }, { key: 'actor', label: '调整人' }] }],
    }
  }
  // 销售填错已签约合同：退回「已报价」，签约生成的应收作废，项目回到已报价；销售负责人修改后重新报价、签约，沿用原项目。
  if (action === '撤销签约')
    return {
      title: action,
      path: `${path}${row.id}/unsign/`,
      subject: `${row.code} · ${row.name}`,
      fields: [{ ...reason, label: '撤销原因', placeholder: '必填；如：合同金额填错，应为 120 万' }],
      notice: { type: 'warning', text: '只在整份合同作废、需要重新报价签约时使用；金额、节点、合同号填错请用「更正合同」原地修改（已收款保留）。撤销后签约生成的应收作废，项目暂停为「已报价」，沿用原项目编号、成员、BOM 与采购。已收款、已开票、已对账、已发货或已签补充协议的合同不能撤销。' },
    }
  if (action !== '签约') throw new Error('不支持的销售操作。')
  const users = row.project || row.pending_project ? [] : await all('/auth/directory/')
  const projectManagers = users.filter(u => hasRoles(u, ['admin', 'general_manager', 'manager']))
  return {
    title: '签约',
    path: `${path}${row.id}/sign/`,
    fields: [
      { key: 'date', label: '签约日期', type: 'date', initial: today(), hint: '填写实际签约日期，不能晚于今天。项目前期设计可按签约前的实际日期登记。' },
      { key: 'contract_number', label: '合同编号（按签署合同填写）', optional: true },
      ...(!row.project && !row.pending_project
        ? [
            { ...select('project_mode', '执行项目安排', [
              { value: 'new', label: '新建销售项目' },
              { value: 'trade', label: '新建代采购项目' },
              { value: 'presale', label: '售前项目转正式' },
            ]), initial: 'new', hint: '只代买货物、不做设计装配的合同选代采购项目：不用建 BOM 和生产任务，采购到货后直接发货签收。' },
            remote('presale_project', '原售前项目', `${path}${row.id}/presale-projects/`, {
              visibleWhen: data => data.project_mode === 'presale',
              hint: '搜索项目编号或名称。只显示执行中且客户相同或未填的售前项目，销售经理须在原项目中。保留编号、负责人、成员、预算和业务记录，保留已有排期，按合同更新名称、客户、设备数量、质保及已填写的需求。',
            }),
            { ...codeField('项目编号', 'project_code'), visibleWhen: (data: Row) => data.project_mode !== 'presale' },
            {
              key: 'manager',
              label: '项目负责人',
              visibleWhen: (data: Row) => data.project_mode !== 'presale',
              searchable: true,
              type: 'select' as const,
              options: options(projectManagers),
              // 销售负责人不一定具备项目经理岗位；预选一个不在候选里的人，下拉会显示成空白且提交必被拒绝。
              initial: salesOnly() ? undefined : projectManagers.some(u => u.id === row.manager) ? row.manager : '',
            },
            {
              key: 'members',
              label: '项目成员',
              visibleWhen: (data: Row) => data.project_mode !== 'presale',
              type: 'multi' as const,
              searchableMulti: true,
              options: options(users),
              optional: true,
            },
          ]
        : []),
      {
        key: 'milestones',
        label: '收款节点',
        type: 'rows',
        dense: true,
        fields: milestoneFields(true),
      },
      {
        key: 'milestone_mismatch', label: '节点合计提醒', type: 'textarea', displayOnly: true, readonly: true,
        initial: `收款节点合计与报价金额 ${money(row.quote_amount)} 元不一致，提交前请调整节点金额。`,
        visibleWhen: data => row.quote_amount != null && milestoneCents(data.milestones) !== cents(row.quote_amount),
      },
      earlyMilestoneReminder(),
    ],
    initial: { contract_number: row.contract_number ?? '', milestones: [{ title: '合同款', amount: row.quote_amount, trigger: '', trigger_days: '', due_date: '' }] },
    // 节点合计必须等于报价金额：提交前在前端按分核对并给出差额，服务端仍是最终校验。
    prepare: data => {
      const quote = cents(row.quote_amount), sum = milestoneCents(data.milestones)
      if (row.quote_amount != null && sum !== quote) throw new Error(`收款节点合计 ${centsText(sum)} 元，报价金额 ${centsText(quote)} 元，差额 ${centsText(sum - quote)} 元，请调整后再签约。`)
      if (row.pending_project) {
        return {
          date: data.date, contract_number: data.contract_number || '', milestones: milestoneRows(data.milestones),
          expected_pending_project: row.pending_project,
        }
      }
      const { project_mode: mode, ...values } = data
      if (mode === 'presale' && !values.presale_project) throw new Error('请选择原售前项目。')
      return { ...values, ...(mode === 'trade' ? { project_type: 'trade' } : {}), milestones: milestoneRows(values.milestones) }
    },
    notice: { type: 'info', text: `${[row.customer_name, row.name].filter(Boolean).join(' · ')}${row.quote_amount ? ` · 报价 ${money(row.quote_amount)} 元` : ''}${row.equipment_quantity ? ` · 设备 ${row.equipment_quantity} 台` : ''}。按签署合同拆分预付款、发货款、验收款及质保尾款，节点合计须等于报价金额。约定「发货后 / 验收后 / 质保期满后 N 天」付款的节点选起算方式并填预计日期，发货、验收登记后自动算出到期日；${row.pending_project ? `签约将沿用已关联售前项目 ${row.pending_project_code}，保留项目编号、成员、已有排期、BOM、采购、库存和成本。若关联有误，请先联系项目经理解除关联` : '已有售前项目时请选择转正式，避免重复建项'}${row.estimate_total != null ? '，报价测算带入项目首版预算' : ''}。` },
  }
}
