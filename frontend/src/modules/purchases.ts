import { codeField } from './shared'
import { documentReverser, requestReversalCommand, reverseReceiptsCommand, reviewCommand } from './document-reversal'
import { flowCommand } from './doc-flow'
import { reconciliationCommand } from './settlement'
import { materialDetails, warehouseLines } from './warehouse-lines'
import { item } from './shared'
import { project } from './shared'
import { remote } from './shared'
import { date } from './shared'
import { termFields, termLabel } from './payment-terms'
import { linkLabel, purchaseLink } from '../utils/links'
// 未关联 BOM 行的物料超出本项目缺口（BOM 需求 − 已领 / 已到货 − 在途）时，服务端要求写明原因并在审批时提示。
const overBomReason: Field = {
  key: 'over_bom_reason', label: '超 BOM 采购原因', type: 'textarea', optional: true,
  placeholder: '仅超出项目 BOM 缺口时填写，如备件、损耗补买、客户追加',
  hint: '按 BOM 补缺请用「从 BOM 多选下单」。本单物料超出项目 BOM 缺口时必须填写，审批人会看到超出数量和原因。',
}
const supplierField = () => remote('supplier', '供应商', '/business/partners/', {
  remoteParams: { is_active: true },
  remoteFilter: p => p.kind !== 'customer',
  remoteLabel: p => `${p.code} · ${p.name} · ${termLabel(p)}`,
})
// 为什么买：成本页据此按原因拆开材料成本；不选时按备注、说明里的明确说法识别。
export const costReasonOptions = [{ value: 'normal', label: '采购物料' }, { value: 'design', label: '设计更改' }, { value: 'customer', label: '客户更改' }, { value: 'loss', label: '生产丢失/损坏' }]
export const costReasonLabel = (value: unknown) => costReasonOptions.find(option => option.value === value)?.label || '未归类'
const costReason = (label = '变更原因') => select('cost_reason', label, costReasonOptions, true)
// 按采购单改归类，或在成本页一次确认本项目里系统认出来的变更采购。
export async function costReasonCommand(projectId: number, purchase?: { id: number; code: string }): Promise<Command> {
  const path = `/business/projects/${projectId}/cost-reasons/`
  const form = await read(path, purchase ? { purchase: purchase.id } : {})
  const suggested = form.lines.filter((line: Row) => line.suggested).length
  return {
    title: purchase ? '变更原因' : '确认变更原因', subject: purchase?.code, path,
    submitLabel: '保存',
    blocked: form.lines.length ? undefined : '没有需要确认的采购明细。',
    notice: { type: 'info', text: `${suggested ? `有 ${suggested} 行按备注、说明或超 BOM 原因认出了原因，请核对。` : ''}变更原因只用于成本页拆分材料成本，不改数量、金额、收货和应付。${form.count > form.lines.length ? `共 ${form.count} 行，本次先处理 ${form.lines.length} 行。` : ''}` },
    fields: [
      { ...rows('lines', '采购明细', [{ key: 'id', label: '明细ID', hidden: true }, { key: 'before', label: '原来的原因', hidden: true }, ...(purchase ? [] : [{ ...t('purchase_code', '采购单'), readonly: true, displayOnly: true, width: 120 }]), { ...t('item', '物料'), readonly: true, displayOnly: true }, { ...t('quantity', '数量'), readonly: true, displayOnly: true, width: 90 }, { ...t('remark', '备注 / 说明'), readonly: true, displayOnly: true }, { ...select('cost_reason', '变更原因', costReasonOptions), width: 150 }]), readonly: true, dense: true },
      optionalReason(),
    ],
    initial: { lines: form.lines.map((line: Row) => ({ ...line, quantity: quantityText(line.quantity), remark: line.remark || '—' })) },
    prepare: data => ({ ...(data.reason ? { reason: data.reason } : {}), lines: (data.lines || []).map((line: Row) => ({ id: line.id, before: line.before || '', cost_reason: line.cost_reason })) }),
  }
}
export const purchaseFields = (): Field[] => [
  codeField('采购单号'),
  project(),
  supplierField(),
  { ...date('order_date', '下单日期'), optional: true, hint: '默认今天；补录以前签的采购时填原合同的下单日期，采购单号填原合同号。' },
  date('due_date', '交期'),
  ...termFields(true),
  { ...date('payment_due_date', '付款到期日'), optional: true, initial: '', hint: '仅指定日期账期填写；现付/月结请留空，实际到期明细在应收应付中查看。历史手工账期留空仍沿用订单交期。' },
  t('note', '说明', true),
  { ...costReason('变更原因（整单）'), hint: '选了就用于整单；不选时按每行备注识别，认不出的算采购物料。多行单子只在整单说明里写了变更的，由成本页列出逐行确认。' },
  overBomReason,
  { key: 'warranty_months', label: '供应商质保月数', initial: '12', numeric: { scale: 0, min: 1, max: 120 }, hint: '按每批合格收货日起算，写入采购合同质保条款；默认 12 个月。' },
  rows('lines', '采购明细', [item(), { ...qty, numeric: { scale: 3, min: 0.001 } }, price, { ...date('due_date', '明细交期'), optional: true }, t('remark', '备注', true), costReason()]),
]
import { all, read } from '../api'
import { BUYER_ROLES, can, purchaseApprover } from '../session'
import { contractReader, money } from '../session'
import { money as formatMoney } from '../utils/money'
import { quantityText } from '../utils/quantity'
import { dateTimeText } from '../utils/datetime'
import { decimalDifference } from '../forms'
import { fromScaled, QUANTITY_SCALE, toScaled, UNIT_PRICE_SCALE } from '../utils/decimal'
import { formatPurchaseAmount, purchaseLineCents } from '../bom-purchase'
import type { Command } from '../types'
import type { Field } from '../types'
import type { Row } from '../types'
import type { Column } from '../types'
import { t } from './shared'
import { select } from './shared'
import { rows } from './shared'
import { reason } from './shared'
import { optionalReason } from './shared'
import { projectLink } from './shared'
import { qty } from './shared'
import { price } from './shared'
import { buyer } from './shared'
import { warehouse } from './shared'
import { C } from './shared'
import { endpoint } from './shared'
import { display } from './shared'
// 审批人退回、同意修改申请或反审后回到草稿的单子：状态直接写明，免得采购在一堆草稿里找不到被退回的那张。
const returnedLabels: Record<string, string> = { 反审: '已反审，待修改', 同意修改申请: '已同意修改，待修改', 退回修改: '已退回，待修改' }
export function receiptStatus(row: Row): string {
  if (row.reversal_request) return row.reversal_request.kind === 'order' ? '待反审 · 整单' : '待反审 · 入库'
  if (row.change_request) return '修改申请待处理'
  if (row.status === 'draft' && row.returned_action) return returnedLabels[row.returned_action] || '已退回，待修改'
  // 两级审批：一级已批、等总经理或经理终审时写明一审人，工作台和列表不再只显示「待批准」。
  if (row.status === 'submitted' && row.first_approved_by_name) return `待终审 · 一审 ${row.first_approved_by_name}`
  const pending = (row.lines || []).reduce((sum: bigint, line: Row) => sum + (toScaled(line.pending_quantity || '0', QUANTITY_SCALE) ?? 0n), 0n)
  if (!pending) return display(row.status)
  const arrivedOnly = !(row.lines || []).some((line: Row) => Number(line.received_quantity || 0) > 0)
  return `${arrivedOnly ? '已到货待检' : display(row.status)} · 隔离 ${fromScaled(pending, QUANTITY_SCALE)}`
}
// 明细合计只作展示：与服务端有效含税合计同口径，逐行扣除已取消数量后按分四舍五入再相加；任一行没有单价（无权查看）时不给合计。
export function purchaseTotal(lines: Row[]): string {
  if (!lines.length || lines.some(line => line.unit_price == null || line.unit_price === '')) return '—'
  const cents = lines.map(line => {
    const cancelled = line.cancelled_quantity
    if (cancelled != null && cancelled !== '' && Number(cancelled) > 0) {
      const effective = decimalDifference(String(line.quantity), String(cancelled))
      if (toScaled(effective, QUANTITY_SCALE) === 0n) return 0n
      return purchaseLineCents(effective, line.unit_price)
    }
    return purchaseLineCents(line.quantity, line.unit_price)
  })
  if (cents.some(value => value == null)) return '—'
  return formatPurchaseAmount(cents.reduce((sum: bigint, value) => sum + value!, 0n))
}
// 谁提交的：没提交过的草稿写创建人。
export function submitterText(row: Row): string {
  if (row.submitted_by_name) return `提交人 ${row.submitted_by_name}`
  return row.created_by_name ? `创建人 ${row.created_by_name}` : ''
}
const shortNote = (text: string) => (text.length > 36 ? `${text.slice(0, 36)}…` : text)
export const columns: Record<string, Column[]> = {
  purchases: [
    C('code', '采购编号'),
    { key: 'original_po', label: '原 PO', format: row => row.original_po || row.code },
    { key: 'submitted_by_name', label: '提交人', format: submitterText },
    { key: 'project_name', label: '项目', link: projectLink },
    { key: 'kind', label: '类别', format: row => row.kind_label || '—' },
    C('supplier_name', '供应商'),
    // 含税合计按明细汇总；无单价权限（仓管）时显示「—」。
    { key: 'total', label: '含税合计（元）', format: row => purchaseTotal(row.lines || []) },
    // 「指定付款日期」没填日期时按订单交期付款：直接写出实际到期日，不让人看到一个没有日期的「指定付款日期」。
    { key: 'payment_term', label: '采购账期', format: row => ((row.payment_term || 'manual') === 'manual' && !row.payment_due_date && row.due_date ? `按交期付款 ${row.due_date}` : termLabel(row)) },
    {
      key: 'status', label: '状态 / 到货待检', format: receiptStatus,
      // 状态下面写退回原因（采购照着改）；谁、何时、哪种退回连同完整原因悬停可看。
      flag: row => row.reversal_request ? { text: display(row.status), wrap: true } : (row.status === 'draft' && row.returned_action ? { text: shortNote(String(row.returned_reason || row.returned_action)), risk: true, wrap: true } : undefined),
      tip: row => (row.status === 'draft' && row.returned_note ? String(row.returned_note) : undefined),
    },
    C('order_date', '下单日期'), C('next_delivery_date', '最近待到货日'), C('payment_due_date', '付款到期日'),
    { key: 'note', label: '说明', format: row => (row.note ? shortNote(String(row.note)) : '—'), tip: row => (row.note ? String(row.note) : undefined) },
  ],
}
export function createLabel(resource: string) {
  return ({ purchases: buyer() && '新建采购' } as Record<string, string | boolean>)[resource] || ''
}
export async function createCommand(resource: string, projectId?: number): Promise<Command> {
  const fields: Field[] = resource === 'purchases' ? purchaseFields() : []
  const path = endpoint(resource)
  return {
    title: String(createLabel(resource)),
    path,
    fields,
    initial: projectId ? { project: projectId } : {},
  }
}
const canEditPurchase = (r: Row) => buyer() && r.can_edit_purchase !== false
// 供应商单笔对账与预付款核准限采购业务岗位（标准/非标/通用采购员、采购经理），不含纯系统管理员。
const canSupplierReconcile = (r: Row) => can([...BUYER_ROLES, 'purchase_manager']) && r.can_edit_purchase !== false
// 草稿、待审批单的修改、提交、整单作废只给建单人和采购审批岗位；其他采购员只能查看。
const canEditDraft = (r: Row) => canEditPurchase(r) && r.can_edit_draft !== false
const canReadContract = (r: Row) => contractReader() && r.can_read_contract !== false
const canReadPurchaseMoney = (r: Row) => money() && r.can_read_money !== false
export function actionNames(resource: string, r: Row): string[] {
  const a: string[] = []
  if (resource === 'purchases') {
    const editable = canEditPurchase(r)
    const readableMoney = canReadPurchaseMoney(r)
    a.push('查看明细', '关联单据', '处理记录')
    if (['approved', 'partial', 'received'].includes(r.status)) {
      a.push('质保记录')
      if (editable || warehouse()) a.push('登记采购质保', '处理采购质保')
    }
    if (editable || readableMoney) a.push('附件')
    if (editable || purchaseApprover(r)) a.push('下载图纸包')
    if (canReadContract(r)) a.push('预览采购合同')
    if (canReadContract(r) && r.status !== 'cancelled' && (['draft', 'submitted'].includes(r.status) ? canEditDraft(r) : editable)) a.push('修改合同信息')
    if (['partial', 'received'].includes(r.status)) a.push('打印入库单')
    if (canEditDraft(r) && r.status === 'draft') a.push('修改采购', '提交采购')
    if (r.status === 'submitted') {
      if (r.change_request) a.push(r.can_review_change ? '处理修改申请' : '查看修改申请')
      else {
        // 待审批单与草稿一样可整单作废（原因必填）；有待处理修改申请时须先由审批人处理。
        if (editable) a.push('申请修改')
        if (canEditDraft(r)) a.push('作废采购')
        if (purchaseApprover(r)) a.push('批准采购', '退回修改')
      }
    }
    if (warehouse() && ['approved', 'partial'].includes(r.status)) a.push('收货')
    // 收货数量、库位或采购单选错：只冲回那几次收货，采购单不退回草稿、应付不变。
    if (r.reversal_request) {
      a.push(r.reversal_request.can_review ? '处理反审申请' : '查看反审申请')
    } else if (warehouse() && ['approved', 'partial', 'received'].includes(r.status)) {
      if (r.lines?.some((l: Row) => Number(l.received_quantity) > 0)) a.push('申请反审入库')
      a.push('申请整单反审')
    }
    if (!r.reversal_request && documentReverser() && ['approved', 'partial', 'received'].includes(r.status) && r.lines?.some((l: Row) => Number(l.received_quantity) > 0)) a.push('反审入库')
    if (editable && ['approved', 'partial'].includes(r.status)) a.push('更新到货计划')
    // 已批准采购改单价（只限尚未收货的明细）和补充说明不用反审：前者同步应付、调高由审批人办理，后者不影响金额。
    if (editable && readableMoney && ['approved', 'partial'].includes(r.status)) a.push('变更单价')
    if (can(['admin', 'manager', 'general_manager']) && r.can_manage === true && ['approved', 'partial', 'received'].includes(r.status)) a.push('补关联 BOM', '关联售后任务')
    if (editable && ['approved', 'partial', 'received'].includes(r.status)) a.push('补充说明')
    if (canSupplierReconcile(r) && ['approved', 'partial', 'received'].includes(r.status)) a.push('发起供应商对账', '申请预付款核准')
    if (editable && r.project && r.status !== 'cancelled') a.push('变更原因')
    if (warehouse() && r.lines?.some((l: Row) => Number(l.pending_quantity) > 0)) a.push('隔离品合格入库', '隔离品退回供应商')
    if (canEditDraft(r) && r.status === 'draft') a.push('作废采购')
    if (editable && ['approved', 'partial'].includes(r.status)) a.push('取消未收余量', '整单取消未收余量')
    // 反审：批准后发现单价、数量等填错，审批人把单子退回草稿（收货一并冲回、应付作废），采购改完重新走审批和收货。
    if (!r.reversal_request && purchaseApprover(r) && ['approved', 'partial', 'received'].includes(r.status)) a.push('反审')
    // BOM 换版后已批准采购里转成新版的明细：向供应商确认新图（维持原价或降价可直接确认，调高单价须采购审批人确认）或取消，确认前仓库不能收货。
    if (editable && ['approved', 'partial'].includes(r.status) && r.lines?.some(revisionPending)) a.unshift('确认换版改单')
  }
  return a
}
const revisionPending = (line: Row) => line.revision_pending && Number(lineRemaining(line, false)) > 0
function lineRemaining(line: Row, subtractPending = true): string {
  const q = toScaled(String(line.quantity || '0'), QUANTITY_SCALE) ?? 0n
  const rep = toScaled(String(line.replace_quantity || '0'), QUANTITY_SCALE) ?? 0n
  const recv = toScaled(String(line.received_quantity || '0'), QUANTITY_SCALE) ?? 0n
  const canc = toScaled(String(line.cancelled_quantity || '0'), QUANTITY_SCALE) ?? 0n
  const pend = subtractPending ? (toScaled(String(line.pending_quantity || '0'), QUANTITY_SCALE) ?? 0n) : 0n
  const diff = q + rep - recv - canc - pend
  return diff > 0n ? fromScaled(diff, QUANTITY_SCALE) : '0'
}
// 采购明细上的换版标记：由哪个旧版转来，或返修改制。
export function revisionTag(line: Row): string {
  if (line.revision_role === 'converted') return `换版：由 ${line.revision_from} 按新图改单${line.revision_pending ? '，待采购确认' : ''}`
  if (line.revision_role === 'rework_stock') return `返修改制：在库旧版 ${line.revision_from}，收货时旧版出库`
  if (line.revision_role === 'rework_issued') return `返修改制：已装机旧版 ${line.revision_from}`
  return ''
}
const contractKeys = ['code', 'order_date', 'project_code', 'buyer_name', 'buyer_address', 'buyer_contact', 'buyer_phone', 'supplier_contact', 'supplier_phone']
// 合同号即采购单号；项目号、甲方信息和乙方联系方式默认取项目、公司和供应商资料，采购可按单改写，已归档版本不变。
export async function contractInfoCommand(id: string | number): Promise<Command> {
  const current = await read(`/business/purchases/${id}/contract-preview/`, { version: 'current' })
  const party = current.buyer || {}, seller = current.supplier || {}, last = current.contact_default || {}
  return {
    title: '修改合同信息', subject: current.code, path: `/business/purchases/${id}/contract-info/`,
    fields: [
      { key: 'code', label: '合同号（采购单号）', readonly: Boolean(current.original_po), hint: current.original_po ? `已关联原 PO ${current.original_po}，保留现有编号。` : '补录以前签的合同时改成原合同号，最多 30 个字符，不能与其他采购单重复；各处单据同步显示新号。' },
      { ...date('order_date', '下单日期'), hint: '按原合同日期填写，不能晚于今天；历史采购价按此日期排列。' },
      { key: 'project_code', label: '合同项目号', optional: true, hint: '留空恢复为系统项目号。' },
      { key: 'buyer_name', label: '甲方名称', optional: true, hint: '甲方各项留空即恢复为公司资料。' },
      { key: 'buyer_address', label: '甲方地址', optional: true },
      { key: 'buyer_contact', label: '甲方联系人', optional: true },
      { key: 'buyer_phone', label: '甲方电话', optional: true },
      { key: 'supplier_contact', label: '乙方联系人', optional: true, hint: '只改本单合同；留空即恢复为供应商资料。' },
      { key: 'supplier_phone', label: '乙方电话', optional: true },
    ],
    initial: {
      code: current.code, order_date: current.date,
      project_code: current.project_code || '', buyer_name: party.name || '', buyer_address: party.address || '',
      // 本单还没填联系人时，带出本人上一张合同填的联系人和电话。
      buyer_contact: party.contact || last.contact || '', buyer_phone: (party.contact ? party.phone : last.phone || party.phone) || '',
      supplier_contact: seller.contact || '', supplier_phone: seller.phone || '',
    },
    prepare: values => Object.fromEntries(contractKeys.map(key => [key, values[key] ?? ''])),
    notice: { type: 'info', text: '合同号和下单日期改的是采购单本身；其余各项只改本单合同上显示的内容，不影响项目、公司和供应商资料。已归档的合同版本保持原样。' },
  }
}
export async function actionCommand(resource: string, r: Row, name: string): Promise<Command> {
  if (name === '发起供应商对账' || name === '申请预付款核准') {
    const prepayment = name === '申请预付款核准'
    const info = await read(`${endpoint(resource)}${r.id}/reconciliation-info/`)
    if (!info?.id) return { title: name, subject: r.code, path: '/business/reconciliations/', fields: [], blocked: '该采购单尚未生成有效应付，请刷新。' }
    if (!prepayment && Number(info.balance) === 0) return { title: name, subject: r.code, path: '/business/reconciliations/', fields: [], blocked: '该采购单当前待结算余额为 0，无需发起对账。' }
    if (prepayment && Number(info.balance) <= 0) return { title: name, subject: r.code, path: '/business/reconciliations/', fields: [], blocked: '该采购单当前没有可申请预付的待付余额。' }
    return reconciliationCommand(info, prepayment)
  }
  if (name === '补关联 BOM' || name === '关联售后任务') {
    const path = endpoint(resource) + r.id + '/trace-links/'
    const info = await read(path)
    const service = name === '关联售后任务'
    const choices = info.lines.filter((line: Row) => service ? info.services.length : line.units.length)
    const option = (item: Row) => ({ label: item.label, value: item.id })
    const targets = (data: Row) => service ? info.services : choices.find((line: Row) => line.id === data.line)?.units || []
    return {
      path, title: name, subject: r.code,
      onChange: { keys: ['line'], run: async () => ({ [service ? 'service_task' : 'bom_line']: null }) },
      blocked: choices.length ? undefined : service ? '没有可关联的采购行或售后任务。请先在项目下登记售后，再核对采购明细。' : '没有同项目、同物料且未关联的明细。请先核对 BOM 和采购单。',
      notice: { type: 'warning', text: service ? '请按原凭证选择。关联仅供追溯，领料时仍须指定该售后任务，成本按实际净领料归集。' : '按原图纸核实单元。确认后不可覆盖，不补记收货、库存或应付。' },
      fields: [
        select('line', '采购明细', choices.map(option)),
        { ...select(service ? 'service_task' : 'bom_line', service ? '交付批次与售后任务' : '对应 BOM 单元', []), optionsFor: data => targets(data).map(option) },
        reason,
      ],
    }
  }
  if (name === '修改合同信息') return contractInfoCommand(r.id)
  if (['申请修改', '处理修改申请', '查看修改申请'].includes(name)) {
    const detail = await read(`${endpoint(resource)}${r.id}/`)
    const pending = detail.change_request
    if (name === '申请修改') return {
      title: name, subject: detail.code, path: `${endpoint(resource)}${r.id}/request-change/`,
      submitLabel: '提交修改申请',
      fields: [{ ...reason, label: '修改原因', type: 'textarea', hint: '请写清哪项填错、准备怎样修改，例如第 3 项数量由 10 改为 5。' }],
      blocked: detail.status !== 'submitted' ? '仅待审批采购单可申请修改，请刷新采购单。' : pending ? '已有待处理的修改申请，请勿重复申请。' : undefined,
      notice: { type: 'info', text: '提交申请后暂停本单采购审批。审批人同意后退回草稿，修改完成须重新提交审批。供应商选错时，在原单「操作 → 修改采购」中更换。物料选错可作废后重建。已批准订单请按原流程取消余量或更正。' },
      prepare: data => ({ reason: data.reason }),
    }
    const readonly = name === '查看修改申请'
    return {
      title: name, subject: detail.code, path: `${endpoint(resource)}${r.id}/review-change/`, readonly,
      blocked: !pending ? '修改申请已处理，请关闭并刷新采购单。' : !readonly && !detail.can_review_change ? '本人申请不能自行处理，请交由其他有权限的审批人员。' : undefined,
      fields: [
        { key: 'requested_by', label: '申请人', readonly: true, displayOnly: true },
        { key: 'requested_at', label: '申请时间', readonly: true, displayOnly: true },
        { key: 'request_reason', label: '修改原因', type: 'textarea', readonly: true, displayOnly: true },
        ...(!readonly ? [select('decision', '处理结果', [{ value: 'approve', label: '同意，退回草稿修改' }, { value: 'reject', label: '驳回，保留待审批' }]), { ...reason, label: '处理意见', type: 'textarea' as const }] : []),
      ],
      initial: { requested_by: pending?.requested_by, requested_at: dateTimeText(pending?.requested_at, ''), request_reason: pending?.reason },
      prepare: data => ({ request_id: pending?.id, decision: data.decision, reason: data.reason }),
      submitLabel: '确认处理申请',
      notice: { type: 'info', text: '审批人同意后，采购员在本单「操作 → 修改采购」中更换供应商，再重新提交审批。驳回修改申请后，原单继续待审批。处理记录会保留。' },
    }
  }
  if (name === '申请反审入库' || name === '申请整单反审') return requestReversalCommand(r.id, name === '申请整单反审')
  if (name === '处理反审申请' || name === '查看反审申请') {
    const current = await read(`${endpoint(resource)}${r.id}/`)
    const pending = current.reversal_request
    if (!pending || pending.id !== r.reversal_request?.id) throw new Error('反审申请已变化，请刷新后重试。')
    if (!pending.can_review || name === '查看反审申请') return {
      title: name, subject: current.code, path: '', readonly: true, fields: [],
      notice: { type: 'info', text: `${pending.requested_by} 于 ${dateTimeText(pending.requested_at)} 申请${pending.kind === 'order' ? '整单反审' : `冲回 ${pending.receipts.length} 条入库`}：${pending.reason}。等待审批人处理。` },
    }
    const command = pending.kind === 'order' ? await actionCommand(resource, current, '反审') : await reverseReceiptsCommand(r.id, undefined, pending)
    return reviewCommand(r.id, pending, command)
  }
  if (name === '反审入库') return reverseReceiptsCommand(r.id)
  if (name === '反审') {
    const check = await read(`${endpoint(resource)}${r.id}/unapprove-check/`)
    const receipts = (check.receipts || []) as Row[]
    const listed = receipts.slice(0, 5).map(row => `${row.item_name} ${quantityText(row.quantity)}${row.unit ? ` ${row.unit}` : ''}（${row.location}，${row.received_date} 收货）`).join('；')
    const plan = receipts.length
      ? `将冲回 ${receipts.length} 次收货：${listed}${receipts.length > 5 ? ` 等` : ''}，库存相应减少；`
      : '本单还没有收货；'
    const problems = (check.problems || []) as string[]
    return {
      title: name, subject: r.code || `采购单 #${r.id}`,
      path: `${endpoint(resource)}${r.id}/unapprove/`,
      submitLabel: '确认反审，退回草稿',
      fields: [{ ...reason, label: '反审原因', type: 'textarea', hint: '写清要改什么，例如「第 2 项单价 12 改为 10.5」。采购在状态栏和处理记录里都能看到。' }],
      blocked: problems.length ? problems.map((text, index) => (problems.length > 1 ? `${index + 1}. ${text}` : text)).join('\n') : undefined,
      notice: {
        type: 'warning',
        text: `${plan}应付 ${check.payable} 元作废。单子退回草稿后，由采购「修改采购」改数量、单价或交期，再提交审批；批准后仓库重新收货，收货日期可填实际到货日。${check.contract_versions ? '本单已归档过采购合同，改单后请与供应商重签并归档新版本。' : ''}`,
      },
      successNote: () => '已退回草稿。请采购修改后重新提交审批；批准后仓库重新收货。',
      prepare: data => ({ reason: data.reason }),
    }
  }
  if (name === '整单取消未收余量') {
    const detail = await read(`${endpoint(resource)}${r.id}/`)
    const remaining = detail.lines.filter((line: Row) => Number(decimalDifference(line.quantity, line.received_quantity, line.cancelled_quantity)) > 0)
    const pending = remaining.filter((line: Row) => Number(line.pending_quantity || 0) > 0)
    const blocked = !['approved', 'partial'].includes(detail.status)
      ? '采购状态已变化，请刷新列表；草稿和待审批采购请用“作废采购”整单作废。'
      : pending.length
        ? `本单有 ${pending.length} 条明细仍在待检，请仓管先完成隔离品合格入库或退回供应商，再整单取消。也可按明细取消其他未收物料。`
        : !remaining.length ? '本单没有可取消的未收余量，请刷新采购单。' : undefined
    return {
      title: name, subject: detail.code || r.code || `采购单 #${r.id}`,
      path: `${endpoint(resource)}${r.id}/cancel-remainder/`,
      submitLabel: '确认整单取消未收余量', fields: [reason], blocked,
      prepare: data => ({ reason: data.reason }),
      alternatives: [{ label: '改为按明细取消', open: () => actionCommand(resource, r, '取消未收余量') }],
      notice: { type: 'warning', text: `将一次取消本 PO 全部 ${remaining.length} 条明细的未收余量，无需逐条填写数量。已收货、库存和付款流水保留，应付按取消金额冲减；提交时以最新未收余量为准。` },
    }
  }
  if (name === '确认换版改单') {
    const detail = await read(`${endpoint(resource)}${r.id}/`)
    const lines = (detail.lines || []).filter(revisionPending)
    const options = lines.map((line: Row) => ({ value: line.id, label: `${line.item_code} ${line.item_name}（由 ${line.revision_from} 转来）· 未收 ${quantityText(decimalDifference(line.quantity, line.received_quantity, line.cancelled_quantity))}` }))
    const prices = Object.fromEntries(lines.map((line: Row) => [line.id, line.unit_price]))
    const approver = purchaseApprover(detail)
    const priceRaised = (data: Row) => data.decision === 'confirm' && data.unit_price !== '' && data.unit_price != null && Number(data.unit_price) > Number(prices[data.line] ?? 0)
    return {
      title: name, subject: detail.code,
      path: `${endpoint(resource)}${r.id}/revision-review/`,
      submitLabel: '提交',
      // 已归档过签署合同的，确认后合同内容就变了：提醒拿新图和价格与供应商签补充协议，再归档新版本。
      successNote: (result: Row) => result.contract_version ? `本单已归档合同第 ${result.contract_version} 版，按新图改单后请与供应商确认新图和价格，签回后在「预览采购合同」归档新版本。` : '',
      blocked: lines.length ? undefined : '本单没有待确认的换版明细，请刷新采购单。',
      notice: { type: 'info', text: '工程师已把这批物料换成新版：旧版未到货的余量已取消，同单新增了新版明细。请向供应商确认能否按新图供货：维持原价或降价可直接确认；调高单价会增加已批准应付，须由采购经理或项目经理独立确认并复核预算；不能做就取消余量。确认前仓库不能收这一行。' },
      fields: [
        { key: 'line', label: '换版明细', type: 'select', options },
        { key: 'decision', label: '处理', type: 'select', options: [{ value: 'confirm', label: '按新图改单（供应商确认）' }, { value: 'cancel', label: '取消余量（供应商不接受改图）' }] },
        { ...price, label: '新版含税单价（元）', visibleWhen: (data: Row) => data.decision === 'confirm', hint: approver ? '默认沿用原单价；调高单价会增加已批准应付并触发独立审批与预算复核。' : '默认沿用原单价；维持原价或降价可直接确认，调高单价须由采购经理或项目经理确认。' },
        { key: 'confirm_over_budget', label: '确认承担超预算调价（仅超预算时需勾选）', type: 'boolean', initial: false, optional: true, visibleWhen: (data: Row) => approver && priceRaised(data) },
        { ...reason, label: '说明', hint: '如供应商确认的邮件或报价单号。' },
      ],
      initial: { line: lines[0]?.id, decision: 'confirm', unit_price: lines[0]?.unit_price ?? '', confirm_over_budget: false },
      prepare: data => {
        const changed = data.decision === 'confirm' && data.unit_price !== '' && data.unit_price != null && String(data.unit_price) !== String(prices[data.line])
        return {
          line: data.line,
          decision: data.decision,
          reason: data.reason,
          ...(changed ? { unit_price: data.unit_price } : {}),
          ...(changed && data.confirm_over_budget === true ? { confirm_over_budget: true } : {}),
        }
      },
    }
  }
  if (name === '取消未收余量') {
    const detail = await read(`${endpoint(resource)}${r.id}/`)
    const lines = detail.lines.filter((line: Row) => Number(decimalDifference(line.quantity, line.received_quantity, line.cancelled_quantity)) > 0 && Number(line.pending_quantity || 0) === 0)
    return {
      title: name, path: `${endpoint(resource)}${r.id}/cancel-remainder/`,
      alternatives: [{ label: '改为整单取消未收余量', open: () => actionCommand(resource, r, '整单取消未收余量') }],
      fields: [reason, { ...rows('lines', '本次取消明细', [
        { key: 'line', label: '明细ID', hidden: true },
        { key: 'item_label', label: '采购物料', readonly: true, displayOnly: true },
        { key: 'remaining', label: '可取消未收数量', readonly: true, displayOnly: true },
        { ...qty, label: '本次取消数量', numeric: { scale: 3, min: 0 } },
      ]), readonly: true, compact: true }],
      initial: { lines: lines.map((line: Row) => ({ line: line.id, item_label: `${line.item_name} · ${line.assembly_unit || '未分单元'}`, remaining: decimalDifference(line.quantity, line.received_quantity, line.cancelled_quantity), quantity: '0' })) },
      prepare: data => {
        const selected = data.lines.filter((line: Row) => Number(line.quantity || 0) !== 0)
        if (!selected.length) throw new Error('请至少填写一条本次取消数量。')
        return { reason: data.reason, lines: selected.map((line: Row) => ({ line: line.line, quantity: line.quantity })) }
      },
      ...(lines.length ? {} : { blocked: '没有可取消的未收明细，请先处理隔离中的到货或刷新采购单。' }),
      notice: { type: 'warning', text: '仅取消填写数量的明细，填 0 的行继续履约；应付按本次取消金额冲减。隔离明细需先处理，已收数量不能取消。' },
    }
  }
  if (['质保记录', '登记采购质保', '处理采购质保'].includes(name)) {
    const path = `/business/purchases/${r.id}/warranty/`, info = await read(path)
    if (name === '质保记录') return { title: name, path, readonly: true, initial: { cases: info.cases.map((x: Row) => ({ ...x, within_warranty: x.within_warranty == null ? '' : x.within_warranty ? '是' : '否' })) }, fields: [rows('cases', '质保记录', [t('item', '物料'), { ...t('status', '质保进度'), flow: 'warranty' }, t('id', '编号'), t('date', '报修日期'), t('quantity', '数量'), t('description', '故障'), t('response', '供应商响应与处理'), t('warranty_end', '质保截止'), t('within_warranty', '报修时在保'), t('replacement', '换货收货流水'), t('returned', '退货流水'), t('expense', '费用原单')])] }
    if (name === '登记采购质保') return { title: name, path, fields: [select('receipt', '原收货批次', info.receipts.map((x: Row) => ({ value: x.id, label: `批次${x.id} · ${x.item} · 数量${quantityText(x.quantity)} · 质保至${x.warranty_end}` }))), date('date', '报修日期'), qty, { key: 'description', label: '故障描述', type: 'textarea' }], notice: { type: 'info', text: `逐批按合格收货日起 ${info.warranty_months ?? 12} 个月提示质保。登记不改变库存和成本；退换货复用原库存业务，费用由财务登记后关联。` } }
    // 只取收货和采购退货两类流水，由服务端按类型过滤，不再拉取整个项目的全部库存流水。
    const [receipts, returns] = await Promise.all([
      all('/business/moves/', { project: r.project, kind: 'receipt' }).then(rows => rows.filter(x => !x.reversed)),
      all('/business/moves/', { project: r.project, kind: 'purchase_return' }),
    ])
    const allowExpense = canReadPurchaseMoney(r)
    const expenses = allowExpense ? await all('/business/entries/', { project: r.project, kind: 'expense', cancelled: false }) : []
    return { title: name, path, fields: [select('case', '质保事项', info.cases.filter((x: Row) => ['待响应', '维修中'].includes(x.status)).map((x: Row) => ({ value: x.id, label: `${x.id} · ${x.item} · ${x.description}` }))), select('status', '处理结果', [{ value: 'repairing', label: '维修中' }, { value: 'replaced', label: '已更换' }, { value: 'closed', label: '已关闭' }]), { key: 'response', label: '供应商响应、责任与处理说明', type: 'textarea' }, select('replacement', '补换货收货流水', receipts.map(x => ({ value: x.id, label: `${x.id} · ${x.item_name} · ${quantityText(x.quantity)}` })), true), select('returned', '原批次退货流水', returns.map(x => ({ value: x.id, label: `${x.id} · ${x.item_name} · ${quantityText(x.quantity)}` })), true), ...(allowExpense ? [select('expense', '关联已登记费用', expenses.map(x => ({ value: x.id, label: `${x.title} · ${formatMoney(x.amount)}` })), true)] : [])], prepare: values => ({ ...values, expected_updated_at: info.cases.find((x: Row) => x.id === Number(values.case))?.updated_at }) }
  }
  if (name === '更新到货计划') {
    const detail = await read(`${endpoint(resource)}${r.id}/`)
    return { title: name, path: `${endpoint(resource)}${r.id}/delivery-plan/`, fields: [optionalReason(undefined, '选填，如供应商确认的改期原因；不填按「更新到货计划」记录'), { ...rows('lines', '未完成明细', [{ key: 'id', label: '明细ID', hidden: true }, { ...t('item_name', '物料'), readonly: true }, date('due_date', '承诺到货日期')]), readonly: true }], initial: { lines: detail.lines.filter((l: Row) => Number(decimalDifference(l.quantity, l.received_quantity, l.cancelled_quantity)) > 0).map((l: Row) => ({ ...l, due_date: l.due_date || detail.due_date })) }, prepare: data => ({ ...(data.reason ? { reason: data.reason } : {}), expected_updated_at: detail.updated_at, lines: data.lines.map((l: Row) => ({ id: l.id, due_date: l.due_date })) }), notice: { type: 'info', text: '更新供应商承诺到货日期并留记录，不改变原应付期限。' } }
  }
  if (name === '关联单据') return flowCommand(`${endpoint(resource)}${r.id}/flow/`)
  if (name === '变更单价') {
    const form = await read(`${endpoint(resource)}${r.id}/amend/`)
    const lines = form.lines as Row[]
    const editableLines = lines.filter(line => !line.blocked)
    const facts = [['paid', '已付款'], ['invoiced', '已开票'], ['reconciled', '已对账']].filter(([key]) => Number(form[key!])).map(([key, label]) => `${label} ¥${formatMoney(form[key!])}`)
    const locked = lines.filter(line => line.blocked).map(line => `${line.item}（${line.blocked}）`)
    return {
      title: name, subject: form.code || r.code || `采购单 #${r.id}`,
      path: `${endpoint(resource)}${r.id}/amend/`,
      submitLabel: '保存单价变更',
      blocked: editableLines.length ? undefined : '本单明细都已有收货、取消、退货或换版记录，不能直接改价；请用「反审」退回草稿修改。',
      notice: {
        type: 'info',
        text: [
          '供应商调价、单价填错时，未收货的明细可直接改单价，应付金额同步调整，不用反审和重新收货。',
          form.can_increase ? '调高单价会增加采购金额，保存时复核项目预算，超预算请改走反审后按超预算审批。' : '调高单价须由采购经理或项目经理办理；采购员可直接调低单价。',
          `当前应付 ¥${formatMoney(form.payable)}${facts.length ? `，${facts.join('，')}；变更后应付不能低于 ¥${formatMoney(form.minimum)}` : ''}。`,
          locked.length ? `不能改价的明细：${locked.join('、')}。` : '',
        ].filter(Boolean).join(''),
      },
      fields: [
        { ...rows('lines', '可改价明细', [{ key: 'id', label: '明细ID', hidden: true }, { ...t('item', '物料'), readonly: true }, { ...t('quantity_text', '数量'), readonly: true, displayOnly: true }, { ...t('old_price', '原含税单价'), readonly: true, displayOnly: true }, { key: 'unit_price', label: '新含税单价（元）', numeric: { scale: UNIT_PRICE_SCALE, min: 0 } }]), readonly: true },
        { ...reason, label: '改价原因', type: 'textarea', hint: '如：供应商 3 月起调价，报价单号 Q2026-031。' },
      ],
      initial: { lines: editableLines.map(line => ({ id: line.id, item: line.item, quantity_text: quantityText(line.quantity), old_price: formatMoney(line.unit_price), unit_price: line.unit_price })) },
      prepare: data => ({ reason: data.reason, expected_updated_at: form.expected_updated_at, lines: (data.lines || []).map((line: Row) => ({ id: line.id, unit_price: line.unit_price })) }),
      successNote: () => '单价已变更，应付已同步调整。变更记入「处理记录」。',
    }
  }
  if (name === '变更原因') return costReasonCommand(Number(r.project), { id: Number(r.id), code: r.code || `采购单 #${r.id}` })
  if (name === '补充说明') {
    const detail = await read(`${endpoint(resource)}${r.id}/`)
    return {
      title: name, subject: detail.code || r.code || `采购单 #${r.id}`,
      path: `${endpoint(resource)}${r.id}/note/`,
      fields: [{ key: 'note', label: '说明', type: 'textarea', optional: true, hint: '最多 500 字，如送货联系人、包装要求、供应商补充承诺。' }],
      initial: { note: detail.note || '' },
      notice: { type: 'info', text: '只改说明，不影响数量、金额、收货和应付，修改记入「处理记录」。' },
      prepare: data => ({ note: data.note || '' }),
    }
  }
  if (name === '处理记录') {
    const summary = (l: Row) => {
      if (l.supplier_change) return `供应商：${l.supplier_change.old_name} → ${l.supplier_change.new_name}`
      if (l.operation === 'purchase.revision_convert') {
        return `${l.old_item || '旧版'} → ${l.new_item || '新版'}，数量 ${quantityText(l.quantity || '0')}${l.credit ? `，冲减 ¥${formatMoney(l.credit)}` : ''}`
      }
      if (l.operation === 'purchase.revision_confirm') {
        const priceNote = l.before_price && l.after_price && l.before_price !== l.after_price ? `单价 ¥${formatMoney(l.before_price)} → ¥${formatMoney(l.after_price)}` : '按原价确认'
        return [l.item, priceNote].filter(Boolean).join(' · ')
      }
      if (l.operation === 'purchase.revision_cancel') return `取消数量 ${quantityText(l.quantity || '0')}`
      if (l.operation === 'purchase.amend') {
        const prices = (l.lines || []).map((row: Row) => `${row.item || `明细${row.line}`}：${row.before_price !== undefined ? `单价 ¥${formatMoney(row.before_price)} → ¥${formatMoney(row.after_price)}` : '单价已变更'}`).join('；')
        return l.before_payable && l.after_payable ? `${prices}；应付 ¥${formatMoney(l.before_payable)} → ¥${formatMoney(l.after_payable)}` : prices
      }
      if (l.operation === 'purchase.cost_reason') return (l.lines || []).map((row: Row) => `明细${row.line}：${costReasonLabel(row.before_reason)} → ${costReasonLabel(row.after_reason)}`).join('；')
      if (l.operation === 'purchase.note') return `说明：${l.before_note || '（空）'} → ${l.after_note || '（空）'}`
      const concessions = (l.concessions || []) as Row[]
      const concessionText = concessions.length
        ? `；让步接收：${concessions.map(c => `${c.item || ''} 折价 ¥${formatMoney(c.concession_price)}（扣款 ¥${formatMoney(c.discount)}：${c.reason || ''}）`).join('、')}`
        : ''
      const text = (l.lines || []).map((row: Row) => `明细${row.line || row.id}：数量 ${row.quantity || '0'}${l.operation === 'purchase.cancel_remainder' ? '' : `，隔离 ${row.pending_quantity || '0'}`}${row.remark ? `，备注：${row.remark}` : ''}`).join('；')
      return (l.operation === 'purchase.cancel_remainder' && l.credit ? `${text}${text ? '；' : ''}冲减 ¥${formatMoney(l.credit)}` : text) + concessionText
    }
    return { title: name, path: '', readonly: true, initial: { lines: (await all(`/business/purchases/${r.id}/handling-history/`)).map(l => ({ ...l, date: dateTimeText(l.date), quantity_summary: summary(l), operation: ({ 'purchase.request_reversal': '提交反审申请', 'purchase.reject_reversal': '驳回反审申请', 'purchase.reverse_receipts': '反审入库（冲回收货）', 'purchase.request_change': '申请修改', 'purchase.review_change': l.decision === 'approve' ? '同意修改申请' : '驳回修改申请', 'purchase.reject': '退回修改', 'purchase.edit': '修改采购', 'purchase.receive': '到货登记', 'purchase.quality_accept': '隔离品合格入库', 'purchase.quality_return': '隔离品退回供应商', 'purchase.delivery_plan': '更新到货计划', 'purchase.cancel_remainder': '取消未收余量', 'purchase.revision_convert': '换版按新图改单', 'purchase.revision_confirm': '确认换版改单', 'purchase.revision_cancel': '取消换版余量', 'purchase.unapprove': '反审（退回草稿）', 'purchase.amend': '变更单价', 'purchase.note': '补充说明', 'purchase.cost_reason': '变更原因' } as Record<string, string>)[l.operation] || l.operation })) }, fields: [rows('lines', '处理记录', [t('date', '时间'), t('actor', '操作人'), t('operation', '操作'), t('reason', '原因 / 处理意见'), t('quantity_summary', '明细与数量'), t('next_step', '后续处理')])] }
  }
  if (name === '修改采购') {
    const detail = await read(`${endpoint(resource)}${r.id}/`)
    const origDue = String(detail.due_date || '')
    const hasDivergedLineDue = (detail.lines || []).some((l: Row) => l.due_date && String(l.due_date) !== origDue)
    const supplierFields: Field[] = [
      { ...t('supplier_name', '当前供应商'), readonly: true, displayOnly: true },
    ]
    if (detail.supplier_editable) supplierFields.push({
      ...supplierField(), key: 'replacement_supplier', label: '更换供应商', optional: true,
      hint: '选择新供应商后，请核对本单账期和单价。留空沿用当前供应商。',
    })
    return {
      title: name, subject: detail.code, path: `${endpoint(resource)}${r.id}/edit/`,
      fields: [
        ...supplierFields,
        {
          ...date('due_date', '交期'),
          hint: '填写供应商确认的交货日期；修改整单交期时，原与整单交期一致的明细交期会自动同步，无需逐行重填。付款到期日按采购账期独立计算。',
        },
        ...(hasDivergedLineDue
          ? [{
              key: 'sync_line_due_dates',
              label: '同步整单交期到全部明细',
              type: 'boolean' as const,
              optional: true,
              hint: '当前存在明细交期与整单交期不一致的行；勾选后可将上方整单交期统一应用到全部明细。',
            }]
          : []),
        ...termFields(true).map(f => ({ ...f, ...(f.key === 'payment_days' ? { visibleWhen: (d: Row) => (d.payment_term || detail.payment_term) === 'custom' } : {}), label: f.key === 'payment_term' ? '采购账期' : f.label, optional: true, hint: f.key === 'payment_term' ? '草稿阶段可调整；月结＝每批合格收货当月月底＋天数。' : f.hint })),
        { ...date('payment_due_date', '付款到期日'), optional: true, initial: '', visibleWhen: (d: Row) => (d.payment_term || detail.payment_term) === 'manual', hint: '仅指定日期账期填写；现付/月结由实际收货自动计算。' },
        t('note', '说明', true),
        { key: 'warranty_months', label: '供应商质保月数', numeric: { scale: 0, min: 1, max: 120 } },
        reason,
        overBomReason,
        {
          ...rows('lines', '采购明细（草稿支持增删行，至少保留 1 行）', [
            { key: 'id', label: '明细ID', hidden: true },
            { ...item(), label: '物料' },
            { ...qty, numeric: { scale: 3, min: 0.001 } },
            price,
            { ...date('due_date', '明细交期'), optional: true },
            t('remark', '备注', true),
            costReason(),
          ]),
          compact: true,
        },
      ],
      initial: {
        ...detail,
        ...(hasDivergedLineDue ? { sync_line_due_dates: false } : {}),
        lines: detail.lines.map((l: Row) => ({ ...l, due_date: l.due_date || detail.due_date, remark: l.remark || '', cost_reason: l.cost_reason || '' })),
      },
      prepare: data => {
        const headerChanged = Boolean(data.due_date) && String(data.due_date) !== origDue
        const syncAll = Boolean(data.sync_line_due_dates)
        const resolveLineDue = (l: Row) => {
          if (syncAll) return data.due_date
          const cur = String(l.due_date || '')
          if (!cur || (headerChanged && cur === origDue)) return data.due_date
          return cur
        }
        return {
          ...(detail.supplier_editable && data.replacement_supplier ? { supplier: data.replacement_supplier } : {}),
          due_date: data.due_date,
          ...((data.payment_term || detail.payment_term) === 'manual' ? { payment_due_date: data.payment_due_date } : {}),
          ...(data.payment_term ? { payment_term: data.payment_term } : {}),
          ...(data.payment_days !== undefined && data.payment_days !== '' && data.payment_days !== null ? { payment_days: data.payment_days } : {}),
          note: data.note,
          warranty_months: data.warranty_months,
          reason: data.reason,
          ...(data.over_bom_reason ? { over_bom_reason: data.over_bom_reason } : {}),
          expected_updated_at: detail.updated_at,
          lines: (data.lines || []).map((l: Row) => (
            l.id
              ? { id: l.id, quantity: l.quantity, unit_price: l.unit_price, due_date: resolveLineDue(l), remark: l.remark || '', cost_reason: l.cost_reason || '' }
              : { item: l.item, quantity: l.quantity, unit_price: l.unit_price, ...(l.due_date ? { due_date: syncAll ? data.due_date : l.due_date } : {}), ...(l.remark ? { remark: l.remark } : {}), ...(l.cost_reason ? { cost_reason: l.cost_reason } : {}) }
          )),
        }
      },
    }
  }
  if (name === '批准采购') {
    const check = await read(`/business/purchases/${r.id}/budget-check/`)
    const itemIds = [...new Set(((r.lines || []) as Row[]).map(l => Number(l.item)).filter(id => id > 0))]
    const historyEntries = await Promise.all(
      itemIds.map(async id => [id, await read(`/business/items/${id}/price-history/`, { limit: 5 }).catch(() => null)] as const),
    )
    const priceHistoryMap = Object.fromEntries(historyEntries.filter(([, v]) => v && (v.count > 0 || v.agreements?.length)))
    const amount = Number(check.purchase_amount ?? 0)
    const tierLine = check.second_approval_amount ? Number(check.second_approval_amount) : null
    // 二级审批：已过一级的显示一级审批人；达到金额线但尚未一级审批的，提示批准后还需经理终审。
    // 超过总经理审批金额：总经理批准即生效，其他人批准后转给总经理。
    const bossText = check.boss_line ? `${check.boss_reason}。` : ''
    const tierText = r.first_approved_by_name
      ? `一级审批：${r.first_approved_by_name}（${dateTimeText(r.first_approved_at, '')}）。${bossText ? `${bossText}本次为总经理审批。` : '本单达到二级审批线，本次为经理终审。'}`
      : bossText && !check.is_boss ? `${bossText}你批准后还要总经理批准。`
      : tierLine !== null && amount >= tierLine ? `本单金额达到二级审批线 ¥${formatMoney(tierLine)}：你批准后为一级审批，还需另一位经理终审。` : ''
    const overAgreement = Boolean(check.agreement_overruns?.length)
    const summary = check.scope === 'purchasing'
      ? `本单 ¥${formatMoney(check.purchase_amount)}；材料占用 ¥${formatMoney(check.materials_occupied)}；累计采购净额 ¥${formatMoney(check.purchase_net)}${check.configured ? `；材料预算 ¥${formatMoney(check.materials_budget)}` : ''}。`
      : `本单 ¥${formatMoney(check.purchase_amount)}；批准后实际＋在途 ¥${formatMoney(check.occupied_total)}；累计采购净额 ¥${formatMoney(check.purchase_net)}。`
    const bomWarnings: string[] = check.bom_warnings || []
    const bomText = bomWarnings.length ? `BOM 核对：${bomWarnings.join('；')}。` : ''
    const content = approvalContent(r, check, priceHistoryMap)
    if (check.over_budget) return {
      title: '超预算采购审批', path: `/business/purchases/${r.id}/approve-over-budget/`,
      notice: { type: 'warning', text: `${tierText}${check.warnings.join('；')}。${summary}${bomText}` },
      fields: [...content.fields, { ...reason, label: '超预算批准原因', type: 'textarea' }, { key: 'confirmed', label: '确认承担本次超预算采购', type: 'boolean', initial: false }],
      initial: content.initial,
      prepare: data => ({ reason: data.reason, confirmed: data.confirmed, expected_snapshot: check.snapshot }),
    }
    return {
      title: r.first_approved_by_name ? '采购终审' : name, path: `/business/purchases/${r.id}/approve/`,
      fields: [...content.fields, overAgreement
        ? { ...reason, label: '高于协议价的原因', type: 'textarea', hint: '有明细单价高于该供应商有效协议价，须写明原因。' }
        : { ...reason, optional: true, hint: '申请人不可自行审批。' }],
      initial: content.initial,
      prepare: data => (data.reason ? { reason: data.reason } : {}),
      notice: { type: check.configured && !bomWarnings.length && !tierText && !overAgreement ? 'info' : 'warning', text: `${tierText}${check.configured ? `预算检查通过。${summary}` : `项目未设置预算，本次批准不进行预算拦截。${summary}`}${bomText}` },
    }
  }
  let path = endpoint(resource) + r.id + '/'
  let fields: Field[] = [reason]
  let initial: Row = {}
  let method: 'post' | 'patch' = 'post'
  let readonly = false
  let receive: Command['prepare']
  const routes: Record<string, string> = {
    提交采购: 'submit',
    批准采购: 'approve',
    收货: 'receive',
    取消未收余量: 'cancel-remainder',
    作废采购: 'cancel-remainder',
    退回修改: 'reject',
    隔离品合格入库: 'quality-accept',
    隔离品退回供应商: 'quality-return',
  }
  if (routes[name]) path += routes[name] + '/'
  if (['提交采购', '批准采购'].includes(name)) fields = []
  if (name === '退回修改') {
    const content = approvalContent(r, {})
    fields = [...content.fields, reason]
    initial = content.initial
  }
  if (['查看明细', '收货', '隔离品合格入库', '隔离品退回供应商'].includes(name)) {
    const detail = await read(endpoint(resource) + r.id + '/')
    readonly = name === '查看明细'
    if (readonly) {
      const lines = (detail.lines || []).map((line: Row) => purchaseDetailLine(line, detail))
      const has = (key: string) => lines.some((line: Row) => Number(line[key] || 0) > 0)
      const latest = lines.map((line: Row) => line.last_received_date).filter(Boolean).sort().pop() || ''
      fields = [
        { key: 'supplier_name', label: '供应商' },
        { key: 'project_label', label: '项目' },
        { key: 'receipt_status', label: '到货与检验状态' },
        { key: 'last_received_label', label: '最近入库日期' },
        { key: 'order_date', label: '下单日期' },
        { key: 'due_date', label: '交期' },
        ...(canReadPurchaseMoney(detail) || canEditPurchase(detail) ? [{ key: 'total_label', label: '含税合计（元）' }] : []),
        { key: 'payment_term_label', label: '采购账期' },
        { key: 'payment_due_date', label: '付款到期日', optional: true },
        { key: 'warranty_months', label: '供应商质保月数' },
        { key: 'note', label: '说明', optional: true, wide: true },
        // 明细首列合并名称、编码、规格（窄面板不用横向找编码）；入库日期列出最近一批，分批到货逐批列出。
        rows('lines', '采购明细', [
          // 列宽按 1366 宽屏的明细工作区（约 1010px）收紧，入库日期列不用横向滚动就能看到。
          { key: 'material_text', label: '物料 / 编码 / 规格', multiline: true, width: 192, href: row => purchaseLink(row.purchase_url), hrefLabel: row => `${linkLabel(purchaseLink(row.purchase_url))}购买链接` },
          { key: 'project_unit', label: '项目号 / 单元', multiline: true, width: 110 },
          { ...t('due_date', '明细交期'), width: 116, short: true },
          { ...qty, label: '采购数量', width: 80, short: true },
          ...(canReadPurchaseMoney(detail) || canEditPurchase(detail) ? [{ ...price, width: 100, short: true }] : []),
          { ...t('received_quantity', '已收'), width: 64, short: true },
          { ...t('remaining', '待收'), width: 64, short: true },
          { ...t('cancelled_quantity', '已取消'), width: 72, short: true },
          ...(has('returned_quantity') ? [{ ...t('returned_quantity', '已退货'), width: 64, short: true }] : []),
          ...(has('pending_quantity') ? [{ ...t('pending_quantity', '到货待检'), width: 88, short: true }] : []),
          { key: 'received_label', label: '入库日期', multiline: true, width: 136 },
          { ...t('remark', '备注'), multiline: true, width: 132 },
          ...(lines.some((line: Row) => line.cost_reason) ? [{ ...t('cost_reason_label', '变更原因'), width: 120, short: true }] : []),
        ]),
      ]
      initial = { ...detail, receipt_status: receiptStatus(detail), last_received_label: latest, payment_term_label: termLabel(detail), project_label: [detail.project_code, detail.project_name].filter(Boolean).join(' · '), total_label: purchaseTotal(detail.lines || []), lines: lines.map((line: Row) => ({ ...line, cost_reason_label: costReasonLabel(line.cost_reason), ...Object.fromEntries(['quantity', 'received_quantity', 'cancelled_quantity', 'returned_quantity', 'pending_quantity', 'remaining'].filter(key => key in line).map(key => [key, quantityText(line[key])])), ...(line.unit_price == null || line.unit_price === '' ? {} : { unit_price: formatMoney(line.unit_price) }) })) }
    } else {
      const locations: string[] = name === '隔离品退回供应商' ? [] : await read('/business/stocks/locations/')
      // The API renders timestamps in the business timezone; preserve that date across browser timezones.
      const createdDate = String(detail.order_date || detail.created_at || '').slice(0, 10)
      // 入库日期放在第一项：保存后写入库存流水，在库存流水、现有库存和采购明细中都能查到。
      fields = [
        ...(name === '隔离品退回供应商' ? [] : [
          { ...date('received_date', name === '收货' ? '入库日期（实际到货 / 合格收货日）' : '入库日期（检验合格日）'), hint: name === '收货' ? '按实际到货当天填写，记入库存流水，可在「库存流水」「现有库存」和采购明细中查到；仅隔离的到货也按实际日期登记。早于采购创建日期须填补录原因，锁账期间不能补录。' : '按检验合格当天填写，记入库存流水；不能早于该明细的隔离到货日期。早于采购创建日期须填补录原因，锁账期间不能补录。' },
          { key: 'location', label: '库位', initial: '主仓', suggestions: locations, hint: '从已有库位中选择；全角字符和多余空格会自动统一。' },
          { key: 'new_location', label: '新建库位', type: 'boolean' as const, initial: false, optional: true, hint: '仅首次使用某个库位时勾选，避免同一库位录成多种写法。' },
          { key: 'backfill_reason', label: '补录原因', type: 'textarea' as const, optional: !createdDate, visibleWhen: (data: Row) => !createdDate || (!!data.received_date && data.received_date < createdDate), hint: `下单日期${createdDate ? `为 ${createdDate}` : '以前'}，请说明实际到货依据与迟录原因；补录保留审计。` },
        ]),
        name === '隔离品退回供应商' ? reason : optionalReason(name === '收货' ? '送货单号 / 备注' : undefined, `选填，如送货单号、检验记录；不填按「${name === '收货' ? '采购收货' : '隔离品合格入库'}」记录`),
        { ...rows('lines', '本次收货', [
          { key: 'line', label: '明细ID', hidden: true },
          { key: 'item_label', label: '采购物料', readonly: true, displayOnly: true },
          qty,
          ...(name === '收货' ? [{ key: 'pending_quantity', label: '不合格隔离数量', initial: '0' }] : []),
          ...(name === '隔离品合格入库' ? [
            { key: 'concession_price', label: '让步折价单价（选填）', optional: true, placeholder: '正常合格留空；让步折价填折后单价' },
            { key: 'concession_reason', label: '让步原因（折价时必填）', optional: true, placeholder: '如表面轻微划痕折价让步接收' },
          ] : []),
        ]), readonly: true, compact: true },
      ]
      initial = {
        lines: detail.lines
          .map((l: Row) => ({
            line: l.id,
            item_label: `${l.item_name} · ${l.assembly_unit || '未分单元'}`,
            quantity: name === '收货' ? lineRemaining(l, true) : l.pending_quantity,
            ...(name === '收货' ? { pending_quantity: '0' } : {}),
            ...(name === '隔离品合格入库' ? { concession_price: '', concession_reason: '' } : {}),
          }))
          .filter((l: Row) => Number(l.quantity) > 0),
      }
      if (name === '收货') {
        // 默认全部勾选并按待收填入（一键整单收货不变）；未到货的行取消勾选即可。
        const cancel = canEditPurchase(detail)
        const lines = detail.lines.map((line: Row) => ({
          ...materialDetails(line), line: line.id, project_code: detail.project_code,
          required_quantity: line.bom_quantity ?? line.quantity,
          remaining: lineRemaining(line, true),
          quantity: lineRemaining(line, true),
          quarantined: line.pending_quantity || '0',
          selected: true, ...(cancel ? { cancel_remainder: false } : {}),
          pending_quantity: '0', remark: '',
        })).filter((line: Row) => Number(line.remaining) > 0 && !detail.lines.find((source: Row) => source.id === line.line)?.revision_pending)
        fields[fields.length - 1] = warehouseLines('receipt', lines, { cancel })
        // 「余量不再到货」与「取消未收余量」同一规则：原因必填，应付按取消金额冲减，需采购权限。
        if (cancel) fields.push({
          key: 'cancel_reason', label: '余量不再到货原因', type: 'textarea',
          visibleWhen: (data: Row) => (data.lines || []).some((line: Row) => line.selected !== false && line.cancel_remainder === true),
          placeholder: '如 供应商停产不再补货、改用库存、设计变更不再需要',
          hint: '勾选「余量不再到货」的行将同时取消剩余未收数量，应付按取消金额冲减，与「取消未收余量」相同并保留记录。',
        })
        initial = { lines }
        const limits = Object.fromEntries(lines.map((line: Row) => [String(line.line), String(line.remaining)]))
        receive = data => receiptLines(data, limits)
      }
    }
  }
  let prepare: Command['prepare']
  if (['收货', '隔离品合格入库', '隔离品退回供应商'].includes(name)) prepare = receive || receiptLines
  const notice: Command['notice'] = name === '作废采购'
    ? { type: 'warning', text: `将作废本单全部采购明细，请填写作废原因。${r.status === 'submitted' ? '待审批单作废后审批人无需再处理。' : ''}` }
    : name === '提交采购'
      ? { type: 'info', text: `${[r.supplier_name, r.project_code || r.project_name].filter(Boolean).join(' · ')} · ${(r.lines || []).length} 行明细 · 含税合计 ${purchaseTotal(r.lines || [])} 元。提交后由项目经理、采购经理或总经理审批，申请人不能审批本人提交的采购。` }
      : name === '收货' && r.lines?.some(revisionPending)
        ? { type: 'warning', text: '本单有 BOM 换版转来的新版明细，待采购向供应商确认新图后才能收货，暂不在本次收货列表中。' }
        : undefined
  const successNote: Command['successNote'] = name === '收货' ? result => (result.cancelled?.length ? `已同时取消 ${result.cancelled.length} 行未收余量，应付已按取消金额冲减。` : '') : undefined
  return { title: name, path, fields, initial, method, readonly, ...(prepare ? { prepare } : {}), ...(notice ? { notice } : {}), ...(successNote ? { successNote } : {}) }
}
// 采购详情明细：首列合并名称、编码、规格（及图号、品牌），项目号与单元一列；入库日期取逐批合格入库记录。
export function purchaseDetailLine(line: Row, detail: Row): Row {
  const receipts: Row[] = line.receipts || []
  const remaining = lineRemaining(line, true)
  const drawing = line.drawing_number ? `图号 ${line.drawing_number}${line.drawing_revision ? `（${line.drawing_revision}）` : ''}` : ''
  return {
    ...line,
    material_text: [
      line.item_name || '—',
      [line.item_code && `编码 ${line.item_code}`, line.specification && `规格 ${line.specification}`].filter(Boolean).join(' · '),
      [drawing, line.brand && `品牌 ${line.brand}`].filter(Boolean).join(' · '),
      revisionTag(line),
    ].filter(Boolean).join('\n'),
    project_unit: [detail.project_code || '—', (line.service_task ? '售后任务 #' + line.service_task : line.assembly_unit || '未分单元')].join('\n'),
    remaining: remaining.startsWith('-') ? '0' : remaining,
    // 首行是最近入库日期；分批到货时逐批列出日期和数量，批次多时只列最近 3 批，单元格不被撑得过高。
    received_label: !receipts.length ? '—' : receipts.length === 1 ? receipts[0]!.received_date : [
      line.last_received_date || receipts[receipts.length - 1]!.received_date,
      `共 ${receipts.length} 批${receipts.length > 3 ? '，列出最近 3 批' : ''}`,
      ...receipts.slice(-3).map(receipt => `${receipt.received_date} 入库 ${quantityText(receipt.quantity)}`),
    ].join('\n'),
  }
}
// 审批、退回前不离开对话框就能核对的采购内容：供应商、项目、交期、账期、合计和逐行明细（含 BOM 核对结果）。
// 只用列表行已有的数据，不额外读取明细；明细按“一行一条”的只读文本列出，侧栏和窄屏里也不会撑成逐行表单。
export function approvalContent(r: Row, check: Row, priceHistoryMap: Record<number, Row> = {}): { fields: Field[]; initial: Row } {
  const shown = (key: string, label: string, extra: Partial<Field> = {}): Field => ({ key, label, readonly: true, displayOnly: true, ...extra })
  const notes: Record<string, string> = check.bom_lines || {}
  const lines = (r.lines || []).map((line: Row, i: number) => {
    const hist = priceHistoryMap[Number(line.item)]
    let histNote = ''
    if (hist && hist.avg_price != null) {
      const cur = Number(line.unit_price || 0)
      const avg = Number(hist.avg_price)
      const diffPct = avg > 0 ? Math.round(((cur - avg) / avg) * 100) : 0
      histNote = diffPct > 10
        ? `⚠ 高于历史均价 +${diffPct}%（历史均价 ¥${hist.avg_price} / 最近 ¥${hist.last_price}）`
        : `历史最近 ¥${hist.last_price}（均价 ¥${hist.avg_price}）`
    }
    // 同一供应商有效协议价：高于协议价时批准须写原因（后端同样拦截）。
    const agreement = ((priceHistoryMap[Number(line.item)]?.agreements || []) as Row[]).find(row => Number(row.supplier) === Number(r.supplier))
    if (agreement) histNote = `${Number(line.unit_price || 0) > Number(agreement.unit_price) ? '⚠ 高于协议价' : '协议价'} ¥${agreement.unit_price}${histNote ? `；${histNote}` : ''}`
    return [
      `${i + 1}. ${[line.item_code, line.item_name, line.specification].filter(Boolean).join(' · ')}`,
      ...(line.assembly_unit ? [line.assembly_unit] : []),
      `${quantityText(line.quantity)}${line.unit ? ` ${line.unit}` : ''} × ${formatMoney(line.unit_price)} = ${purchaseTotal([line])}`,
      line.bom_line ? '按 BOM 下单' : notes[String(line.id)] || '未关联 BOM 行',
      ...(line.remark ? [`备注：${line.remark}`] : []),
      ...(histNote ? [histNote] : []),
    ].join('｜')
  })
  return {
    fields: [
      shown('supplier_name', '供应商'),
      shown('project_label', '项目'),
      shown('schedule_label', '交期 · 采购账期'),
      shown('total_label', '含税合计（元）'),
      ...(check.over_bom_reason ? [shown('over_bom_reason', '超 BOM 采购原因', { wide: true })] : []),
      shown('approval_lines', `采购明细（${lines.length} 行）`, { type: 'textarea', wide: true }),
    ],
    initial: {
      supplier_name: r.supplier_name || '—',
      project_label: [r.project_code, r.project_name].filter(Boolean).join(' · ') || '—',
      schedule_label: `${r.due_date || '—'} · ${termLabel(r)}`,
      total_label: purchaseTotal(r.lines || []),
      over_bom_reason: check.over_bom_reason || '',
      approval_lines: lines.join('\n') || '—',
    },
  }
}
// 未勾选或未到货的明细（合格与隔离数量均为 0）本次不提交，勾选了「余量不再到货」的行即使本次为 0 也提交；
// 全部为 0 时在前端直接提示。limits 为各明细待收数量：多送在前端先拦下，服务端锁内仍会重新校验。
export function receiptLines(data: Row, limits?: Record<string, string>): Row {
  const all: Row[] = data.lines || []
  if (limits && !all.some(l => l.selected !== false)) throw new Error('请至少勾选一条本次到货的明细。')
  const lines: Row[] = []
  all.forEach(({ selected, cancel_remainder: cancel, concession_price, concession_reason, ...line }, index) => {
    if (selected === false) return
    if (Number(line.quantity || 0) === 0 && Number(line.pending_quantity || 0) === 0 && cancel !== true) return
    const limit = limits?.[String(line.line)]
    if (limit != null && decimalDifference(limit, String(line.quantity || '0'), String(line.pending_quantity || '0')).startsWith('-')) {
      throw new Error(`第 ${index + 1} 行超过待收 ${quantityText(limit)}：多送部分不能入本单，请联系采购「新建采购」补单后再收。`)
    }
    const cleanLine: Row = {
      ...line,
      ...(cancel === true ? { cancel_remainder: true } : {}),
      ...(concession_price !== undefined && concession_price !== '' && concession_price !== null
        ? { concession_price, concession_reason: concession_reason || '' }
        : {}),
    }
    lines.push(cleanLine)
  })
  if (!lines.length) throw new Error('请至少填写一条到货数量。')
  return { ...data, lines }
}
