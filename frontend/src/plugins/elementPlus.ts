import type { App } from 'vue'
import {
  ElAlert,
  ElButton,
  ElCheckbox,
  ElDialog,
  ElDropdown,
  ElDropdownItem,
  ElDropdownMenu,
  ElIcon,
  ElInput,
  ElInputNumber,
  ElLoading,
  ElOption,
  ElPagination,
  ElPopover,
  ElRadioButton,
  ElRadioGroup,
  ElSelect,
  ElSkeleton,
  ElStep,
  ElSteps,
  ElSwitch,
  ElTable,
  ElTableColumn,
  ElTabPane,
  ElTabs,
  ElTag,
  ElTooltip,
} from 'element-plus'

// 只全局注册用到的组件。模板里新用的 <el-*> 必须加到这里或在组件内引入，否则页面上会显示成纯文字；
// element-plus-registration.spec.ts 会检查（组件单测挂的是完整 ElementPlus，发现不了）。
export function installElementPlus(app: App) {
  app.use(ElLoading)
  for (const component of [
    ElAlert,
    ElButton,
    ElCheckbox,
    ElDialog,
    ElDropdown,
    ElDropdownItem,
    ElDropdownMenu,
    ElIcon,
    ElInput,
    ElInputNumber,
    ElOption,
    ElPagination,
    ElPopover,
    ElRadioButton,
    ElRadioGroup,
    ElSelect,
    ElSkeleton,
    ElStep,
    ElSteps,
    ElSwitch,
    ElTable,
    ElTableColumn,
    ElTabPane,
    ElTabs,
    ElTag,
    ElTooltip,
  ]) {
    app.use(component)
  }
}
