import { readFileSync } from 'node:fs'
import { beforeEach, expect, it, vi } from 'vitest'
import { begin, DOING, fillIn, NEW } from './doing'
import { read, write } from './api'
import { user } from './session'
import type { Command } from './types'

vi.mock('./api', async original => ({ ...(await original<typeof import('./api')>()), read: vi.fn(), write: vi.fn(), all: vi.fn().mockResolvedValue([]) }))
const page = (...results: object[]) => ({ results, next: null, count: results.length })
const fills = (...values: object[]) => values.forEach(value => vi.mocked(write).mockResolvedValueOnce({ values: value }))
beforeEach(() => {
  vi.resetAllMocks()
  user.value = { id: 1, username: 'pm', role: 'manager', roles: ['manager'] } as never
})

it('列表上有的操作，小岗都办得了：新增按钮时必须同时登记到这里', () => {
  const known = new Set([...Object.values(DOING).flatMap(entry => entry.names), ...Object.values(NEW).flat(), '新建销售', '上传附件'])
  const missing: string[] = []
  for (const name of ['projects', 'bom', 'purchases', 'inventory', 'finance', 'masterdata', 'settings', 'documents', 'settlement', 'bills', 'sales']) {
    const source = readFileSync(`src/modules/${name}.ts`, 'utf8').replace(/\r\n/g, '\n')
    const bodies = [...source.matchAll(/function (?:actionNames|salesActions|salesBusinessActions|createLabel)\([\s\S]*?\n}\n/g)]
    expect(bodies.length, name).toBeGreaterThan(0)
    for (const [body] of bodies) for (const [, label] of body.replace(/\/\/.*/g, '').matchAll(/'([^'\n]*[一-龥][^'\n]*)'/g)) if (!known.has(label!)) missing.push(`${name}：${label}`)
  }
  expect(missing).toEqual([])
})

it('每一种操作都写进了技能目录，AI 才知道系统能办什么', () => {
  const catalog = readFileSync('../backend/apps/business/services/chat/catalog.py', 'utf8')
  const missing = Object.values(DOING).flatMap(({ title, names }) => names.filter(name => name !== '编辑' && !catalog.includes(name)).map(name => `${title}：${name}`))
  expect(missing).toEqual([])
  // 技能里给的页面都真有这个页签。
  const views: Record<string, string> = { projects: 'Projects', purchases: 'Purchases', inventory: 'Inventory', finance: 'Finance', masterdata: 'Masterdata', settings: 'Settings', hr: 'HR' }
  const wrong = [...catalog.matchAll(/link='\/([a-z]+)\?(?:[^']*&)?section=([a-z-]+)/g)].filter(([, page, section]) => views[page!] && !readFileSync(`src/views/${views[page!]}Page.vue`, 'utf8').includes(`'${section}'`)).map(([link]) => link)
  expect(wrong).toEqual([])
})

it('一句话找到任务，打开改期表单并填好日期；不直接保存', async () => {
  fills({ action: '任务：改计划日期', record: '接线' }, { planned_date: '2026-12-30' })
  vi.mocked(read).mockResolvedValue(page({ id: 9, title: '电气接线', status: 'open', kind: 'electrical', project: 3, project_manager: 1, can_manage: true, planned_date: '2026-12-28' }))
  const step = await begin('接线改到12月30号')
  expect(vi.mocked(read).mock.calls[0]).toEqual(['/business/tasks/', expect.objectContaining({ search: '接线' })])
  if (step.command) expect(step.command.path).toContain('/business/tasks/9/')
  // 除了问 AI 填什么，没有任何保存请求。
  expect(vi.mocked(write).mock.calls.every(call => call[0] === '/business/assistant/fill/')).toBe(true)
})

it('岗位不能办的说明原因，不打开表单', async () => {
  user.value = { id: 2, username: 'wh', role: 'warehouse', roles: ['warehouse'] } as never
  fills({ action: '新建项目' })
  expect(await begin('新建一个项目')).toEqual({ text: '“新建项目”不在你的岗位范围内。' })
  fills({ action: '项目：结项', record: 'P1' })
  vi.mocked(read).mockResolvedValue(page({ id: 3, code: 'P1', name: '甲', status: 'warranty', can_manage: false }))
  const step = await begin('P1 结项')
  expect(step.command).toBeUndefined()
  expect(step.text).toContain('现在不能“结项”')
})

it('对得上几条时列出来选', async () => {
  user.value = { id: 1, username: 'a', role: 'admin', roles: ['admin'] } as never
  fills({ action: '客户 / 供应商：编辑', record: '精机' }, {})
  vi.mocked(read).mockResolvedValue(page({ id: 1, code: 'C1', name: '甲精机', kind: 'customer' }, { id: 2, code: 'C2', name: '乙精机', kind: 'customer' }))
  const step = await begin('改精机的资料')
  expect(step.choices?.map(choice => choice.label)).toEqual(['C1 · 甲精机', 'C2 · 乙精机'])
  const next = await step.choices![1]!.run()
  expect(next.command?.path).toContain('/2/')
})

it('没听出是哪件事时如实说', async () => {
  fills({})
  expect((await begin('那个弄一下')).text).toContain('没有听出')
})

const command: Command = {
  title: '登记费用', path: '/x/', initial: { note: '原说明' }, fields: [
    { key: 'project', label: '项目', type: 'select', remotePath: '/business/projects/', remoteFilter: row => row.status === 'active' },
    { key: 'amount', label: '金额' }, { key: 'note', label: '说明', optional: true }, { key: 'due_date', label: '付款到期日', type: 'date' },
    { key: 'kind', label: '类别', type: 'select', options: [{ value: 'a', label: '运费' }, { value: 'b', label: '差旅' }] },
    { key: 'file', label: '凭证', type: 'file', optional: true }, { key: 'secret', label: '密码', type: 'password', optional: true },
  ],
}
it('填好说到的内容，对不上的和没说的都写清楚；文件和密码不交给 AI', async () => {
  fills({ project: '甲线', amount: '800', kind: '运费' })
  vi.mocked(read).mockResolvedValue(page({ id: 1, name: '甲线一期', status: 'active' }, { id: 2, name: '甲线二期', status: 'active' }))
  const step = await fillIn(command, '甲线运费800')
  const sent = vi.mocked(write).mock.calls[0]![1] as { fields: { key: string; type: string }[] }
  expect(sent.fields.map(field => `${field.key}:${field.type}`)).toEqual(['project:text', 'amount:number', 'note:text', 'due_date:date', 'kind:select'])
  expect(step.command!.initial).toMatchObject({ amount: '800', kind: 'a', note: '原说明', project: '' })
  expect(step.text).toContain('没有对上唯一的项目“甲线”')
  expect(step.text).toContain('还要填：项目、付款到期日')
  // 筛掉不能选的以后只剩一条，就用它。
  fills({ project: '甲线' })
  vi.mocked(read).mockResolvedValue(page({ id: 1, name: '甲线一期', status: 'closed' }, { id: 2, name: '甲线二期', status: 'active' }))
  expect((await fillIn(command, '甲线')).command!.initial!.project).toBe(2)
})

it('收货这类已有明细按行号填，不新增行、不动没说到的行', async () => {
  const receipt: Command = { title: '收货', path: '/x/', initial: { lines: [{ line: 5, name: '气缸', quantity: '2' }, { line: 6, name: '导轨', quantity: '4' }] }, fields: [
    { key: 'lines', label: '明细', type: 'rows', fields: [{ key: 'line', label: '行', hidden: true }, { key: 'name', label: '物料', readonly: true }, { key: 'quantity', label: '数量' }] },
  ] }
  fills({ lines: [{ row: 2, quantity: '3' }] })
  const step = await fillIn(receipt, '导轨只到了3根')
  expect((vi.mocked(write).mock.calls[0]![1] as { fields: { lines: string[] }[] }).fields[0]!.lines).toEqual(['气缸', '导轨'])
  expect(step.command!.initial!.lines).toEqual([{ line: 5, name: '气缸', quantity: '2' }, { line: 6, name: '导轨', quantity: '3' }])
})

it('AI 没填成也照样打开表单', async () => {
  vi.mocked(write).mockRejectedValueOnce(new Error('服务商繁忙'))
  const step = await fillIn(command, '甲线运费800')
  expect(step.command).toBe(command)
  expect(step.text).toContain('请自己填')
})

it('没对上的叫法，本人选定保存后记住；记住过的直接对应', async () => {
  fills({ project: '老厂线' })
  vi.mocked(read).mockResolvedValue(page())
  const step = await fillIn(command, '老厂线运费')
  vi.mocked(write).mockResolvedValue({ id: 1 })
  step.command!.learn!({ project: 7 })
  expect(vi.mocked(write).mock.calls.at(-1)!.slice(0, 2)).toEqual(['/business/assistant/terms/', { path: '/business/projects/', phrase: '老厂线', id: 7 }])
  vi.mocked(write).mockResolvedValueOnce({ values: { project: '老厂线' }, known: { '/business/projects/|老厂线': 7 } })
  vi.mocked(read).mockImplementation(async path => path === '/business/projects/7/' ? { id: 7, name: '甲线', status: 'active' } : page())
  const again = await fillIn(command, '老厂线运费')
  expect(again.command!.initial!.project).toBe(7)
  expect(again.command!.learn).toBeUndefined()
})
