/** 施工排期调班的请求封装：延期排期、可用窗口、调班确认与到岗台账。 */
import { request } from './client'

export type ShiftWindow = {
  工匠姓名: string
  技艺类别: string
  日期: string
  开始时间: string
  结束时间: string
  工时: number
  班次编号: number[]
  可用: boolean
  标签: string
}

export type ShiftConflict = {
  开始时间: string
  结束时间: string
  计划工序: string
  工匠姓名: string
  回执编号: string | null
  班次状态?: string
}

export type ShiftSwap = {
  id: number
  排期ID: number
  计划工序: string
  工种: string
  工匠姓名: string
  日期: string
  开始时间: string
  结束时间: string
  状态: string
  回执编号: string
  主管: string
  冲突说明?: string
}

export type ShiftResult = {
  ok: boolean
  message: string
  schedule_id?: number
  process?: string
  craft?: string
  windows: ShiftWindow[]
  swap_id?: number
  status?: string
  receipt?: string | null
  swap?: ShiftSwap
  conflict?: ShiftConflict
}

export type DelayedSchedule = {
  id: number
  status: string
  计划工序: string
  开始日期: string
  结束日期: string
  工种: string
  工时: number
  可用窗口数: number
  首个可用窗口: ShiftWindow | null
}

export type ShiftLedgerRow = {
  id: number
  工匠姓名: string
  技艺类别: string
  日期: string
  开始时间: string
  结束时间: string
  status: string
  计划工序: string
  排期ID: number | null
  回执编号: string
}

async function readJson<T>(response: Response, fallback: string): Promise<T> {
  if (!response.ok) throw new Error(`${fallback}（HTTP ${response.status}）`)
  return (await response.json()) as T
}

export async function fetchDelayedSchedules(craft = ''): Promise<DelayedSchedule[]> {
  const query = craft ? `?craft=${encodeURIComponent(craft)}` : ''
  const payload = await readJson<{ items: DelayedSchedule[] }>(
    await request(`/api/construction_schedule/delayed/list${query}`), '延期排期读取失败')
  return payload.items
}

export async function fetchAvailableWindows(
  scheduleId: number,
  options: { craft?: string; date?: string } = {},
): Promise<ShiftResult> {
  const params = new URLSearchParams()
  if (options.craft) params.set('craft', options.craft)
  if (options.date) params.set('date', options.date)
  const suffix = params.toString() ? `?${params}` : ''
  return readJson<ShiftResult>(
    await request(`/api/construction_schedule/${scheduleId}/available-windows${suffix}`),
    '可用窗口查询失败')
}

export async function createShiftSwap(body: Record<string, unknown>): Promise<ShiftResult> {
  return readJson<ShiftResult>(
    await request('/api/shift-swap', { method: 'POST', body: JSON.stringify(body) }),
    '调班确认失败')
}

export async function receiveShiftSwap(swapId: number, operator = '领工员'): Promise<ShiftResult> {
  return readJson<ShiftResult>(
    await request(`/api/shift-swap/${swapId}/receive`, {
      method: 'POST', body: JSON.stringify({ 主管: operator }),
    }),
    '调班接收失败')
}

export async function fetchShiftSwaps(status = ''): Promise<ShiftSwap[]> {
  const query = status ? `?status=${encodeURIComponent(status)}` : ''
  const payload = await readJson<{ items: ShiftSwap[] }>(
    await request(`/api/shift-swap${query}`), '调班单读取失败')
  return payload.items
}

export async function fetchShiftLedger(
  options: { date?: string; craftsman?: string } = {},
): Promise<ShiftLedgerRow[]> {
  const params = new URLSearchParams()
  if (options.date) params.set('date', options.date)
  if (options.craftsman) params.set('craftsman', options.craftsman)
  const query = params.toString() ? `?${params}` : ''
  const payload = await readJson<{ items: ShiftLedgerRow[] }>(
    await request(`/api/shift-swap/ledger${query}`), '到岗台账读取失败')
  return payload.items
}
