import { onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { readBlob, read, write } from '../api'
import { message, requestKey } from './request'

// 从收件目录点“去处理”过来：取回原件交给页面上原来的识别入口，保存后把那份文件标为已处理。
const TYPES: Record<string, string> = { jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', webp: 'image/webp', pdf: 'application/pdf' }

export function useInboxFile(flow: string, ready: () => unknown, start: (file: File) => unknown) {
  const route = useRoute()
  const router = useRouter()
  const inboxId = ref('')
  const inboxError = ref('')
  let taking = ''

  async function take() {
    const id = String(route?.query.inbox || '')
    if (!id || taking === id || !ready()) return
    taking = id
    inboxError.value = ''
    try {
      const row = (await read('/business/inbox/files/', { file: id })).results[0]
      if (!row || row.flow !== flow) return
      if (row.ticket_readonly) { inboxError.value = '个人报销票据只能由上传人办理。'; return }
      if (row.status !== 'pending') { inboxError.value = `收件目录里的“${row.name}”已经处理过，或需要重新处理。`; return }
      const blob = await readBlob(`/business/inbox/files/${id}/download/`)
      inboxId.value = id
      await start(new File([blob], row.name, { type: TYPES[String(row.name).split('.').pop()!.toLowerCase()] || '' }))
    } catch (e) { inboxError.value = `没有取到收件目录里的文件：${message(e)}` }
  }

  // 换成手工选的文件后，保存的就不是收件目录里的那份了。
  function release() { inboxId.value = '' }

  async function finish() {
    const id = inboxId.value
    if (!id) return
    inboxId.value = ''
    try {
      await write(`/business/inbox/files/${id}/process/`, { post: true }, requestKey())
      const { inbox: _inbox, ...query } = route.query
      await router.replace({ query })
    } catch (e) { inboxError.value = `已保存，但收件目录里的文件没有标为已处理：${message(e)}` }
  }

  onMounted(() => { void take() })
  watch([() => route?.query.inbox, ready], () => { void take() })
  return { inboxId, inboxError, release, finish }
}
