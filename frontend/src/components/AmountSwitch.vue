<script setup lang="ts">
import { nextTick, ref } from 'vue'

// “开关 + 数值”：关掉就是不启用（空值），打开才出现数值框。
const props = defineProps<{ label: string; unit?: string; disabled?: boolean; off?: string; integer?: boolean }>()
const value = defineModel<string | number>({ required: true })
const off = props.off ?? ''
const on = ref(String(value.value ?? '') !== off)
const input = ref<HTMLInputElement>()
async function toggle(event: Event) {
  on.value = (event.target as HTMLInputElement).checked
  value.value = on.value ? '' : off
  if (on.value) { await nextTick(); input.value?.focus() }
}
</script>

<template>
  <template v-if="on"><input ref="input" v-model.trim="value" required :inputmode="integer ? 'numeric' : 'decimal'" :disabled="disabled" :aria-label="label" /><span v-if="unit">{{ unit }}</span></template>
  <input class="switch" type="checkbox" role="switch" :checked="on" :disabled="disabled" :aria-label="`启用${label}`" @change="toggle" />
</template>
