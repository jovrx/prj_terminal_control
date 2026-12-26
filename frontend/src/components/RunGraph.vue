<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElButton } from 'element-plus'
import type { AutonomousRun } from '../types'

const props = defineProps<{
  runs: AutonomousRun[]
  statusLabel: (s: AutonomousRun['status']) => string
}>()
const emit = defineEmits<{ retry: [run: AutonomousRun] }>()
const parents = defineModel<string[]>({ required: true })
const selected = ref('')
const current = computed(() => props.runs.find((r) => r.run_id === selected.value))
const w = 174,
  h = 68,
  gap = 54
interface Node {
  run: AutonomousRun
  x: number
  y: number
  before: string[]
  after: string[]
}
// Topological columns keep independent nodes side by side even when polling reorders runs.
const graph = computed(() => {
  const nodes = new Map<string, Node>()
  for (const run of [...props.runs].sort((a, b) => a.run_id.localeCompare(b.run_id))) {
    nodes.set(run.run_id, { run, x: 6, y: 6, before: [], after: [] })
  }
  for (const node of nodes.values())
    for (const dep of node.run.dependencies || []) {
      const parent = nodes.get(dep.run_id)
      if (parent) {
        node.before.push(dep.run_id)
        parent.after.push(node.run.run_id)
      }
    }
  const pending = new Map(Array.from(nodes, ([id, node]) => [id, node.before.length]))
  const queue = Array.from(nodes.values()).filter((node) => !node.before.length)
  const rows = new Map<number, number>()
  let width = 0,
    height = 0
  for (const node of queue) {
    node.y = rows.get(node.x) ?? 6
    rows.set(node.x, node.y + h + 16)
    width = Math.max(width, node.x + w + 6)
    height = Math.max(height, node.y + h + 6)
    for (const id of node.after) {
      const child = nodes.get(id)!
      child.x = Math.max(child.x, node.x + w + gap)
      pending.set(id, pending.get(id)! - 1)
      if (!pending.get(id)) queue.push(child)
    }
  }
  const edges = queue.flatMap((node) =>
    node.after.map((id) => {
      const target = nodes.get(id)!,
        x = node.x + w,
        y = node.y + h / 2,
        end = target.y + h / 2
      return {
        from: node.run.run_id,
        to: id,
        d: `M${x} ${y} C${x + 32} ${y} ${target.x - 32} ${end} ${target.x - 5} ${end} m-6 -4 l6 4 -6 4`,
      }
    }),
  )
  return { nodes, queue, edges, width, height }
})
function relatives(direction: 'before' | 'after') {
  const ids = new Set<string>()
  const stack = [selected.value]
  while (stack.length) {
    const node = graph.value.nodes.get(stack.pop()!)
    for (const id of node?.[direction] || [])
      if (!ids.has(id)) {
        ids.add(id)
        stack.push(id)
      }
  }
  return ids
}
const upstream = computed(() => relatives('before'))
const downstream = computed(() => relatives('after'))
function toggle(id: string) {
  parents.value = parents.value.includes(id)
    ? parents.value.filter((p) => p !== id)
    : [...parents.value, id]
}
</script>
<template>
  <section aria-label="计划依赖图">
    <strong>计划依赖图</strong>
    <p>从左向右执行。同列计划可并行，请为并行任务选择不同终端和独立工作区。</p>
    <div class="scroll">
      <div class="canvas" :style="{ width: graph.width + 'px', height: graph.height + 'px' }">
        <svg aria-hidden="true" :width="graph.width" :height="graph.height">
          <path
            v-for="edge in graph.edges"
            :key="edge.from + ':' + edge.to"
            :d="edge.d"
            :class="{ active: edge.from === selected || edge.to === selected }"
          />
        </svg>
        <button
          v-for="{ run, x, y } in graph.queue"
          :key="run.run_id"
          type="button"
          :aria-pressed="selected === run.run_id"
          :title="run.run_id"
          :class="{ related: upstream.has(run.run_id) || downstream.has(run.run_id) }"
          :style="{ left: x + 'px', top: y + 'px', width: w + 'px', height: h + 'px' }"
          @click="selected = run.run_id"
        >
          <b>{{ parents.includes(run.run_id) ? '✓ ' : '' }}{{ run.steps[0]?.title }}</b>
          <span :class="run.status">{{ run.agent }} · {{ statusLabel(run.status) }}</span>
        </button>
      </div>
    </div>
    <div v-if="current" class="detail">
      <strong>{{ current.steps[0]?.title }} · {{ current.run_id }}</strong>
      <small
        >上游 {{ upstream.size }} · 下游 {{ downstream.size }} · {{ current.terminal_id }}</small
      >
      <small v-for="dep in current.dependencies" :key="dep.run_id"
        >{{ dep.run_id }} · {{ dep.verdict || dep.status }} {{ dep.branch }} {{ dep.head }}</small
      >
      <small v-if="current.dependency_gate && current.dependency_gate !== 'pass'">{{
        current.dependency_gate === 'included' ? '工作区须包含上游末版提交' : '要求上游末版提交证据'
      }}</small>
      <small v-if="current.last_error" class="FAILED">{{ current.last_error }}</small>
      <div>
        <ElButton
          v-if="current.status !== 'CANCELLED'"
          size="small"
          :disabled="parents.length >= 20 && !parents.includes(current.run_id)"
          @click="toggle(current.run_id)"
          >{{ parents.includes(current.run_id) ? '取消前置' : '设为前置' }}</ElButton
        >
        <ElButton
          v-if="['FAILED', 'WAITING_MANUAL'].includes(current.status) && !current.waiting_task"
          size="small"
          @click="emit('retry', current)"
          >重试当前节点</ElButton
        >
      </div>
    </div>
  </section>
</template>
<style scoped>
section {
  margin: 12px 0;
  min-width: 0;
  font-size: 14px;
}
p,
small,
span {
  font-size: 12px;
  color: var(--text-secondary);
}
.scroll {
  overflow: auto;
  max-height: 320px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--surface-subtle);
}
.canvas {
  position: relative;
}
path {
  fill: none;
  stroke: var(--text-secondary);
  stroke-width: 1.4;
}
path.active {
  stroke: var(--el-color-primary);
  stroke-width: 2.2;
}
button {
  position: absolute;
  text-align: left;
  cursor: pointer;
  padding: 10px;
  background: var(--el-bg-color);
  border: 1px solid var(--border);
  border-radius: 9px;
  color: var(--text-primary);
}
button.related {
  border-color: var(--el-color-primary);
}
button:hover,
button[aria-pressed='true'] {
  outline: 2px solid var(--el-color-primary);
}
b,
span {
  display: block;
  white-space: nowrap;
  text-overflow: ellipsis;
  overflow: hidden;
  line-height: 22px;
}
.COMPLETED {
  color: var(--el-color-success);
}
.FAILED,
.WAITING_MANUAL {
  color: var(--el-color-danger);
}
.detail {
  display: grid;
  gap: 6px;
  overflow-wrap: anywhere;
  padding: 10px 0;
}
</style>
