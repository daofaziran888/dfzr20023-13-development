/** 饲料仓储接口：批量到货验收、批次入库回执、报告补传与领料办理。 */
import { request } from './client'

export type ArrivalItem = {
  batch_no: string
  feed_type: string
  qty: number
  report_no?: string
  report_confirmed: boolean
}

export type WarehouseResult<T> = {
  ok: boolean
  message: string
  data?: T
}

async function postJson<T>(path: string, body: unknown): Promise<WarehouseResult<T>> {
  const response = await request(path, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  return (await response.json()) as WarehouseResult<T>
}

async function getJson<T>(path: string): Promise<T> {
  const response = await request(path)
  if (!response.ok) throw new Error('仓储数据读取失败')
  return (await response.json()) as T
}

export function acceptArrivals(vehicle: string, items: ArrivalItem[]) {
  return postJson<{
    车次: string
    结果: Array<Record<string, string | number | boolean>>
    入库批次数: number
    待补批次数: number
  }>('/api/feed-warehouse/arrivals/accept', { vehicle, items })
}

export function listArrivals() {
  return getJson<{ ok: boolean; items: Record<string, unknown>[] }>(
    '/api/feed-warehouse/arrivals',
  )
}

export function listReceipts() {
  return getJson<{
    ok: boolean
    available: Record<string, unknown>[]
    waiting_report: Record<string, unknown>[]
    available_kg: number
    waiting_kg: number
  }>('/api/feed-warehouse/receipts')
}

export function getReceipt(batchNo: string) {
  return getJson<{ ok: boolean; message?: string; receipt?: Record<string, unknown> }>(
    `/api/feed-warehouse/receipts/${encodeURIComponent(batchNo)}`,
  )
}

export function confirmReport(batch_no: string, report_no: string) {
  return postJson<Record<string, unknown>>('/api/feed-warehouse/reports/confirm', {
    batch_no,
    report_no,
  })
}

export function stockLedger() {
  return getJson<{ ok: boolean; items: Record<string, unknown>[] }>(
    '/api/feed-warehouse/stock',
  )
}

export function submitRequisition(payload: {
  token: string
  batch_no: string
  feed_type: string
  qty: number
  team?: string
}) {
  return postJson<Record<string, unknown>>('/api/feed-warehouse/requisitions', payload)
}

export function listRequisitions(status?: string) {
  const query = status ? `?status=${encodeURIComponent(status)}` : ''
  return getJson<{ ok: boolean; items: Record<string, unknown>[] }>(
    `/api/feed-warehouse/requisitions${query}`,
  )
}

export function queryRequisition(token: string) {
  return getJson<Record<string, unknown>>(
    `/api/feed-warehouse/requisitions/${encodeURIComponent(token)}`,
  )
}

export function issueMaterial(token: string) {
  return postJson<Record<string, unknown>>('/api/feed-warehouse/requisitions/issue', { token })
}

export function reapplyRequisition(token: string) {
  return postJson<Record<string, unknown>>('/api/feed-warehouse/requisitions/reapply', { token })
}
