import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { user } from '../session'
import RequirementReader from './RequirementReader.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
beforeEach(() => { vi.resetAllMocks(); user.value = { id: 7, roles: ['sales_manager'] } })
afterEach(() => { user.value = null })

const answer = {
  items: [
    { category: 'takt', label: '节拍与产能', requirement: '12 秒/件', quote: '节拍 12 秒', warning: '' },
    { category: 'size', label: '尺寸与场地', requirement: '长 3600', quote: '长 3500', warning: '数字不一致' },
  ],
  questions: [{ question: '节拍按哪个？', reason: '矛盾', quotes: [], warning: '' }],
  keywords: ['拧紧'],
  notices: [],
}
const sale = (values: object = {}) => ({ id: 4, status: 'draft', manager: 7, requirements: '原说明', updated_at: 'v1', ...values })
const stubs = { 'router-link': { template: '<a><slot /></a>' } }
const button = (wrapper: ReturnType<typeof mount>, label: string) => wrapper.findAll('button').find(item => item.text() === label)!
async function organise(record = sale()) {
  vi.mocked(read).mockImplementation(async (path: string) => path.endsWith('read-requirements/') ? { ready: true, documents: true, name: '测试服务商' } : record)
  const wrapper = mount(RequirementReader, { props: { sale: record }, global: { plugins: [ElementPlus], stubs } })
  await button(wrapper, '整理客户技术要求 / 找类似项目').trigger('click')
  await flushPromises()
  await wrapper.get('textarea[aria-label="客户要求文字"]').setValue('节拍 12 秒')
  vi.mocked(write).mockResolvedValueOnce(answer)
  await wrapper.get('form.req-form').trigger('submit')
  await flushPromises()
  await button(wrapper, '生成需求说明草稿').trigger('click')
  return wrapper
}
const draft = (wrapper: ReturnType<typeof mount>) => (wrapper.get('textarea[aria-label="需求说明草稿"]').element as HTMLTextAreaElement).value

it('别人负责的销售单不显示', () => {
  const wrapper = mount(RequirementReader, { props: { sale: sale({ manager: 8 }) }, global: { plugins: [ElementPlus] } })
  expect(wrapper.text()).toBe('')
})

it('对不上原文的条目默认不带入，确认后追加到现有说明', async () => {
  const wrapper = await organise()
  expect(draft(wrapper)).toContain('12 秒/件')
  expect(draft(wrapper)).not.toContain('3600')
  expect(draft(wrapper)).toContain('节拍按哪个？')
  const text = draft(wrapper)
  vi.mocked(write).mockResolvedValueOnce({})
  await button(wrapper, '追加到需求说明').trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1]!.slice(0, 2)).toEqual(['/business/sales/4/edit/', { requirements: `原说明\n\n${text}`, reason: '整理客户技术要求', expected_updated_at: 'v1' }])
  expect(wrapper.emitted('saved')).toHaveLength(1)
})

it('已经存上的内容再点追加不会写第二遍', async () => {
  const wrapper = await organise()
  vi.mocked(read).mockResolvedValue(sale({ requirements: draft(wrapper) }))
  vi.mocked(write).mockClear()
  await button(wrapper, '追加到需求说明').trigger('click')
  await flushPromises()
  expect(write).not.toHaveBeenCalled()
  expect(wrapper.emitted('saved')).toHaveLength(1)
})

it('已报价的单要先确认报价会清空；已签约走修改需求说明', async () => {
  const quoted = await organise(sale({ status: 'quoted' }))
  expect(button(quoted, '追加到需求说明').attributes('disabled')).toBeDefined()
  const signed = await organise(sale({ status: 'signed' }))
  vi.mocked(write).mockClear()
  await button(signed, '替换需求说明').trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]![0]).toBe('/business/sales/4/info/')
  expect(vi.mocked(write).mock.calls[0]![1]).not.toHaveProperty('expected_updated_at')
})

it('超过字数上限不保存；类似项目只显示返回的金额', async () => {
  const wrapper = await organise()
  await wrapper.get('textarea[aria-label="需求说明草稿"]').setValue('长'.repeat(20001))
  vi.mocked(write).mockClear()
  await button(wrapper, '替换需求说明').trigger('click')
  await flushPromises()
  expect(write).not.toHaveBeenCalled()
  expect(wrapper.text()).toContain('最多 20000 字')
  vi.mocked(read).mockResolvedValue({ results: [{ kind: 'project', id: 2, code: 'P2', name: '旧线', customer: '甲', status: '到终验收', days: 40, keywords: ['拧紧'], contract_amount: '100.00' }] })
  await wrapper.get('form.req-search').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('合同额')
  expect(wrapper.text()).toContain('40 天')
  expect(wrapper.text()).not.toContain('实际成本')
})
