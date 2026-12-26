import { beforeEach, expect, it, vi } from 'vitest'

const { read } = vi.hoisted(() => ({ read: vi.fn() }))
vi.mock('../api', () => ({ read, all: vi.fn().mockResolvedValue([]), write: vi.fn() }))
vi.mock('../catalog', async original => ({ ...await original<typeof import('../catalog')>(), catalog: vi.fn().mockResolvedValue({ users: [{ id: 1, display_name: '王经理', role: 'manager' }], projects: [], items: [], partners: [] }) }))
import { applicableFields, payload } from '../forms'
import { user } from '../session'
import { actionCommand, actionNames, projectFields, shipNote } from './projects'

const project = { id: 7, code: 'P7', name: '示例', manager: 1, members: [], status: 'active', can_manage: true, equipment_quantity: 1 }
let readiness: Record<string, unknown>
beforeEach(() => {
  user.value = { id: 1, role: 'manager', roles: ['manager'] } as never
  read.mockImplementation(async (path: string) => path.includes('readiness') ? readiness : { lines: [] })
})
const gap = { key: 'follow_up', ok: false, label: '跟进任务', detail: '1 项未完成' }

it('offers shipping with leftovers only when the server lists them, and sends who and when', async () => {
  readiness = { ship: [gap], open_items: [], release: '' }
  expect((await actionCommand('projects', project, '发货')).alternatives).toBeUndefined()
  readiness = { ship: [gap], open_items: [{ key: 'task:3', title: '调试未完成' }, { key: 'item:5', title: '缺料：端子' }], release: '' }
  const blocked = await actionCommand('projects', project, '发货')
  expect(blocked.blocked).toContain('跟进任务')
  const command = await blocked.alternatives![0]!.open()
  expect(command.blocked).toBeUndefined()
  const data = { ...command.initial, open_reason: '客户急用', open_owner: 1, open_due_date: '2027-01-20', date: '2027-01-05' } as Record<string, any>
  data.open_lines[1].due_date = '2027-01-10'
  const sent = command.prepare!(payload(command.fields, data))
  expect(sent.open_items).toEqual({ reason: '客户急用', owner: 1, due_date: '2027-01-20', lines: [{ key: 'item:5', due_date: '2027-01-10' }] })
  expect(Object.keys(sent).filter(key => key.startsWith('open_'))).toEqual(['open_items'])
  expect(shipNote({ open_items: 2 })).toContain('2 项遗留')
})

it('still asks for release first when the customer is overdue', async () => {
  readiness = { ship: [gap], open_items: [{ key: 'task:3', title: '调试未完成' }], release: 'needed' }
  const command = await (await actionCommand('projects', project, '发货')).alternatives![0]!.open()
  expect(command.title).toBe('申请放行发货')
})

it('ships trade goods from the warehouse or registers the customer signature', async () => {
  const trade = { ...project, project_type: 'trade' }
  readiness = { ship: [], release: '', goods: {
    warehouse: [{ item: 5, item_name: '电机', quantity: '2.000' }, { item: 6, item_name: '减速机', quantity: '1.000' }],
    direct: [{ line: 9, purchase_code: 'PO1', supplier_name: '甲厂', item_name: '泵', quantity: '3.000', document_required: true }], can_finish: false } }
  const command = await actionCommand('projects', trade, '发货')
  const keys = (data: Record<string, unknown>) => applicableFields(command.fields, data).map(field => field.key)
  expect(keys({ mode: 'warehouse' })).not.toContain('signed_by')
  expect(keys({ mode: 'direct' })).toEqual(expect.arrayContaining(['signed_by', 'document', 'purchase_lines']))
  const base = { ...command.initial, date: '2027-01-05', final: 'no' } as Record<string, any>
  base.lines[1].quantity = '0'
  const sent = command.prepare!(payload(command.fields, base))
  expect(sent).toMatchObject({ mode: 'warehouse', final: false, lines: [{ item: 5, quantity: '2.000' }] })
  expect(sent).not.toHaveProperty('purchase_lines')
  const direct: Record<string, any> = { ...base, mode: 'direct', signed_by: '李工', final: 'yes' }
  // 直发数量不预填：没送到的货不能一不留神就登记成已签收。
  expect(() => command.prepare!(payload(command.fields, direct))).toThrow('数量')
  direct.purchase_lines[0].quantity = '3.000'
  expect(() => command.prepare!(payload(command.fields, direct))).toThrow('签收单')
  expect(command.prepare!(payload(command.fields, { ...direct, document: 4 }))).toMatchObject({ final: true, document: 4, signed_by: '李工', purchase_lines: [{ line: 9, quantity: '3.000' }] })
  readiness = { ship: [], release: '', goods: { warehouse: [], direct: [], can_finish: true } }
  expect((await actionCommand('projects', trade, '发货')).prepare!({})).toEqual({ mode: 'finish' })
})

it('limits the type correction of a signed project to equipment and trade', () => {
  const catalog = { users: [], projects: [], items: [], partners: [] } as never
  const type = (record?: Record<string, unknown>) => projectFields(catalog, record).find(field => field.key === 'project_type')
  expect(type({ status: 'active', has_sale: true, project_type: 'sales' })?.options?.map(option => option.value)).toEqual(['sales', 'trade'])
  expect(type({ status: 'delivering', has_sale: true, project_type: 'sales' })).toBeUndefined()
  expect(applicableFields(projectFields(catalog), { project_type: 'trade' }).map(field => field.key)).not.toContain('equipment_quantity')
})

it('takes a wrongly registered batch back one step at a time and says what stands in the way', async () => {
  const row = { id: 3, project: 7, can_correct_ship_date: true, accepted_date: '2027-01-05', quantity: 1 }
  expect(actionNames('deliveries', row)).toContain('撤销验收')
  expect(actionNames('deliveries', row)).not.toContain('撤销发货')
  expect(actionNames('deliveries', { ...row, accepted_date: null })).toContain('撤销发货')
  expect(actionNames('deliveries', { ...row, direct: true, is_trade: true })).toEqual(expect.arrayContaining(['撤销发货', '取消全部发完']))
  expect(actionNames('deliveries', { ...row, can_correct_ship_date: false })).not.toContain('撤销验收')
  read.mockResolvedValue({ updated_at: 'v1', undo_ship: ['采购已有对账单 RC1，请财务先作废对账单'], undo_accept: [], manual_punch: 2, receivables: ['尾款'] })
  const ship = await actionCommand('deliveries', { ...row, accepted_date: null }, '撤销发货')
  expect(ship.blocked).toContain('RC1')
  expect(ship.notice?.text).toContain('2 条手工登记')
  const accept = await actionCommand('deliveries', row, '撤销验收')
  expect(accept.blocked).toBeUndefined()
  expect(accept.notice?.text).toContain('尾款')
  expect(accept.path).toBe('/business/deliveries/3/undo-accept/')
  expect(accept.prepare!({ reason: '日期错' })).toEqual({ reason: '日期错', expected_updated_at: 'v1' })
})

it('corrects the signer of a direct shipment, sending it only when it changed', async () => {
  const row = { id: 3, project: 7, direct: true, signed_by: '李公', serial_numbers: '', logistics_info: '' }
  const command = await actionCommand('deliveries', row, '维护交付资料')
  expect(command.fields.map(field => field.key)).toEqual(expect.arrayContaining(['signed_by', 'document']))
  expect(command.prepare!({ signed_by: '李公' })).not.toHaveProperty('signed_by')
  expect(command.prepare!({ signed_by: '李工', reason: '写错' })).toMatchObject({ signed_by: '李工', reason: '写错' })
})
