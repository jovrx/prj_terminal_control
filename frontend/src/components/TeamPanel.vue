<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElOption, ElSelect } from 'element-plus'
import type { Project, RequestApi, TeamIdentity, Terminal } from '../types'
import TeamProject from './TeamProject.vue'
const props = defineProps<{
  request: RequestApi
  online: boolean
  member?: TeamIdentity
  projects?: Project[]
  terminals?: Terminal[]
}>()
const selected = ref('')
const projectId = computed(
  () =>
    props.member?.project_id ||
    (props.projects?.find((p) => p.project_id === selected.value) || props.projects?.[0])
      ?.project_id,
)
</script>
<template>
  <p v-if="!projectId">请先添加本机项目。</p>
  <template v-else>
    <ElSelect
      v-if="!member"
      :model-value="projectId"
      aria-label="协作项目"
      style="max-width: 320px; margin-bottom: 16px"
      @change="selected = $event"
    >
      <ElOption v-for="p in projects" :key="p.project_id" :label="p.name" :value="p.project_id" />
    </ElSelect>
    <TeamProject
      :key="projectId"
      :pid="projectId"
      :member="member"
      :online="online"
      :request="request"
      :terminals="terminals || []"
    />
  </template>
</template>
