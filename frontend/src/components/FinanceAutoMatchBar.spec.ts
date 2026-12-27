import { flushPromises, shallowMount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import { read, write } from '../api'
import { user } from '../session'
import FinanceAutoMatchBar from './FinanceAutoMatchBar.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const stubs = {
  ElButton: { props: ['disabled', 'loading'], template: '<button :disabled="disabled"><slot /></button>' },
  ElAlert: { props: ['title'], template: '<p role="status">{{ title }}</p>' },
  ElTag: { template: '<span><slot /></span>' },
}

beforeEach(() => {
  vi.resetAllMocks()
  user.value = { id: 1, roles: ['finance'] }
})

it('展示确定流水与疑点条数，支持展开明细并一键自动匹配后刷新列表', async () => {
  vi.mocked(read)
    .mockResolvedValueOnce({
      ready_count: 2,
      doubt_count: 1,
      manual_count: 1,
      ready: [
        { id: 10, date: '2026-08-01', counterparty: '中国工商银行', amount: '-15.00', label: '非经营往来核销：银行手续费 / 工本费 · 15.00', basis: '摘要含「手续费」' },
        { id: 11, date: '2026-08-02', counterparty: '甲客户', amount: '4000.00', label: '汇总认领到 P1 的 2 笔应收（4000.00）', basis: '金额等于该项目全部未结应收合计' },
      ],
      doubt: [
        { id: 12, date: '2026-08-03', counterparty: '乙供应商', amount: '-300.00', label: '核销对账单', reason: '实际付到尾号 9999 的账号，与档案不一致' },
      ],
    })
    .mockResolvedValueOnce({ ready_count: 0, doubt_count: 1, manual_count: 1, ready: [], doubt: [] })
  vi.mocked(write).mockResolvedValueOnce({ count: 2, done: [{ id: 10 }, { id: 11 }], skipped: [{ id: 12 }], failed: [] })

  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'bank-records', projectId: 7, revision: 1 },
    global: { stubs },
  })
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/bank-records/auto-apply/', { project: 7 })
  expect(wrapper.text()).toContain('已识别 2 笔确定流水可直接自动匹配')
  expect(wrapper.text()).toContain('另有 1 笔存在疑点需人工核对')
  expect(wrapper.text()).toContain('已跳过 1 笔人工撤销记录')

  await wrapper.findAll('button').find(b => b.text() === '查看明细')!.trigger('click')
  expect(wrapper.text()).toContain('银行手续费')
  expect(wrapper.text()).toContain('尾号 9999')

  await wrapper.findAll('button').find(b => b.text().startsWith('一键自动匹配确定流水'))!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/bank-records/auto-apply/', { project: 7 }, expect.any(String))
  expect(wrapper.emitted('changed')).toHaveLength(1)
  expect(wrapper.text()).toContain('已自动匹配 2 笔流水；1 笔存在疑点已留给人工核对')
  wrapper.unmount()
})

it('非财务角色不请求接口且不渲染自动匹配条', async () => {
  user.value = { id: 2, roles: ['purchaser'] }
  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'acceptance-bills', revision: 1 },
    global: { stubs },
  })
  await flushPromises()
  expect(read).not.toHaveBeenCalled()
  expect(wrapper.find('.auto-match-bar').exists()).toBe(false)
  wrapper.unmount()
})
