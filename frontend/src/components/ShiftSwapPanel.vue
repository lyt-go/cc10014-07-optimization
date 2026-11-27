<template>
  <section class="shift-panel" data-testid="shift-panel">
    <header class="shift-head">
      <div>
        <h3>{{ title }}</h3>
        <p class="shift-desc">{{ description }}</p>
      </div>
      <button class="btn ghost" type="button" data-testid="shift-refresh" @click="refresh">
        刷新可用班次
      </button>
    </header>

    <p v-if="errorMessage" class="error-text" data-testid="shift-error">{{ errorMessage }}</p>

    <div v-if="conflict" class="shift-conflict" data-testid="shift-conflict">
      <strong>时段冲突</strong>
      <span>{{ conflictMessage }}</span>
      <span class="shift-conflict-meta">
        {{ conflict.开始时间 }}-{{ conflict.结束时间 }} 已安排给「{{ conflict.计划工序 }}」
        <template v-if="conflict.回执编号">（回执 {{ conflict.回执编号 }}）</template>
      </span>
      <span class="shift-hint">失败后仍可从下方可用窗口继续选择。</span>
    </div>

    <div v-if="receipt" class="shift-receipt" data-testid="shift-receipt">
      <strong>本次回执</strong>
      <span data-testid="shift-receipt-code">{{ receipt }}</span>
      <span v-if="lastSwap">
        {{ lastSwap.计划工序 }} {{ lastSwap.日期 }} {{ lastSwap.开始时间 }}-{{ lastSwap.结束时间 }}
        · {{ lastSwap.工匠姓名 }}
      </span>
    </div>

    <table v-if="mode === 'schedule'" class="data-table shift-table">
      <thead>
        <tr>
          <th>计划工序</th>
          <th>工种</th>
          <th>需要工时</th>
          <th>可用窗口</th>
          <th>首个可用窗口</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="row in delayed"
          :key="row.id"
          :data-testid="`delayed-${row.id}`"
          :class="{ selected: selectedId === row.id }"
        >
          <td>{{ row.计划工序 }}</td>
          <td>{{ row.工种 || '—' }}</td>
          <td>{{ row.工时 }} 小时</td>
          <td>{{ row.可用窗口数 }}</td>
          <td>{{ row.首个可用窗口?.标签 || '暂无' }}</td>
          <td class="row-actions">
            <button
              class="link"
              type="button"
              :data-testid="`query-windows-${row.id}`"
              @click="loadWindows(row)"
            >
              查询可用窗口
            </button>
          </td>
        </tr>
        <tr v-if="!delayed.length">
          <td colspan="6" class="empty-state">当前没有待调班的延期排期</td>
        </tr>
      </tbody>
    </table>

    <template v-if="mode === 'windows' && activeSchedule">
      <p class="shift-active">
        正在为「{{ activeSchedule.计划工序 }}」（{{ activeSchedule.工时 }} 小时）选择班次，
        以下窗口均来自同工种到岗台账。
      </p>
      <table class="data-table shift-table">
        <thead>
          <tr>
            <th>工匠</th>
            <th>日期</th>
            <th>时段</th>
            <th>工时</th>
            <th>占用班次</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="(item, index) in windows"
            :key="`${item.工匠姓名}-${item.日期}-${item.开始时间}-${item.结束时间}`"
            :data-testid="`window-${index}`"
          >
            <td>{{ item.工匠姓名 }}</td>
            <td>{{ item.日期 }}</td>
            <td>{{ item.开始时间 }}-{{ item.结束时间 }}</td>
            <td>{{ item.工时 }} 小时</td>
            <td>{{ item.班次编号.join('、') }}</td>
            <td class="row-actions">
              <button
                class="link"
                type="button"
                :disabled="submitting"
                :data-testid="`confirm-window-${index}`"
                @click="confirmWindow(item)"
              >
                直接确认调班
              </button>
            </td>
          </tr>
          <tr v-if="!windows.length">
            <td colspan="6" class="empty-state">{{ emptyHint }}</td>
          </tr>
        </tbody>
      </table>
      <button class="btn ghost" type="button" @click="mode = 'schedule'; activeSchedule = null">
        返回延期排期
      </button>
    </template>

    <template v-if="mode === 'receive'">
      <table class="data-table shift-table">
        <thead>
          <tr>
            <th>调班单</th>
            <th>计划工序</th>
            <th>工匠</th>
            <th>班次</th>
            <th>状态</th>
            <th>回执</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="swap in swaps"
            :key="swap.id"
            :data-testid="`swap-${swap.id}`"
            :data-status="swap.状态"
          >
            <td>{{ swap.id }}</td>
            <td>{{ swap.计划工序 }}</td>
            <td>{{ swap.工匠姓名 }}</td>
            <td>{{ swap.日期 }} {{ swap.开始时间 }}-{{ swap.结束时间 }}</td>
            <td>{{ swap.状态 }}</td>
            <td>{{ swap.回执编号 || '—' }}</td>
            <td class="row-actions">
              <button
                class="link"
                type="button"
                :disabled="swap.状态 === '已接收'"
                :data-testid="`receive-${swap.id}`"
                @click="receive(swap)"
              >
                接收调班
              </button>
            </td>
          </tr>
          <tr v-if="!swaps.length">
            <td colspan="7" class="empty-state">暂无待接收的调班单</td>
          </tr>
        </tbody>
      </table>
    </template>

    <table v-if="mode === 'receive' && ledger.length" class="data-table shift-table ledger">
      <thead>
        <tr>
          <th>到岗台账班次</th>
          <th>工匠</th>
          <th>状态</th>
          <th>计划工序</th>
          <th>回执</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in ledger" :key="row.id">
          <td>{{ row.日期 }} {{ row.开始时间 }}-{{ row.结束时间 }}</td>
          <td>{{ row.工匠姓名 }}</td>
          <td>{{ row.status }}</td>
          <td>{{ row.计划工序 || '—' }}</td>
          <td>{{ row.回执编号 || '—' }}</td>
        </tr>
      </tbody>
    </table>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  createShiftSwap,
  fetchDelayedSchedules,
  fetchAvailableWindows,
  fetchShiftLedger,
  fetchShiftSwaps,
  receiveShiftSwap,
  type DelayedSchedule,
  type ShiftConflict,
  type ShiftLedgerRow,
  type ShiftSwap,
  type ShiftWindow,
} from '@/api/shift'

const props = defineProps<{
  mode: 'schedule' | 'receive'
  title: string
  description: string
}>()

const emit = defineEmits<{ (event: 'changed'): void }>()

const delayed = ref<DelayedSchedule[]>([])
const activeSchedule = ref<DelayedSchedule | null>(null)
const windows = ref<ShiftWindow[]>([])
const emptyHint = ref('')
const swaps = ref<ShiftSwap[]>([])
const ledger = ref<ShiftLedgerRow[]>([])
const errorMessage = ref('')
const conflict = ref<ShiftConflict | null>(null)
const conflictMessage = ref('')
const receipt = ref('')
const lastSwap = ref<ShiftSwap | null>(null)
const submitting = ref(false)
const selectedId = ref<number | null>(null)
// 每个排期保留一个幂等键：冲突后换窗口提交会生成新回执，同一时段重复提交复用原回执。
const idempotencyKeys = new Map<number, string>()

const mode = ref<'schedule' | 'windows' | 'receive'>(props.mode)
watch(() => props.mode, (value) => { mode.value = value })

onMounted(refresh)

async function refresh() {
  errorMessage.value = ''
  try {
    if (props.mode === 'schedule') {
      delayed.value = await fetchDelayedSchedules()
      if (activeSchedule.value) {
        await loadWindows(activeSchedule.value, false)
      }
    } else {
      swaps.value = await fetchShiftSwaps()
      ledger.value = await fetchShiftLedger()
    }
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '数据读取失败'
  }
}

async function loadWindows(row: DelayedSchedule, reset = true) {
  errorMessage.value = ''
  if (reset) {
    conflict.value = null
    conflictMessage.value = ''
  }
  activeSchedule.value = row
  selectedId.value = row.id
  mode.value = 'windows'
  try {
    const result = await fetchAvailableWindows(row.id)
    windows.value = result.windows
    emptyHint.value = result.message || '暂无可用窗口'
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '可用窗口查询失败'
  }
}

async function confirmWindow(item: ShiftWindow) {
  if (!activeSchedule.value) return
  const schedule = activeSchedule.value
  submitting.value = true
  conflict.value = null
  errorMessage.value = ''
  if (!idempotencyKeys.has(schedule.id)) {
    idempotencyKeys.set(schedule.id, `swap-${schedule.id}-${Date.now()}`)
  }
  try {
    const result = await createShiftSwap({
      schedule_id: schedule.id,
      工匠姓名: item.工匠姓名,
      技艺类别: item.技艺类别,
      日期: item.日期,
      开始时间: item.开始时间,
      结束时间: item.结束时间,
      idempotency_key: idempotencyKeys.get(schedule.id),
    })
    if (!result.ok) {
      conflict.value = result.conflict || null
      conflictMessage.value = result.message
      windows.value = result.windows || []
      emptyHint.value = '暂无可继续选择的窗口'
      await refresh()
      return
    }
    receipt.value = result.receipt || ''
    lastSwap.value = result.swap || null
    conflict.value = null
    conflictMessage.value = ''
    idempotencyKeys.delete(schedule.id)
    await refresh()
    emit('changed')
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '调班确认失败'
  } finally {
    submitting.value = false
  }
}

async function receive(swap: ShiftSwap) {
  errorMessage.value = ''
  try {
    const result = await receiveShiftSwap(swap.id)
    if (!result.ok) throw new Error(result.message)
    await refresh()
    emit('changed')
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '调班接收失败'
  }
}

const hasDelayed = computed(() => delayed.value.length > 0)
defineExpose({ hasDelayed })
</script>

<style scoped>
.shift-panel { background: #fff; border: 1px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 16px; }
.shift-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
.shift-head h3 { margin: 0 0 4px; font-size: 15px; }
.shift-desc { margin: 0; color: var(--muted); font-size: 12px; }
.shift-table { margin-top: 12px; }
.shift-table tr.selected { background: #eef4ff; }
.shift-active { font-size: 13px; color: var(--muted); margin: 12px 0 0; }
.shift-conflict { margin-top: 12px; padding: 10px 12px; border: 1px solid #f6c7c2; background: #fef3f2; border-radius: 8px; display: flex; flex-direction: column; gap: 4px; font-size: 13px; }
.shift-conflict-meta { color: #b42318; }
.shift-hint { color: var(--muted); font-size: 12px; }
.shift-receipt { margin-top: 12px; padding: 10px 12px; border: 1px solid #b7e4c7; background: #ecfdf3; border-radius: 8px; display: flex; gap: 10px; flex-wrap: wrap; font-size: 13px; }
.shift-receipt strong { color: #067647; }
.ledger { margin-top: 12px; }
</style>
