import { request } from './client'
import type {
  FollowupRow,
  PauseBatch,
  PauseBatchItem,
  PauseReceipt,
} from '@/data/types'

async function post<T>(path: string, body: unknown): Promise<T> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  if (!response.ok) throw new Error(`接口返回 ${response.status}，操作未完成`)
  return (await response.json()) as T
}

async function get<T>(path: string): Promise<T> {
  const response = await request(path)
  if (!response.ok) throw new Error(`接口返回 ${response.status}，数据未更新`)
  return (await response.json()) as T
}

export function createPauseBatch(payload: {
  elder_id?: number
  elder_ids?: number[]
  request_id?: string
  reminder_ids?: number[]
  entry_ids?: string[]
  names?: string[]
  verification_visit_id?: number
  nurse?: string
  next_day_nurse?: string
  operator?: string
  note?: string
}): Promise<PauseBatch> {
  return post<PauseBatch>('/api/medicine-pause/batches', payload)
}

export function acceptPauseBatch(
  batchId: number,
  payload: { nurse?: string; next_day_nurse?: string; operator?: string } = {},
): Promise<PauseBatch & { receipts: PauseReceipt[]; counts: Record<string, number> }> {
  return post(`/api/medicine-pause/batches/${batchId}/accept`, payload)
}

export function processPauseItem(batchId: number, reminderId: number): Promise<{
  ok: boolean
  message: string
  status: string
}> {
  return post(`/api/medicine-pause/batches/${batchId}/items/${reminderId}/process`, {})
}

export function loadPauseBatch(batchId: number): Promise<PauseBatch> {
  return get<PauseBatch>(`/api/medicine-pause/batches/${batchId}`)
}

export function createCorrection(
  batchId: number,
  payload: {
    revoke_item_ids: number[]
    followup_original?: boolean
    followup_next_day?: boolean
    note?: string
  },
): Promise<{ ok: boolean; message: string; revoked: number[]; issued_to: string }> {
  return post(`/api/medicine-pause/batches/${batchId}/corrections`, payload)
}

export function scheduleNextDayVisit(
  batchId: number,
  payload: { nurse: string; date?: string },
): Promise<{ ok: boolean; visit_id: number; receipt: PauseReceipt }> {
  return post(`/api/medicine-pause/batches/${batchId}/followup`, {
    kind: '次日新探访',
    ...payload,
  })
}

export function claimPauseReceipt(
  receiptId: number,
  payload: { nurse: string; shift: string; visit_id?: number; items?: number[] },
): Promise<{ ok: boolean; message: string; settlement: Record<string, unknown> }> {
  return post(`/api/medicine-pause/receipts/${receiptId}/claim`, payload)
}

export function deliverPauseReceipt(
  receiptId: number,
  payload: {
    nurse: string
    visit_id?: number
    results: { reminder_id: number; completed: boolean; result: string }[]
  },
): Promise<{ ok: boolean; message: string; results: { reminder_id: number; ok: boolean; message: string }[] }> {
  return post(`/api/medicine-pause/receipts/${receiptId}/deliver`, payload)
}

export function recordOfflineSign(
  receiptId: number,
  payload: {
    nurse: string
    items: number[]
    signed: boolean
    self_verified: boolean
    result?: string
  },
): Promise<{ ok: boolean; message: string; results: { reminder_id: number; status: string }[] }> {
  return post(`/api/medicine-pause/receipts/${receiptId}/offline-sign`, payload)
}

export function loadBatchFollowup(batchId: number): Promise<{
  ok: boolean
  items: FollowupRow[]
  voucher: { id: string; status: string; redeemed_by: string | null }
  receipts: PauseReceipt[]
}> {
  return get(`/api/medicine-pause/batches/${batchId}/followup`)
}

export function loadVisitScope(visitId: number): Promise<{
  ok: boolean
  items: FollowupRow[]
  pending_items: FollowupRow[]
  out_of_scope: { reminder_id: number; medicine_name: string; can_handle: boolean }[]
  can_redeem_voucher: boolean
}> {
  return get(`/api/medicine-pause/visits/${visitId}/scope`)
}

export type { PauseBatch, PauseBatchItem, PauseReceipt, FollowupRow }
