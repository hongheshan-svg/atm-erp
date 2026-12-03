<script setup lang="ts">
// ECharts 的唯一封装：按需注册柱状、折线、饼图、标线和 Canvas 渲染器，随容器尺寸自适应，卸载时释放实例。
// 图表只做直观呈现，数值始终能在旁边的表格或说明里读到，不依赖悬停。
import { onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { init, use, type ECharts, type EChartsCoreOption } from 'echarts/core'
import { BarChart, LineChart, PieChart } from 'echarts/charts'
import { AriaComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

use([BarChart, LineChart, PieChart, AriaComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent, CanvasRenderer])

const props = withDefaults(defineProps<{ option: EChartsCoreOption; label: string; height?: number }>(), { height: 280 })
const emit = defineEmits<{ select: [params: Record<string, unknown>] }>()
const host = ref<HTMLDivElement | null>(null)
const chart = shallowRef<ECharts | null>(null)
let observer: ResizeObserver | null = null

onMounted(() => {
  if (!host.value) return
  const instance = init(host.value, undefined, { renderer: 'canvas' })
  instance.setOption(props.option)
  instance.on('click', params => emit('select', params as unknown as Record<string, unknown>))
  chart.value = instance
  if (typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(() => instance.resize())
    observer.observe(host.value)
  }
})
watch(() => props.option, option => chart.value?.setOption(option, { notMerge: true }))
onBeforeUnmount(() => {
  observer?.disconnect()
  chart.value?.dispose()
  chart.value = null
})
</script>
<template>
  <div ref="host" class="echart" role="img" :aria-label="label" :style="{ height: `${height}px` }" />
</template>
<style scoped>
.echart { width: 100%; min-width: 0; }
</style>
