<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { today } from '../forms'
import { slipRoute } from '../modules/inventory'
import { can } from '../session'
import { money } from '../utils/money'
import { quantityText } from '../utils/quantity'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

const props = defineProps<{ revision?: number; projectId?: number }>()
const emit = defineEmits<{ changed: [] }>()

type ScanMode = 'issue' | 'receive' | 'lookup'
interface Feedback {
  tone: 'success' | 'error' | 'warning' | 'info'
  text: string
  time: string
  code: string
}
interface IssueRow extends Row {
  picked: number
}
interface ReceiveRow extends Row {
  goodQty: number
  quarantineQty: number
}

const canWarehouse = computed(() => can(['admin', 'warehouse']))
const mode = ref<ScanMode>(canWarehouse.value ? 'issue' : 'lookup')
const scanInput = ref('')
const scanBusy = ref(false)
const scanInputRef = ref<{ focus?: () => void } | null>(null)
const feedback = ref<Feedback | null>(null)
const recentLogs = ref<Feedback[]>([])

// 摄像头原生 BarcodeDetector 支持（零额外依赖；不支持的浏览器自动隐藏按钮）
const cameraSupported = ref(false)
const cameraActive = ref(false)
const videoRef = ref<HTMLVideoElement | null>(null)
let mediaStream: MediaStream | null = null
let scanRaf = 0
let lastCameraCode = ''
let lastCameraAt = 0

// 模式一：防错扫码领料（按项目 BOM）
const projects = ref<Row[]>([])
const selectedProject = ref<number | null>(props.projectId || null)
const bomMeta = ref<{ project_code: string; project_name: string; pending_items: number; missing_items: number } | null>(null)
const bomLines = ref<IssueRow[]>([])
const bomLoading = ref(false)
const recipient = ref('')
const issueReason = ref('')
const confirmShared = ref(false)
const issueSubmitting = ref(false)
const issuedSlip = ref<{ id: number; code: string } | null>(null)

// 模式二：扫码收货（按采购单）
const openPurchases = ref<Row[]>([])
const selectedPurchaseId = ref<number | null>(null)
const activePurchase = ref<Row | null>(null)
const receiveLines = ref<ReceiveRow[]>([])
const receiveLoading = ref(false)
const locations = ref<string[]>([])
const targetLocation = ref('主仓')
const receiveAsQuarantine = ref(false)
const receivedDate = ref(today())
const receiveReason = ref('')
const receiveSubmitting = ref(false)

// 模式三：扫码查库
const lookupResult = ref<Row | null>(null)

function nowTime() {
  return new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

function recordFeedback(tone: Feedback['tone'], code: string, text: string) {
  const item: Feedback = { tone, code, text, time: nowTime() }
  feedback.value = item
  recentLogs.value = [item, ...recentLogs.value].slice(0, 8)
}

function parseRaw(raw: string) {
  const text = raw.trim()
  if (text.startsWith('ERP|')) {
    const parts = text.split('|')
    return { kind: 'item', code: (parts[1] || '').trim(), location: (parts[2] || '').trim() }
  }
  const upper = text.toUpperCase()
  for (const [prefix, kind] of [['ITEM:', 'item'], ['PO:', 'purchase'], ['PRJ:', 'project'], ['LOC:', 'location']] as const) {
    if (upper.startsWith(prefix)) return { kind, code: text.slice(prefix.length).trim(), location: '' }
  }
  return { kind: 'auto', code: text, location: '' }
}

function focusInput() {
  void nextTick(() => scanInputRef.value?.focus?.())
}

async function loadOptions() {
  if (!canWarehouse.value) return
  try {
    const [projRes, approvedRes, partialRes, locs] = await Promise.all([
      read('/business/projects/', { page_size: 200 }),
      read('/business/purchases/', { status: 'approved', page_size: 100 }),
      read('/business/purchases/', { status: 'partial', page_size: 100 }),
      read('/business/stocks/locations/'),
    ])
    projects.value = (projRes?.results || []).filter((p: Row) => ['active', 'delivering'].includes(String(p.status)))
    openPurchases.value = [...(approvedRes?.results || []), ...(partialRes?.results || [])]
    locations.value = Array.isArray(locs) ? locs.filter(Boolean) : []
    if (locations.value.length && !locations.value.includes(targetLocation.value)) {
      targetLocation.value = locations.value[0]
    }
  } catch {
    // 静默兜底，用户仍可通过扫码单号直接加载
  }
}

async function loadProjectBom(pid: number | null) {
  bomLines.value = []
  bomMeta.value = null
  confirmShared.value = false
  if (!pid || !canWarehouse.value) return
  bomLoading.value = true
  try {
    const data = await read('/business/stocks/bom-issue/', { project: pid })
    bomMeta.value = {
      project_code: String(data?.project_code || ''),
      project_name: String(data?.project_name || ''),
      pending_items: Number(data?.pending_items || 0),
      missing_items: Number(data?.missing_items || 0),
    }
    bomLines.value = (data?.lines || []).map((row: Row) => ({ ...row, picked: 0 }))
  } catch (e) {
    recordFeedback('error', `项目#${pid}`, `加载项目 BOM 失败：${message(e)}`)
  } finally {
    bomLoading.value = false
  }
}

function hydratePurchase(po: Row) {
  activePurchase.value = po
  selectedPurchaseId.value = Number(po.id)
  receiveLines.value = (po.lines || []).map((line: Row) => {
    const open = line.open_quantity != null
      ? Number(line.open_quantity)
      : Math.max(
          0,
          Number(line.quantity || 0)
            + Number(line.replace_quantity || 0)
            - Number(line.received_quantity || 0)
            - Number(line.cancelled_quantity || 0)
            - Number(line.pending_quantity || 0),
        )
    return {
      ...line,
      line: line.line ?? line.id,
      open_quantity: open,
      goodQty: 0,
      quarantineQty: 0,
    }
  })
}

async function loadPurchaseDetail(poId: number | null) {
  activePurchase.value = null
  receiveLines.value = []
  if (!poId || !canWarehouse.value) return
  receiveLoading.value = true
  try {
    const po = await read(`/business/purchases/${poId}/`)
    hydratePurchase(po)
  } catch (e) {
    recordFeedback('error', `PO#${poId}`, `加载采购单失败：${message(e)}`)
  } finally {
    receiveLoading.value = false
  }
}

function itemPickedTotal(itemId: number) {
  return bomLines.value
    .filter(row => Number(row.item) === itemId)
    .reduce((sum, row) => sum + Number(row.picked || 0), 0)
}

async function handleIssueScan(raw: string) {
  const parsed = parseRaw(raw)
  if (!parsed.code) return

  // 若尚未选项目或显式扫项目码，优先解析项目
  if (!selectedProject.value || parsed.kind === 'project') {
    const res = await read('/business/stocks/scan-resolve/', { code: raw })
    if (res?.kind === 'project' && res.project?.id) {
      selectedProject.value = Number(res.project.id)
      await loadProjectBom(selectedProject.value)
      recordFeedback('success', raw, `已切换领料项目：${res.project.code} ${res.project.name}`)
      return
    }
    if (!selectedProject.value) {
      recordFeedback('warning', raw, '请先在上方选择领料项目（或直接扫描项目编号）。')
      return
    }
  }

  const codeLower = parsed.code.toLowerCase()
  const locLower = parsed.location.toLowerCase()
  const candidates = bomLines.value.filter(
    row =>
      String(row.item_code || '').toLowerCase() === codeLower
      || (row.drawing_number && String(row.drawing_number).toLowerCase() === codeLower),
  )

  if (!candidates.length) {
    // 尝试查一下是不是扫了别的项目编码
    const res = await read('/business/stocks/scan-resolve/', { code: raw })
    if (res?.kind === 'project' && res.project?.id) {
      selectedProject.value = Number(res.project.id)
      await loadProjectBom(selectedProject.value)
      recordFeedback('success', raw, `已切换领料项目：${res.project.code} ${res.project.name}`)
      return
    }
    const itemLabel = res?.kind === 'item' ? `${res.item.code} ${res.item.name}` : parsed.code
    recordFeedback(
      'error',
      raw,
      `防错拦截：物料「${itemLabel}」不在本项目待领 BOM 中或当前无可用库存，禁止错领！`,
    )
    return
  }

  // 优先匹配二维码携带的库位；否则选择第一个还有可用余量的库位
  const ordered = [...candidates].sort((a, b) => {
    const aMatch = locLower && String(a.location || '').toLowerCase() === locLower ? 0 : 1
    const bMatch = locLower && String(b.location || '').toLowerCase() === locLower ? 0 : 1
    return aMatch - bMatch
  })

  const itemId = Number(ordered[0].item)
  const bomRem = Number(ordered[0].bom_remaining || 0)
  const alreadyItem = itemPickedTotal(itemId)
  const itemRoom = Number((bomRem - alreadyItem).toFixed(3))
  if (itemRoom <= 0) {
    recordFeedback(
      'error',
      raw,
      `防错拦截：${ordered[0].item_code} ${ordered[0].item_name} 已达本项目 BOM 未领上限（${quantityText(bomRem)} ${ordered[0].unit || ''}），禁止超领！`,
    )
    return
  }

  const target = ordered.find(row => Number(row.available || 0) - Number(row.picked || 0) > 0)
  if (!target) {
    recordFeedback(
      'error',
      raw,
      `防错拦截：${ordered[0].item_code} ${ordered[0].item_name} 各库位可用库存已全部计入本次领料，无法继续增加！`,
    )
    return
  }

  const stockRoom = Number((Number(target.available || 0) - Number(target.picked || 0)).toFixed(3))
  const step = Math.min(1, itemRoom, stockRoom)
  target.picked = Number((Number(target.picked || 0) + step).toFixed(3))
  recordFeedback(
    'success',
    raw,
    `校验通过：${target.item_code} ${target.item_name}（库位 ${target.location}）+${quantityText(step)}，本次累计 ${quantityText(target.picked)} / BOM 未领 ${quantityText(bomRem)}`,
  )
}

async function handleReceiveScan(raw: string) {
  const parsed = parseRaw(raw)
  if (!parsed.code) return

  if (!activePurchase.value || parsed.kind === 'purchase') {
    const res = await read('/business/stocks/scan-resolve/', { code: raw })
    if (res?.kind === 'purchase' && res.purchase?.id) {
      if (!['approved', 'partial'].includes(String(res.purchase.status))) {
        recordFeedback('error', raw, `防错拦截：采购单 ${res.purchase.code} 当前状态不可收货（仅已批准/部分收货可收货）。`)
        return
      }
      hydratePurchase(res.purchase)
      recordFeedback('success', raw, `已锁定收货采购单：${res.purchase.code}（${res.purchase.supplier_name}）`)
      return
    }
    if (!activePurchase.value) {
      recordFeedback('warning', raw, '请先在上方选择待收货采购单（或直接扫描采购单号）。')
      return
    }
  }

  const codeLower = parsed.code.toLowerCase()
  const candidates = receiveLines.value.filter(
    row =>
      String(row.item_code || '').toLowerCase() === codeLower
      || (row.drawing_number && String(row.drawing_number).toLowerCase() === codeLower),
  )

  if (!candidates.length) {
    const res = await read('/business/stocks/scan-resolve/', { code: raw })
    if (res?.kind === 'purchase' && res.purchase?.id) {
      if (!['approved', 'partial'].includes(String(res.purchase.status))) {
        recordFeedback('error', raw, `防错拦截：采购单 ${res.purchase.code} 当前状态不可收货。`)
        return
      }
      hydratePurchase(res.purchase)
      recordFeedback('success', raw, `已切换采购单：${res.purchase.code}（${res.purchase.supplier_name}）`)
      return
    }
    const itemLabel = res?.kind === 'item' ? `${res.item.code} ${res.item.name}` : parsed.code
    recordFeedback(
      'error',
      raw,
      `防错拦截：物料「${itemLabel}」不在采购单 ${activePurchase.value.code} 的明细中！`,
    )
    return
  }

  if (candidates.every(row => row.revision_pending)) {
    recordFeedback('error', raw, `防错拦截：${candidates[0].item_code} 属于换版改单待采购确认明细，暂不可收货！`)
    return
  }

  const target = candidates.find(
    row => !row.revision_pending && Number(row.open_quantity || 0) - Number(row.goodQty || 0) - Number(row.quarantineQty || 0) > 0,
  )
  if (!target) {
    recordFeedback(
      'error',
      raw,
      `防错拦截：${candidates[0].item_code} ${candidates[0].item_name} 已达本采购单未收上限（${quantityText(candidates[0].open_quantity)}），禁止超收！`,
    )
    return
  }

  const room = Number((Number(target.open_quantity || 0) - Number(target.goodQty || 0) - Number(target.quarantineQty || 0)).toFixed(3))
  const step = Math.min(1, room)
  if (receiveAsQuarantine.value) {
    target.quarantineQty = Number((Number(target.quarantineQty || 0) + step).toFixed(3))
    recordFeedback(
      'warning',
      raw,
      `已计入待检隔离：${target.item_code} ${target.item_name} +${quantityText(step)}（隔离累计 ${quantityText(target.quarantineQty)}）`,
    )
  } else {
    target.goodQty = Number((Number(target.goodQty || 0) + step).toFixed(3))
    recordFeedback(
      'success',
      raw,
      `扫码收货 +${quantityText(step)}：${target.item_code} ${target.item_name}（合格累计 ${quantityText(target.goodQty)} / 待收 ${quantityText(target.open_quantity)}）`,
    )
  }
}

async function handleLookupScan(raw: string) {
  const res = await read('/business/stocks/scan-resolve/', { code: raw })
  lookupResult.value = res
  if (res?.kind === 'unknown') {
    recordFeedback('error', raw, String(res.message || `未找到「${raw}」匹配记录。`))
  } else if (res?.kind === 'item') {
    recordFeedback('success', raw, `识别物料：${res.item.code} ${res.item.name}，在库合计 ${quantityText(res.total_quantity)} ${res.item.unit || ''}`)
  } else if (res?.kind === 'location') {
    recordFeedback('success', raw, `识别库位：${res.location}，共 ${res.total_lines} 种在库物料`)
  } else if (res?.kind === 'purchase') {
    recordFeedback('success', raw, `识别采购单：${res.purchase.code}（${res.purchase.supplier_name}）`)
  } else if (res?.kind === 'project') {
    recordFeedback('success', raw, `识别项目：${res.project.code} ${res.project.name}`)
  }
}

async function processScan(rawOverride?: string) {
  const raw = (rawOverride ?? scanInput.value).trim()
  if (!raw || scanBusy.value) return
  scanInput.value = ''
  scanBusy.value = true
  try {
    if (mode.value === 'issue' && canWarehouse.value) {
      await handleIssueScan(raw)
    } else if (mode.value === 'receive' && canWarehouse.value) {
      await handleReceiveScan(raw)
    } else {
      await handleLookupScan(raw)
    }
  } catch (e) {
    recordFeedback('error', raw, message(e))
  } finally {
    scanBusy.value = false
    focusInput()
  }
}

const pickedIssueLines = computed(() => bomLines.value.filter(row => Number(row.picked || 0) > 0))
async function submitIssue() {
  if (!selectedProject.value || !pickedIssueLines.value.length || issueSubmitting.value) return
  issueSubmitting.value = true
  issuedSlip.value = null
  try {
    const res = await write(
      '/business/stocks/bom-issue/',
      {
        project: selectedProject.value,
        lines: pickedIssueLines.value.map(row => ({ stock: row.stock, quantity: String(row.picked) })),
        ...(recipient.value.trim() ? { recipient: recipient.value.trim() } : {}),
        ...(issueReason.value.trim() ? { reason: issueReason.value.trim() } : {}),
        ...(confirmShared.value ? { confirm_shared: true } : {}),
      },
      requestKey(),
    )
    issuedSlip.value = res?.slip ? { id: Number(res.slip), code: String(res.slip_code || '') } : null
    ElMessage.success(`扫码领料成功${res?.slip_code ? `，已生成领料单 ${res.slip_code}` : ''}。`)
    recordFeedback('success', res?.slip_code || '领料过账', `已成功过账 ${pickedIssueLines.value.length} 行领料明细。`)
    confirmShared.value = false
    await loadProjectBom(selectedProject.value)
    emit('changed')
  } catch (e) {
    const err = message(e)
    recordFeedback('error', '领料过账失败', err)
    ElMessage.error(err)
  } finally {
    issueSubmitting.value = false
    focusInput()
  }
}

const pickedReceiveLines = computed(() =>
  receiveLines.value.filter(row => Number(row.goodQty || 0) > 0 || Number(row.quarantineQty || 0) > 0),
)
async function submitReceive() {
  if (!activePurchase.value?.id || !pickedReceiveLines.value.length || receiveSubmitting.value) return
  if (!targetLocation.value.trim()) {
    ElMessage.warning('请填写收货入库库位。')
    return
  }
  receiveSubmitting.value = true
  try {
    const isNewLoc = locations.value.length > 0 && !locations.value.includes(targetLocation.value.trim())
    await write(
      `/business/purchases/${activePurchase.value.id}/receive/`,
      {
        location: targetLocation.value.trim(),
        ...(isNewLoc ? { new_location: true } : {}),
        received_date: receivedDate.value || today(),
        ...(receiveReason.value.trim() ? { reason: receiveReason.value.trim() } : {}),
        lines: pickedReceiveLines.value.map(row => ({
          line: row.line,
          quantity: String(row.goodQty || 0),
          ...(Number(row.quarantineQty || 0) > 0 ? { pending_quantity: String(row.quarantineQty) } : {}),
        })),
      },
      requestKey(),
    )
    ElMessage.success(`采购单 ${activePurchase.value.code} 扫码收货成功！`)
    recordFeedback('success', activePurchase.value.code, `已成功入库 ${pickedReceiveLines.value.length} 行采购明细。`)
    await Promise.all([loadOptions(), loadPurchaseDetail(activePurchase.value.id)])
    emit('changed')
  } catch (e) {
    const err = message(e)
    recordFeedback('error', '收货过账失败', err)
    ElMessage.error(err)
  } finally {
    receiveSubmitting.value = false
    focusInput()
  }
}

function jumpToProjectIssue(projectId: number) {
  mode.value = 'issue'
  selectedProject.value = projectId
  void loadProjectBom(projectId)
  focusInput()
}

function jumpToPurchaseReceive(po: Row) {
  mode.value = 'receive'
  hydratePurchase(po)
  focusInput()
}

// 手机摄像头扫码（仅浏览器原生支持 BarcodeDetector 时启用）
async function startCamera() {
  if (!cameraSupported.value || cameraActive.value) return
  try {
    const BarcodeDetectorCtor = (window as unknown as { BarcodeDetector?: new (opts: { formats: string[] }) => { detect: (el: HTMLVideoElement) => Promise<Array<{ rawValue: string }>> } }).BarcodeDetector
    if (!BarcodeDetectorCtor || !navigator.mediaDevices?.getUserMedia) return
    const detector = new BarcodeDetectorCtor({ formats: ['qr_code', 'code_128', 'ean_13', 'code_39'] })
    mediaStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' } })
    cameraActive.value = true
    await nextTick()
    if (videoRef.value) {
      videoRef.value.srcObject = mediaStream
      await videoRef.value.play()
    }
    const tick = async () => {
      if (!cameraActive.value || !videoRef.value) return
      try {
        const codes = await detector.detect(videoRef.value)
        if (codes.length && codes[0].rawValue) {
          const code = codes[0].rawValue.trim()
          const now = Date.now()
          if (code && (code !== lastCameraCode || now - lastCameraAt > 1500)) {
            lastCameraCode = code
            lastCameraAt = now
            await processScan(code)
          }
        }
      } catch {
        // 单帧识别失败忽略继续
      }
      if (cameraActive.value) scanRaf = window.requestAnimationFrame(tick)
    }
    scanRaf = window.requestAnimationFrame(tick)
  } catch (e) {
    stopCamera()
    ElMessage.warning(`无法启动摄像头扫码：${message(e)}`)
  }
}

function stopCamera() {
  cameraActive.value = false
  if (scanRaf) {
    window.cancelAnimationFrame(scanRaf)
    scanRaf = 0
  }
  if (mediaStream) {
    mediaStream.getTracks().forEach(t => t.stop())
    mediaStream = null
  }
}

watch(() => props.projectId, pid => {
  if (pid && mode.value === 'issue' && pid !== selectedProject.value) {
    selectedProject.value = pid
    void loadProjectBom(pid)
  }
})
watch(() => props.revision, () => {
  void loadOptions()
  if (selectedProject.value && mode.value === 'issue') void loadProjectBom(selectedProject.value)
  if (activePurchase.value?.id && mode.value === 'receive') void loadPurchaseDetail(activePurchase.value.id)
})

onMounted(() => {
  cameraSupported.value = typeof window !== 'undefined' && 'BarcodeDetector' in window && Boolean(navigator.mediaDevices?.getUserMedia)
  void loadOptions()
  if (selectedProject.value && canWarehouse.value) void loadProjectBom(selectedProject.value)
  focusInput()
})
onBeforeUnmount(stopCamera)
</script>

<template>
  <section class="scan-workstation">
    <header class="scan-header">
      <div>
        <h3>仓库扫码极速作业台</h3>
        <p class="muted">支持 USB / 蓝牙扫码枪（扫入回车即校验）与手机摄像头，兼容系统二维码标签（<code>ERP|物料编码|库位</code>）、图号、采购单号、项目号与库位。</p>
      </div>
      <el-radio-group v-model="mode" size="small" aria-label="扫码作业模式" @change="focusInput">
        <el-radio-button v-if="canWarehouse" value="issue">防错扫码领料</el-radio-button>
        <el-radio-button v-if="canWarehouse" value="receive">扫码收货</el-radio-button>
        <el-radio-button value="lookup">扫码查库</el-radio-button>
      </el-radio-group>
    </header>

    <div class="scan-bar">
      <el-input
        ref="scanInputRef"
        v-model="scanInput"
        size="large"
        clearable
        :placeholder="mode === 'issue' ? '扫入物料二维码/编码（或项目编号）后回车，自动按 BOM 防错累加…' : mode === 'receive' ? '扫入采购单号或到货物料二维码/编码后回车…' : '扫入物料二维码、编码、图号、库位、采购单号或项目号…'"
        aria-label="扫码输入框"
        @keyup.enter="processScan()"
      />
      <el-button type="primary" size="large" :loading="scanBusy" @click="processScan()">识别 / 校验</el-button>
      <el-button v-if="cameraSupported && !cameraActive" size="large" plain @click="startCamera">手机摄像头扫码</el-button>
      <el-button v-if="cameraActive" size="large" type="danger" plain @click="stopCamera">关闭摄像头</el-button>
    </div>

    <div v-if="cameraActive" class="camera-box">
      <video ref="videoRef" playsinline muted class="camera-video" />
      <span class="muted">请将物料二维码或条形码对准取景框，识别后自动累加并防抖 1.5 秒。</span>
    </div>

    <el-alert
      v-if="feedback"
      :title="feedback.text"
      :type="feedback.tone"
      :closable="false"
      show-icon
      class="scan-feedback"
      role="status"
    />

    <!-- 模式一：防错扫码领料 -->
    <div v-if="mode === 'issue' && canWarehouse" class="scan-body">
      <div class="scan-controls">
        <el-select
          v-model="selectedProject"
          filterable
          clearable
          placeholder="选择领料项目（也可直接扫项目号）"
          style="min-width: 260px"
          @change="() => loadProjectBom(selectedProject)"
        >
          <el-option v-for="p in projects" :key="p.id" :value="p.id" :label="`${p.code} · ${p.name}`" />
        </el-select>
        <el-input v-model="recipient" placeholder="领料人（选填，如装配班 张师傅）" style="max-width: 220px" />
        <el-input v-model="issueReason" placeholder="领料说明（选填）" style="max-width: 220px" />
        <el-checkbox v-model="confirmShared">允许领用其他项目到货</el-checkbox>
        <el-button type="success" :disabled="!pickedIssueLines.length" :loading="issueSubmitting" @click="submitIssue">
          确认过账并生成领料单（{{ pickedIssueLines.length }} 行）
        </el-button>
      </div>

      <section v-if="issuedSlip" class="slip-banner" role="status">
        <strong>扫码领料成功 · 领料单 {{ issuedSlip.code }}</strong>
        <router-link class="el-button el-button--primary el-button--small" :to="slipRoute(issuedSlip.id)">查看 / 打印领料单</router-link>
      </section>

      <p v-if="bomMeta" class="muted scan-summary">
        当前项目：<strong>{{ bomMeta.project_code }} {{ bomMeta.project_name }}</strong> · 待领 BOM 物料 {{ bomMeta.pending_items }} 种（其中 {{ bomMeta.missing_items }} 种当前无库存）。
      </p>

      <el-table v-if="selectedProject" v-loading="bomLoading" :data="bomLines" border size="small" empty-text="本项目当前没有可领的在库 BOM 物料">
        <el-table-column prop="item_code" label="物料编码" min-width="120" />
        <el-table-column prop="item_name" label="物料名称" min-width="150" show-overflow-tooltip />
        <el-table-column prop="specification" label="规格" min-width="120" show-overflow-tooltip />
        <el-table-column prop="assembly_units" label="装配单元" min-width="110" show-overflow-tooltip />
        <el-table-column prop="location" label="库位" width="100" />
        <el-table-column label="BOM 未领" width="100" align="right">
          <template #default="{ row }">{{ quantityText(row.bom_remaining) }} {{ row.unit }}</template>
        </el-table-column>
        <el-table-column label="库位可用" width="100" align="right">
          <template #default="{ row }">{{ quantityText(row.available) }}</template>
        </el-table-column>
        <el-table-column label="本次扫码领料" width="150" align="right">
          <template #default="{ row }">
            <el-input-number
              v-model="row.picked"
              :min="0"
              :max="Math.min(Number(row.available || 0), Number(row.bom_remaining || 0))"
              :precision="3"
              :step="1"
              size="small"
              controls-position="right"
            />
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 模式二：扫码收货 -->
    <div v-else-if="mode === 'receive' && canWarehouse" class="scan-body">
      <div class="scan-controls">
        <el-select
          v-model="selectedPurchaseId"
          filterable
          clearable
          placeholder="选择待收货采购单（或直接扫采购单号）"
          style="min-width: 280px"
          @change="() => loadPurchaseDetail(selectedPurchaseId)"
        >
          <el-option
            v-for="po in openPurchases"
            :key="po.id"
            :value="po.id"
            :label="`${po.code} · ${po.supplier_name || ''} · ${po.project_name || ''}`"
          />
        </el-select>
        <el-input v-model="targetLocation" placeholder="入库库位（如 主仓）" style="max-width: 150px" />
        <el-input v-model="receivedDate" type="date" style="max-width: 160px" aria-label="实际收货日期" />
        <el-input v-model="receiveReason" placeholder="送货单号 / 备注（选填）" style="max-width: 200px" />
        <el-switch v-model="receiveAsQuarantine" active-text="扫码计入待检隔离" inactive-text="扫码合格入库" />
        <el-button type="success" :disabled="!pickedReceiveLines.length" :loading="receiveSubmitting" @click="submitReceive">
          确认扫码收货（{{ pickedReceiveLines.length }} 行）
        </el-button>
      </div>

      <p v-if="activePurchase" class="muted scan-summary">
        当前采购单：<strong>{{ activePurchase.code }}</strong> · 供应商：{{ activePurchase.supplier_name }} · 项目：{{ activePurchase.project_code }} {{ activePurchase.project_name }}
      </p>

      <el-table v-if="activePurchase" v-loading="receiveLoading" :data="receiveLines" border size="small" empty-text="该采购单没有明细">
        <el-table-column prop="item_code" label="物料编码" min-width="120" />
        <el-table-column prop="item_name" label="物料名称" min-width="150" show-overflow-tooltip />
        <el-table-column prop="specification" label="规格" min-width="120" show-overflow-tooltip />
        <el-table-column label="未收余量" width="100" align="right">
          <template #default="{ row }">{{ quantityText(row.open_quantity) }} {{ row.unit }}</template>
        </el-table-column>
        <el-table-column label="本次合格入库" width="145" align="right">
          <template #default="{ row }">
            <el-input-number
              v-model="row.goodQty"
              :min="0"
              :max="Math.max(0, Number(row.open_quantity || 0) - Number(row.quarantineQty || 0))"
              :disabled="row.revision_pending || Number(row.open_quantity || 0) <= 0"
              :precision="3"
              :step="1"
              size="small"
              controls-position="right"
            />
          </template>
        </el-table-column>
        <el-table-column label="本次隔离待检" width="145" align="right">
          <template #default="{ row }">
            <el-input-number
              v-model="row.quarantineQty"
              :min="0"
              :max="Math.max(0, Number(row.open_quantity || 0) - Number(row.goodQty || 0))"
              :disabled="row.revision_pending || Number(row.open_quantity || 0) <= 0"
              :precision="3"
              :step="1"
              size="small"
              controls-position="right"
            />
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 模式三：扫码查库 -->
    <div v-else class="scan-body">
      <div v-if="lookupResult?.kind === 'item'" class="lookup-card">
        <header class="lookup-head">
          <div>
            <strong>{{ lookupResult.item.code }} · {{ lookupResult.item.name }}</strong>
            <span class="muted">{{ [lookupResult.item.specification, lookupResult.item.brand, lookupResult.item.drawing_number ? `图号 ${lookupResult.item.drawing_number}` : ''].filter(Boolean).join(' · ') }}</span>
          </div>
          <div class="lookup-kpis">
            <el-tag type="primary" effect="plain">全仓合计 {{ quantityText(lookupResult.total_quantity) }} {{ lookupResult.item.unit }}</el-tag>
            <el-tag v-if="lookupResult.total_value != null" type="info" effect="plain">库存金额 ¥ {{ money(lookupResult.total_value) }}</el-tag>
          </div>
        </header>
        <el-table :data="lookupResult.stocks" border size="small" empty-text="当前全仓无库存记录">
          <el-table-column prop="location" label="库位" width="120" />
          <el-table-column label="库存数量" width="120" align="right">
            <template #default="{ row }">{{ quantityText(row.quantity) }} {{ row.unit }}</template>
          </el-table-column>
          <el-table-column label="最近异动" width="140">
            <template #default="{ row }">{{ row.last_move_date || '—' }}</template>
          </el-table-column>
          <el-table-column label="库龄状态" width="130">
            <template #default="{ row }">
              <el-tag v-if="row.is_stale" type="warning" size="small">呆滞 {{ row.stale_days }} 天</el-tag>
              <el-tag v-else type="success" size="small">正常（{{ row.stale_days }} 天）</el-tag>
            </template>
          </el-table-column>
          <el-table-column v-if="lookupResult.total_value != null" label="单位成本" width="120" align="right">
            <template #default="{ row }">¥ {{ money(row.unit_cost) }}</template>
          </el-table-column>
          <el-table-column v-if="lookupResult.total_value != null" label="库位金额" width="130" align="right">
            <template #default="{ row }">¥ {{ money(row.stock_value) }}</template>
          </el-table-column>
        </el-table>
      </div>

      <div v-else-if="lookupResult?.kind === 'location'" class="lookup-card">
        <header class="lookup-head">
          <strong>库位 {{ lookupResult.location }}</strong>
          <span class="muted">共 {{ lookupResult.total_lines }} 种在库物料</span>
        </header>
        <el-table :data="lookupResult.stocks" border size="small" empty-text="该库位当前为空">
          <el-table-column prop="item_code" label="物料编码" min-width="120" />
          <el-table-column prop="item_name" label="物料名称" min-width="160" />
          <el-table-column prop="specification" label="规格" min-width="120" />
          <el-table-column label="库存数量" width="120" align="right">
            <template #default="{ row }">{{ quantityText(row.quantity) }} {{ row.unit }}</template>
          </el-table-column>
          <el-table-column label="库龄状态" width="120">
            <template #default="{ row }">
              <el-tag v-if="row.is_stale" type="warning" size="small">呆滞 {{ row.stale_days }} 天</el-tag>
              <span v-else class="muted">正常</span>
            </template>
          </el-table-column>
        </el-table>
      </div>

      <div v-else-if="lookupResult?.kind === 'project'" class="lookup-card lookup-inline">
        <div>
          <strong>项目 {{ lookupResult.project.code }} · {{ lookupResult.project.name }}</strong>
          <span class="muted">状态：{{ lookupResult.project.status }} · 交期：{{ lookupResult.project.due_date || '未定' }}</span>
        </div>
        <div class="lookup-kpis">
          <el-button v-if="canWarehouse" type="primary" size="small" @click="jumpToProjectIssue(lookupResult.project.id)">去防错扫码领料</el-button>
          <router-link class="el-button el-button--small" :to="`/projects/${lookupResult.project.id}`">查看项目详情</router-link>
        </div>
      </div>

      <div v-else-if="lookupResult?.kind === 'purchase'" class="lookup-card lookup-inline">
        <div>
          <strong>采购单 {{ lookupResult.purchase.code }}</strong>
          <span class="muted">{{ lookupResult.purchase.supplier_name }} · {{ lookupResult.purchase.project_code }} {{ lookupResult.purchase.project_name }}（{{ lookupResult.purchase.lines.length }} 行明细）</span>
        </div>
        <div class="lookup-kpis">
          <el-button
            v-if="canWarehouse && ['approved', 'partial'].includes(String(lookupResult.purchase.status))"
            type="primary"
            size="small"
            @click="jumpToPurchaseReceive(lookupResult.purchase)"
          >
            去扫码收货
          </el-button>
          <router-link class="el-button el-button--small" :to="`/purchases/${lookupResult.purchase.id}`">查看采购单</router-link>
        </div>
      </div>

      <p v-else class="muted">扫描或输入任意物料二维码、编码、图号、库位、采购单号或项目号，即可即时查询库存与状态。</p>
    </div>

    <aside v-if="recentLogs.length" class="scan-log" aria-label="本次扫码校验流水">
      <h4>最近扫码记录</h4>
      <ul>
        <li v-for="(item, idx) in recentLogs" :key="idx" :class="`log-${item.tone}`">
          <time>{{ item.time }}</time>
          <code>{{ item.code }}</code>
          <span>{{ item.text }}</span>
        </li>
      </ul>
    </aside>
  </section>
</template>

<style scoped>
.scan-workstation { display: flex; flex-direction: column; gap: 14px; }
.scan-header { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 12px; }
.scan-header h3 { margin: 0 0 4px; font-size: 16px; }
.scan-header p { margin: 0; font-size: 13px; }
.scan-bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.scan-bar :deep(.el-input) { flex: 1; min-width: 240px; }
.camera-box { display: flex; flex-direction: column; gap: 6px; align-items: flex-start; }
.camera-video { width: min(420px, 100%); max-height: 260px; border-radius: 8px; background: #0f172a; object-fit: cover; }
.scan-feedback { font-weight: 500; }
.scan-controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.scan-controls :deep(.el-select) { flex: 0 1 300px; width: min(300px, 100%); }
.scan-body { display: flex; flex-direction: column; gap: 12px; }
.scan-summary { margin: 0; font-size: 13px; }
.slip-banner { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; padding: 10px 14px; border: 1px solid #bbf7d0; border-radius: 6px; background: #f0fdf4; color: #166534; }
.lookup-card { border: 1px solid var(--surface-border); border-radius: 8px; padding: 14px; background: var(--panel); display: flex; flex-direction: column; gap: 10px; }
.lookup-inline { flex-direction: row; flex-wrap: wrap; align-items: center; justify-content: space-between; }
.lookup-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
.lookup-head > div:first-child { display: flex; flex-direction: column; gap: 2px; }
.lookup-kpis { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.scan-log { border-top: 1px solid var(--line); padding-top: 10px; }
.scan-log h4 { margin: 0 0 6px; font-size: 13px; color: var(--ink-3); }
.scan-log ul { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
.scan-log li { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; padding: 4px 8px; border-radius: 4px; background: var(--surface-alt, #f8fafc); }
.scan-log li.log-error { background: #fef2f2; color: #991b1b; }
.scan-log li.log-success { background: #f0fdf4; color: #166534; }
.scan-log li.log-warning { background: #fffbeb; color: #92400e; }
.scan-log time { color: var(--ink-4); font-variant-numeric: tabular-nums; }
</style>
