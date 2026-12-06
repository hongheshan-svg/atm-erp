import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import ExceptionRadarPanel, { type ExceptionRadarData } from './ExceptionRadarPanel.vue'
import { write } from '../api'
import { user } from '../session'

vi.mock('../api', () => ({ write: vi.fn() }))

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  })
}

const sampleData: ExceptionRadarData = {
  generated_at: '2026-12-06T09:00:00+08:00',
  date: '2026-12-06',
  total_count: 2,
  high_count: 1,
  categories: [
    { key: 'schedule_mismatch', label: '交期倒挂', count: 1, high_count: 1 },
    { key: 'four_flow_risk', label: '四流缺口', count: 1, high_count: 0 },
  ],
  items: [
    {
      id: 'schedule_mismatch:1',
      category: 'schedule_mismatch',
      category_label: '交期倒挂',
      severity: 'high',
      project: 1,
      code: 'PRJ-01',
      title: 'PRJ-01 视觉检测线',
      summary: '2 行 BOM 承诺交期晚于需求日，最大延期 10 天',
      path: '/bom?project=1&view=purchase',
    },
    {
      id: 'four_flow_risk:1',
      category: 'four_flow_risk',
      category_label: '四流缺口',
      severity: 'medium',
      project: 1,
      code: 'PRJ-01',
      title: 'PRJ-01 视觉检测线',
      summary: '供应商欠票 ¥30,000.00',
      path: '/projects/1?tab=finance',
    },
  ],
}

beforeEach(() => {
  vi.clearAllMocks()
  user.value = { id: 1, roles: ['admin'], display_name: '管理员' }
  vi.mocked(write).mockResolvedValue({ enabled: true, sent_cards: 2, total_recipients: 3 })
})

it('展示分类胶囊筛选、高危高亮、直达链接，并支持管理员推送企微异常早报', async () => {
  const wrapper = mount(ExceptionRadarPanel, {
    props: { data: sampleData, wecomEnabled: true },
    global: { plugins: [ElementPlus, makeRouter()] },
  })
  expect(wrapper.text()).toContain('例外管理雷达')
  expect(wrapper.text()).toContain('高危 1 项')
  expect(wrapper.findAll('.radar-row')).toHaveLength(2)

  // 点击「四流缺口」筛选
  const pill = wrapper.findAll('.radar-pill').find(b => b.text().includes('四流缺口'))!
  await pill.trigger('click')
  expect(wrapper.findAll('.radar-row')).toHaveLength(1)
  expect(wrapper.text()).toContain('供应商欠票')

  // 点击推送企微异常早报
  const pushBtn = wrapper.findAll('button').find(b => b.text().includes('推送企微异常早报'))!
  await pushBtn.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/workbench/push-daily-brief/', {}, expect.any(String))
  wrapper.unmount()
})

it('无异常或普通岗位不显示推送按钮与空面板', () => {
  user.value = { id: 9, roles: ['warehouse'], display_name: '仓管' }
  const emptyWrapper = mount(ExceptionRadarPanel, {
    props: { data: { ...sampleData, total_count: 0, high_count: 0, categories: [], items: [] }, wecomEnabled: true },
    global: { plugins: [ElementPlus, makeRouter()] },
  })
  expect(emptyWrapper.find('.radar-panel').exists()).toBe(false)
  emptyWrapper.unmount()

  const whWrapper = mount(ExceptionRadarPanel, {
    props: { data: sampleData, wecomEnabled: true },
    global: { plugins: [ElementPlus, makeRouter()] },
  })
  expect(whWrapper.text()).not.toContain('推送企微异常早报')
  whWrapper.unmount()
})
