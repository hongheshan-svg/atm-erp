import { codeField } from './shared'
import { previewAction } from '../document-preview'
import { all, download, read } from '../api'
import { BUYER_ROLES, can, user } from '../session'
import type { Column, Command, Field, Row } from '../types'
import { C, date, finance, optionalReason, reason, remote, t } from './shared'
import { termLabel } from './payment-terms'
import { money } from '../utils/money'
import { fromScaled, MONEY_SCALE, toScaled } from '../utils/decimal'
import { dateTimeText } from '../utils/datetime'

const kinds: Record<string, string> = { settlement: '业务对账', prepayment: '预付款核准', refund: '退款对账' }
const states: Record<string, string> = { pm_review: '待采购经理复核', draft: '待确认', confirmed: '已确认', void: '已作废' }
const nonOperatingOptions = [
  { value: 'interest', label: '银行结息 / 利息收入' },
  { value: 'loan', label: '银行贷款本息 / 融资往来' },
  { value: 'petty_cash', label: '现金备用金存取' },
  { value: 'staff_advance', label: '员工借款 / 还款 / 代扣往来' },
  { value: 'bank_fee', label: '银行手续费 / 工本费' },
  { value: 'other_misc', label: '其他非经营往来（认证/押金等）' },
]
function guessNonOperatingKind(r: Row): string {
  const hint = `${r.reason || ''} ${r.counterparty || ''}`
  if (/结息|利息/.test(hint)) return 'interest'
  if (/贷款|融资/.test(hint)) return 'loan'
  if (/备用金/.test(hint)) return 'petty_cash'
  if (/手续费|工本费/.test(hint)) return 'bank_fee'
  if (/借款|还款|社保补缴/.test(hint)) return 'staff_advance'
  return 'other_misc'
}
// 银行流水、承兑汇票共用：匹配建议列、列表加载后补取本页建议、多选确认入账。
type SuggestResource = 'bank-records' | 'acceptance-bills'
export const suggestionColumn: Column = { key: 'suggestion', label: '匹配建议', format: r => r.suggestion ? `${r.suggestion.exact ? '✓ ' : ''}${r.suggestion.label}` : '', tip: r => r.suggestion?.basis }
export async function enrichSuggestions(resource: SuggestResource, rows: Row[]): Promise<Row[]> {
  if (!finance()) return rows
  const open = rows.filter(r => !r.void_reason && !r.needs_review && Number(r.remaining_amount) > 0).map(r => r.id)
  if (!open.length) return rows
  const found = await read(`/business/${resource}/suggestions/`, { ids: open.join(',') })
  return rows.map(r => (found[String(r.id)] ? { ...r, suggestion: found[String(r.id)] } : r))
}
export async function confirmSuggestionsCommand(resource: SuggestResource, r: Row): Promise<Command> {
  const path = `/business/${resource}/`, label = resource === 'bank-records' ? '流水' : '票据'
  const dated = (row: Row) => String(row.date || row.trade_date || '')
  // 列出本次可确认的全部建议，默认只勾当前这条；服务端按最新数据重算建议后逐条入账。
  const suggested = (await all(path, { state: 'suggested' })).slice(0, 100) as Row[]
  const found = suggested.length ? await read(`${path}suggestions/`, { ids: suggested.map(row => row.id).join(',') }) : {}
  const of = (row: Row) => (row.id === r.id ? r.suggestion : found[String(row.id)])
  const rows = [r, ...suggested.filter(row => row.id !== r.id)].filter(row => of(row)?.action)
  return {
    title: '确认匹配建议', subject: `${dated(r)} · ${money(r.amount)} · ${r.counterparty}`, path: `${path}confirm-suggestions/`, submitLabel: '确认入账',
    notice: { type: 'info', text: '按系统建议登记收款、匹配已登记收付款或核销已确认对账单；确认时按最新数据重新核对，金额或款项已变化的会跳过并说明原因。可多选一次确认。' },
    fields: [{ key: 'ids', label: `确认的${label}与建议`, type: 'multi', searchableMulti: true, options: rows.map(row => ({ value: row.id, label: `${dated(row)} ${money(row.amount)} ${row.counterparty} → ${of(row).label}` })) }, optionalReason(undefined, '选填；不填按「确认系统匹配建议」记录')],
    initial: { ids: [r.id] },
    successNote: result => result.failed?.length ? `已确认 ${result.count} 条；${result.failed.length} 条未处理：${result.failed.map((item: Row) => item.reason).join('；')}` : `已确认 ${result.count} 条。`,
  }
}
export const enrichRows = async (resource: string, rows: Row[]) => resource === 'bank-records' ? enrichSuggestions(resource, rows) : rows
export const columns: Record<string, Column[]> = {
  reconciliations: [C('code', '对账单号'), C('project_name', '项目'), C('entry_title', '款项'),
    { key: 'kind', label: '类型', format: r => kinds[String(r.kind)] || String(r.kind) },
    { key: 'status', label: '状态', format: r => r.status !== 'void' && !r.valid ? '原业务已变化' : states[String(r.status)] || String(r.status) },
    { key: 'difference', label: '对账差异', format: r => money(r.difference) }, { key: 'approved_amount', label: '核准金额', format: r => money(r.approved_amount) }, { key: 'remaining_amount', label: '剩余额度', format: r => money(r.remaining_amount) }, C('created_by_name', '发起人'), C('pm_reviewed_name', '采购经理复核'), C('confirmed_name', '确认人')],
  // 本公司银行账户：账号对应开户行，流水按账号显示「中国工商银行 基本户 ****0379」。
  'bank-accounts': [C('account', '银行账号'), C('bank_label', '开户银行'), C('alias', '简称 / 用途'), { key: 'opening_balance', label: '期初余额', format: r => r.opening_balance == null ? '未填' : `${money(r.opening_balance, { currency: true })}（${r.opening_date}）` }, C('is_active', '启用')],
  'bank-records': [C('id', '流水ID'), C('date', '银行日期'), { key: 'account', label: '账户', format: r => String(r.account_label || r.account || '') }, C('reference', '流水号 / 导入标识'), C('counterparty', '对方户名'), C('project_name', '项目'), C('amount', '收入 / 支出'), { key: 'remaining_amount', label: '未匹配金额', format: r => money(r.remaining_amount) },
    { key: 'void_reason', label: '状态', format: r => r.void_reason ? '已作废' : r.needs_review ? '待核实户名' : Number(r.remaining_amount) === 0 ? '已核对' : '待认领 / 匹配' },
    suggestionColumn],
}
export const createLabel = (resource: string) => !finance() ? '' : resource === 'bank-records' ? '登记银行到账 / 出账' : resource === 'bank-accounts' ? '新增银行账户' : ''
async function bankOptions() {
  return (await read('/business/bank-accounts/banks/')).map((row: Row) => ({ value: String(row.value), label: String(row.label) }))
}
function bankAccountFields(banks: { value: string; label: string }[], editing: boolean): Field[] {
  return [
    ...(editing ? [] : [{ ...t('account', '银行账号'), hint: '填写完整账号，可含空格；保存时去掉空格。' }]),
    { key: 'bank', label: '开户银行', type: 'select', optional: !editing, options: banks, hint: editing ? '对公账户没有统一卡头，开户行以这里为准。' : '个人银行卡可留空，按卡头（前 6 位）自动识别；对公账户没有统一卡头，请选择开户银行。' },
    { ...t('alias', '简称 / 用途', true), placeholder: '如 基本户、一般户、工资户' },
    { ...t('opening_balance', '期初余额（元）', true), placeholder: '按对账单或网银填写', hint: '填写某一天日终的账户余额；之后导入的流水会在此基础上推算当前余额，现金流预测自动带入。' },
    { key: 'opening_date', label: '余额日期', type: 'date', optional: true, hint: '与期初余额成对填写；当天的流水视为已含在余额中。两项都留空即清除。' },
  ]
}
export async function createCommand(resource: string, projectId?: number): Promise<Command> {
  if (resource === 'bank-accounts') return {
    title: '新增银行账户', path: '/business/bank-accounts/', fields: bankAccountFields(await bankOptions(), false), initial: {},
    notice: { type: 'info', text: '导入银行原始流水时，系统会按文件格式识别开户行并自动登记该账户；这里用于补录尚未导入过流水的账户或修正开户行。' },
  }
  // 已登记的本公司账号作为候选（仍可输入新账号）；新的数字账号登记后自动补一条账户，开户行待补。
  const accounts = finance() ? ((await all('/business/bank-accounts/', { is_active: true })) as Row[]) : []
  const accountField: Field = { ...t('account', '账户标识'), ...(accounts.length ? { suggestions: accounts.map(a => String(a.account)), hint: `已登记：${accounts.map(a => a.label).join('；')}` } : {}) }
  return { title: String(createLabel(resource)), path: '/business/bank-records/', fields: [
    date(), accountField, t('reference', '银行流水号'), t('counterparty', '对方户名'),
    t('amount', '银行金额（收入正数、支出负数）'),
    // 真实发生的银行流水即使属于已结项项目也要能登记，所以这里不按状态过滤。
    remote('project', '已知项目（不确定可留空）', '/business/projects/', { optional: true }), optionalReason(undefined, '选填；不填按「登记银行流水」记录'),
  ], initial: projectId ? { project: projectId } : {}, notice: { type: 'info', text: '按银行实际记录登记，不直接改变项目余额。已登记过收付款的请选择匹配；尚未登记的收入请选择认领，避免重复收款。未知项目的记录保留在全局待认领列表。' } }
}
// 对账可选附件：项目内的合同与结算凭证，加上销售单、采购单上的附件（单据附件只能是合同或其他）。
// 按分类分别读取，图纸、交付验收等不相关附件不再整批下载；合并后按服务端默认的新上传在前排序。
async function reconciliationDocuments(project: unknown) {
  const groups = await Promise.all(['contract', 'receipt', 'other'].map(category => all('/business/documents/', { project, category })))
  return groups.flat().filter(d => d.sale || d.purchase || ['contract', 'receipt'].includes(d.category)).sort((a, b) => Number(b.id) - Number(a.id))
}
// 月结采购以采购对账并经采购经理复核为准：结算付款只能在采购完成月度对账并由采购经理复核后，由财务在同一页确认。
export const monthlyCheckText = '该采购单账期为月结：请采购先在「供应商月度对账」核对收货、退货并经采购经理复核通过，再由财务「确认月度对账」后付款。'
export const monthlyCheckLink = { label: '前往供应商月度对账', path: '/purchases?section=monthly' }
export async function reconciliationCommand(entry: Row, prepayment = false): Promise<Command> {
  if (!prepayment && entry.monthly_settled && Number(entry.balance) > 0) return {
    title: '生成对账单', path: '/business/reconciliations/', subject: entry.title || `款项 ${entry.id}`, fields: [], blocked: monthlyCheckText, links: [monthlyCheckLink],
  }
  const docs = Array.isArray(entry.documents) ? entry.documents : await reconciliationDocuments(entry.project)
  const kind = prepayment ? 'prepayment' : Number(entry.balance) < 0 ? 'refund' : 'settlement'
  const isSupplier = Boolean(entry.purchase)
  const noticeText = prepayment
    ? '供应商预付款必须填写合同依据。采购员发起后须先经采购经理复核，再由项目经理或总经理核准；采购经理本人发起直接进入经理核准。未收货部分不能通过普通对账付款。'
    : isSupplier
      ? '保存原业务快照供核对。采购员发起后须先经采购经理复核，再流转至财务确认；采购经理本人发起直接进入财务确认。普通采购付款额度受已收货净额约束；差异须回到原业务纠正。'
      : '保存原业务快照供核对。差异须回到原业务纠正。生成后仍需财务确认。'
  return { title: prepayment ? '申请预付款核准' : '生成对账单', path: '/business/reconciliations/', draftScope: `entry:${entry.id}:${kind}`, subject: entry.title || `款项 ${entry.id}`,
    fields: [codeField('对账单号'), t('counterparty_balance', '对方确认余额（待退款填负数）'), t('approved_amount', '本次申请额度（元）'),
      { key: 'basis', label: '合同编号及付款条款依据', optional: !prepayment },
      { key: 'document', label: '对账或合同附件', type: 'select', upload: { context: { project: entry.project }, category: 'receipt' }, optional: true, options: docs.map((d: Row) => ({ value: d.id, label: d.original_name })) }, optionalReason(undefined, '选填；不填按「发起对账」记录')],
    initial: { counterparty_balance: String(entry.balance), approved_amount: String(entry.balance).replace(/^-/, '') },
    prepare: data => ({ ...data, entry: entry.id, kind }), notice: { type: 'info', text: noticeText } }
}
// 未被认领、匹配、退回占用的流水才能调整归属项目（与作废误录同一口径）。
const untouched = (r: Row) => !r.void_reason && Number(r.remaining_amount) === Math.abs(Number(r.amount))
export function actionNames(resource: string, r: Row): string[] {
  if (resource === 'bank-accounts') return finance() ? ['编辑'] : []
  if (resource === 'reconciliations') return ['查看对账明细',
    ...(r.status === 'pm_review' && r.valid && can(['purchase_manager']) ? ['采购经理复核通过', '退回对账'] : []),
    ...(r.status === 'pm_review' && !can(['purchase_manager']) && r.created_by != null && r.created_by === user.value?.id && can([...BUYER_ROLES]) ? ['撤回对账'] : []),
    ...(r.status === 'draft' && r.valid && (r.kind === 'prepayment' ? can(['general_manager', 'manager']) : can(['finance'])) ? ['确认对账'] : []),
    ...(r.status !== 'void' && r.status !== 'pm_review' && finance() ? ['作废对账'] : [])]
  if (!finance()) return []
  return ['查看银行明细', ...(r.suggestion?.action ? ['确认匹配建议'] : []), ...(untouched(r) ? ['调整归属项目'] : []), ...(!r.void_reason ? [
    ...(r.needs_review ? ['核实对方户名'] : []),
    ...(!r.needs_review && Number(r.remaining_amount) > 0 ? [
      ...(Number(r.amount) > 0 ? ['认领到账', '关联未认领款退回'] : ['按原 PO 付款核销', '批量核销多笔应付', '核销月度工资', '核销公司费用']),
      ...(!r.project ? ['内部账户互转', '非经营 / 往来核销'] : []),
      '匹配已有收付款',
    ] : []),
    ...(Number(r.amount) > 0 && (r.returns || []).some((m: Row) => (!m.kind || m.kind === 'return') && !m.reversal_of && !m.reversal__id) ? ['撤销退回关联'] : []),
    ...((r.returns || []).some((m: Row) => m.kind === 'transfer' && !m.reversal_of && !m.reversal__id) ? ['撤销内部互转'] : []),
    ...(r.matches.some((m: Row) => !m.reversal_of && !m.reversal__id) ? ['撤销银行匹配'] : []),
    ...(Number(r.remaining_amount) === Math.abs(Number(r.amount)) ? ['作废误录银行记录'] : []),
  ] : [])]
}
export async function actionCommand(resource: string, r: Row, name: string): Promise<Command> {
  if (resource === 'bank-accounts') return {
    title: '编辑银行账户', subject: String(r.account), path: `/business/bank-accounts/${r.id}/`, method: 'patch',
    fields: [...bankAccountFields(await bankOptions(), true), { key: 'is_active', label: '启用', type: 'boolean' }],
    initial: { bank: r.bank || '', alias: r.alias || '', is_active: r.is_active !== false, opening_balance: r.opening_balance ?? '', opening_date: r.opening_date ?? '' },
  }
  if (name === '确认匹配建议') return confirmSuggestionsCommand('bank-records', r)
  if (name === '调整归属项目') return {
    title: name, subject: `${r.date} · ${money(r.amount)} · ${r.counterparty}`, path: `/business/bank-records/${r.id}/set-project/`,
    notice: { type: 'info', text: '系统按户名自动标的项目或登记时选错的项目可在这里改掉；清空后回到全局待认领。已认领或匹配的流水请先撤销匹配。' },
    fields: [remote('project', '归属项目（留空表示清空）', '/business/projects/', { optional: true }), optionalReason(undefined, '选填；不填按「调整归属项目」记录')],
    initial: { project: r.project || '' },
    prepare: (data: Row) => ({ project: data.project || null, ...(data.reason ? { reason: data.reason } : {}) }),
  }
  if (name === '查看银行明细' && r.source?.file) {
    const command = await actionCommand(resource, { ...r, source: undefined }, name)
    command.fields.unshift({ key: 'sourceFacts', label: '原始银行凭据', type: 'rows', fields: [t('label', '字段'), t('value', '内容')] })
    command.initial = { ...command.initial, sourceFacts: Object.entries({ 文件: r.source.file, 原文件行号: r.source.row, 银行原始编号: r.source.original_reference, 原始户名: r.source.counterparty || '原文件未提供', 对方账号: r.source.counterparty_account, 交易时间: r.source.timestamp, 银行余额: r.source.balance }).map(([label, value]) => ({ label, value })) }
    return command
  }
  if (name === '采购经理复核通过') {
    const next = r.kind === 'prepayment' ? '项目经理或总经理核准' : '财务确认'
    return {
      title: name, subject: r.code, path: `/business/reconciliations/${r.id}/pm-review/`, submitLabel: '复核通过',
      fields: [optionalReason('复核意见', '选填；不填按「采购经理复核通过」记录')],
      notice: { type: 'info', text: `请核对供应商余额、收退货及合同依据。复核通过后，本对账单将流转至${next}。` },
    }
  }
  if (name === '退回对账' || name === '撤回对账') {
    return {
      title: name, subject: r.code, path: `/business/reconciliations/${r.id}/void/`,
      fields: [{ ...reason, label: name === '退回对账' ? '退回原因' : '撤回原因' }],
      notice: { type: 'warning', text: name === '退回对账' ? '退回后本对账单作废留痕，须由采购重新核对后发起。' : '撤回后本对账单作废留痕，可重新发起。' },
    }
  }
  if (name === '确认对账') {
    // 服务端对预付款核准做申请人分离：生成人本人不可确认，须由其他项目经理或总经理确认。前端仅提前提示。
    const own = r.kind === 'prepayment' && r.created_by != null && r.created_by === user.value?.id
    const check = '确认前请查看对账明细并核对对方余额、合同、收退货及原收付款。服务端将重新检查源数据和额度。'
    return { title: name, path: `/business/reconciliations/${r.id}/confirm/`,
      fields: [optionalReason(undefined, '选填；不填按「确认对账」记录')],
      ...(own ? { blocked: '本对账单由你生成，须由其他项目经理或总经理确认。' } : {}),
      notice: { type: 'info', text: check } }
  }
  if (name === '作废对账') return { title: name, path: `/business/reconciliations/${r.id}/void/`, fields: [reason], notice: { type: 'info', text: '保留原对账及已关联流水，未使用额度立即失效。' } }
  if (name === '查看对账明细') {
    const d = await read(`/business/reconciliations/${r.id}/`), s = d.snapshot
    const facts = [
      ['项目', s.project.name], ['款项', s.entry.title], ['原金额', s.entry.amount], ['冲减', s.entry.credit_amount],
      ['原已结算', s.paid], ['系统余额', s.balance], ['对方余额', d.counterparty_balance], ['差异', d.difference],
      ['当时可结算额度', s.eligible], ['申请额度', d.approved_amount], ['剩余额度', d.remaining_amount], ['合同依据', d.basis],
      ['发起人', d.created_by_name],
      ...(d.pm_reviewed_name ? [['采购经理复核人', d.pm_reviewed_name], ['采购经理复核时间', dateTimeText(d.pm_reviewed_at, '')], ['采购经理复核意见', d.pm_review_note]] : []),
      ['确认人', d.confirmed_name], ['确认时间', dateTimeText(d.confirmed_at, '')], ['作废原因', d.void_reason],
      ...(s.monthly ? [['对账月份', s.monthly.month], ['月期初', s.monthly.opening], ['月收货', s.monthly.received], ['月退货', s.monthly.returned], ['月净付款', s.monthly.paid], ['月期末', s.monthly.closing]] : []),
      ...(s.purchase ? [['采购单', s.purchase.code], ['供应商', s.purchase.supplier], ['采购账期', termLabel(s.purchase)], ['收货净额', s.received_net]] : []),
      // 三单对照（采购、收货、发票、已付）：按公司规则提示或限制结算付款。
      ...(s.invoice_match && s.invoice_match.mode !== 'off' ? [['三单对照', `采购 ${s.invoice_match.ordered} / 收货 ${s.invoice_match.received} / 发票 ${s.invoice_match.invoiced} / 已付 ${s.invoice_match.paid}（${s.invoice_match.mode_label}）`], ...((s.invoice_match.warnings || []) as string[]).map(text => ['发票核对', text])] : []),
      ...(s.contract ? [['合同编号', s.contract.contract_number || ''], ['现行合同金额', s.contract.amount]] : []),
    ].map(([label, value]) => ({ label, value }))
    // 待采购经理复核、或预付款核准只有项目经理或总经理能确认时，在明细顶部说明原因。
    const confirmNote = d.status === 'pm_review' && d.valid
      ? '待采购经理复核通过后，再流转至财务确认 / 经理核准'
      : d.kind === 'prepayment' && d.status === 'draft' && d.valid && !can(['general_manager', 'manager'])
        ? '预付款对账须由项目经理或总经理确认'
        : ''
    return { title: name, path: '', readonly: true, initial: { confirm_note: confirmNote, facts, lines: s.lines || [], payments: s.payments, deliveries: s.deliveries || [] },
      fields: [
        ...(confirmNote ? [{ key: 'confirm_note', label: '确认要求', readonly: true, displayOnly: true }] : []),
        { key: 'facts', label: '对账依据与差异', type: 'rows', fields: [t('label', '项目'), t('value', '内容')] },
        { key: 'lines', label: '采购明细快照', type: 'rows', fields: [t('item__name', '物料'), t('quantity', '采购数量'), t('unit_price', '单价'), t('received_quantity', '已收'), t('returned_quantity', '已退'), t('cancelled_quantity', '取消'), t('pending_quantity', '隔离')] },
        { key: 'payments', label: '原资金流水', type: 'rows', fields: [t('id', '流水ID'), t('amount', '金额'), t('reversal_of', '冲销原记录')] },
        { key: 'deliveries', label: '交付快照', type: 'rows', fields: [t('code', '批次'), t('quantity', '数量'), t('accepted_date', '验收日期')] },
      ], notice: { type: d.valid ? 'info' : 'warning', text: d.valid ? '以下为生成时的原业务快照。确认后的分次收付消耗额度；其他业务变化需重新核对。' : '原业务已变化或此对账单已作废，不能用于新的付款。' },
      actions: d.document ? [previewAction(d.document, '对账附件'), { label: '下载对账附件', run: async () => { const doc = await read(`/business/documents/${d.document}/`); await download(doc.download_url, doc.original_name) } }] : [] }
  }
  const path = `/business/bank-records/${r.id}/`
  if (name === '核实对方户名') return { title: name, path: path + 'review/', fields: [t('counterparty', '核实后的对方户名'), optionalReason(undefined, '选填，如回单编号；不填按「核实户名」记录')], notice: { type: 'info', text: '根据银行回单核实真实户名并填写依据。原始文件内容仍保留在银行明细，核实操作记录审计日志，不自动核销。' } }
  if (name === '关联未认领款退回') {
    // 退回必须同账户、同户名，直接按这两个条件查；方向和未匹配余额是计算值，留在前端判断。
    const banks = await all('/business/bank-records/', { account: r.account, counterparty: r.counterparty })
    return { title: name, path: path + 'return-unclaimed/', fields: [{ key: 'returned', label: '实际退回的银行支出', type: 'select', options: banks.filter(b => !b.void_reason && Number(b.amount) < 0 && Number(b.remaining_amount) > 0).map(b => ({ value: b.id, label: `${b.reference} · ${b.date} · 可匹配 ${money(b.remaining_amount)}` })) }, t('amount', '退回金额（元）'), reason], initial: { amount: r.remaining_amount }, notice: { type: 'info', text: '用于错汇、多汇的未认领部分。先登记真实银行支出，再关联原收入；不会虚增合同、费用或项目收付款。' } }
  }
  if (name === '撤销退回关联') return { title: name, path: path + 'reverse-return/', fields: [{ key: 'offset', label: '原退回关联', type: 'select', options: (r.returns || []).filter((m: Row) => (!m.kind || m.kind === 'return') && !m.reversal_of && !m.reversal__id).map((m: Row) => ({ value: m.id, label: `${m.id} · 银行支出 ${m.returned_id} · ${money(m.amount)}` })) }, reason] }
  if (name === '内部账户互转') {
    const banks = await all('/business/bank-records/')
    const targetAmt = Number(r.remaining_amount)
    const targetDay = Date.parse(String(r.date || '')) || 0
    const candidates = banks
      .filter(b => !b.void_reason && !b.needs_review && !b.project && b.account !== r.account && Number(b.remaining_amount) > 0 && Number(b.amount) * Number(r.amount) < 0)
      .sort((a, b) => {
        const aExact = Number(a.remaining_amount) === targetAmt ? 0 : 1
        const bExact = Number(b.remaining_amount) === targetAmt ? 0 : 1
        if (aExact !== bExact) return aExact - bExact
        const aDiff = Math.abs((Date.parse(String(a.date || '')) || 0) - targetDay)
        const bDiff = Math.abs((Date.parse(String(b.date || '')) || 0) - targetDay)
        return aDiff - bDiff
      })
    return {
      title: '内部账户互转核销',
      subject: `${r.account} · ${r.date} · 待匹配 ¥${money(r.remaining_amount)}`,
      path: path + 'internal-transfer/',
      blocked: candidates.length ? undefined : '当前没有可配对的其他账户反向待匹配银行流水；请先导入或登记另一银行的对应流水。',
      fields: [
        { key: 'counterpart', label: '对应另一账户银行流水（按金额与日期优先排序）', type: 'select', options: candidates.map(b => ({ value: b.id, label: `${b.date} · ${b.account} · ${Number(b.amount) > 0 ? '收入' : '支出'} ¥${money(String(b.amount).replace(/^-/, ''))}（待匹配 ¥${money(b.remaining_amount)}）· ${b.counterparty}` })) },
        t('amount', '互转金额（元）'),
        optionalReason(undefined, '选填；不填按「内部账户互转核销」记录'),
      ],
      initial: { amount: r.remaining_amount },
      notice: { type: 'info', text: '用于公司不同银行账户之间的一出一入资金调拨成对抵消，不计入项目收入或公司费用；提交后两笔流水同步扣减待匹配余额。' },
    }
  }
  if (name === '撤销内部互转') return { title: name, path: path + 'reverse-transfer/', fields: [{ key: 'offset', label: '原内部互转关联', type: 'select', options: (r.returns || []).filter((m: Row) => m.kind === 'transfer' && !m.reversal_of && !m.reversal__id).map((m: Row) => ({ value: m.id, label: `${m.id} · 收入 #${m.source_id} ↔ 支出 #${m.returned_id} · ¥${money(m.amount)}` })) }, reason], notice: { type: 'info', text: '撤销后将恢复两笔银行流水的待匹配余额，原互转记录保留在审计历史中。' } }
  if (name === '非经营 / 往来核销') {
    return {
      title: '非经营 / 往来款核销',
      subject: `${r.counterparty || ''} · ${Number(r.amount) > 0 ? '收入' : '支出'} · 待匹配 ¥${money(r.remaining_amount)}`,
      path: path + 'match-non-operating/',
      fields: [
        { key: 'kind', label: '往来分类', type: 'select', options: nonOperatingOptions },
        t('amount', '本次核销金额（元）'),
        optionalReason(undefined, '选填；如银行回单说明或往来事由'),
      ],
      initial: { kind: guessNonOperatingKind(r), amount: r.remaining_amount },
      notice: { type: 'info', text: '用于银行结息、贷款本息、现金备用金存取、员工个人借还/社保代扣、银行小额手续费、网银认证等非项目款项，不虚增项目营收或公司运营费用；后续可通过「撤销银行匹配」撤销。' },
    }
  }
  if (name === '查看银行明细') return { title: name, path: '', readonly: true, initial: { ...r, lines: r.matches }, fields: [t('reference', '银行流水号'), t('counterparty', '对方户名'), t('amount', '银行金额'), t('remaining_amount', '未匹配金额'), t('reason', '说明'), t('void_reason', '作废原因'), { key: 'lines', label: '匹配与撤销历史', type: 'rows', fields: [t('id', '记录ID'), t('payment_id', '收付流水ID'), t('payment__entry__title', '核销去向'), t('amount', '匹配金额'), t('reason', '原因'), t('reversal_of', '撤销原匹配')] }, { key: 'returns', label: '退回与内部互转历史', type: 'rows', fields: [t('id', '记录ID'), t('kind_label', '类型'), t('source_id', '收入流水ID'), t('returned_id', '支出流水ID'), t('amount', '抵消金额'), t('reason', '原因'), t('reversal_of', '撤销原关联')] }] }
  if (name === '作废误录银行记录') return { title: name, path: path + 'void/', fields: [reason] }
  if (name === '撤销银行匹配') return { title: name, path: path + 'unmatch/', fields: [{ key: 'match', label: '原匹配', type: 'select', options: r.matches.filter((m: Row) => !m.reversal_of && !m.reversal__id).map((m: Row) => ({ value: m.id, label: `${m.payment_id ? `流水 ${m.payment_id}` : (m.payment__entry__title || '非款项核销')} · ${money(m.amount)}` })) }, reason], notice: { type: 'info', text: '仅撤销银行匹配并保留历史，不冲销原收付款、工资或公司费用。' } }
  if (name === '批量核销多笔应付' || name === '按原 PO 付款核销') {
    const recs = await all('/business/reconciliations/', {
      status: 'confirmed',
      ...(r.project ? { entry__project: r.project } : {}),
    })
    const eligible = recs.filter(s => s.valid && Number(s.remaining_amount) > 0 && s.kind !== 'refund')
    if (name === '按原 PO 付款核销') {
      const groups = new Map<string, Row[]>()
      for (const rec of eligible) {
        if (!rec.original_po || rec.kind !== 'settlement') continue
        const parts = groups.get(rec.original_po) || []
        parts.push(rec)
        groups.set(rec.original_po, parts)
      }
      const total = (parts: Row[]) => parts.reduce((sum, part) => sum + (toScaled(part.remaining_amount, MONEY_SCALE) ?? 0n), 0n)
      return {
        title: name, subject: `${r.counterparty || ''} · 银行支出剩余 ¥${money(r.remaining_amount)}`,
        path: path + 'batch-match/', submitLabel: '按已确认余额付款并核销',
        blocked: groups.size ? undefined : '没有可用的已确认采购应付，请先完成供应商对账和财务确认。',
        notice: { type: 'info', text: '一次核销所选原 PO 下列出的全部已确认结算余额。请核对供应商、项目和金额。部分付款请用“批量核销多笔应付”。' },
        fields: [
          { key: 'original_po', label: '原 PO / 供应商 / 本次核销金额 / 项目', type: 'select', searchable: true, placeholder: '搜索原 PO、供应商或项目',
            options: [...groups].map(([value, parts]) => ({
              value, label: `${value} · ${parts[0]!.supplier_name} · ¥${fromScaled(total(parts), MONEY_SCALE)} · ${parts.map(p => p.project_name + ' ¥' + money(p.remaining_amount)).join('、')}`,
            })) },
          optionalReason(undefined, '选填，记录本笔银行支出核销依据'),
        ],
        prepare: data => {
          const parts = groups.get(data.original_po) || []
          if (!parts.length) throw new Error('请选择原 PO。')
          if (total(parts) > (toScaled(r.remaining_amount, MONEY_SCALE) ?? 0n)) throw new Error('核销总额超过银行支出余额，请用“批量核销多笔应付”分配部分付款。')
          return { ...data, items: parts.map(part => ({ reconciliation: part.id, amount: part.remaining_amount })) }
        },
      }
    }
    return {
      title: '汇总出账批量核销多笔应付',
      subject: `${r.counterparty || ''} · 待匹配 ¥${money(r.remaining_amount)}`,
      path: path + 'batch-match/',
      submitLabel: '确认批量付款并核销',
      blocked: eligible.length ? undefined : '当前没有可用的已确认应付对账单；请先在「付款与退款对账」或「供应商月度对账」中确认对账单。',
      notice: {
        type: 'info',
        text: `本笔银行出账剩余可匹配 ¥${money(r.remaining_amount)}。仅填写本次需要核销的应付对账单金额（留空或填 0 的行不核销）；提交后在同一事务内自动生成多笔银行付款流水并全部核销至本条银行记录。`,
      },
      fields: [
        {
          key: 'items',
          label: '已确认应付对账单（填写本次核销金额，留空不选）',
          type: 'rows',
          readonly: true,
          compact: true,
          fields: [
            { key: 'reconciliation', label: 'ID', hidden: true },
            { key: 'label', label: '对账单 / 项目 / 款项', readonly: true, displayOnly: true },
            { key: 'remaining', label: '可核销额度', readonly: true, displayOnly: true },
            { key: 'amount', label: '本次核销金额（元）', optional: true, placeholder: '留空不核销' },
          ],
        },
        optionalReason(undefined, '选填；不填按「批量核销银行流水」记录'),
      ],
      initial: {
        items: eligible.map(s => ({
          reconciliation: s.id,
          label: `${s.original_po || ''} · ${s.code} · ${s.project_name || ''} · ${s.entry_title || ''}`,
          remaining: money(s.remaining_amount),
          amount: '',
        })),
      },
      prepare: data => {
        const picked = ((data.items || []) as Row[]).filter(row => Number(row.amount || 0) > 0)
        if (!picked.length) throw new Error('请至少在一行填写大于 0 的本次核销金额。')
        return {
          items: picked.map(row => ({ reconciliation: row.reconciliation, amount: String(row.amount).trim() })),
          ...(data.reason ? { reason: data.reason } : {}),
        }
      },
    }
  }
  if (name === '核销月度工资') {
    const res = await read('/business/hr-payroll/', { scope: 'paid' })
    // 每张已发工资表可分别核销实发工资代发，以及社保、公积金、个税代缴（单位加个人合计）。
    const options = ((res?.results || []) as Row[]).flatMap(p => [
      ...(Number(p.bank_unmatched) > 0 ? [{ value: `${p.id}:`, label: `${p.month} 实发工资（合计 ¥${money(p.net_total)} · 待核销 ¥${money(p.bank_unmatched)}）` }] : []),
      ...Object.entries((p.remittances || {}) as Record<string, Row>)
        .filter(([, part]) => Number(part.unmatched) > 0)
        .map(([key, part]) => ({ value: `${p.id}:${key}`, label: `${p.month} ${part.label}代缴（单位加个人 ¥${money(part.total)} · 待核销 ¥${money(part.unmatched)}）` })),
    ])
    return {
      title: '核销月度工资代发 / 代缴',
      path: path + 'match-payroll/',
      fields: [
        { key: 'target', label: '工资表及核销内容', type: 'select', options },
        t('amount', '本次核销金额（元）'),
        optionalReason(undefined, '选填；不填按「核销月度工资代发」或「核销社保 / 公积金 / 个税代缴」记录'),
      ],
      initial: { amount: r.remaining_amount },
      prepare: ({ target, ...data }) => {
        const [period, part] = String(target || '').split(':')
        return { ...data, payroll_period: Number(period) || target, part: part || '' }
      },
      notice: { type: 'info', text: '仅可核销已批准发放的月度工资表；社保、公积金按单位加个人合计核销。不重复生成项目收付款流水。' },
    }
  }
  if (name === '核销公司费用') {
    const list = (await all('/business/company-expenses/')).filter(e => !e.cancelled && Number(e.bank_unmatched) > 0)
    return {
      title: '核销公司日常费用',
      path: path + 'match-company-expense/',
      fields: [
        { key: 'company_expense', label: '待核销公司费用', type: 'select', options: list.map(e => ({ value: e.id, label: `${e.date} · ${e.title}（待核销 ¥${money(e.bank_unmatched)}）` })) },
        t('amount', '本次核销金额（元）'),
        optionalReason(undefined, '选填；不填按「核销公司费用」记录'),
      ],
      initial: { amount: r.remaining_amount },
      notice: { type: 'info', text: '用于房租、水电、软件订阅、日常报销等公司级非项目银行出账核销。' },
    }
  }
  if (name === '匹配已有收付款') {
    // 能匹配的一定是同账户的银行结算流水；未指定项目时若不下推就要拉全量收付流水。
    const payments = await all('/business/payments/', { method: 'bank', account: r.account, ...(r.project ? { entry__project: r.project } : {}) })
    return { title: name, path: path + 'match/', fields: [{ key: 'payment', label: '已有收付款流水', type: 'select', options: payments.filter(p => !p.reversal_of && !p.reversed_by && !p.bank_matched && Number(p.cash_amount) * Number(r.amount) > 0 && Math.abs(Number(p.amount)) <= Number(r.remaining_amount)).map(p => ({ value: p.id, label: `${p.id} · ${p.entry_title} · ${money(p.amount)} · ${p.date}` })) }, optionalReason(undefined, '选填；不填按「匹配银行流水」记录')], notice: { type: 'info', text: '按账户、方向和金额核对已有记录，匹配不会新增收付款。若列表为空，请检查原记录的银行方式和账户。' } }
  }
  // 只有未结清的款项能被认领；不带 unsettled 时未指定项目就会拉出历史上全部款项。
  const entries = await all('/business/entries/', { unsettled: 'true', ...(r.project ? { project: r.project } : {}) })
  const statements = await all('/business/reconciliations/', {
    status: 'confirmed',
    kind: 'refund',
    ...(r.project ? { entry__project: r.project } : {}),
  })
  return { title: name, path: path + 'allocate/', fields: [
    { key: 'entry', label: '认领款项', type: 'select', options: entries.filter(e => e.kind === 'receivable' ? Number(e.balance) > 0 : Number(e.balance) < 0).map(e => ({ value: e.id, label: `${e.project_name} · ${e.title} · 待结 ${money(e.balance)}` })) },
    t('amount', '认领金额（元）'), { key: 'reconciliation', label: '供应商退款对账（客户收款可不选）', type: 'select', optional: true, options: statements.filter(s => s.valid && Number(s.remaining_amount) > 0).map(s => ({ value: s.id, label: `${s.code} · ${s.entry_title} · ${money(s.remaining_amount)}` })) }, optionalReason(undefined, '选填；不填按「认领银行流水」记录'),
  ], initial: { amount: r.remaining_amount }, notice: { type: 'info', text: '认领会登记收款并匹配本条银行记录。已经登记的款项请使用“匹配已有收付款”，避免重复入账。供应商退款仍需有效退款对账。' } }
}
