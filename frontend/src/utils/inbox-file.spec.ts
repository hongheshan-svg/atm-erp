import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { read, readBlob, write } from '../api'
import { useInboxFile } from './inbox-file'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), readBlob: vi.fn() }))
const started = vi.fn()
const row = { id: 9, name: '票据.JPG', flow: 'ticket', status: 'pending' }
beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(read).mockResolvedValue({ results: [row] })
  vi.mocked(readBlob).mockResolvedValue(new Blob(['x']))
})

async function render(path = '/hr?section=claims&inbox=9', flow = 'ticket', ready = ref(true)) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:all(.*)*', component: { template: '<i/>' } }] })
  await router.push(path)
  let api!: ReturnType<typeof useInboxFile>
  mount(defineComponent({ setup() { api = useInboxFile(flow, () => ready.value, started); return () => null } }), { global: { plugins: [router] } })
  await flushPromises()
  return { api, router, ready }
}

it('取回原件交给识别入口，保存后标为已处理并去掉地址里的编号', async () => {
  const { api, router } = await render()
  const file = started.mock.calls[0]![0] as File
  expect([file.name, file.type]).toEqual(['票据.JPG', 'image/jpeg'])
  expect(write).not.toHaveBeenCalled()
  await api.finish()
  expect(vi.mocked(write).mock.calls[0]!.slice(0, 2)).toEqual(['/business/inbox/files/9/process/', { post: true }])
  expect(router.currentRoute.value.query).toEqual({ section: 'claims' })
})

it('入口没准备好时等着，别的流程的文件和处理过的文件不取', async () => {
  const waiting = await render(undefined, 'ticket', ref(false))
  expect(started).not.toHaveBeenCalled()
  waiting.ready.value = true
  await flushPromises()
  expect(started).toHaveBeenCalledTimes(1)
  await render(undefined, 'contract')
  expect(started).toHaveBeenCalledTimes(1)
  vi.mocked(read).mockResolvedValue({ results: [{ ...row, status: 'done' }] })
  const { api } = await render()
  expect(started).toHaveBeenCalledTimes(1)
  expect(api.inboxError.value).toContain('已经处理过')
})

it('改选了别的文件后，保存不再影响收件目录里的那份', async () => {
  const { api } = await render()
  api.release()
  await api.finish()
  expect(write).not.toHaveBeenCalled()
})

it('管理员打开他人票据的旧链接时不取原件代办', async () => {
  vi.mocked(read).mockResolvedValue({ results: [{ ...row, ticket_readonly: true }] })
  const { api } = await render()
  expect(api.inboxError.value).toContain('只能由上传人办理')
  expect(readBlob).not.toHaveBeenCalled()
  expect(started).not.toHaveBeenCalled()
})
