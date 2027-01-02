<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { write } from '../api'
import type { Row } from '../types'
import { message, requestKey } from '../utils/request'

// 收件目录设置（管理员）：一个目录只走一种流程，自动入账默认关闭。
const props = defineProps<{ modelValue: boolean; initialFlow?: string; folder: Row | null; flows: Row[]; trial: Row | null; drop?: Row | null }>()
const emit = defineEmits<{ 'update:modelValue': [value: boolean]; saved: [] }>()
const form = ref({ name: '', flow: 'bank', roles: [] as string[], account: '', auto_post: false, is_active: true, drop_user: '' as string | number, mail_from: '' })
const busy = ref(false)
const error = ref('')
watch(() => props.modelValue, open => {
  if (!open) return
  error.value = ''
  const row = props.folder
  const preset = props.flows.find(item => item.value === props.initialFlow) || props.flows[0]
  form.value = row
    ? { name: row.name, flow: row.flow, roles: [...row.roles], account: row.account, auto_post: row.auto_post, is_active: row.is_active, drop_user: row.drop_user || '', mail_from: (row.mail_from || []).join('\n') }
    : { name: props.initialFlow ? preset?.label || '' : '', flow: preset?.value || 'bank', roles: (preset?.roles || []).map((role: Row) => role.value), account: '', auto_post: false, is_active: true, drop_user: '', mail_from: '' }
}, { immediate: true })
const flow = computed(() => props.flows.find(item => item.value === form.value.flow))
const roles = computed<Row[]>(() => flow.value?.roles || [])
// 只列有权用这个目录的人；报销票据要认本人，不能代收。
const people = computed<Row[]>(() => form.value.flow === 'ticket' ? [] : (props.drop?.users || []).filter((user: Row) => user.roles.some((role: string) => role === 'admin' || form.value.roles.includes(role))))
async function save() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const data = { ...form.value, mail_from: flow.value?.mailed ? form.value.mail_from.split(/[\s,，;；]+/).filter(Boolean) : [], auto_post: !flow.value?.paper && form.value.auto_post, drop_user: people.value.some(user => user.value === form.value.drop_user) ? form.value.drop_user : null, account: form.value.flow === 'bank' ? form.value.account.trim() : '', roles: form.value.roles.filter(role => roles.value.some(item => item.value === role)) }
    await write(`/business/inbox/folders/${props.folder ? `${props.folder.id}/` : ''}`, data, requestKey(), props.folder ? 'patch' : 'post')
    ElMessage.success('收件目录已保存。')
    emit('saved')
    emit('update:modelValue', false)
  } catch (e) { error.value = message(e) } finally { busy.value = false }
}
</script>

<template>
  <el-dialog :model-value="modelValue" :title="folder ? '设置收件目录' : '新建收件目录'" width="min(560px, 94vw)" :close-on-click-modal="false" @update:model-value="emit('update:modelValue', $event)">
    <form id="inbox-folder-form" class="folder-form" @submit.prevent="save">
      <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
      <label class="field"><span>目录名称</span><input v-model="form.name" maxlength="50" required placeholder="如：工行基本户流水" :disabled="busy" /></label>
      <label class="field"><span>走哪个流程</span><select v-model="form.flow" :disabled="busy || !!folder?.files"><option v-for="flow in flows" :key="flow.value" :value="flow.value">{{ flow.label }}</option></select><small v-if="folder?.files" class="muted">已收过文件，不能改流程；需要时停用后另建一个。</small></label>
      <fieldset><legend>哪些岗位可以放文件（管理员始终可以）</legend><label v-for="role in roles" :key="role.value" class="check"><input v-model="form.roles" type="checkbox" :value="role.value" :disabled="busy" /><span>{{ role.label }}</span></label></fieldset>
      <label v-if="form.flow === 'bank'" class="field"><span>本方银行账号（选填）</span><input v-model="form.account" maxlength="40" :disabled="busy" /><small class="muted">文件里没有本方账号时用它；文件里的账号和它不一致时，整份不处理。</small></label>
      <label v-if="!flow?.paper" class="check"><input v-model="form.auto_post" type="checkbox" :disabled="busy" /><span>{{ form.flow === 'bills' ? '自动登记签收成功的网银原表' : flow?.table ? '核对无误的自动导入' : '能确定的自动入账' }}</span></label>
      <p v-if="form.flow === 'bills'" class="muted">网银原表中的本方账号须已启用，所填机构名称须与公司资料相符，签收成功才能自动登记。邮件、聊天、其他格式及缺少签收凭据的清单先核对。核销另按财务助手设置执行，不发起新付款。</p>
      <p v-else-if="form.flow === 'statement'" class="muted">每行填写日期、原 PO 或分单号、物料、数量、含税单价和金额。单张 PO 也可在抬头标明采购单号，省略明细单号列。未收货的已批准采购单先等待实际收货。同月可以分批提交。比对完成后，已启用自动登记的批次会在次月按采购权限提交复核。</p>
      <p v-else-if="flow?.paper" class="muted">读出内容后给出入口，由人在原来的页面核对保存。{{ form.flow === 'ticket' ? '每个人只看得到自己放的票据。' : '' }}</p>
      <p v-else-if="flow?.table" class="muted">不勾选时读出内容后等人点“导入”。勾选后，每一行都通过检查才自动导入；看不清、疑似重复或有一行出错的仍由人处理。导入的单据照常走审批。</p>
      <p v-else-if="trial" class="muted">不勾选时只读取文件、给出建议，由财务点“入账”。建议先试用一段时间再打开。近 {{ trial.days }} 天按建议入账 {{ trial.accepted }} 笔，之后撤销 {{ trial.undone }} 笔。</p>
      <p v-if="drop?.problem && form.flow !== 'ticket'" class="muted">服务器文件夹自动收取用不了：{{ drop.problem }}。</p>
      <label v-if="drop && form.flow !== 'ticket' && (!drop.problem || flow?.mailed)" class="field"><span>自动收的文件以谁的名义收下（选填）</span><select v-model="form.drop_user" :disabled="busy"><option value="">不自动收</option><option v-for="user in people" :key="user.value" :value="user.value">{{ user.label }}</option></select><small v-if="!drop.problem" class="muted">选了之后，系统每 5 分钟收一次共享文件夹里这个目录的文件。能往那个文件夹放文件的人，等于用这个人的权限上传，请在服务器上管好文件夹权限。</small></label>
      <label v-if="drop && flow?.mailed" class="field"><span>从邮件自动收：发件邮箱（选填，每行一个）</span><textarea v-model="form.mail_from" rows="2" :disabled="busy" placeholder="如：银行发对账单的邮箱、开票平台的邮箱" /><small class="muted">这些邮箱发到公司邮箱的附件，系统自动放进这个目录。发件人可以伪造，邮件中的承兑清单须先核对再导入，流水和发票由财务核对后点“入账”。带密码的文件和压缩包收不了。{{ drop.mail_ready ? '' : '现在还没有开启收信，请先到“设置 → 公司资料 → 公司邮箱”开启。' }}</small></label>
      <label class="check"><input v-model="form.is_active" type="checkbox" :disabled="busy" /><span>启用这个目录</span></label>
    </form>
    <template #footer><el-button :disabled="busy" @click="emit('update:modelValue', false)">取消</el-button><el-button type="primary" native-type="submit" form="inbox-folder-form" :loading="busy">保存</el-button></template>
  </el-dialog>
</template>

<style scoped>
.folder-form { display: grid; gap: 12px; }
.field { display: grid; gap: 4px; font-size: 13px; }
.check { display: flex; align-items: center; gap: 8px; margin-right: 16px; }
.check input { width: auto; min-height: 0; flex: none; }
.folder-form fieldset { padding: 8px 12px; border: 1px solid var(--brand-line); border-radius: 8px; }
.folder-form p { margin: 0; }
</style>
