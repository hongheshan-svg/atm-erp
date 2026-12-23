<script setup lang="ts">
import InboxPanel from '../components/InboxPanel.vue'
import ModulePage from '../components/ModulePage.vue'
</script>
<template>
  <ModulePage title="收件目录" v-slot="{ revision, refresh }">
    <InboxPanel :revision="revision" @changed="refresh" />
  </ModulePage>
</template>
