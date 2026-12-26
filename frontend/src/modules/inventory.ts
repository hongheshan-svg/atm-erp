import { UNIT_PRICE_SCALE } from '../utils/decimal'
import { materialDetails, warehouseLines } from './warehouse-lines'
import { all, read } from '../api'
import { can } from '../session'
import type { Command } from '../types'
import type { Field } from '../types'
import type { Row } from '../types'
import type { Column } from '../types'
import { date, t } from './shared'
import { display } from './shared'
import { select } from './shared'
import { reason } from './shared'
import { optionalReason } from './shared'
import { projectLink } from './shared'
import { purchaseLink } from './shared'
import { qty } from './shared'
import { warehouse } from './shared'
import { C } from './shared'
import { project } from './shared'
import { quantityText } from '../utils/quantity'
import { partTypeLabel } from '../product-categories'
import { dateTimeText } from '../utils/datetime'
import { item } from './shared'
import { endpoint } from './shared'
import { remote, rows } from './shared'
import { documentReverser, reverseReceiptsCommand, reverseSlipCommand } from './document-reversal'
const positiveQuantity: Field = { ...qty, numeric: { scale: 3, min: 0.001 } }
// 业务日期：收货、领料、退料等实际发生的日期，补录时按填写的日期；没有填写的按登记当天（接口时间已是业务时区）。
export const businessDay = (row: Row) => String(row.business_date || row.issued_on || dateTimeText(row.created_at, '').slice(0, 10) || '—')
// 出入库的业务日期：默认今天，补录往年数据时改成实际日期。成本始终按录入当时的库存均价计算。
export const moveDate = (label: string, hint = ''): Field => ({ ...date('date', label), wide: false, hint: `${hint}默认今天，补录以前的记录时改成实际日期；不能选未来日期，已锁账的期间不能补录。` })
const issueDate = moveDate('领料日期', '成本按录入时的库存均价计算，补录请先收货、再领料。')
// 领料单打印页；领料成功提示、领料单列表和库存流水都链到这里。
export const slipRoute = (id: number | string) => ({ path: `/inventory/issue-slips/${id}` })
// 领料人：实际来仓库领料的人（班组、装配人员，不一定有系统账号），记在领料单上；经办仓管另由系统记录。
export const recipientField: Field = { key: 'recipient', label: '领料人', optional: true, type: 'text', wide: false, placeholder: '选填，实际来领料的人，如装配班 张师傅' }
export const columns: Record<string, Column[]> = {
  stocks: [
    C('item_code', '物料编码'),
    C('item_name', '物料名称'),
    C('specification', '规格'), C('brand', '品牌'),
    { key: 'part_type', label: '类别', format: row => partTypeLabel(row.part_type) },
    C('location', '库位'),
    { key: 'quantity', label: '库存数量', format: row => (row.quantity == null ? display(row.quantity) : `${quantityText(row.quantity)}${row.unit ? ` ${row.unit}` : ''}`) },
    // 本库位最近一次采购合格入库的日期，便于追溯到货时间；列表里显示在库存数量下方（带「入库」字样），没有采购入库（如只有期初）不显示。
    { key: 'last_received_date', label: '最近入库日期', format: row => (row.last_received_date ? `入库 ${row.last_received_date}` : '—') },
  ],
  // 领料领给了哪个项目、收货来自哪张采购单、谁在什么时候操作，都直接在流水里看到并可跳转。
  moves: [
    { key: 'item_name', label: '物料', format: row => [row.item_code, row.item_name].filter(Boolean).join(' · ') || '—' },
    C('kind', '类型'),
    { key: 'quantity', label: '数量', format: row => (row.quantity == null ? '—' : `${quantityText(row.quantity)}${row.unit ? ` ${row.unit}` : ''}`) },
    { key: 'business_date', label: '业务日期', format: businessDay },
    { key: 'project_name', label: '项目', format: row => [row.project_code, row.project_name].filter(Boolean).join(' · ') || '—', link: projectLink },
    // 收货、采购退货链到采购单，领料链到所属领料单；与「业务日期」列共存，1366 宽不出整页横向滚动。
    { key: 'purchase_code', label: '关联单据', format: row => row.purchase_code || row.slip_code || '—', link: row => purchaseLink(row) || (row.slip ? slipRoute(row.slip) : undefined) },
    C('location', '库位'),
    C('reason', '说明'),
    { key: 'created_at', label: '登记时间', format: row => dateTimeText(row.created_at) },
    C('created_by_name', '操作人'),
    C('remark', '备注'),
  ],
  'issue-slips': [
    {
      key: 'code', label: '领料单号', link: row => slipRoute(row.id),
      // 已反审 / 红冲的原单仍列出；重新领过的写明新单号。
      flag: row => (row.reversal_label ? { text: `${row.reversal_label}${row.replacement_code ? `，改为 ${row.replacement_code}` : ''}`, risk: true, wrap: true } : row.replaces_code ? { text: `改正自 ${row.replaces_code}` } : undefined),
    },
    { key: 'project_name', label: '项目', format: row => [row.project_code, row.project_name].filter(Boolean).join(' · ') || '—', link: projectLink },
    { key: 'items_summary', label: '物料', format: row => row.items_summary ? `${row.items_summary}（${row.line_count} 行）` : '—' },
    { key: 'task_title', label: '售后/任务', format: row => row.task_title || '—' },
    { key: 'recipient', label: '领料人', format: row => row.recipient || '—' },
    C('reason', '领料说明'),
    C('created_by_name', '经办仓管'),
    { key: 'issued_on', label: '领料日期', format: businessDay },
  ],
}
// BOM 缺料行「登记现有库存」：实物在库房、系统里没有时由仓管或采购经理补录，登记后缺料自动扣减。
export const stockRegistrar = () => can(['admin', 'warehouse', 'purchase_manager'])
export async function registerStockCommand(line: Row): Promise<Command> {
  const locations: string[] = await read('/business/stocks/locations/')
  return {
    title: '登记现有库存',
    subject: [line.item_code, line.item_name, line.specification].filter(Boolean).join(' · '),
    path: '/business/stocks/register/',
    submitLabel: '登记入库',
    fields: [
      { ...positiveQuantity, label: `库房实有数量${line.unit ? `（${line.unit}）` : ''}`, hint: '只填系统里还没有的数量，按实物填写，可以多于本行缺料。' },
      { key: 'location', label: '库位', initial: '主仓', suggestions: locations },
      { key: 'new_location', label: '新建库位', type: 'boolean', initial: false, optional: true, hint: '仅首次使用某个库位时勾选，避免同一库位录成多种写法。' },
      { key: 'unit_cost', label: '单位成本（元）', numeric: { scale: UNIT_PRICE_SCALE, min: 0 }, hint: '按原采购单价填写，领料时计入项目材料成本；查不到时与采购核对估价，确无成本填 0。' },
      moveDate('入库日期'),
      { ...reason, label: '说明', type: 'textarea', placeholder: '如：上个项目余料，已清点' },
    ],
    initial: { quantity: quantityText(line.shortage, ''), location: '主仓' },
    prepare: data => ({ ...data, bom_line: line.bom_line }),
    notice: { type: 'info', text: '用于库房已有、系统里没有的实物。登记后进入全公司共享库存，不为本项目预留，其他项目也能领；确定归本项目用的请尽早领料。采购到货请在采购单「收货」，不要在这里重复登记。' },
    successNote: result => (Number(result.shortage) > 0 ? `库存已登记，本行仍缺 ${quantityText(result.shortage)}，请继续采购。` : '库存已登记，本行不再缺料，无需下单。') + (Number(result.other_projects) > 0 ? `注意：另有 ${result.other_projects} 个项目也待领这种物料，库存不预留，请核对「其他项目待领」，归本项目用的尽早领料。` : ''),
  }
}
export function createLabel(resource: string) {
  return (
    ({ stocks: can(['admin']) && '期初入库' } as Record<string, string | boolean>)[resource] || ''
  )
}
export async function createCommand(resource: string, projectId?: number): Promise<Command> {
  let fields: Field[] = []
  let path = endpoint(resource)
  if (resource === 'stocks') {
    path += 'opening/'
    const locations: string[] = await read('/business/stocks/locations/')
    fields = [
      item(),
      { key: 'location', label: '库位', initial: '主仓', suggestions: locations, hint: '期初可建立新库位；全角字符和多余空格会自动统一。' },
      positiveQuantity,
      t('unit_cost', '单位成本（元）'),
      moveDate('期初日期'),
      optionalReason(undefined, '选填；不填按「期初库存」记录'),
    ]
  }
  return {
    title: String(createLabel(resource)),
    path,
    fields,
    initial: projectId ? { project: projectId } : {},
  }
}
const sharedArrival: Field = { key: 'confirm_shared', label: '允许领用其他项目的到货', type: 'boolean', initial: false, optional: true }
const sharedHint = '库存不按项目预留。系统提示本次领料会用到其他项目已到货、未领用的物料时，确认挪用再勾选，并通知相关项目补采。'
const allowOverBom: Field = {
  key: 'allow_over_bom',
  label: '允许超 BOM / 非 BOM 领料',
  type: 'boolean',
  initial: false,
  optional: true,
  hint: '常规生产领料按 BOM 剩余需求卡控；确属装配损坏补领、调试消耗或随设备备件时勾选并填写原因，留存完整审计。',
}
const overBomReason: Field = {
  key: 'over_bom_reason',
  label: '超 BOM 领料原因',
  type: 'textarea',
  optional: true,
  visibleWhen: (data: Row) => Boolean(data.allow_over_bom),
  placeholder: '勾选「允许超 BOM 领料」时必填，如：调试烧毁传感器补领、随设备易损备件等',
}
// 领料关联的售后任务：只列所选项目未完成的售后任务；别的项目的任务选了也会被服务端拒绝。
function serviceTask(tasks: Row[]): Field {
  return {
    ...select('task', '售后任务（生产领料留空）', [], true),
    optionsFor: (data) => tasks.filter((task) => String(task.project) === String(data.project)).map((task) => ({ value: task.id, label: task.title })),
  }
}
// 库存页勾选批量领料：一页最多勾 100 行，一张领料单打印出来仍便于核对签字。
export const issueSelectionLimit = 100
export const issueSelectable = (row: Row) => Number(row.quantity) > 0
// 勾选的库存行一次领出、生成一张领料单（与按 BOM 领料同一接口，可选售后任务）。
// 本次数量默认留空、逐行按实物填写：共享库存不按项目预留，预填可用量容易把整库位误领出；需要全领时点「全部按可用填入」。
export async function stockIssueCommand(selected: Row[]): Promise<Command> {
  const path = '/business/stocks/bom-issue/'
  const ids = [...new Set(selected.map(row => row.id))]
  const base = { title: '批量领料', path }
  if (!ids.length) return { ...base, fields: [], blocked: '请先在现有库存里勾选要领的物料。' }
  // 打开时按勾选重读一次当前库存，翻页或刷新期间被领走的行不再按旧数量显示。
  const [fresh, tasks] = await Promise.all([
    read('/business/stocks/', { id__in: ids.join(','), page_size: ids.length }),
    all('/business/tasks/', { kind: 'service', status: 'open' }),
  ])
  const current = new Map<number, Row>((fresh.results || []).map((stock: Row) => [stock.id, stock]))
  const usable = ids.map(id => current.get(id)).filter((stock): stock is Row => !!stock && issueSelectable(stock))
  const dropped = ids.length - usable.length
  const lines: Row[] = usable.map(stock => ({ ...materialDetails(stock), stock: stock.id, remaining: stock.quantity, quantity: '', remark: '' }))
  const droppedText = dropped ? `另有 ${dropped} 行已无可用库存，已从本次领料中去掉。` : ''
  if (!lines.length) return { ...base, fields: [], blocked: `勾选的物料当前都没有可用库存。${droppedText}请刷新列表后重新勾选。` }
  return {
    ...base,
    submitLabel: `确认领料出库（${lines.length} 行）`,
    fields: [
      project(),
      issueDate,
      serviceTask(tasks),
      warehouseLines('issue', lines, { location: true }),
      recipientField,
      optionalReason('领料说明', '选填，如使用工位；不填按「项目领料」记录，选售后任务按「售后领料」'),
      { ...sharedArrival, hint: sharedHint },
      allowOverBom,
      overBomReason,
    ],
    initial: { lines },
    notice: { type: droppedText ? 'warning' : 'info', text: `${droppedText}已勾选 ${lines.length} 行，逐行填写本次领料数量后一次出库，生成一张领料单；任一行不通过则整单不出库。已验收项目须选该项目的售后任务。` },
    prepare: ({ lines: rows, ...rest }) => {
      const picked: Row[] = rows || []
      picked.forEach((row, index) => {
        const line = lines.find(item => item.stock === row.stock)
        if (line && Number(row.quantity) > Number(line.remaining)) throw new Error(`第 ${index + 1} 行 ${line.item_name}（${line.location}）：本次领料 ${row.quantity} 超过本库位可用 ${line.remaining}。`)
      })
      return { ...rest, lines: picked.map(row => ({ stock: row.stock, quantity: row.quantity, ...(row.remark ? { remark: row.remark } : {}) })) }
    },
  }
}
// 按项目 BOM 一次领多行（库存页 /inventory?project=<id>&issue=bom 直接打开）：服务端按 BOM 未领数量和库位预填，
// 一次事务出库，任一行不通过整单不出库。
export async function bomIssueCommand(projectId?: number): Promise<Command> {
  const path = '/business/stocks/bom-issue/'
  const base = { title: '按 BOM 领料', path, submitLabel: '确认按 BOM 领料出库' }
  if (!projectId) return { ...base, fields: [], blocked: '请先在上方「项目筛选」选择项目，系统会列出该项目 BOM 未领完且有库存的物料。' }
  const data = await read(path, { project: projectId })
  const lines = (data.lines || []).map((line: Row) => ({
    ...materialDetails(line), project_code: data.project_code, project_name: data.project_name,
    assembly_unit: line.assembly_units, remaining: line.available, remark: '',
    // 默认不勾、数量为 0；勾上才按服务端建议数量填入（见 WarehouseLines）。
    suggested: line.quantity, quantity: '0', selected: false,
  }))
  const missing = data.missing_items ? `其中 ${data.missing_items} 种当前无库存，需采购或等待到货。` : ''
  if (!lines.length) return {
    ...base, fields: [], subject: data.project_code,
    blocked: data.pending_items ? `本项目还有 ${data.pending_items} 种 BOM 物料未领完，但都没有可用库存。${missing}` : '本项目 BOM 物料已全部领完，无需再领。',
  }
  return {
    ...base, subject: [data.project_code, data.project_name].filter(Boolean).join(' · '),
    fields: [
      { key: 'project', label: '项目', hidden: true },
      issueDate,
      warehouseLines('issue', lines, { batch: true }),
      recipientField,
      optionalReason(undefined, '选填；不填按「项目领料」记录'),
      { ...sharedArrival, hint: sharedHint },
    ],
    initial: { project: projectId, lines },
    notice: { type: 'info', text: `本项目 BOM 还有 ${data.pending_items} 种物料未领完。${missing}勾选本次要领的行，系统按 BOM 未领数量和库位填入数量，可改小；没勾的行本次不领。可按非标件、标准件筛选，按住 Shift 点勾选框连续多选。整单一次出库，任一行不通过则全部不出库。` },
    prepare: ({ lines: rows, ...rest }) => {
      const picked = ((rows || []) as Row[]).map((row, index) => ({ row, index })).filter(({ row }) => row.selected)
      if (!picked.length) throw new Error('请先勾选本次要领的物料。')
      const empty = picked.find(({ row }) => !(Number(row.quantity || 0) > 0))
      if (empty) {
        const line = lines.find((item: Row) => item.stock === empty.row.stock) || {}
        throw new Error(`第 ${empty.index + 1} 行 ${line.item_name || ''}（${line.location || ''}）已勾选，请填写本次领料数量，或取消勾选。`)
      }
      const selected = picked.map(({ row }) => row)
      return { ...rest, project: projectId, lines: selected.map((row: Row) => ({ stock: row.stock, quantity: row.quantity, ...(row.remark ? { remark: row.remark } : {}) })) }
    },
  }
}
// 项目余料批量退回：按项目列出原领料流水，填写需要退回的数量与目标库位后一次原子退库。
export async function batchReturnCommand(projectId?: number): Promise<Command> {
  const path = '/business/stocks/return-batch/'
  const base = { title: '项目批量退料', path, submitLabel: '确认批量退料入库' }
  if (!projectId) return { ...base, fields: [], blocked: '请先在上方「项目筛选」选择项目，再发起该项目的批量退料。' }
  const data = await read('/business/moves/', { project: projectId, kind: 'issue', page_size: 100 })
  const issues = (data?.results || []) as Row[]
  if (!issues.length) return { ...base, fields: [], blocked: '当前项目暂无可退的原领料流水。' }
  const rows = issues.map(m => ({
    move: m.id,
    item_label: `${m.item_code || ''} ${m.item_name || ''}`.trim(),
    issued_qty: quantityText(Math.abs(Number(m.quantity || 0))),
    origin_location: m.location || '主仓',
    quantity: '',
    location: m.location || '主仓',
  }))
  return {
    ...base,
    fields: [
      {
        key: 'lines',
        label: '原领料流水（仅填写需要退回行的数量，留空或填 0 表示不退）',
        type: 'rows',
        fields: [
          { key: 'move', label: '流水ID', readonly: true },
          { key: 'item_label', label: '物料', readonly: true },
          { key: 'issued_qty', label: '原领数量', readonly: true },
          { key: 'quantity', label: '本次退回数量', optional: true },
          { key: 'location', label: '退回库位（可改为余料仓）', optional: true },
        ],
      },
      moveDate('退料日期', '不能早于原领料日期。'),
      reason,
    ],
    initial: { lines: rows },
    notice: { type: 'info', text: '仅退回填写了大于 0 数量的行；整批原子入库，任一行超可退余量或触及已交付设备必留量则全部不退。' },
    prepare: ({ lines: edited, ...rest }) => {
      const picked = ((edited || []) as Row[]).filter(row => Number(row.quantity || 0) > 0)
      if (!picked.length) throw new Error('请至少在一行填写大于 0 的本次退回数量。')
      return {
        ...rest,
        project: projectId,
        lines: picked.map(row => ({
          move: row.move,
          quantity: String(row.quantity).trim(),
          ...(row.location && String(row.location).trim() ? { location: String(row.location).trim() } : {}),
        })),
      }
    },
  }
}
export function actionNames(resource: string, r: Row): string[] {
  const a: string[] = []
  // 库存为 0 时不给「领料」：勾选框本来就不可选，按钮也不能让人填完整张领料单再被拒绝。
  if (resource === 'stocks' && warehouse()) a.push(...(issueSelectable(r) ? ['领料'] : []), '盘点')
  // 金额较大的库存调整由经理办理（管控规则里设置），所以经理也能盘点。
  else if (resource === 'stocks' && r.manager_count && can(['general_manager', 'manager'])) a.push('盘点')
  // 长周期件预留：采购经理或经理批准某项目挪用的额度，仓管凭额度领用（管理员两者都能做）。
  if (resource === 'stocks' && can(['admin', 'general_manager', 'manager', 'purchase_manager'])) a.push('批准挪用')
  if (resource === 'issue-slips') {
    a.push('查看 / 打印')
    if (!r.reversal_mode && documentReverser()) a.push('反审领料单')
    if (r.reversal_mode && !r.replacement && warehouse()) a.push('重新领料')
  }
  if (resource === 'moves' && warehouse()) {
    if (r.kind === 'issue' && !r.reversed) a.push('退料')
    // 采购反审已冲回的收货不能再退货（服务端同样拒绝）。
    if (r.kind === 'receipt' && !r.reversed) a.push('采购退货')
    if (r.kind === 'purchase_return' && !r.reversed && !r.undoes) a.push('撤销采购退货')
  }
  if (resource === 'moves' && documentReverser() && r.kind === 'receipt' && r.purchase && !r.reversed) a.push('反审入库')
  return a
}
// 原领料单冲回后改正重领：带出原单的项目、领料人和明细，物料、库位、数量、项目都可改，新单与原单互相关联。
async function reissueCommand(r: Row): Promise<Command> {
  const [slip, tasks] = await Promise.all([
    read(`/business/issue-slips/${r.id}/`),
    all('/business/tasks/', { kind: 'service', status: 'open' }),
  ])
  return {
    title: '重新领料', subject: `改正 ${slip.code}`, path: '/business/stocks/bom-issue/', submitLabel: '确认领料出库',
    fields: [
      project(),
      issueDate,
      serviceTask(tasks),
      rows('lines', '领料明细', [
        remote('stock', '物料与库位', '/business/stocks/', {
          remoteFilter: issueSelectable,
          remoteLabel: row => `${row.item_code} · ${row.item_name}${row.specification ? ` · ${row.specification}` : ''} · ${row.location}（可用 ${quantityText(row.quantity)}）`,
        }),
        positiveQuantity,
        t('remark', '备注', true),
      ]),
      recipientField,
      optionalReason('领料说明', '选填；不填按「项目领料」记录'),
      { ...sharedArrival, hint: sharedHint },
      allowOverBom,
      overBomReason,
    ],
    initial: {
      project: slip.project, date: businessDay(slip), task: slip.task || '', recipient: slip.recipient, reason: slip.reason,
      lines: (slip.lines || []).map((line: Row) => ({ stock: line.stock, quantity: quantityText(line.quantity), remark: line.remark })),
    },
    notice: { type: 'info', text: `已带出原单 ${slip.code} 的内容，改正填错的项目、物料或数量后提交，生成新的领料单；原单保留「${slip.reversal_label}」记录。` },
    prepare: ({ lines, ...data }) => ({
      ...data, replaces: slip.id,
      lines: ((lines || []) as Row[]).map(row => ({ stock: row.stock, quantity: row.quantity, ...(row.remark ? { remark: row.remark } : {}) })),
    }),
  }
}
export async function actionCommand(resource: string, r: Row, name: string): Promise<Command> {
  if (name === '反审领料单') return reverseSlipCommand(r)
  if (name === '重新领料') return reissueCommand(r)
  if (name === '反审入库') return reverseReceiptsCommand(r.purchase, r.id)
  let path = endpoint(resource) + r.id + '/'
  let fields: Field[] = [reason]
  let initial: Row = {}
  let method: 'post' | 'patch' = 'post'
  let readonly = false
  let prepare: Command['prepare']
  const routes: Record<string, string> = {
    盘点: 'count',
    批准挪用: 'release',
    退料: 'return-material',
    采购退货: 'return-purchase',
    撤销采购退货: 'undo-return-purchase',
  }
  if (routes[name]) path += routes[name] + '/'
  if (name === '领料') {
    path = '/business/stocks/issue/'
    const stock = await read(`/business/stocks/${r.id}/`)
    const lines = [{ ...materialDetails(stock), stock: stock.id, remaining: stock.quantity, quantity: '', remark: '' }]
    initial = { stock: stock.id, lines }
    const tasks = await all('/business/tasks/', { kind: 'service', status: 'open' })
    fields = [
      project(),
      issueDate,
      serviceTask(tasks),
      warehouseLines('issue', lines),
      recipientField,
      optionalReason(undefined, '选填，如使用工位；不填按「项目领料」记录'),
      { ...sharedArrival, hint: sharedHint },
      allowOverBom,
      overBomReason,
    ]
    prepare = ({ lines, ...data }) => ({ ...data, stock: r.id, quantity: lines[0].quantity, ...(lines[0].remark ? { remark: lines[0].remark } : {}) })
  }
  if (name === '盘点') {
    fields = [
      { ...qty, label: '实盘数量', ...(Number(r.quantity) === 0 ? { hint: '当前库存为零。若有盘盈，请联系管理员在库存页面盘点并填写单位成本；仓管不能提交零库存盘盈。' } : {}) },
      ...(Number(r.quantity) === 0 && can(['admin']) ? [t('unit_cost', '盘盈单位成本（元）')] : []),
      reason,
    ]
    initial = { quantity: r.quantity }
    prepare = (data) => ({
      ...data,
      expected_quantity: r.quantity,
      expected_updated_at: r.updated_at,
    })
  }
  if (name === '批准挪用') {
    fields = [
      { ...project(), hint: '要领用这批长周期件的项目；批准后仓管按额度领用，用完需重新批准。' },
      { ...positiveQuantity, label: '批准挪用数量' },
      { ...reason, label: '批准原因', hint: '如原项目延期、已安排补采；会留痕备查。' },
    ]
  }
  if (name === '退料') fields = [positiveQuantity, moveDate('退料日期', '不能早于原领料日期。'), reason]
  if (name === '撤销采购退货') return {
    title: name, path, fields: [reason], submitLabel: '确认撤销退货',
    notice: { type: 'info', text: `退回的 ${String(r.quantity).replace(/^-/, '')} ${r.unit || ''} 重新入库，供应商应付恢复；原退货流水保留。数量填错的，撤销后按正确数量重新登记退货。` },
  }
  if (name === '采购退货') {
    fields = [
      positiveQuantity,
      moveDate('退货日期', '不能早于原收货日期。'),
      reason,
      {
        key: 'replace_expected',
        label: '要求供应商免费补发（退货换货）',
        type: 'boolean',
        initial: false,
        optional: true,
        hint: '勾选后该采购单重新开放同数量待收额度，供应商补发到货后可直接按原采购单再次收货并回冲退货贷项；不勾选则按正常扣款退货结案。',
      },
      { ...sharedArrival, hint: '库存不按项目预留。系统提示本次退货会用到其他项目已到货、未领用的物料时，确认挪用再勾选，并通知相关项目补采。' },
    ]
  }
  return { title: name, path, fields, initial, method, readonly, prepare }
}
