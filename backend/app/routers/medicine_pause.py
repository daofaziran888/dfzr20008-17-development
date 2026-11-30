"""用药提醒批量暂停接口：按确认范围受理、逐条核对、回执下发给护理员。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services import medicine_pause as pause_service

router = APIRouter(prefix="/api/medicine-pause", tags=["用药提醒批量暂停"])


# ============================================================================
# 请求模型
# ============================================================================

class BatchCreatePayload(BaseModel):
    elder_id: int | None = None
    elder_ids: list[int] = Field(default_factory=list)
    operator: str = ""
    request_id: str | None = None
    reminder_ids: list[int] = Field(default_factory=list)
    entry_ids: list[str] = Field(default_factory=list)
    names: list[str] = Field(default_factory=list)
    verification_visit_id: int | None = None
    nurse: str = "护理员-原班"
    next_day_nurse: str = "护理员-次日班"
    note: str = ""


class BatchAcceptPayload(BaseModel):
    operator: str = ""
    nurse: str | None = None
    next_day_nurse: str | None = None


class ItemProcessPayload(BaseModel):
    operator: str = ""
    verified_result: str | None = None
    source: str = "逐条核对"


class CorrectionPayload(BaseModel):
    revoke_item_ids: list[int] = Field(default_factory=list)
    revoke_reminder_ids: list[int] = Field(default_factory=list)
    valid: bool = True
    followup_original: bool = True
    followup_next_day: bool = True
    operator: str = "家属"
    note: str = ""


class VisitSchedulePayload(BaseModel):
    kind: str = "次日新探访"
    nurse: str = ""
    date: str = ""
    visit_id: int | None = None
    shift: str = ""


class ClaimPayload(BaseModel):
    nurse: str = ""
    shift: str = ""
    visit_id: int | None = None
    items: list[int] = Field(default_factory=list)


class HandoverPayload(BaseModel):
    to_nurse: str
    to_shift: str = "次日班"
    reason: str = ""
    operator: str = ""


class DeliveryPayload(BaseModel):
    nurse: str = ""
    visit_id: int | None = None
    results: Any = None
    voucher_id: str | None = None
    source: str = "上门核实"
    offline_signed: bool = False


class OfflineSignPayload(BaseModel):
    nurse: str = ""
    items: list[int] = Field(default_factory=list)
    signed: bool = True
    self_verified: bool = True
    voucher_id: str | None = None
    signature: str = ""
    note: str = ""
    result: str = ""


class VoucherRedeemPayload(BaseModel):
    receipt_id: int | None = None
    nurse: str = ""
    visit_id: int | None = None
    items: list[int] = Field(default_factory=list)


class VisitVerifyPayload(BaseModel):
    results: Any = None
    reminder_ids: list[int] = Field(default_factory=list)
    nurse: str = ""
    voucher_id: str | None = None
    redeem: bool = True
    source: str = "探访办理核实"


# ============================================================================
# 批次
# ============================================================================

@router.post("/batches")
def create_batch(payload: BatchCreatePayload) -> dict[str, Any]:
    """按本批明确选中的提醒创建批量暂停。"""
    return pause_service.create_batch(
        elder_id=payload.elder_id,
        elder_ids=payload.elder_ids,
        operator=payload.operator,
        request_id=payload.request_id,
        reminder_ids=payload.reminder_ids,
        entry_ids=payload.entry_ids,
        names=payload.names,
        verification_visit_id=payload.verification_visit_id,
        nurse=payload.nurse,
        next_day_nurse=payload.next_day_nurse,
        note=payload.note,
    )


@router.get("/batches")
def list_batches(request_id: str | None = Query(default=None),
                 elder_id: int | None = Query(default=None)) -> dict[str, Any]:
    return pause_service.list_batches(request_id=request_id, elder_id=elder_id)


@router.get("/batches/{batch_id}")
def get_batch(batch_id: int) -> dict[str, Any]:
    batch = pause_service.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=f"暂停批次 {batch_id} 不存在")
    return batch


@router.get("/batches/{batch_id}/items")
def get_batch_items(batch_id: int) -> dict[str, Any]:
    items = pause_service.get_batch_items(batch_id)
    if items is None:
        raise HTTPException(status_code=404, detail=f"暂停批次 {batch_id} 不存在")
    return items


@router.post("/batches/{batch_id}/accept")
def accept_batch(batch_id: int, payload: BatchAcceptPayload | None = None) -> dict[str, Any]:
    payload = payload or BatchAcceptPayload()
    return pause_service.accept_batch(
        batch_id, operator=payload.operator,
        nurse=payload.nurse, next_day_nurse=payload.next_day_nurse,
    )


@router.post("/batches/{batch_id}/items/{reminder_id}/process")
def process_item(batch_id: int, reminder_id: int,
                 payload: ItemProcessPayload | None = None) -> dict[str, Any]:
    payload = payload or ItemProcessPayload()
    return pause_service.process_item(
        batch_id, reminder_id,
        operator=payload.operator,
        verified_result=payload.verified_result,
        source=payload.source,
    )


@router.post("/batches/{batch_id}/corrections")
def create_correction(batch_id: int, payload: CorrectionPayload) -> dict[str, Any]:
    return pause_service.create_correction(
        batch_id,
        revoke_item_ids=payload.revoke_item_ids,
        revoke_reminder_ids=payload.revoke_reminder_ids,
        valid=payload.valid,
        followup_original=payload.followup_original,
        followup_next_day=payload.followup_next_day,
        operator=payload.operator,
        note=payload.note,
    )


@router.post("/batches/{batch_id}/followup")
def schedule_followup(batch_id: int, payload: VisitSchedulePayload) -> dict[str, Any]:
    return pause_service.schedule_visit(
        batch_id,
        kind=payload.kind,
        nurse=payload.nurse,
        date=payload.date,
        visit_id=payload.visit_id,
        shift=payload.shift,
    )


@router.post("/batches/{batch_id}/handover-authorization")
def authorize_handover(batch_id: int, allowed: bool = Query(default=True),
                       operator: str = Query(default="健康管理师")) -> dict[str, Any]:
    return pause_service.authorize_handover(batch_id, operator=operator, allowed=allowed)


@router.get("/batches/{batch_id}/followup")
def batch_followup(batch_id: int) -> dict[str, Any]:
    status = pause_service.followup_status(batch_id)
    if status is None:
        raise HTTPException(status_code=404, detail=f"暂停批次 {batch_id} 不存在")
    return status


# ============================================================================
# 回执与申领
# ============================================================================

@router.get("/receipts")
def list_receipts(batch_id: int | None = Query(default=None)) -> dict[str, Any]:
    return pause_service.list_receipts(batch_id=batch_id)


@router.post("/receipts/{receipt_id}/claim")
def claim_receipt(receipt_id: int, payload: ClaimPayload | None = None) -> dict[str, Any]:
    payload = payload or ClaimPayload()
    return pause_service.claim_receipt(
        receipt_id,
        nurse=payload.nurse,
        shift=payload.shift,
        visit_id=payload.visit_id,
        items=payload.items or None,
    )


@router.post("/receipts/{receipt_id}/handover")
def handover_receipt(receipt_id: int, payload: HandoverPayload) -> dict[str, Any]:
    return pause_service.handover_receipt(
        receipt_id,
        to_nurse=payload.to_nurse,
        to_shift=payload.to_shift,
        reason=payload.reason,
        operator=payload.operator,
    )


@router.post("/receipts/{receipt_id}/deliver")
def deliver_receipt(receipt_id: int, payload: DeliveryPayload) -> dict[str, Any]:
    return pause_service.deliver_receipt(
        receipt_id,
        nurse=payload.nurse,
        visit_id=payload.visit_id,
        results=payload.results,
        voucher_id=payload.voucher_id,
        source=payload.source,
        offline_signed=payload.offline_signed,
    )


@router.post("/receipts/{receipt_id}/offline-sign")
def record_offline_sign(receipt_id: int, payload: OfflineSignPayload) -> dict[str, Any]:
    return pause_service.record_offline_sign(
        receipt_id,
        nurse=payload.nurse,
        items=payload.items or None,
        signed=payload.signed,
        self_verified=payload.self_verified,
        voucher_id=payload.voucher_id,
        signature=payload.signature,
        note=payload.note,
        result=payload.result,
    )


# ============================================================================
# 探访与凭据
# ============================================================================

@router.get("/visits/{visit_id}/scope")
def visit_scope(visit_id: int, receipt_id: int | None = Query(default=None)) -> dict[str, Any]:
    return pause_service.visit_scope(visit_id, receipt_id=receipt_id)


@router.get("/visits/{visit_id}/followup")
def visit_followup(visit_id: int, receipt_id: int | None = Query(default=None)) -> dict[str, Any]:
    return pause_service.visit_scope(visit_id, receipt_id=receipt_id)


@router.post("/visits/{visit_id}/verify")
def visit_verify(visit_id: int, payload: VisitVerifyPayload) -> dict[str, Any]:
    """从某一次探访（原巡访补办或次日新探访）办理核实。"""
    return pause_service.record_visit_verification(
        visit_id,
        results=payload.results,
        reminder_ids=payload.reminder_ids or None,
        nurse=payload.nurse,
        voucher_id=payload.voucher_id,
        redeem=payload.redeem,
        source=payload.source,
    )


@router.post("/vouchers/{voucher_id}/redeem")
def redeem_voucher(voucher_id: str, payload: VoucherRedeemPayload | None = None) -> dict[str, Any]:
    payload = payload or VoucherRedeemPayload()
    return pause_service.redeem_voucher(
        voucher_id,
        receipt_id=payload.receipt_id,
        nurse=payload.nurse,
        visit_id=payload.visit_id,
        items=payload.items or None,
    )


# ============================================================================
# 提醒历史
# ============================================================================

@router.get("/reminders/{reminder_id}/history")
def reminder_history(reminder_id: int) -> dict[str, Any]:
    history = pause_service.reminder_pause_history(reminder_id)
    if history is None:
        raise HTTPException(status_code=404, detail=f"用药提醒 {reminder_id} 不存在")
    return history


@router.get("/reminders/by-entry/{entry_id}/history")
def reminder_history_by_entry(entry_id: str) -> dict[str, Any]:
    row = pause_service._find_reminder_by_ref(entry_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"用药提醒 {entry_id} 不存在")
    return pause_service.reminder_pause_history(int(row["id"])) or {}
