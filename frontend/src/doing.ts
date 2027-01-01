import type { RouteLocationRaw } from 'vue-router'
import { read, write } from './api'
import { actionCommand, actionNames, createCommand, createLabel, endpoint } from './business'
import { options as labelled } from './catalog'
import { applicableFields, defaults } from './forms'
import { bomCommand } from './modules/bom'
import type { Command, Field, Row } from './types'
import { requestKey } from './utils/request'

// 小岗办事：一句话 → 找到单据 → 打开系统原有的表单并填好 → 本人核对后提交。
// 能不能办由 actionNames / createLabel 按本人岗位和单据状态决定，和列表上看到的按钮一致；这里不另设规则。
export const NEW: Record<string, string[]> = {
  sales: ['新建销售'], projects: ['新建项目'], tasks: ['新建任务'], purchases: ['新建采购'], stocks: ['期初入库'], entries: ['登记费用'],
  items: ['新增物料'], partners: ['新增往来单位'], users: ['新增用户'],
}
export const DOING: Record<string, { title: string; names: string[] }> = {
  sales: { title: '销售单', names: ['查看明细', '打印报价单', '编辑销售', '报价', '签约', '取消销售', '送货单', '交付与回款', '变更记录', '关联单据', '补充协议记录', '修改需求说明', '签订补充协议', '转交负责人', '更正合同', '调整工期', '工期调整记录', '撤销签约', '附件'] },
  projects: { title: '项目', names: ['编辑项目', '修改项目号', '关联待签销售单', '解除待签关联', '发货', '结项', '取消项目', '重新打开', '登记售后', '接续历史质保', '维护 BOM'] },
  tasks: { title: '任务', names: ['开始任务', '完成任务', '登记工时', '改计划日期', '重新分配', '编辑任务', '取消任务', '重开任务', '更正开始日期', '补录开始日期', '更正完成日期', '补录完成日期', '删除任务', '查看工时'] },
  deliveries: { title: '发货记录', names: ['验收', '更正发货日期', '撤销验收', '撤销发货', '取消全部发完', '维护交付资料', '查看配套清单', '送货单', '打印发货/验收单', '整改与遗留清单'] },
  time: { title: '工时记录', names: ['更正工时'] },
  bom: { title: 'BOM 行', names: ['修改此行', '升版', '替换物料', '移除'] },
  purchases: { title: '采购单', names: ['查看明细', '修改采购', '提交采购', '批准采购', '退回修改', '收货', '作废采购', '申请修改', '处理修改申请', '查看修改申请', '更新到货计划', '变更单价', '补充说明', '变更原因', '取消未收余量', '整单取消未收余量', '隔离品合格入库', '隔离品退回供应商', '申请反审入库', '申请整单反审', '处理反审申请', '查看反审申请', '反审入库', '反审', '确认换版改单', '发起供应商对账', '申请预付款核准', '补关联 BOM', '关联售后任务', '登记采购质保', '处理采购质保', '质保记录', '修改合同信息', '预览采购合同', '打印入库单', '下载图纸包', '关联单据', '处理记录', '附件'] },
  stocks: { title: '库存', names: ['领料', '盘点', '批准挪用'] },
  moves: { title: '出入库流水', names: ['退料', '采购退货', '撤销采购退货', '反审入库'] },
  'issue-slips': { title: '领料单', names: ['查看 / 打印', '反审领料单', '重新领料'] },
  entries: { title: '应收应付', names: ['登记收付款', '查看收付流水', '查看到期明细', '申请预付款核准', '生成对账单', '调整到期日', '退款', '取消费用'] },
  payments: { title: '收付款流水', names: ['查看凭证', '预览凭证', '下载凭证', '补录凭证', '冲销付款'] },
  reconciliations: { title: '对账单', names: ['查看对账明细', '采购经理复核通过', '退回对账', '撤回对账', '确认对账', '作废对账'] },
  'bank-accounts': { title: '银行账户', names: ['编辑'] },
  'bank-records': { title: '银行流水', names: ['查看银行明细', '确认匹配建议', '匹配已有收付款', '认领到账', '调整归属项目', '核实对方户名', '关联未认领款退回', '按原 PO 付款核销', '批量核销多笔应付', '核销月度工资', '核销公司费用', '内部账户互转', '非经营 / 往来核销', '撤销退回关联', '撤销内部互转', '撤销银行匹配', '作废误录银行记录'] },
  'acceptance-bills': { title: '承兑票据', names: ['查看票据明细', '关联到期兑付', '登记背书', '关联已有背书', '确认匹配建议', '匹配已有收付款', '认领到账', '调整归属项目', '批量核销多笔应付', '撤销票据核销', '作废误录票据'] },
  items: { title: '物料', names: ['编辑', '版本记录', '图纸附件'] },
  partners: { title: '客户 / 供应商', names: ['编辑'] },
  users: { title: '用户', names: ['编辑', '解除登录锁定'] },
  company: { title: '公司资料', names: ['编辑', '应用项目规范', '锁账与重开'] },
  codes: { title: '编号规则', names: ['编辑'] },
  documents: { title: '附件', names: ['预览附件', '下载', '删除附件'] },
}
// 这些操作本来就是一个页面，不是表单。
const PAGES: Record<string, (row: Row) => RouteLocationRaw> = {
  'purchases:预览采购合同': row => `/purchases/${row.id}/contract`,
  'purchases:打印入库单': row => `/purchases/${row.id}/receipt-print`,
  'sales:打印报价单': row => `/sales/${row.id}/quote-print`,
  'sales:送货单': row => ({ path: '/sales', query: { section: 'delivery-notes', delivery: row.code } }),
  'deliveries:送货单': row => `/projects/delivery-notes/${row.id}`,
  'deliveries:打印发货/验收单': row => `/projects/deliveries/${row.id}/print`,
}
// 要在列表里看的（附件、下载、工时明细、整改清单）：打开列表并定位到这条。
const IN_LIST = new Set(['附件', '图纸附件', '下载图纸包', '查看工时', '整改与遗留清单', '查看 / 打印', '预览附件', '下载', '预览凭证', '下载凭证'])
const HOMES: Record<string, string> = {
  tasks: 'projects', deliveries: 'projects', time: 'projects', stocks: 'inventory', moves: 'inventory', 'issue-slips': 'inventory', items: 'masterdata', partners: 'masterdata',
  entries: 'finance', payments: 'finance', reconciliations: 'finance', 'bank-accounts': 'finance', 'bank-records': 'finance', 'acceptance-bills': 'finance',
  users: 'settings', company: 'settings', codes: 'settings',
}
const SECTIONS: Record<string, string> = { 'bank-records': 'bank', 'bank-accounts': 'bank', 'acceptance-bills': 'bills', 'issue-slips': 'slips' }
export function whereIs(resource: string, row: Row): RouteLocationRaw {
  if (['projects', 'deliveries', 'documents', 'bom'].includes(resource)) return `/projects/${resource === 'projects' ? row.id : row.project}`
  return { path: `/${HOMES[resource] || resource}`, query: { section: SECTIONS[resource] || resource, resource, focus: String(row.id), project: String(row.project || 'all') } }
}
export const nameOf = (row: Row) => [row.code, row.title || row.item_name || row.name || row.reference || row.counterparty || row.supplier_name || row.customer_name || row.username, row.project_name].filter(Boolean).slice(0, 3).join(' · ') || `记录 ${row.id}`

export type Choice = { label: string; run: () => Promise<Step> }
export type Step = { text: string; command?: Command; to?: RouteLocationRaw; choices?: Choice[] }
// 公司自己的叫法会由服务端记住（services/chat/terms.py）；只有这三类按名称对应的才记。
const NAMED = new Set(['/business/projects/', '/business/items/', '/business/partners/'])
const learn = (path: string, phrase: string, id: unknown) => {
  if (NAMED.has(path) && phrase.trim().length > 1 && Number.isInteger(Number(id)) && Number(id) > 0) void write('/business/assistant/terms/', { path, phrase, id: Number(id) }, requestKey()).catch(() => { /* 没记住不影响办事 */ })
}
let known: Record<string, number> = {}
type Plain = { path?: string; key: string; label: string; type: string; hint?: string; options?: string[]; lines?: string[]; fields?: Plain[] }
const ask = async (text: string, title: string, fields: Plain[]): Promise<Row> => {
  const result = await write('/business/assistant/fill/', { text, title, fields }, requestKey())
  known = { ...known, ...result.known }
  return result.values || {}
}
const listOf = (result: Row | Row[]): Row[] => Array.isArray(result) ? result : result.results || []
const same = (a: unknown, b: string) => String(a ?? '').trim().toLowerCase() === b.trim().toLowerCase()

/** 对应到唯一一条记录；名称或编号完全相同的优先，说不准返回 undefined。 */
async function only(path: string, phrase: string, params: Row = {}, accept?: (row: Row) => boolean): Promise<Row | undefined> {
  const target = known[`${path}|${phrase}`]
  if (target) {
    const row = await read(`${path}${target}/`).catch(() => undefined)
    if (row && (!accept || accept(row)) && !(params.is_active === true && row.is_active === false)) return row
  }
  const found = listOf(await read(path, { ...params, search: phrase, page_size: 20 })).filter(row => (!accept || accept(row)) && !(params.is_active === true && row.is_active === false))
  const exact = found.filter(row => [row.code, row.name, row.item_code, row.specification, row.display_name, row.username].some(value => same(value, phrase)))
  return exact.length === 1 ? exact[0] : found.length === 1 ? found[0] : undefined
}

/** 听懂要办哪种单据的哪个操作，找到单据，返回打开的表单或要本人选的几项。 */
export async function begin(text: string): Promise<Step> {
  const all = Object.entries(DOING).flatMap(([resource, { title, names }]) => [...(NEW[resource] || []), ...names.map(name => `${title}：${name}`)])
  const plan = await ask(text, '要办哪件事', [
    { key: 'action', label: '要办的操作', type: 'select', options: all, hint: '选最符合原话意思的一项，都不像就留空' },
    { key: 'record', label: '是哪一条', type: 'text', hint: '单号、任务名、物料、单位或人名；新建时留空' },
    { key: 'project', label: '哪个项目', type: 'text', path: '/business/projects/', hint: '项目名称或编号' },
  ])
  const chosen = String(plan.action || '')
  if (!chosen) return { text: '没有听出要办哪张单据的哪件事。换个说法试试，例如“把 PO123 的到货日期改到下周三”“给王工的接线任务改期到周五”。' }
  const fresh = Object.keys(NEW).find(resource => NEW[resource]!.includes(chosen))
  const project = plan.project && await only('/business/projects/', plan.project).catch(() => undefined)
  if (fresh) {
    const allowed = createLabel(fresh)
    // 往来单位、物料等同一资源只有一个新建入口；没有就是岗位不允许。
    if (!allowed) return { text: `“${chosen}”不在你的岗位范围内。` }
    return fillIn(await createCommand(fresh, project ? project.id : undefined), text)
  }
  const [resource, entry] = Object.entries(DOING).find(([, { title }]) => chosen.startsWith(`${title}：`))!
  const name = chosen.slice(entry.title.length + 1)
  return locate(resource, name, text, String(plan.record || ''), plan.project ? String(plan.project) : '', project || undefined)
}

async function locate(resource: string, name: string, text: string, record: string, place: string, project?: Row): Promise<Step> {
  const { title } = DOING[resource]!
  let rows: Row[]
  try {
    if (resource === 'company') rows = [await read(endpoint(resource)) as Row].flatMap(listOrOne)
    else if (resource === 'projects' && project) rows = [project]
    else {
      const params = { page_size: 50, ...(project && resource !== 'projects' ? { project: project.id } : {}) }
      const search = record || (project ? '' : place)
      rows = listOf(await read(endpoint(resource), { ...params, ...(search ? { search } : {}) }))
    }
  } catch (e) {
    if ((e as { response?: { status?: number } }).response?.status === 403) return { text: `${title}不在你的岗位范围内。` }
    throw e
  }
  if (!rows.length) return { text: `没有找到${record || place ? `“${record || place}”对应的` : ''}${title}。说一下单号或名称再试。` }
  const able = rows.filter(row => namesOf(resource, row).includes(name))
  if (!able.length) {
    if (rows.length > 1) return { text: `找到 ${rows.length} 条${title}，现在都不能“${name}”：状态不对，或不在你的岗位范围内。` }
    const row = rows[0]!
    const others = DOING[resource]!.names.filter(label => namesOf(resource, row).includes(label)).slice(0, 8)
    return { text: `${title} ${nameOf(row)} 现在不能“${name}”：状态不对，或不在你的岗位范围内。${others.length ? '现在能办这些：' : ''}`, choices: others.map(label => ({ label, run: () => perform(resource, row, label, text) })) }
  }
  const exact = record ? able.filter(row => [row.code, row.title, row.name, row.item_code, row.reference].some(value => same(value, record))) : []
  if (able.length === 1 || exact.length === 1) return perform(resource, exact[0] || able[0]!, name, text)
  return { text: `有 ${able.length} 条${title}对得上，是哪一条？${able.length > 8 ? '只列前 8 条，也可以说得更具体些。' : ''}`, choices: able.slice(0, 8).map(row => ({ label: nameOf(row), run: () => { learn(endpoint(resource), record || place, row.id); return perform(resource, row, name, text) } })) }
}
const listOrOne = (value: Row): Row[] => Array.isArray(value) ? value : value.results || [value]
const namesOf = (resource: string, row: Row) => {
  const names = actionNames(resource, row)
  return resource === 'projects' && names.includes('编辑项目') ? [...names, '维护 BOM'] : names
}

async function perform(resource: string, row: Row, name: string, text: string): Promise<Step> {
  const page = PAGES[`${resource}:${name}`]
  if (page) return { text: `已打开${DOING[resource]!.title} ${nameOf(row)} 的“${name}”。`, to: page(row) }
  if (IN_LIST.has(name)) return { text: `已打开${DOING[resource]!.title} ${nameOf(row)}，点“${name}”即可。`, to: whereIs(resource, row) }
  const command = resource === 'projects' && name === '维护 BOM' ? await bomCommand(row.id) : await actionCommand(resource, row, name)
  command.subject ||= nameOf(row)
  return fillIn(command, text)
}

const amount = /quantity|amount|price|hours|days|cost|budget|total|rate|count/
function plain(field: Field, data: Row): Plain | undefined {
  if (field.hidden || field.readonly && field.type !== 'rows' || field.displayOnly || field.type === 'file' || field.type === 'password' || field.randomPassword) return
  const base = { key: field.key, label: field.label, ...(field.hint ? { hint: field.hint } : {}) }
  if (field.type === 'rows') {
    const rows: Row[] = data[field.key] || []
    // 已有明细（如收货要逐行填数量）按行号对应，不另起新行。
    const shown = (field.fields || []).filter(f => f.readonly || f.displayOnly)
    const lines = shown.length && rows.length ? rows.slice(0, 60).map(row => shown.map(f => row[f.key]).filter(Boolean).join(' ')) : []
    const fields = (field.fields || []).flatMap(f => plain(f, {}) || []).filter(f => f.type !== 'rows')
    return fields.length ? { ...base, type: 'rows', fields, ...(lines.length ? { lines } : {}) } : undefined
  }
  if (field.type === 'boolean' || field.type === 'date') return { ...base, type: field.type }
  if (field.remotePath) return field.type === 'multi' ? undefined : { ...base, type: 'text', path: field.remotePath }
  const choices = field.optionsFor ? field.optionsFor(data) : field.options
  if (choices) return choices.length && choices.length <= 200 ? { ...base, type: field.type === 'multi' || field.type === 'checks' ? 'multi' : 'select', options: choices.map(option => option.label) } : undefined
  return { ...base, type: field.numeric || amount.test(field.key) ? 'number' : 'text' }
}

/** 把话里说到的填进表单；没说的保留表单默认值，对不上的写在提示里由本人选。 */
export async function fillIn(command: Command, text: string): Promise<Step> {
  const opened = command.subject ? `${command.title}（${command.subject}）` : command.title
  if (command.readonly || command.blocked || !command.fields.length) return { text: command.readonly ? `已打开：${opened}。` : `已打开“${opened}”，核对后提交。`, command }
  const initial = defaults(command.fields, command.initial || {})
  const fields = applicableFields(command.fields, initial)
  // 按条件才出现的栏也要能填到，例如选“其他”以后的说明。
  const asked = command.fields.flatMap(field => plain(field, initial) || []).slice(0, 60)
  if (!asked.length) return { text: `已打开“${opened}”，核对后提交。`, command }
  let found: Row
  try { found = await ask(text, opened, asked) } catch { return { text: `已打开“${opened}”，这次没能自动填写，请自己填。`, command } }
  const done: string[] = [], missed: string[] = []
  // 没对上的叫法：等本人在表单里选定并保存，就记住。
  const unknown: { path: string; phrase: string; at: (data: Row) => unknown }[] = []
  const resolve = async (list: Field[], values: Row, base: Row, at: (data: Row) => Row | undefined = data => data): Promise<Row> => {
    const result: Row = { ...base }
    for (const field of list) {
      const value = values[field.key]
      if (value === undefined) continue
      if (field.type === 'rows') {
        const current: Row[] = base[field.key] || []
        const numbered = (value as Row[]).some(row => row.row)
        const rows: Row[] = numbered ? current.map(row => ({ ...row })) : []
        for (const row of value as Row[]) {
          const index = numbered ? Number(row.row) - 1 : rows.length
          rows[index] = await resolve(field.fields || [], row, numbered ? rows[index]! : defaults(field.fields || []), data => at(data)?.[field.key]?.[index])
        }
        result[field.key] = rows
        continue
      }
      let entered: unknown = value
      if (field.remotePath) {
        const row = await only(field.remotePath, String(value), field.remoteParams, field.remoteFilterFor ? field.remoteFilterFor(result) : field.remoteFilter).catch(() => undefined)
        if (!row) { missed.push(`${field.label}“${value}”`); unknown.push({ path: field.remotePath, phrase: String(value), at: data => at(data)?.[field.key] }); continue }
        entered = row.id
        done.push(`${field.label}：${labelled([row])[0]!.label}`)
      } else {
        const choices = field.optionsFor ? field.optionsFor(result) : field.options
        if (choices) {
          const picked = choices.filter(option => (Array.isArray(value) ? value : [value]).includes(option.label)).map(option => option.value)
          if (!picked.length) continue
          entered = Array.isArray(value) ? picked : picked[0]
        }
        done.push(`${field.label}：${Array.isArray(value) ? value.join('、') : value === true ? '是' : value === false ? '否' : value}`)
      }
      result[field.key] = entered
    }
    return result
  }
  const values = await resolve(command.fields, found, initial)
  const lacking = fields.filter(field => !field.optional && !field.hidden && !field.displayOnly && !field.readonly && field.type !== 'boolean' && (values[field.key] === '' || values[field.key] == null)).map(field => field.label)
  const notes = [
    done.length ? `小岗按你说的填了 ${done.join('；')}。` : '话里没有说到要填的内容。',
    missed.length ? `没有对上唯一的${missed.join('、')}，请自己选。` : '',
    lacking.length ? `还要填：${lacking.join('、')}。` : '',
  ].filter(Boolean).join('')
  return {
    text: `已打开“${opened}”。${notes}核对后提交才会保存。`,
    command: { ...command, ...(unknown.length ? { learn: (data: Row) => unknown.forEach(({ path, phrase, at }) => learn(path, phrase, at(data))) } : {}), initial: { ...(command.initial || {}), ...values }, notice: { type: command.notice?.type || 'info', text: [command.notice?.text, `${notes}核对后提交。`].filter(Boolean).join('\n') } },
  }
}
