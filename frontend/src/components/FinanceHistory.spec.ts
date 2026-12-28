import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { installElementPlus } from '../plugins/elementPlus'
import { read, write } from '../api'
import FinanceHistory from './FinanceHistory.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), saveBlob: vi.fn() }))

it('接续需要逐笔预览，修改明细后须重新预览，核实凭据后才确认', async () => {
  const row = { entry: 16, balance: '74000.00', net: '74000.00', kind: 'payable', project: 'P1', code: 'PO1', statements: [{ id: 25, status: 'confirmed', left: '74000' }], bank: { id: 37, reference: 'B1' } }
  vi.mocked(read).mockResolvedValue({ count: 2, results: [{ ...row, entry: 13, statements: [] }, row] })
  vi.mocked(write).mockResolvedValueOnce({ rows: [{ ...row, action: 'pay' }], token: 'first' })
    .mockResolvedValueOnce({ rows: [{ ...row, action: 'match' }], token: 'second' })
    .mockResolvedValueOnce({ created: 0, matched: 1, skipped: 0 })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
  const w = mount(FinanceHistory, { props: { revision: 0 }, global: { plugins: [{ install: installElementPlus }, router] } })
  await flushPromises()
  async function click(label: string) {
    await w.findAll('button').find(el => el.text().includes(label))!.trigger('click')
    await flushPromises()
  }
  expect(w.text()).toContain('需先确认足额对账单')
  expect(w.findAll('button').filter(el => el.text() === '加入核对')).toHaveLength(1)
  await click('加入核对')
  expect(w.get('textarea').element.value).toContain('16\t37\t74000.00\t25')
  expect(write).not.toHaveBeenCalled()
  await click('预览核对')
  expect(w.text()).toContain('补登记付款并匹配')
  await w.get('textarea').setValue('16\t37\t10')
  expect(w.text()).not.toContain('确认接续')
  await click('预览核对')
  expect(w.text()).toContain('只匹配已有收付')
  await w.get('[aria-label="核对依据"]').setValue('已核对回执')
  await click('确认接续')
  expect(write).toHaveBeenLastCalledWith('/business/entries/history-confirm/', expect.objectContaining({ token: 'second', reason: '已核对回执' }), expect.any(String))
  expect(w.emitted('changed')).toHaveLength(1)
  expect(w.text()).toContain('仅匹配 1 笔')
  w.unmount()
})
