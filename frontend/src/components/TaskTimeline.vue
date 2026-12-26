<script setup lang="ts" generic="T extends Task | FleetTask">
import { computed, ref, watch } from 'vue'
import { ElDatePicker, ElOption, ElPagination, ElSelect } from 'element-plus'
import { statusNames, statusTone, stopped } from '../domain'
import type { FleetTask, Task, TaskTimeRange } from '../types'
import StatusBadge from './StatusBadge.vue'

const props = defineProps<{
  tasks: T[]
  fleet?: boolean
  loading?: boolean
  pagination?: { page: number; size: number; total: number }
}>()
const emit = defineEmits<{
  inspect: [task: T]
  range: [range: TaskTimeRange | null]
  page: [page: number]
}>()

const today = new Date()
const date = ref(dateInput(today))
const period = ref<'all' | 'day' | 'week' | 'hour'>('all')
const hour = ref(today.getHours())
const hours = Array.from({ length: 24 }, (_, index) => index)
const groupBy = ref(props.fleet ? 'machine' : 'project')
const localPage = ref(1)
const dayStart = computed(() => new Date(`${date.value}T00:00:00`))
const range = computed<TaskTimeRange | null>(() => {
  if (period.value === 'all') return null
  const start = new Date(dayStart.value)
  if (period.value === 'hour') {
    start.setHours(hour.value)
    return { start: start.getTime(), end: start.getTime() + 3_600_000 }
  }
  const end = new Date(dayStart.value)
  if (period.value === 'week') start.setDate(start.getDate() - 6)
  end.setDate(end.getDate() + 1)
  return { start: start.getTime(), end: end.getTime() }
})
watch(
  range,
  (value) => {
    localPage.value = 1
    emit('range', value)
  },
  { immediate: true },
)

const timeLabel = new Intl.DateTimeFormat('zh-CN', {
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
})
const dateLabel = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric',
  month: 'long',
  day: 'numeric',
  weekday: 'short',
})
const shortDate = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric' })
const minute = 60_000

function dateInput(date: Date) {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
    .map((part) => String(part).padStart(2, '0'))
    .join('-')
}

function atMidnight(time: number) {
  return new Date(time).setHours(0, 0, 0, 0)
}

function timestamp(value: string | number | null | undefined) {
  if (value == null) return null
  const time = typeof value === 'number' ? value * 1000 : Date.parse(value)
  return Number.isFinite(time) ? time : null
}

function percentage(time: number, { start, end }: TaskTimeRange) {
  return Math.min(100, Math.max(0, ((time - start) / (end - start)) * 100))
}

function clock(time: number, day: number) {
  const hour = timeLabel.format(time)
  return atMidnight(time) === day ? hour : `${shortDate.format(time)} ${hour}`
}

function duration(start: number, end: number) {
  const seconds = Math.floor((end - start) / 1000)
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  if (hours) return `${hours} 小时 ${minutes} 分`
  if (minutes) return `${minutes} 分 ${seconds % 60} 秒`
  return seconds ? `${seconds} 秒` : '<1 秒'
}

function statusLabel(task: T) {
  if (task.status === 'PENDING') return '待派发'
  if (task.status === 'REJECTED') return '未受理'
  if (task.status === 'CANCELLED' && 'machine_id' in task && task.source !== 'node') {
    return '已停止跟踪'
  }
  return statusNames[task.status]
}

const rows = computed(() => {
  const now = Date.now()
  return props.tasks
    .flatMap((task) => {
      const submitted = timestamp(task.created_at)
      const started = timestamp(task.started_at)
      const completed = timestamp(task.completed_at)
      const start = started ?? submitted
      if (start == null || (range.value && start >= range.value.end)) return []

      const finished =
        task.status === 'REJECTED' || (task.status !== 'PENDING' && stopped.has(task.status))
      const ongoing = started != null && completed == null && !finished
      const ending = started != null && completed != null && completed >= started ? completed : null
      const end = ending ?? (ongoing ? Math.max(now, start) : start)
      if (range.value && end < range.value.start) return []

      const day = atMidnight(Math.max(start, range.value?.start ?? start))
      const isFleet = 'machine_id' in task
      const project = task.project_name || '未分组'
      const group =
        groupBy.value === 'machine' && isFleet
          ? { id: task.machine_id, name: task.machine_name }
          : { id: (!isFleet && task.project_id) || project, name: project }
      const tone =
        task.status === 'PENDING'
          ? 'neutral'
          : task.status === 'REJECTED'
            ? 'red'
            : statusTone(task.status)
      const length = ending == null ? '' : duration(start, ending)
      const time =
        started == null
          ? `已提交 ${clock(start, day)}`
          : ending != null
            ? `${clock(start, day)}–${clock(end, day)} · ${length}`
            : ongoing
              ? `${clock(start, day)} 开始 · 跟踪中`
              : `${clock(start, day)} 开始`
      return [
        {
          task,
          group,
          day,
          start,
          end,
          tone,
          time,
          length,
          ongoing,
          key: isFleet ? `${task.source}:${task.machine_id}:${task.task_id}` : task.task_id,
          title: ('pool_title' in task && task.pool_title) || task.instruction.split('\n')[0],
          bar: ending != null || ongoing,
          context: isFleet ? (groupBy.value === 'machine' ? project : task.machine_name) : '',
        },
      ]
    })
    .sort((a, b) => b.start - a.start)
})

const pageSize = computed(() => props.pagination?.size ?? 24)
const total = computed(() => props.pagination?.total ?? rows.value.length)
const page = computed(() => props.pagination?.page ?? localPage.value)
const offset = computed(() => (page.value - 1) * pageSize.value)
const visibleRows = computed(() =>
  props.pagination ? rows.value : rows.value.slice(offset.value, offset.value + pageSize.value),
)
watch(total, (count) => {
  if (!props.pagination)
    localPage.value = Math.min(localPage.value, Math.ceil(count / pageSize.value) || 1)
})

function changePage(page: number) {
  if (props.pagination) emit('page', page)
  else localPage.value = page
}

function zoomToDay(day: number) {
  date.value = dateInput(new Date(day))
  period.value = 'day'
}

function dayScale(day: number, tasks: typeof rows.value) {
  const nextDay = new Date(day)
  const tomorrow = nextDay.setDate(nextDay.getDate() + 1)
  const bounds =
    period.value === 'hour' && range.value ? range.value : { start: day, end: tomorrow }
  if (period.value === 'hour') return { ...bounds, step: 15 * minute }

  const first = Math.max(day, Math.min(...tasks.map((task) => task.start)))
  const last = Math.min(tomorrow, Math.max(...tasks.map((task) => task.end)))
  const steps = [5, 10, 15, 30, 60, 120, 180, 240, 360]
  const interval = steps.find((step) => step * minute * 4 >= last - first) ?? 360
  const step = interval * minute
  const start = Math.max(day, day + Math.floor((first - day - step / 2) / step) * step)
  const end = Math.min(tomorrow, day + Math.ceil((last - day + step / 2) / step) * step)
  return { start, end, step }
}

const days = computed(() => {
  const sections = new Map<number, typeof rows.value>()
  for (const row of visibleRows.value) {
    const section = sections.get(row.day)
    if (section) section.push(row)
    else sections.set(row.day, [row])
  }
  return [...sections].map(([day, tasks]) => {
    const scale = dayScale(day, tasks)
    const ticks = [scale.start]
    for (
      let tick = scale.start + scale.step;
      tick <= scale.end - scale.step / 2;
      tick += scale.step
    ) {
      ticks.push(tick)
    }
    ticks.push(scale.end)
    const groups = new Map<string, { name: string; rows: typeof tasks }>()
    for (const row of tasks) {
      const group = groups.get(row.group.id)
      if (group) group.rows.push(row)
      else groups.set(row.group.id, { name: row.group.name, rows: [row] })
    }
    return {
      day,
      scale,
      title: dateLabel.format(day),
      ticks: ticks.map((time) => ({
        time,
        label:
          atMidnight(time) === day || period.value === 'hour' ? timeLabel.format(time) : '24:00',
        position: `${percentage(time, scale)}%`,
      })),
      groups,
    }
  })
})
</script>

<template>
  <section class="timeline" aria-label="任务执行时间轴" :aria-busy="loading || undefined">
    <div class="timeline-toolbar">
      <ElDatePicker
        v-if="period !== 'all'"
        v-model="date"
        aria-label="时间轴日期"
        type="date"
        value-format="YYYY-MM-DD"
        :clearable="false"
        :editable="false"
      />
      <ElSelect v-model="period" aria-label="时间轴范围" class="timeline-select">
        <ElOption value="all" label="全部记录" />
        <ElOption value="day" label="当天" />
        <ElOption value="week" label="截至该日的 7 天" />
        <ElOption value="hour" label="单小时" />
      </ElSelect>
      <ElSelect
        v-if="period === 'hour'"
        v-model="hour"
        aria-label="选择小时"
        class="timeline-select"
      >
        <ElOption
          v-for="value in hours"
          :key="value"
          :value="value"
          :label="`${String(value).padStart(2, '0')}:00`"
        />
      </ElSelect>
      <ElSelect v-if="fleet" v-model="groupBy" aria-label="时间轴分组" class="timeline-select">
        <ElOption value="machine" label="按机器分组" />
        <ElOption value="project" label="按项目分组" />
      </ElSelect>
    </div>

    <div v-if="total" class="timeline-meta">
      <p class="timeline-count">
        共 <b>{{ total }}</b> 条任务
        <small v-if="visibleRows.length"
          >显示第 {{ offset + 1 }}–{{ offset + visibleRows.length }} 条</small
        >
      </p>
      <ElPagination
        v-if="total > pageSize"
        :current-page="page"
        :page-size="pageSize"
        :total="total"
        layout="prev, pager, next"
        :pager-count="5"
        @current-change="changePage"
      />
    </div>

    <div v-if="days.length" class="timeline-legend" aria-label="时间轴图例">
      <span><i class="legend-interval" />执行区间</span>
      <span><i class="legend-point" />时间点</span>
      <small v-if="period !== 'hour'">各天按有记录的时段缩放</small>
    </div>
    <section v-for="section in days" :key="section.day" class="timeline-day">
      <header class="timeline-day-heading">
        <h3>{{ section.title }}</h3>
        <button
          v-if="period !== 'day' && period !== 'hour'"
          type="button"
          @click="zoomToDay(section.day)"
        >
          查看当天
        </button>
      </header>
      <div class="timeline-scroll">
        <div class="timeline-chart">
          <div class="chart-axis">
            <span>任务</span>
            <div class="chart-scale" aria-hidden="true">
              <span
                v-for="tick in section.ticks"
                :key="tick.time"
                :style="{ left: tick.position }"
                >{{ tick.label }}</span
              >
            </div>
          </div>

          <section v-for="[key, group] in section.groups" :key="key" class="chart-group">
            <h4>{{ group.name }}</h4>
            <button
              v-for="row in group.rows"
              :key="row.key"
              type="button"
              class="chart-row"
              @click="emit('inspect', row.task)"
            >
              <span class="chart-task">
                <strong :title="row.title">{{ row.title }}</strong>
                <span class="chart-task-status">
                  <StatusBadge :tone="row.tone" :label="statusLabel(row.task)" />
                  <span v-if="row.context" class="task-context">{{ row.context }}</span>
                </span>
                <small>{{ row.time }}</small>
              </span>
              <span class="chart-track" aria-hidden="true">
                <i
                  v-for="tick in section.ticks"
                  :key="tick.time"
                  :style="{ left: tick.position }"
                />
                <span
                  class="chart-mark"
                  :class="[row.tone, { 'is-bar': row.bar, 'is-ongoing': row.ongoing }]"
                  :style="{
                    '--from': `${percentage(row.start, section.scale)}%`,
                    '--to': `${percentage(row.end, section.scale)}%`,
                  }"
                >
                  <span
                    v-if="
                      percentage(row.end, section.scale) - percentage(row.start, section.scale) >=
                      21
                    "
                  >
                    {{ row.length || (row.ongoing ? '跟踪中' : '') }}
                  </span>
                </span>
              </span>
            </button>
          </section>
        </div>
      </div>
    </section>
    <p v-if="!days.length" class="timeline-empty">
      {{ loading ? '正在加载任务…' : '所选时间范围内暂无任务。' }}
    </p>
  </section>
</template>

<style scoped>
.timeline {
  padding: 0 20px 16px;
}
.timeline-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}
.timeline-toolbar > :deep(.el-date-editor) {
  width: 150px;
}
.timeline-select {
  width: 152px;
}
.timeline-meta,
.timeline-day-heading,
.timeline-legend {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 14px;
}
.timeline-meta,
.timeline-day-heading {
  justify-content: space-between;
}
.timeline-count {
  margin: 0;
  color: var(--ink);
  font-size: 14px;
}
.timeline-count small {
  margin-inline-start: 9px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}
.timeline-legend {
  margin: 10px 0 12px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.timeline-legend span {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.timeline-legend small {
  font-size: inherit;
}
.legend-interval {
  width: 18px;
  height: 8px;
  border-radius: 3px;
  background: var(--el-color-primary);
}
.legend-point {
  width: 8px;
  height: 8px;
  border: 2px solid currentColor;
  border-radius: 50%;
}
.timeline-day {
  margin-top: 14px;
  border: 1px solid var(--line);
  border-radius: 9px;
  overflow: hidden;
}
.timeline-day-heading {
  min-height: 43px;
  padding: 7px 14px;
  border-bottom: 1px solid var(--line);
  background: var(--el-fill-color-light);
}
.timeline-day-heading h3 {
  margin: 0;
  color: var(--ink);
  font-size: 14px;
}
.timeline-day-heading button {
  padding: 4px 0;
  border: 0;
  background: transparent;
  color: var(--el-color-primary);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}
.timeline-scroll {
  overflow-x: auto;
}
.timeline-chart {
  min-width: 660px;
}
.chart-axis,
.chart-row {
  display: grid;
  grid-template-columns: 248px minmax(0, 1fr);
  gap: 14px;
  padding: 0 16px;
}
.chart-axis {
  align-items: center;
  min-height: 37px;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
  background: var(--surface);
}
.chart-scale {
  position: relative;
  height: 16px;
  font-variant-numeric: tabular-nums;
}
.chart-scale span {
  position: absolute;
  transform: translateX(-50%);
  white-space: nowrap;
}
.chart-scale span:first-child {
  transform: none;
}
.chart-scale span:last-child {
  transform: translateX(-100%);
}
.chart-group h4 {
  margin: 0;
  padding: 6px 16px;
  border-block: 1px solid var(--line);
  color: var(--el-text-color-secondary);
  font-size: 12px;
  background: var(--el-fill-color-lighter);
}
.chart-row {
  width: 100%;
  border: 0;
  border-bottom: 1px solid var(--line);
  background: transparent;
  text-align: left;
  color: var(--ink);
  cursor: pointer;
}
.chart-row:last-child {
  border-bottom: 0;
}
.chart-row:hover,
.chart-row:focus-visible {
  background: var(--el-fill-color-light);
}
.chart-row:focus-visible {
  outline: 2px solid var(--el-color-primary);
  outline-offset: -2px;
}
.chart-task {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-content: center;
  align-items: center;
  gap: 3px 8px;
  min-width: 0;
  min-height: 52px;
  padding: 8px 0;
}
.chart-task strong,
.task-context {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.chart-task-status {
  display: contents;
}
.chart-task-status :deep(.status-badge) {
  grid-column: 2;
  grid-row: 1;
}
.chart-task small {
  grid-column: 1 / -1;
  font-variant-numeric: tabular-nums;
}
.task-context {
  grid-column: 1 / -1;
}
.chart-track {
  display: flex;
  align-items: center;
  position: relative;
  background: color-mix(in srgb, var(--el-fill-color-light) 55%, transparent);
}
.chart-task small,
.task-context,
.timeline-empty {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.chart-track i {
  position: absolute;
  inset-block: 0;
  width: 1px;
  background: var(--line);
}
.chart-mark {
  --interval-color: var(--el-text-color-secondary);
  position: absolute;
  top: 50%;
  left: clamp(6px, var(--from), calc(100% - 6px));
  width: 10px;
  height: 10px;
  border: 2px solid var(--interval-color);
  border-radius: 50%;
  transform: translate(-50%, -50%);
  background: var(--surface);
}
.chart-mark.is-bar {
  display: grid;
  place-items: center;
  left: var(--from);
  right: calc(100% - var(--to));
  width: auto;
  min-width: 4px;
  height: 22px;
  padding-inline: 3px;
  overflow: hidden;
  border: 1px solid color-mix(in srgb, var(--interval-color) 72%, var(--line));
  border-radius: 4px;
  background: color-mix(in srgb, var(--interval-color) 32%, var(--surface));
  color: var(--ink);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  transform: translateY(-50%);
}
.chart-mark.green {
  --interval-color: var(--el-color-success);
}
.chart-mark.blue {
  --interval-color: var(--el-color-primary);
}
.chart-mark.amber {
  --interval-color: var(--el-color-warning);
}
.chart-mark.red {
  --interval-color: var(--el-color-danger);
}
.chart-mark.is-ongoing {
  border-right: 2px dashed var(--interval-color);
}
.timeline-empty {
  margin: 20px 0 8px;
}
@media (max-width: 640px) {
  .timeline {
    padding-inline: 12px;
  }
}
</style>
