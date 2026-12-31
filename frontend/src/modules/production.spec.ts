import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { all, read } from '../api'
import { actionCommand, actionNames, createCommand } from '../business'
import { user } from '../session'
import type { Row } from '../types'

vi.mock('../api', () => ({ all: vi.fn(), read: vi.fn(), write: vi.fn() }))

// 项目下拉改走 RemoteSelect 后，派工范围由 remoteFilter 判断，选定项目由详情接口取回。
const projects: Record<number, Row> = {
  1: { id: 1, name: '参与项目', status: 'active', can_manage_production: true, can_manage: false },
  2: { id: 2, name: '采购可读项目', status: 'active', can_manage_production: false },
  3: { id: 3, name: '缺少权限标记项目', status: 'active' },
  4: { id: 4, name: '负责项目', status: 'active', can_manage: true, can_manage_production: true },
}
beforeEach(() => {
  vi.clearAllMocks()
  user.value = { id: 8, roles: ['production_manager', 'purchaser'] }
  vi.mocked(read).mockImplementation(async path => path.includes('milestone-template') ? {
    stages: ['design', 'purchase', 'assembly', 'test', 'shipping', 'site'].map(value => ({ value, label: value })), nodes: [],
  } : projects[Number(path.split('/')[3])] ?? {})
  vi.mocked(all).mockImplementation(async path => path === '/auth/directory/' ? [{ id: 9, display_name: '装配员' }] : [])
})
afterEach(() => { user.value = null })

describe('生产经理任务与售后权限', () => {
  it('新建仅列授权项目与装配调试阶段，兼职采购项目不能成为派工目标', async () => {
    const command = await createCommand('tasks', 1)
    expect(command.initial).toEqual({ project: 1 })
    const projectField = command.fields.find(field => field.key === 'project')!
    expect(projectField.remotePath).toBe('/business/projects/')
    expect([1, 2, 3].filter(id => projectField.remoteFilter!(projects[id]!))).toEqual([1])
    expect(projectField.remoteFilter!({ ...projects[1]!, status: 'warranty' })).toBe(false)
    expect(projectField.readonly).toBe(true)
    expect(command.prepare?.({ project: 2, kind: 'assembly' })).toEqual({ project: 1, kind: 'assembly' })
    expect(command.fields.find(field => field.key === 'kind')?.options?.map(option => option.value)).toEqual(['assembly', 'test'])
    await expect(createCommand('tasks', 2)).rejects.toThrow('没有当前项目的生产派工权限')
    user.value = { id: 8, roles: ['manager', 'production_manager'] }
    const limited = await createCommand('tasks', 1)
    expect(limited.fields.find(field => field.key === 'kind')?.options?.map(option => option.value)).toEqual(['assembly', 'test'])
    const managerCommand = await createCommand('tasks', 4)
    expect(managerCommand.fields.find(field => field.key === 'kind')?.options?.map(option => option.value)).toEqual(['design', 'purchase', 'assembly', 'test', 'shipping', 'site'])
  })

  it('可为授权生产任务派工完成和补团队工时，不能操作其他项目或设计验收任务', async () => {
    const row = { id: 2, assignee: 9, kind: 'assembly', status: 'open', can_manage: true, can_confirm: true, can_cancel: true, can_reopen: false }
    expect(actionNames('tasks', row)).toEqual(['查看工时', '登记工时', '开始任务', '完成任务', '改计划日期', '重新分配', '编辑任务', '取消任务'])
    const command = await actionCommand('tasks', row, '登记工时')
    const usersField = command.fields.find(field => field.key === 'users')!
    expect(usersField.type).toBe('multi')
    expect(usersField.options).toEqual([{ value: 9, label: '装配员' }])
    expect(command.initial).toEqual({ multi: false, split_mode: 'split', users: [9] })
    expect(command.fields.map(field => field.key)).not.toContain('hourly_cost')
    expect(command.prepare?.({ multi: false, users: [9], split_mode: 'split', date: '2026-12-25', hours: '8' })).toEqual({ user: 9, date: '2026-12-25', hours: '8' })
    expect(command.prepare?.({ multi: false, users: [9, 10], split_mode: 'each', date: '2026-12-25', hours: '8' })).toEqual({ users: [9, 10], split_mode: 'each', date: '2026-12-25', hours: '8' })
    expect(command.successNote?.({ people_count: 3, split_mode: 'split', hours: '24.00', per_person_hours: '8.00', auto_added_members: ['王知鑫'] })).toContain('已按 3 人平摊登记合计 24.00 小时')
    expect(command.successNote?.({ people_count: 3, split_mode: 'split', hours: '24.00', per_person_hours: '8.00', auto_added_members: ['王知鑫'] })).toContain('已自动将 王知鑫 加入本项目成员')
    expect(actionNames('tasks', { ...row, can_manage: false, can_confirm: false })).toEqual(['查看工时'])
    expect(actionNames('tasks', { ...row, kind: 'design', can_manage: false, can_confirm: false })).toEqual(['查看工时'])
    expect(actionNames('tasks', { ...row, kind: 'acceptance', can_manage: false, can_confirm: false })).toEqual(['查看工时'])
    const own = { ...row, kind: 'design', assignee: 8, can_manage: false, can_confirm: false }
    expect(actionNames('tasks', own)).toEqual(['查看工时'])
    expect((await actionCommand('tasks', own, '登记工时')).fields.some(field => field.key === 'users')).toBe(true)
    user.value = { id: 8, roles: ['manager', 'purchaser'] }
    expect(actionNames('tasks', { ...row, can_manage: false, can_confirm: false })).toEqual(['查看工时'])
    await expect(createCommand('tasks', 2)).rejects.toThrow('没有当前项目的生产派工权限')
  })

  it('生产任务登记工时直接列出在职车间成员并标注部门，设计任务仍只列本项目成员', async () => {
    vi.mocked(read).mockResolvedValue({ id: 1, manager: 2, members: [8], status: 'active', can_manage_production: true })
    vi.mocked(all).mockResolvedValue([
      { id: 2, display_name: '刘敏', username: 'liumin', roles: ['manager'], department: '' },
      { id: 8, display_name: '秦涛', username: 'qintao', roles: ['production_manager'], department: '装配车间' },
      { id: 18, display_name: '王知鑫', username: 'wangzhixin', roles: ['member'], department: '装配车间' },
      { id: 11, display_name: '吴兴广', username: 'wuxingguang', roles: ['mechanical_engineer'], department: '机械部' },
    ])
    const assemblyCmd = await actionCommand('tasks', { id: 5, project: 1, assignee: 8, kind: 'assembly', discipline: 'production', status: 'open' }, '登记工时')
    const assemblyOpts = assemblyCmd.fields.find(f => f.key === 'users')!.options!
    expect(assemblyOpts.map(o => o.value)).toEqual([2, 8, 18])
    expect(assemblyOpts.find(o => o.value === 18)?.label).toContain('装配车间')
    const designCmd = await actionCommand('tasks', { id: 6, project: 1, assignee: 8, kind: 'design', discipline: 'mechanical', status: 'open' }, '登记工时')
    expect(designCmd.fields.find(f => f.key === 'users')!.options!.map(o => o.value)).toEqual([2, 8])
  })

  it('收费售后可派工完成但不能取消或重开；普通生产任务遵循独立状态标记', () => {
    const charged = { kind: 'service', status: 'open', assignee: 9, can_manage: true, can_confirm: true, can_cancel: false, can_reopen: false }
    expect(actionNames('tasks', charged)).toEqual(['查看工时', '登记工时', '开始任务', '完成任务', '改计划日期', '重新分配', '编辑任务'])
    expect(actionNames('tasks', { ...charged, status: 'done' })).toEqual(['查看工时', '登记工时', '补录开始日期', '补录完成日期', '编辑任务'])
    expect(actionNames('tasks', { ...charged, kind: 'test', status: 'done', can_reopen: true })).toEqual(['查看工时', '登记工时', '补录开始日期', '补录完成日期', '编辑任务', '重开任务'])
    expect(actionNames('tasks', { ...charged, kind: 'test', status: 'done', can_cancel: true, can_reopen: true })).toEqual(['查看工时', '登记工时', '补录开始日期', '补录完成日期', '编辑任务', '取消任务', '重开任务'])
    expect(actionNames('tasks', { ...charged, kind: 'install' })).not.toContain('取消任务')
    expect(actionNames('time', { user: 9, hours: '2', can_amend: true })).toEqual(['更正工时'])
    expect(actionNames('time', { user: 9, hours: '2', can_amend: false })).toEqual([])
    expect(actionNames('time', { user: 9, hours: '2', can_amend: true, reversed_by: 3 })).toEqual([])
  })

  it('仅参与项目提供免费售后登记，不允许通过输入收费金额创建应收', async () => {
    const project = { id: 1, status: 'warranty', can_manage: false, can_register_service: true }
    expect(actionNames('projects', project)).toEqual(['登记售后'])
    expect(actionNames('projects', { ...project, can_register_service: false })).toEqual([])
    expect(actionNames('projects', { ...project, can_register_service: undefined })).toEqual([])
    const command = await actionCommand('projects', project, '登记售后')
    expect(command.path).toBe('/business/projects/1/service/')
    expect(command.fields.some(field => field.key === 'fee')).toBe(false)
    expect(command.notice?.text).toContain('质保内免费')
    expect(command.prepare?.({ title: '安装维护', fee: '900' })).toEqual({ title: '安装维护', fee: '0' })
    user.value = { id: 8, roles: ['manager', 'production_manager'] }
    const limited = await actionCommand('projects', project, '登记售后')
    expect(limited.fields.some(field => field.key === 'fee')).toBe(false)
    expect(limited.prepare?.({ fee: '900' })).toEqual({ fee: '0' })
    user.value = { id: 8, roles: ['manager'] }
    const managerCommand = await actionCommand('projects', { ...project, can_manage: true }, '登记售后')
    expect(managerCommand.fields.some(field => field.key === 'fee')).toBe(true)
  })
})
