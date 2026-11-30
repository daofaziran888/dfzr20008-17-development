/** 纯前端数据层的公共类型：与全栈版后端返回的结构保持一致，换回后端时页面不用改。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}

export type PauseStatus = '已核实' | '暂停成功' | '待确认' | '暂停已撤销'

export type PauseBatchItem = {
  reminder_id: number
  entry_id: string
  medicine_name: string
  elder_id: number | null
  elder_name: string
  status: PauseStatus
  reason: string
  verification: { result: string; operator: string; source: string } | null
}

export type PauseReceipt = {
  id: number
  ref: string
  kind: string
  nurse: string
  shift: string
  visit_id: number | null
  voucher_id: string
  items: number[]
  status: string
  settlement: Record<string, { can_redeem: boolean; held_by: string | null }>
}

export type PauseBatch = {
  ok: boolean
  message?: string
  batch_id: number
  request_id: string
  elder_id: number
  elder_ids: number[]
  elder_name: string
  scope: number[]
  excluded: { reminder_id: number; medicine_name: string; elder_id: number; reason: string }[]
  receipts: number[] | PauseReceipt[]
  voucher_id: string
  items: PauseBatchItem[]
  counts?: Record<string, number>
  idempotent?: boolean
}

export type FollowupRow = {
  reminder_id: number
  medicine_name: string
  status: PauseStatus
  verification: { result: string; source: string } | null
  location: 'original' | 'next_day' | null
  assigned_to: string | null
  original_visit: { visit_id: number | null; can_supplement: boolean; supplement_allowed: boolean }
  next_day_visit: { visit_id: number | null; scheduled: boolean; nurse: string; shift: string }
  settlement: { can_redeem: boolean; held_by: string | null }
}

