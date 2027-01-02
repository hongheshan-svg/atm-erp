import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { read, write } from '../api'
import { user } from '../session'
import InboxPanel from './InboxPanel.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn() }))
const folder = { id: 1, name: '工行流水', flow: 'bank', flow_label: '银行流水', roles: ['finance'], role_labels: ['财务'], account: '', auto_post: false, is_active: true, suffixes: ['.xlsx'], hint: '', files: 1, waiting: 1 }
const file = { id: 7, name: '九月.xlsx', folder: 1, folder_name: '工行流水', flow: 'bank', uploaded_by: '财务', uploaded_at: '2026-09-01T00:00:00Z', status: 'done', status_label: '已处理', message: '', finished: true, rows: 3, known: 1, posted: 1, ready: 1, waiting: 0, review: false, account_required: false, gap: false, recognized: null, more: false, since: null }
let files: object[] = [file]
beforeEach(() => {
  vi.resetAllMocks()
  files = [file]
  user.value = { id: 1, roles: ['finance'] }
  vi.mocked(read).mockImplementation(async path => path.endsWith('folders/')
    ? { editable: false, folders: [folder], flows: [], trial: { days: 90, accepted: 0, undone: 0 }, ai: { ready: false } }
    : { count: path.endsWith('files/') ? files.length : 0, results: path.endsWith('files/') ? files : [] })
})
async function render(query = '') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:all(.*)*', component: { template: '<i/>' } }] })
  await router.push(`/inbox${query.replace('&', '?')}`)
  const wrapper = mount(InboxPanel, { props: { revision: 0 }, attachTo: document.body, global: { plugins: [ElementPlus, router] } })
  await flushPromises()
  return wrapper
}

it('管理员可从缺少的单据流程预选目录，保存前不启用', async () => {
  vi.mocked(read).mockImplementation(async path => path.endsWith('folders/')
    ? { editable: true, folders: [], flows: [{ value: 'bank', label: '银行流水', roles: [] }, { value: 'invoice', label: '发票', roles: [] }], trial: { days: 90, accepted: 0, undone: 0 }, ai: { ready: false } }
    : { count: 0, results: [] })
  const wrapper = await render()
  await wrapper.findAll('button').find(b => b.text() === '新建发票目录')!.trigger('click')
  await flushPromises()
  expect(wrapper.findComponent({ name: 'InboxFolderDialog' }).props('initialFlow')).toBe('invoice')
  expect(write).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('拖入文件后没做完的接着处理到完', async () => {
  vi.mocked(write).mockResolvedValueOnce({ ...file, more: true, since: 'T1' }).mockResolvedValueOnce({ ...file, more: true, since: 'T1' }).mockResolvedValueOnce(file)
  const wrapper = await render()
  await wrapper.get('.inbox-folder').trigger('drop', { dataTransfer: { files: [new File(['x'], '九月.xlsx')] } })
  await flushPromises()
  expect(vi.mocked(write).mock.calls.map(call => call[0])).toEqual(['/business/inbox/folders/1/upload/', '/business/inbox/files/7/process/', '/business/inbox/files/7/process/'])
  expect(vi.mocked(write).mock.calls[2]![1]).toEqual({ since: 'T1' })
  expect(wrapper.emitted('changed')).toHaveLength(1)
  wrapper.unmount()
})

it('几份文件里有一份失败，其余照常处理并说明是哪一份', async () => {
  vi.mocked(write).mockRejectedValueOnce(new Error('这份文件已经在目录里了')).mockResolvedValueOnce(file)
  const wrapper = await render()
  await wrapper.get('.inbox-folder').trigger('drop', { dataTransfer: { files: [new File(['x'], '甲.xlsx'), new File(['y'], '乙.xlsx')] } })
  await flushPromises()
  expect(write).toHaveBeenCalledTimes(2)
  expect(wrapper.text()).toContain('甲.xlsx：这份文件已经在目录里了')
  wrapper.unmount()
})

it('第一次见到的格式核对列后带着对应关系重新处理', async () => {
  files = [{ ...file, status: 'rejected', status_label: '整份未处理', message: '第一次收到这种格式', posted: 0, ready: 0, recognized: { by: 'ai', provider: '甲', confirmed: false, sheet: 'S', header_row: 1, headers: [{ index: 0, name: '日期', sample: '9/1' }], columns: [{ key: 'date', label: '交易日期', required: '必填', source: [0] }], defaults: {}, notices: [] } }]
  vi.mocked(write).mockResolvedValue(file)
  const wrapper = await render('&file=7')
  await wrapper.findAll('button').find(button => button.text().includes('开始处理'))!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/inbox/files/7/process/', { mapping: { sheet: 'S', header_row: 1, columns: { date: [0] }, defaults: {} } }, expect.any(String))
  wrapper.unmount()
})

it('业务表格先看读出的内容再导入，不提供整份撤销', async () => {
  files = [{ ...file, flow: 'items', table: true, status: 'pending', status_label: '待处理', posted: 0, ready: 2, rows: 2, sample: { columns: ['物料名称'], rows: [{ row: 2, status: '', values: ['甲阀'] }] } }]
  const list = await render()
  expect(list.text()).toContain('查看并导入')
  expect(list.text()).not.toContain('导入 2 行')
  list.unmount()
  const detail = await render('&file=7')
  expect(detail.get('.inbox-sample').text()).toContain('甲阀')
  expect(detail.text()).toContain('导入 2 行')
  expect(detail.text()).not.toContain('整份撤销')
  detail.unmount()
})

it('超过两百笔的承兑清单可翻到末行，不会提交登记', async () => {
  const rows = Array.from({ length: 201 }, (_, index) => ({ row: index + 2, values: [`票号-${index + 1}`] }))
  files = [{ ...file, flow: 'bills', rows: rows.length, table: true, status: 'pending', review_id: 'large', ready: rows.length, sample: { columns: ['票据包号码'], rows } }]
  const wrapper = await render('&file=7')
  expect(wrapper.findAll('.inbox-sample tbody tr')).toHaveLength(100)
  await wrapper.get('.inbox-file .btn-next').trigger('click')
  await wrapper.get('.inbox-file .btn-next').trigger('click')
  expect(wrapper.get('.inbox-sample').text()).toContain('票号-201')
  expect(write).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('承兑汇票逐行核对后只提交本次预览，支持回台账核销', async () => {
  files = [{ ...file, flow: 'bills', table: true, status: 'pending', review_id: 'verified-file', ready: 1, invalid: 2, posted: 0, review: true, sample: { columns: ['票据包号码'], rows: [{ row: 2, status: '可导入', values: ['BILL1001'] }] } }]
  vi.mocked(write).mockResolvedValue(files[0]!)
  const wrapper = await render('&file=7')
  expect(wrapper.text()).toContain('2 行未生效')
  expect(wrapper.text()).toContain('BILL1001')
  expect(wrapper.get('.inbox-actions a').attributes('href')).toBe('/finance?section=bills')
  await wrapper.findAll('button').find(button => button.text() === '导入 1 行')!.trigger('click')
  await flushPromises()
  expect(write).not.toHaveBeenCalled()
  Array.from(document.querySelectorAll<HTMLButtonElement>('.el-message-box .el-button--primary')).at(-1)!.click()
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]!.slice(0, 2)).toEqual(['/business/inbox/files/7/process/', { post: true, review_id: 'verified-file' }])
  wrapper.unmount()
})

it('单据给出去处理的入口，标为已处理前先确认', async () => {
  files = [{ ...file, id: 8, name: '合同.pdf', flow: 'contract', status: 'pending', status_label: '待处理', message: '对应销售单 S1', paper: true, link: '/sales?section=orders&inbox=8', posted: 0, ready: 0 }]
  vi.mocked(write).mockResolvedValue(files[0]!)
  const wrapper = await render()
  expect(wrapper.get('.inbox-actions a').attributes('href')).toBe('/sales?section=orders&inbox=8')
  expect(wrapper.text()).not.toContain('共 3 行')
  await wrapper.findAll('button').find(button => button.text() === '标为已处理')!.trigger('click')
  await flushPromises()
  expect(write).not.toHaveBeenCalled()
  Array.from(document.querySelectorAll<HTMLButtonElement>('.el-message-box .el-button--primary')).at(-1)!.click()
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]!.slice(0, 2)).toEqual(['/business/inbox/files/8/process/', { post: true }])
  wrapper.unmount()
})

it('普通岗位只能上传，不能看到目录删除操作', async () => {
  const wrapper = await render()
  expect(wrapper.find('[aria-label^="删除目录"]').exists()).toBe(false)
  expect(wrapper.find('[aria-label="放入工行流水"]').exists()).toBe(true)
  wrapper.unmount()
})

it('管理员搜索并确认删除空目录，取消或已有文件时不删除', async () => {
  const rows = ['银行流水', '送货单', '采购单', '项目任务', '报销票据'].map((name, i) => ({
    ...folder, name, id: i + 1, files: i === 0 ? 1 : 0, waiting: 0, revision: 'version1', flow_label: name
  }))
  vi.mocked(read).mockImplementation(async path => path.endsWith('folders/')
    ? { editable: true, folders: rows, flows: [], trial: { days: 90, accepted: 0, undone: 0 }, ai: { ready: true } }
    : { count: 0, results: [] })
  const dialog = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValueOnce('confirm' as never)
  const wrapper = await render()
  try {
    expect(wrapper.get('[aria-label="删除目录银行流水"]').attributes('disabled')).toBeDefined()
    await wrapper.get('input[aria-label="搜索收件目录"]').setValue('送货')
    expect(wrapper.findAll('.inbox-folder')).toHaveLength(1)
    const button = wrapper.get('[aria-label="删除目录送货单"]')
    await button.trigger('click')
    await flushPromises()
    expect(write).not.toHaveBeenCalled()
    vi.mocked(write).mockResolvedValue({ id: 2 })
    await button.trigger('click')
    await flushPromises()
    expect(write).toHaveBeenCalledWith('/business/inbox/folders/2/', { revision: 'version1' }, expect.any(String), 'delete')
  } finally { dialog.mockRestore(); wrapper.unmount() }
})

it('混合文件先分拣、跳过重复，手选后一次确认，失败只重试原文件', async () => {
  vi.mocked(read).mockImplementation(async path => path.endsWith('folders/')
    ? { editable: false, folders: [{ ...folder, revision: 'v1', auto_post: true }, { ...folder, id: 2, name: '旧目录', is_active: false }], flows: [], ai: { ready: true } }
    : { count: 0, results: [] })
  const wrapper = await render()
  vi.mocked(write).mockResolvedValueOnce({ folder: 1, revision: 'v1', sha256: 'a', reason: '本方账号匹配' })
    .mockResolvedValueOnce({ folder: null, sha256: 'b', reason: '请核对' })
    .mockResolvedValueOnce({ sha256: 'a' }).mockResolvedValueOnce({ existing: 7, reason: '已收到' })
  const area = wrapper.get('.sorter')
  await area.get('input[type=checkbox]').setValue(true)
  await area.trigger('drop', { dataTransfer: { files: ['甲', '乙', '丙', '丁'].map(n => new File([n], n + '.xlsx')) } })
  await flushPromises()
  const calls = vi.mocked(write).mock.calls
  expect(calls.map(c => c[0])).toEqual(Array(4).fill('/business/inbox/sort/'))
  expect((calls[0]![1] as FormData).get('use_ai')).toBe('1')
  expect(area.text()).toContain('本方账号匹配')
  expect(area.text()).toContain('已跳过')
  expect(area.text()).toContain('自动入账')
  expect(area.text()).not.toContain('旧目录')
  expect(area.findAll('select')).toHaveLength(2)
  expect(area.text()).toContain('确认投递 1 份')
  await area.get('[aria-label="乙.xlsx 的投递目录"]').setValue('1')
  const confirm = () => area.findAll('button').find(b => b.text().includes('确认投递'))!
  expect(confirm().text()).toContain('2 份')
  vi.mocked(write).mockResolvedValueOnce(file).mockRejectedValueOnce(new Error('连接中断'))
  await confirm().trigger('click')
  await flushPromises()
  expect(calls[4]![0]).toBe('/business/inbox/folders/1/upload/')
  expect((calls[4]![1] as FormData).get('revision')).toBe('v1')
  expect(confirm().text()).toContain('1 份')
  vi.mocked(write).mockResolvedValueOnce(file)
  await confirm().trigger('click')
  await flushPromises()
  expect(calls).toHaveLength(7)
  expect(calls[6]![2]).toBe(calls[5]![2])
  expect(confirm().attributes('disabled')).toBeDefined()
  wrapper.unmount()
})

it('目录版本不符时不得照旧投递，模型开关默认关闭', async () => {
  const wrapper = await render()
  vi.mocked(write).mockResolvedValueOnce({ folder: 1, revision: 'old' })
  await wrapper.get('.sorter').trigger('drop', { dataTransfer: { files: [new File(['x'], '原件.xlsx')] } })
  await flushPromises()
  expect((vi.mocked(write).mock.calls[0]![1] as FormData).has('use_ai')).toBe(false)
  expect(wrapper.text()).toContain('目录设置已变化')
  expect(wrapper.text()).toContain('确认投递 0 份')
  wrapper.unmount()
})

it('本人勾选同目录多份原件，核对后仅提交预览标识、事由和项目，不回传金额', async () => {
  const receipt = { ...file, name: '车票.pdf', ready: 0, flow: 'ticket', claim_ready: true, status: 'pending' }
  files = [receipt, { ...receipt, id: 8, name: '住宿.pdf' }, { ...receipt, id: 9, folder: 2, name: '其他.pdf' }, file]
  vi.mocked(write).mockResolvedValueOnce({
    review_id: 'proof', amount: '79.00', title: '出差', project: 5, projects: [{ id: 5, label: 'A2601' }],
    items: [{ number: '12345678', amount: '39.50' }, { number: '12345679', amount: '39.50' }],
  }).mockResolvedValueOnce({ code: 'BX01' })
  const wrapper = await render()
  const boxes = wrapper.findAll('input[aria-label^="选择报销"]')
  expect(boxes).toHaveLength(3)
  await boxes[0]!.setValue(true)
  expect(boxes[2]!.attributes('disabled')).toBeDefined()
  await boxes[1]!.setValue(true)
  await wrapper.findAll('button').find(b => b.text() === '合并报销（2）')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/inbox/claims/', { files: [7, 8] }, expect.any(String))
  expect(wrapper.text()).toContain('合计 ¥79.00')
  await wrapper.findAll('button').find(b => b.text() === '提交报销并附原件')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenLastCalledWith('/business/inbox/claims/', {
    files: [7, 8], review_id: 'proof', project: 5, title: '出差',
  }, expect.any(String))
  expect(wrapper.emitted('changed')).toHaveLength(1)
  wrapper.unmount()
})

it('切换账号后丢弃之前的核对结果', async () => {
  files = [{ ...file, ready: 0, flow: 'ticket', claim_ready: true, status: 'pending' }]
  let reply!: (value: object) => void
  vi.mocked(write).mockImplementationOnce(() => new Promise(resolve => { reply = resolve }))
  const wrapper = await render()
  await wrapper.findAll('button').find(b => b.text() === '发起报销')!.trigger('click')
  user.value = { id: 7, roles: ['member'] }
  reply({ title: '之前的报销', amount: '89.00', items: [] })
  await flushPromises()
  expect(wrapper.text()).not.toContain('提交报销并附原件')
  expect(write).toHaveBeenCalledTimes(1)
  wrapper.unmount()
})
