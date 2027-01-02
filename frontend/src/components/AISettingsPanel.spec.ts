import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import { read, write } from '../api'
import AISettingsPanel from './AISettingsPanel.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const state = {
  enabled: true, provider: 'a', base_url: 'https://a.test/v1', model: 'm1', documents: false, tested: null, key_configured: true,
  providers: [
    { key: 'a', name: '甲', region: 'cn', base_url: 'https://a.test/v1', models: ['m1'], docs: '', note: '' },
    { key: 'b', name: '乙', region: 'global', base_url: 'https://b.test/v1', models: ['m2'], docs: 'https://b.test/docs', note: '不在大陆提供' },
    { key: 'custom', name: '自定义', region: 'custom', base_url: '', models: [], docs: '', note: '' },
  ],
}
const spent = { calls: 12, failed: 1, tokens_in: 34000, tokens_out: 5600, cost: '1.2345' }
const usage = { month: '2026-12', priced: true, unpriced_calls: 0, limit: '1', reached: true, near: true, total: spent, by_purpose: [{ label: '识别发票', ...spent }], by_model: [], by_person: [] }
beforeEach(() => { vi.resetAllMocks(); vi.mocked(read).mockImplementation(async path => path.endsWith('usage/') ? usage : state); vi.mocked(write).mockResolvedValue(state) })
async function render() {
  const wrapper = mount(AISettingsPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  return wrapper
}

it('说明表格只发表头样例、PDF 和照片整页发送，默认不发送整页', async () => {
  const wrapper = await render()
  expect(wrapper.text()).toContain('只发表头和前面约 12 行样例')
  expect(wrapper.text()).toContain('客户名称、银行账号、金额都会传到所选的服务商')
  expect((wrapper.get('input[aria-label="允许发送 PDF 和照片"]').element as HTMLInputElement).checked).toBe(false)
  expect(wrapper.findAll('optgroup').map(group => group.attributes('label'))).toEqual(['国内服务商', '境外服务商', '自己填写'])
})

it('换服务商带出地址和模型，并要求重新填写密钥', async () => {
  const wrapper = await render()
  expect(wrapper.text()).toContain('已加密保存')
  await wrapper.get('select').setValue('b')
  expect(wrapper.text()).not.toContain('已加密保存')
  expect(wrapper.text()).toContain('不在大陆提供')
  const priority = wrapper.get('input[aria-label="启用主动风险研判"]')
  expect((priority.element as HTMLInputElement).checked).toBe(false)
  await priority.setValue(true)
  await wrapper.get('input[type=password]').setValue(' k-1 ')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/core/ai/settings/', { enabled: true, provider: 'b', base_url: 'https://b.test/v1', model: 'm2', document: null, documents: false, report_polish: false, agent_priority: true, price_in: '', price_out: '', monthly_limit: '', api_key: 'k-1' }, expect.any(String))
})

it('没有改动时不出现保存条，改了可以撤销', async () => {
  const wrapper = await render()
  expect(wrapper.find('.settings-save').exists()).toBe(false)
  await wrapper.get('input[aria-label="每月上限"]').setValue('50')
  await wrapper.get('.settings-save button').trigger('click')
  expect((wrapper.get('input[aria-label="每月上限"]').element as HTMLInputElement).value).toBe('')
  expect(wrapper.find('.settings-save').exists()).toBe(false)
})

it('没改密钥时不提交密钥字段', async () => {
  const wrapper = await render()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]![1]).not.toHaveProperty('api_key')
})

it('周报润色默认关闭，开关旁写明发送内容，勾选后随设置保存', async () => {
  const wrapper = await render()
  const box = wrapper.get('input[aria-label="允许 AI 润色周报"]')
  expect((box.element as HTMLInputElement).checked).toBe(false)
  expect(wrapper.text()).toContain('会发送项目名称、客户名称和金额')
  await box.setValue(true)
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/core/ai/settings/', expect.objectContaining({ report_polish: true }), expect.any(String))
})

it('显示本月用量和估算费用，到上限时说明已暂停；单价和上限随设置保存', async () => {
  const wrapper = await render()
  expect(read).toHaveBeenCalledWith('/core/ai/usage/', { month: expect.stringMatching(/^\d{4}-\d{2}$/) })
  expect(wrapper.get('.ai-usage').text()).toContain('估算 ¥1.23')
  expect(wrapper.get('.ai-usage').text()).toContain('识别发票')
  expect(wrapper.text()).toContain('已到每月上限 1 元，AI 识别暂停')
  await wrapper.get('input[aria-label="输入单价"]').setValue('2.5')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/core/ai/settings/', expect.objectContaining({ price_in: '2.5', monthly_limit: '' }), expect.any(String))
})

it('文件识别可以另选服务商；同一地址沿用密钥，换了地址要另填', async () => {
  const wrapper = await render()
  await wrapper.get('input[aria-label="文件识别另选模型"]').setValue(true)
  const provider = wrapper.get('select[aria-label="文件识别服务商"]')
  await provider.setValue('a')
  expect(wrapper.text()).toContain('留空就沿用上面的')
  await provider.setValue('b')
  expect(wrapper.text()).not.toContain('留空就沿用上面的')
  await wrapper.get('input[aria-label="文件识别模型"]').setValue(' see-1 ')
  await wrapper.get('input[aria-label="文件识别密钥"]').setValue('k-2')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/core/ai/settings/', expect.objectContaining({ model: 'm1', document: { provider: 'b', base_url: 'https://b.test/v1', model: 'see-1', price_in: '', price_out: '', api_key: 'k-2' } }), expect.any(String))
})

it('取消另选后提交空值，恢复用同一个模型', async () => {
  vi.mocked(read).mockImplementation(async path => path.endsWith('usage/') ? usage : { ...state, document: { provider: 'b', base_url: 'https://b.test/v1', model: 'see-1', price_in: '', price_out: '', key_configured: true } })
  const wrapper = await render()
  const box = wrapper.get('input[aria-label="文件识别另选模型"]')
  expect((box.element as HTMLInputElement).checked).toBe(true)
  await box.setValue(false)
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/core/ai/settings/', expect.objectContaining({ document: null }), expect.any(String))
})

it('快速轻任务可以单独配置轻量模型，关闭时恢复回退主模型', async () => {
  const wrapper = await render()
  await wrapper.get('input[aria-label="快速轻任务另选模型"]').setValue(true)
  await wrapper.get('select[aria-label="快速模型服务商"]').setValue('a')
  expect(wrapper.text()).toContain('留空就沿用上面的')
  await wrapper.get('input[aria-label="快速模型名称"]').setValue(' m1-flash ')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith(
    '/core/ai/settings/',
    expect.objectContaining({
      fast: { provider: 'a', base_url: 'https://a.test/v1', model: 'm1-flash', price_in: '', price_out: '' },
    }),
    expect.any(String),
  )
})
