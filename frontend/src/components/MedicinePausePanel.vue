<template>
  <div v-if="openFlag" class="modal-backdrop" data-testid="batch-pause-panel">
    <section class="modal pause-modal">
      <header class="pause-head">
        <div>
          <h3>用药提醒批量暂停</h3>
          <p class="page-desc">按本批确认范围逐条核对，暂停回执下发给负责核实的护理员。</p>
        </div>
        <button class="btn ghost" data-testid="close-batch-pause" type="button" @click="close">关闭</button>
      </header>

      <p v-if="message" class="pause-message" data-testid="pause-message">{{ message }}</p>
      <p v-if="errorMessage" class="error-text" data-testid="pause-error">{{ errorMessage }}</p>

      <ol class="pause-steps">
        <li :class="{ active: step === 1 }">1. 选择范围</li>
        <li :class="{ active: step === 2 }">2. 管理师逐条核对</li>
        <li :class="{ active: step === 3 }">3. 护理员核实与更正</li>
      </ol>

      <!-- 第 1 步：确认范围 -->
      <div v-if="step === 1" class="pause-step" data-testid="pause-step-scope">
        <div class="filter-bar">
          <label class="filter-item">
            <span>老人ID</span>
            <input v-model="elderId" data-testid="pause-elder-id" placeholder="例如 3" />
          </label>
          <label class="filter-item">
            <span>原巡访ID</span>
            <input v-model="visitId" data-testid="pause-visit-id" placeholder="可选，例如 4" />
          </label>
          <button class="btn" data-testid="pause-load-candidates" type="button" @click="loadCandidates">
            载入候选提醒
          </button>
        </div>

        <table v-if="candidates.length" class="data-table">
          <thead>
            <tr>
              <th>暂停</th>
              <th>提醒编号</th>
              <th>药品</th>
              <th>老人</th>
              <th>当前状态</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in candidates"
              :key="row.reminder_id"
              :data-testid="`pause-candidate-${row.reminder_id}`"
            >
              <td><input v-model="selectedIds" type="checkbox" :value="row.reminder_id" /></td>
              <td>{{ row.entry_id }}</td>
              <td>{{ row.medicine_name }}</td>
              <td>{{ row.elder_name || row.elder_id }}</td>
              <td>{{ row.status }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="empty-state">先输入老人ID并载入候选提醒。</p>

        <div class="page-actions">
          <button
            class="btn primary"
            data-testid="pause-create-batch"
            type="button"
            :disabled="!selectedIds.length"
            @click="createBatch"
          >
            受理批量暂停（{{ selectedIds.length }} 条）
          </button>
        </div>
      </div>

      <!-- 第 2 步：管理师逐条核对 -->
      <div v-if="step === 2" class="pause-step" data-testid="pause-step-review">
        <p class="pause-summary" data-testid="pause-scope-summary">
          本批范围：{{ batch?.elder_name }}，共 {{ batch?.scope.length }} 条。
          范围外同名提醒 {{ batch?.excluded.length ?? 0 }} 条未纳入。
        </p>
        <table class="data-table">
          <thead>
            <tr><th>提醒</th><th>药品</th><th>结果</th><th>说明</th><th>逐条核对</th></tr>
          </thead>
          <tbody>
            <tr
              v-for="item in batch?.items ?? []"
              :key="item.reminder_id"
              :data-testid="`pause-item-${item.reminder_id}`"
              :data-status="item.status"
            >
              <td>{{ item.entry_id }}</td>
              <td>{{ item.medicine_name }}</td>
              <td>{{ item.status }}</td>
              <td>{{ item.reason }}</td>
              <td>
                <button
                  class="link"
                  :data-testid="`pause-process-${item.reminder_id}`"
                  type="button"
                  @click="processItem(item.reminder_id)"
                >
                  核对本条
                </button>
              </td>
            </tr>
          </tbody>
        </table>
        <div class="page-actions">
          <button class="btn primary" data-testid="pause-accept" type="button" @click="acceptBatch">
            受理并下发暂停回执
          </button>
        </div>
      </div>

      <!-- 第 3 步：护理员核实与更正 -->
      <div v-if="step === 3" class="pause-step" data-testid="pause-step-followup">
        <div class="pause-grid">
          <article v-for="receipt in receipts" :key="receipt.id" class="pause-card">
            <h4>{{ receipt.kind }} · {{ receipt.nurse }}（{{ receipt.shift }}）</h4>
            <p class="page-desc">回执 {{ receipt.ref }} · 凭据 {{ receipt.voucher_id }}</p>
            <ul class="pause-list">
              <li v-for="item in followupItems" :key="item.reminder_id">
                {{ item.medicine_name }}：{{ item.status }}
                <span v-if="item.verification" class="pause-note">
                  （{{ item.verification.source }}：{{ item.verification.result }}）
                </span>
                <span v-if="!item.settlement.can_redeem" class="pause-note">
                  核销权：{{ item.settlement.held_by }}
                </span>
              </li>
            </ul>
            <div class="page-actions">
              <button
                class="btn"
                :data-testid="`pause-claim-${receipt.id}`"
                type="button"
                @click="claim(receipt)"
              >
                申领回执
              </button>
              <button
                class="btn"
                :data-testid="`pause-sign-${receipt.id}`"
                type="button"
                @click="sign(receipt)"
              >
                交回本人核验签单（第一条）
              </button>
            </div>
          </article>
        </div>

        <div class="filter-bar">
          <label class="filter-item">
            <span>更正：仅撤销第几条提醒</span>
            <input v-model="revokeIds" data-testid="pause-revoke-ids" placeholder="例如 2" />
          </label>
          <label class="filter-item">
            <span>次日新探访护理员</span>
            <input v-model="nextDayNurse" data-testid="pause-next-nurse" />
          </label>
          <button class="btn" data-testid="pause-submit-correction" type="button" @click="submitCorrection">
            提交更正单给管理师
          </button>
          <button class="btn" data-testid="pause-schedule-next" type="button" @click="scheduleNext">
            安排次日新探访
          </button>
        </div>

        <p class="pause-summary" data-testid="pause-followup-location">
          <template v-for="row in followupItems" :key="row.reminder_id">
            {{ row.medicine_name }}：
            {{ row.location === 'next_day' ? '已移交次日新探访' : row.location === 'original' ? '原巡访可补办' : '无需再办理' }}；
          </template>
        </p>
        <p class="pause-summary" data-testid="pause-voucher">
          巡访凭据 {{ followupVoucher?.id }}：{{ followupVoucher?.status }}
          <span v-if="followupVoucher?.redeemed_by">（{{ followupVoucher.redeemed_by }}）</span>
        </p>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'

import { listEntries } from '@/api/backend-service'
import {
  acceptPauseBatch,
  claimPauseReceipt,
  createCorrection,
  createPauseBatch,
  loadBatchFollowup,
  loadPauseBatch,
  processPauseItem,
  recordOfflineSign,
  scheduleNextDayVisit,
} from '@/api/medicine-pause-service'
import type { FollowupRow, PauseBatch, PauseReceipt } from '@/data/types'

const emit = defineEmits<{ close: []; changed: [] }>()

const openFlag = ref(false)
const step = ref<1 | 2 | 3>(1)
const busying = ref(false)
const message = ref('')
const errorMessage = ref('')

const elderId = ref('3')
const visitId = ref('')
const candidates = ref<{ reminder_id: number; entry_id: string; medicine_name: string; elder_id: number; elder_name: string; status: string }[]>([])
const selectedIds = ref<number[]>([])

const batch = ref<PauseBatch | null>(null)
const receipts = ref<PauseReceipt[]>([])
const followupItems = ref<FollowupRow[]>([])
const followupVoucher = ref<{ id: string; status: string; redeemed_by: string | null } | null>(null)
const revokeIds = ref('2')
const nextDayNurse = ref('护理员-次日班')

const counts = computed(() => batch.value?.counts ?? {})

function reset() {
  step.value = 1
  candidates.value = []
  selectedIds.value = []
  batch.value = null
  receipts.value = []
  followupItems.value = []
  followupVoucher.value = null
  message.value = ''
  errorMessage.value = ''
}

function open() {
  reset()
  openFlag.value = true
}

function close() {
  openFlag.value = false
  emit('close')
}

defineExpose({ open })

function fail(error: unknown) {
  errorMessage.value = error instanceof Error ? error.message : '操作失败'
}

async function loadCandidates() {
  errorMessage.value = ''
  try {
    const payload = await listEntries('medicine_rem', elderId.value ? { 关联老人ID: elderId.value } : {})
    candidates.value = payload.items.map((row) => ({
      reminder_id: Number(row.id),
      entry_id: String(row['登记编号'] ?? `MEDI-${row.id}`),
      medicine_name: String(row['药品名称'] ?? ''),
      elder_id: Number(row['关联老人ID'] ?? 0),
      elder_name: String(row['关联老人姓名'] ?? ''),
      status: String(row.status ?? ''),
    }))
    selectedIds.value = candidates.value
      .filter((row) => row.elder_id === Number(elderId.value) && row.status !== '已撤回')
      .map((row) => row.reminder_id)
  } catch (error) {
    fail(error)
  }
}

async function createBatch() {
  if (busying.value) return
  busying.value = true
  errorMessage.value = ''
  try {
    const payload = await createPauseBatch({
      elder_id: elderId.value ? Number(elderId.value) : undefined,
      reminder_ids: selectedIds.value,
      verification_visit_id: visitId.value ? Number(visitId.value) : undefined,
    })
    if (!payload.ok) throw new Error(payload.message || '批量暂停受理失败')
    batch.value = payload
    message.value = payload.message ?? ''
    step.value = 2
  } catch (error) {
    fail(error)
  } finally {
    busying.value = false
  }
}

async function processItem(reminderId: number) {
  if (!batch.value) return
  errorMessage.value = ''
  try {
    const result = await processPauseItem(batch.value.batch_id, reminderId)
    message.value = result.message
    await refreshBatch()
  } catch (error) {
    fail(error)
  }
}

async function refreshBatch() {
  if (!batch.value) return
  const payload = await loadPauseBatch(batch.value.batch_id)
  batch.value = { ...batch.value, ...payload }
}

async function acceptBatch() {
  if (!batch.value) return
  busying.value = true
  errorMessage.value = ''
  try {
    const payload = await acceptPauseBatch(batch.value.batch_id)
    receipts.value = payload.receipts
    batch.value = { ...batch.value, items: payload.items, counts: payload.counts }
    message.value = payload.message ?? '批量暂停已受理'
    step.value = 3
    await refreshFollowup()
  } catch (error) {
    fail(error)
  } finally {
    busying.value = false
  }
}

async function refreshFollowup() {
  if (!batch.value) return
  const payload = await loadBatchFollowup(batch.value.batch_id)
  followupItems.value = payload.items
  followupVoucher.value = payload.voucher
  receipts.value = payload.receipts
  emit('changed')
}

async function claim(receipt: PauseReceipt) {
  if (!batch.value) return
  errorMessage.value = ''
  try {
    const payload = await claimPauseReceipt(receipt.id, {
      nurse: receipt.nurse,
      shift: receipt.shift,
      visit_id: receipt.visit_id ?? undefined,
    })
    message.value = payload.message
    await refreshFollowup()
  } catch (error) {
    fail(error)
  }
}

async function sign(receipt: PauseReceipt) {
  if (!batch.value) return
  errorMessage.value = ''
  try {
    const first = followupItems.value[0]
    if (!first) throw new Error('当前批次没有待核验的提醒')
    const payload = await recordOfflineSign(receipt.id, {
      nurse: receipt.nurse,
      items: [first.reminder_id],
      signed: true,
      self_verified: true,
      result: '本人核验：已完成核实',
    })
    message.value = payload.message
    await refreshFollowup()
  } catch (error) {
    fail(error)
  }
}

async function submitCorrection() {
  if (!batch.value) return
  errorMessage.value = ''
  const ids = revokeIds.value
    .split(/[,，\s]+/)
    .map((token) => Number(token))
    .filter((value) => Number.isFinite(value) && value > 0)
  try {
    const payload = await createCorrection(batch.value.batch_id, {
      revoke_item_ids: ids,
      followup_original: true,
      followup_next_day: true,
    })
    if (!payload.ok) throw new Error(payload.message)
    message.value = payload.message
    await refreshBatch()
    await refreshFollowup()
  } catch (error) {
    fail(error)
  }
}

async function scheduleNext() {
  if (!batch.value) return
  errorMessage.value = ''
  try {
    const payload = await scheduleNextDayVisit(batch.value.batch_id, {
      nurse: nextDayNurse.value,
    })
    message.value = `已安排次日新探访 #${payload.visit_id}`
    await refreshFollowup()
  } catch (error) {
    fail(error)
  }
}
</script>
