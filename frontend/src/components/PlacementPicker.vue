<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElButton, ElOption, ElSelect } from 'element-plus'
import { agentNames, message, taskAgents } from '../domain'
import type { AgentRole, FleetMachine, Placement, RequestApi, TaskAgent } from '../types'

const props = defineProps<{
  role: AgentRole | null
  machines: FleetMachine[]
  request: RequestApi
  disabled: boolean
}>()
const emit = defineEmits<{ choose: [candidate: Placement] }>()
const role = computed(() =>
  props.role ? { role_id: props.role.role_id, revision: props.role.revision } : undefined,
)
const agent = ref<TaskAgent>('codex')
const selected = ref<string[]>([])
const candidates = ref<Placement[]>([])
const busy = ref(false)
const error = ref('')
const projects = computed(() =>
  props.machines
    .filter((m) => m.online)
    .flatMap((m) =>
      m.projects.map((p) => ({
        key: JSON.stringify([m.machine_id, p.project_id]),
        label: `${m.name} · ${p.name}`,
        machine_id: m.machine_id,
        project_id: p.project_id,
      })),
    ),
)
const scope = computed(() =>
  selected.value
    .map((key, index) => {
      const project = projects.value.find((p) => p.key === key)
      return (
        project && {
          machine_id: project.machine_id,
          project_id: project.project_id,
          priority: Math.max(0, 10 - index),
        }
      )
    })
    .filter(Boolean),
)
watch(
  () => JSON.stringify([agent.value, scope.value, role.value]),
  () => {
    candidates.value = []
    error.value = ''
  },
)
async function match() {
  busy.value = true
  error.value = ''
  candidates.value = []
  try {
    const body = JSON.stringify({ agent: agent.value, projects: scope.value, role: role.value })
    const result = await props.request<Placement[]>('/api/fleet/recommendations', {
      method: 'POST',
      body,
    })
    if (body !== JSON.stringify({ agent: agent.value, projects: scope.value, role: role.value }))
      return
    candidates.value = result
    if (!result.length) error.value = '未找到可用终端，请检查项目占用、Agent 类型和节点版本。'
  } catch (err) {
    error.value = message(err)
  } finally {
    busy.value = false
  }
}
</script>
<template>
  <details>
    <summary>智能匹配空闲终端</summary>
    <p>
      仅勾选允许派发的项目。按勾选顺序优先，结合同角色历史、活跃任务、CPU
      与内存排序。选择推荐后仍需手动提交。
    </p>
    <div class="projects">
      <label v-for="item in projects" :key="item.key" :title="item.key">
        <input v-model="selected" type="checkbox" :value="item.key" :disabled="busy || disabled" />
        {{ item.label }}
        <b v-if="selected.includes(item.key)">#{{ selected.indexOf(item.key) + 1 }}</b>
      </label>
    </div>
    <div class="picker">
      <ElSelect v-model="agent" aria-label="匹配 Agent" :disabled="busy || disabled"
        ><ElOption v-for="a in taskAgents" :key="a" :value="a" :label="agentNames[a]"
      /></ElSelect>
      <ElButton
        :loading="busy"
        :disabled="!scope.length || scope.length > 100 || disabled"
        @click="match"
        >匹配终端</ElButton
      >
    </div>
    <p v-if="error" class="form-error">{{ error }}</p>
    <article
      v-for="candidate in candidates.slice(0, 5)"
      :key="candidate.machine_id + ':' + candidate.terminal_id"
    >
      <span
        >{{ candidate.machine_name }} · {{ candidate.project_name }} · {{ candidate.name }}<br />{{
          candidate.role_match ? '同角色经验 · ' : ''
        }}任务 {{ candidate.active }} · CPU {{ candidate.cpu }}% · 内存
        {{ candidate.memory }}%</span
      >
      <ElButton size="small" :disabled="disabled" @click="emit('choose', candidate)"
        >采用推荐</ElButton
      >
    </article>
  </details>
</template>
<style scoped>
details {
  font-size: 13px;
  line-height: 1.6;
  margin: 10px 0;
}
summary {
  cursor: pointer;
  color: var(--el-color-primary);
}
.projects {
  display: grid;
  max-height: 140px;
  overflow: auto;
  gap: 5px;
}
.picker,
article {
  display: flex;
  gap: 12px;
  align-items: center;
  justify-content: space-between;
  margin-top: 10px;
  overflow-wrap: anywhere;
}
</style>
