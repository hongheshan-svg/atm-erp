import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { installElementPlus } from '../plugins/elementPlus'
import { createMemoryHistory, createRouter } from 'vue-router'
import WarehouseScanPanel from './WarehouseScanPanel.vue'
import { read, write } from '../api'
import { user } from '../session'
// 与应用相同的按需注册：漏注册的组件在测试里同样无法解析。
const ElementPlus = { install: installElementPlus }

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  user.value = { id: 2, roles: ['warehouse'], display_name: '仓管甲' }
  vi.mocked(read).mockImplementation(async (path: string, params?: Record<string, unknown>) => {
    if (path === '/business/projects/') {
      return { results: [{ id: 10, code: 'PRJ-01', name: '检测线', status: 'active' }] }
    }
    if (path === '/business/purchases/') {
      return { results: [{ id: 20, code: 'PO-01', status: 'approved', supplier_name: '甲供应商', project_name: '检测线' }] }
    }
    if (path === '/business/stocks/locations/') {
      return ['A-01', 'B-02']
    }
    if (path === '/business/stocks/bom-issue/') {
      return {
        project: 10,
        project_code: 'PRJ-01',
        project_name: '检测线',
        pending_items: 1,
        missing_items: 0,
        lines: [
          {
            stock: 101,
            item: 1,
            item_code: 'M-001',
            item_name: '伺服电机',
            specification: '400W',
            assembly_units: '主机构',
            location: 'A-01',
            unit: '台',
            bom_remaining: '2.000',
            available: '5.000',
          },
        ],
      }
    }
    if (path === '/business/stocks/scan-resolve/') {
      if (params?.code === 'M-WRONG') {
        return { kind: 'item', item: { id: 9, code: 'M-WRONG', name: '错料螺丝' }, total_quantity: '10.000', stocks: [] }
      }
      if (params?.code === 'PO-01') {
        return {
          kind: 'purchase',
          purchase: {
            id: 20,
            code: 'PO-01',
            status: 'approved',
            supplier_name: '甲供应商',
            project_code: 'PRJ-01',
            project_name: '检测线',
            lines: [
              {
                line: 201,
                item: 1,
                item_code: 'M-001',
                item_name: '伺服电机',
                specification: '400W',
                unit: '台',
                open_quantity: '3.000',
                revision_pending: false,
              },
            ],
          },
        }
      }
      return {
        kind: 'item',
        item: { id: 1, code: 'M-001', name: '伺服电机', specification: '400W', unit: '台' },
        total_quantity: '5.000',
        stocks: [{ stock: 101, location: 'A-01', quantity: '5.000', unit: '台', stale_days: 12, is_stale: false }],
      }
    }
    return {}
  })
  vi.mocked(write).mockResolvedValue({ slip: 88, slip_code: 'ISS-0088' })
})

it('防错扫码领料：BOM 匹配自动累加，非 BOM 物料拦截，确认过账生成领料单', async () => {
  const router = makeRouter()
  const wrapper = mount(WarehouseScanPanel, {
    props: { projectId: 10 },
    global: { plugins: [ElementPlus, router] },
  })
  await flushPromises()

  const input = wrapper.get('input[aria-label="扫码输入框"]')
  // 1. 扫描非 BOM 物料触发防错拦截
  await input.setValue('M-WRONG')
  await input.trigger('keyup.enter')
  await flushPromises()
  expect(wrapper.text()).toContain('防错拦截')
  expect(wrapper.text()).toContain('M-WRONG')

  // 2. 扫描系统二维码 ERP|M-001|A-01 通过并累加 1
  await input.setValue('ERP|M-001|A-01')
  await input.trigger('keyup.enter')
  await flushPromises()
  expect(wrapper.text()).toContain('校验通过')
  expect(wrapper.text()).toContain('确认过账并生成领料单（1 行）')

  // 3. 确认过账调用 /business/stocks/bom-issue/
  const submitBtn = wrapper.findAll('button').find(b => b.text().includes('确认过账并生成领料单'))!
  await submitBtn.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith(
    '/business/stocks/bom-issue/',
    expect.objectContaining({ project: 10, lines: [{ stock: 101, quantity: '1' }] }),
    expect.any(String),
  )
  expect(wrapper.text()).toContain('ISS-0088')
  wrapper.unmount()
})

it('非仓管岗位默认进入扫码查库模式且不展示领料/收货写入按钮', async () => {
  user.value = { id: 5, roles: ['mechanical_engineer'], display_name: '机械工' }
  const router = makeRouter()
  const wrapper = mount(WarehouseScanPanel, {
    global: { plugins: [ElementPlus, router] },
  })
  await flushPromises()

  expect(wrapper.text()).not.toContain('防错扫码领料')
  expect(wrapper.text()).toContain('扫码查库')

  const input = wrapper.get('input[aria-label="扫码输入框"]')
  await input.setValue('M-001')
  await input.trigger('keyup.enter')
  await flushPromises()
  expect(wrapper.text()).toContain('伺服电机')
  expect(wrapper.text()).toContain('全仓合计 5 台')
  expect(wrapper.text()).not.toContain('库存金额')
  wrapper.unmount()
})
