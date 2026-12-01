import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { user } from '../session'
import ModulePurgePanel from './ModulePurgePanel.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

function sampleOverview(selected: string[] = []) {
  const expandedMap: Record<string, string[]> = {
    purchases: ['purchases', 'inventory', 'finance'],
    inventory: ['inventory'],
    finance: ['finance'],
  }
  const expanded = [...new Set(selected.flatMap(k => expandedMap[k] || [k]))]
  const cascaded = expanded.filter(k => !selected.includes(k))
  const mods = [
    { key: 'purchases', label: '采购', description: '采购单及附件', cascades: ['inventory', 'finance'], expanded: ['purchases', 'inventory', 'finance'], total: 5, documents: 1, tables: [{ key: 'purchases', label: '采购单', count: 4 }, { key: 'documents', label: '关联附件', count: 1 }] },
    { key: 'inventory', label: '库存', description: '库存余额与流水', cascades: [], expanded: ['inventory'], total: 3, documents: 0, tables: [{ key: 'stocks', label: '库存余额', count: 3 }] },
    { key: 'finance', label: '收付款', description: '账款与银行流水', cascades: [], expanded: ['finance'], total: 7, documents: 0, tables: [{ key: 'entries', label: '应收应付与费用', count: 7 }] },
  ]
  const totalRecords = mods.filter(m => expanded.includes(m.key)).reduce((s, m) => s + m.total, 0)
  const totalDocuments = mods.filter(m => expanded.includes(m.key)).reduce((s, m) => s + m.documents, 0)
  return {
    confirm_phrase: '确认清空',
    locked_through: null,
    preserved: ['公司资料与锁账设置', '员工账号与角色权限'],
    modules: mods,
    preview: { selected, expanded, cascaded, total_records: totalRecords, total_documents: totalDocuments, warnings: [] },
  }
}

beforeEach(() => { vi.resetAllMocks(); user.value = null })
afterEach(() => { user.value = null; document.body.innerHTML = '' })

it('非管理员不展示强制清空模块面板且不请求接口', async () => {
  user.value = { id: 2, roles: ['manager'] }
  const wrapper = mount(ModulePurgePanel, { global: { plugins: [ElementPlus], stubs: { RouterLink: RouterLinkStub } } })
  await flushPromises()
  expect(wrapper.find('[aria-label="强制清空模块数据"]').exists()).toBe(false)
  expect(read).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('管理员勾选采购自动联动库存与收付款，校验密码后提交精确级联集合并刷新统计', async () => {
  user.value = { id: 1, roles: ['admin'] }
  vi.mocked(read).mockImplementation(async (_path, params) => {
    const raw = String(params?.modules || '')
    return sampleOverview(raw ? raw.split(',') : [])
  })
  vi.mocked(write)
    .mockRejectedValueOnce({ response: { data: { password: ['管理员密码不正确，请重新输入。'] } } })
    .mockResolvedValueOnce({
      selected_modules: ['purchases'],
      cleared_modules: ['purchases', 'inventory', 'finance'],
      cascaded_modules: ['inventory', 'finance'],
      total_deleted: 15,
      deleted_documents: 1,
      deleted_counts: { purchases: 5, inventory: 3, finance: 7 },
      table_counts: {},
      audit_id: 88,
    })

  const wrapper = mount(ModulePurgePanel, {
    attachTo: document.body,
    global: { plugins: [ElementPlus], stubs: { RouterLink: RouterLinkStub, teleport: true } },
  })
  await flushPromises()

  const cards = wrapper.findAll('.module-purge-card')
  expect(cards).toHaveLength(3)
  await cards[0]!.find('input[type="checkbox"]').trigger('change')
  await flushPromises()

  expect(cards[1]!.classes()).toContain('is-cascaded')
  expect(cards[2]!.classes()).toContain('is-cascaded')
  expect(wrapper.text()).toContain('自动级联下游模块：库存、收付款')
  expect(wrapper.text()).toContain('共 15 条记录')

  const openBtn = wrapper.findAll('button').find(b => b.text().includes('预览并确认清空'))!
  await openBtn.trigger('click')
  await flushPromises()

  const submitBtn = wrapper.findAll('button').find(b => b.text().trim() === '确认强制清空')!
  expect(submitBtn.attributes('disabled')).toBeDefined()

  await wrapper.get('#module-purge-reason').setValue('上线前清理采购测试数据')
  await wrapper.get('#module-purge-confirm-text').setValue('确认清空')
  await wrapper.get('#module-purge-password').setValue('wrong-pass')
  await wrapper.get('.module-purge-ack input[type="checkbox"]').setValue(true)
  expect(submitBtn.attributes('disabled')).toBeUndefined()

  await wrapper.get('.module-purge-form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('管理员密码不正确')

  await wrapper.get('#module-purge-password').setValue('right-pass')
  await wrapper.get('.module-purge-form').trigger('submit')
  await flushPromises()

  expect(write).toHaveBeenLastCalledWith(
    '/business/module-purge/',
    {
      modules: ['purchases'],
      confirmed_modules: ['purchases', 'inventory', 'finance'],
      reason: '上线前清理采购测试数据',
      confirm_text: '确认清空',
      password: 'right-pass',
    },
    expect.any(String),
  )
  expect(wrapper.text()).toContain('物理删除 15 条记录（含 1 份附件）')
  expect(wrapper.text()).toContain('#88')
  wrapper.unmount()
})
