import { onBeforeUnmount, ref } from 'vue'
import { readBlob } from '../api'

export function useCompanyLogo() {
  const logoSrc = ref('')
  let generation = 0

  function revoke() {
    if (logoSrc.value) {
      URL.revokeObjectURL(logoSrc.value)
      logoSrc.value = ''
    }
  }

  async function loadLogo(enabled = true) {
    const current = ++generation
    revoke()
    if (!enabled) return
    try {
      const blob = await readBlob('/core/company/logo/')
      if (current === generation) logoSrc.value = URL.createObjectURL(blob)
    } catch {
      if (current === generation) logoSrc.value = ''
    }
  }

  onBeforeUnmount(() => {
    generation++
    revoke()
  })

  return { logoSrc, loadLogo }
}
