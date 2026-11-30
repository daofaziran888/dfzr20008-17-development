"""用药提醒批量暂停：按确认范围逐条核对、下发暂停回执、回收探访核实。

业务背景
--------
健康管理师在用药提醒工作台里需要把一批受影响的提醒一次性暂停，但每一
条都必须由本人逐条核对，不能因为“同名”把其他老人的提醒一起带走。暂停
完成后要把暂停回执交给负责上门核实的护理员，护理员再依据回执核对哪些
提醒还没确认、并在原巡访或次日新探访里交回实际完成的核实。

本模块把这套流程放在内存台账里，并提供三类结果：

- ``暂停成功``：提醒已被暂停，回执已下发；
- ``已核实``：护理员交回了本人实际完成的核实（优先级最高，不会被后到的
  暂停回执或重复处理覆盖）；
- ``待确认``：仍在等待护理员或管理师确认，可重复处理（幂等）。

巡访凭据（voucher）是核销权的唯一载体：一张凭据只能核销一次，所以原班
和次日新班不可能同时拿到核销权。

所有状态变更都收敛在这里，路由层只负责参数转换。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.store import store

# 暂停行状态（与提醒本身 status 字段区分开）
PENDING = "待确认"
PAUSED = "暂停成功"
VERIFIED = "已核实"
REVOKED = "暂停已撤销"

# 提醒本身不可再暂停的终态
UNPAUSABLE_STATUSES = {"已撤回"}

# 视为“核实失败/未办”的关键词
FAILURE_KEYWORDS = ("失败", "未完成", "未核实", "未做", "未服药", "未办")


# ============================================================================
# 内存台账
# ============================================================================

class _Ledger:
    def __init__(self) -> None:
        self.generation = store.generation
        self.batches: dict[int, dict[str, Any]] = {}
        self.items: dict[int, list[dict[str, Any]]] = {}
        self.receipts: dict[int, dict[str, Any]] = {}
        self.vouchers: dict[str, dict[str, Any]] = {}
        self.visits: dict[str, dict[str, Any]] = {}
        self.corrections: dict[int, dict[str, Any]] = {}
        # reminder_id -> 核销权占位（先申领者持有）
        self.settlement: dict[int, dict[str, Any]] = {}
        self.deliveries: list[dict[str, Any]] = []
        self.counters: dict[str, int] = {}
        self.timeline: list[dict[str, Any]] = []

    def next_id(self, prefix: str) -> int:
        self.counters[prefix] = self.counters.get(prefix, 0) + 1
        return self.counters[prefix]

    def log(self, action: str, **detail: Any) -> dict[str, Any]:
        entry = {"at": _now(), "action": action, **detail}
        self.timeline.append(entry)
        return entry


_ledger = _Ledger()


def _ledger_for_store() -> _Ledger:
    """store 被测试重置时，台账同步重建，避免用例之间串数据。"""
    global _ledger
    if _ledger.generation != store.generation:
        _ledger = _Ledger()
    return _ledger


def reset_ledger() -> None:
    """显式重置（测试或演示环境可以直接调用）。"""
    global _ledger
    _ledger = _Ledger()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ============================================================================
# 通用工具
# ============================================================================

def _medicine_rows() -> list[dict[str, Any]]:
    return store.rows("medicine_rem")


def _medicine(entry_id: int) -> dict[str, Any] | None:
    return store.find("medicine_rem", entry_id)


def _elder_name(elder_id: Any) -> str:
    if elder_id is None:
        return ""
    elder = store.find("elder", int(elder_id))
    return str(elder.get("姓名", "")) if elder else ""


def _as_int_list(values: Any) -> list[int]:
    if values is None:
        return []
    if isinstance(values, str):
        chunks = values.replace("，", ",").split(",")
        result, seen = [], set()
        for chunk in chunks:
            token = chunk.strip()
            if token.isdigit() and int(token) not in seen:
                seen.add(int(token))
                result.append(int(token))
        return result
    result, seen = [], set()
    for value in values:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number not in seen:
            seen.add(number)
            result.append(number)
    return result


def _as_name_list(values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        return [x.strip() for x in values.replace("，", ",").split(",") if x.strip()]
    return [str(x).strip() for x in values if str(x).strip()]


def _as_ref_list(values: Any) -> list[str]:
    """把 [1, "MEDI-0002"] 统一成去重后的字符串引用。"""
    if values is None:
        return []
    if isinstance(values, (str, int)):
        items = [values]
    else:
        items = list(values)
    refs: list[str] = []
    for value in items:
        text = str(value).strip()
        if text and text not in refs:
            refs.append(text)
    return refs


def _is_failure(result: str) -> bool:
    return any(keyword in result for keyword in FAILURE_KEYWORDS)


def _safe(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _pause_history(reminder: dict[str, Any]) -> list[dict[str, Any]]:
    history = reminder.get("暂停历史")
    return history if isinstance(history, list) else []


def _add_pause_history(reminder: dict[str, Any], record: dict[str, Any]) -> None:
    history = reminder.get("暂停历史")
    if not isinstance(history, list):
        history = []
        reminder["暂停历史"] = history
    history.append(record)


def _is_paused(reminder: dict[str, Any]) -> bool:
    return reminder.get("暂停状态") == "已暂停"


def _find_reminder_by_ref(ref: str) -> dict[str, Any] | None:
    """原编号（登记编号）或数字 id 都能定位到提醒。"""
    if ref.isdigit():
        row = _medicine(int(ref))
        if row is not None:
            return row
    for row in _medicine_rows():
        if str(row.get("登记编号", "")).casefold() == ref.casefold():
            return row
    return None


def _reminder_ref(row: dict[str, Any]) -> str:
    return str(row.get("登记编号") or f"MEDI-{int(row.get('id', 0)):04d}")


# ============================================================================
# 批次与逐条结果
# ============================================================================

def _item_by_reminder(batch_id: int, reminder_id: int) -> dict[str, Any] | None:
    for item in _ledger_for_store().items.get(int(batch_id), []):
        if int(item["reminder_id"]) == int(reminder_id):
            return item
    return None


def _find_item_any_batch(reminder_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
    ledger = _ledger_for_store()
    for batch_id, items in ledger.items.items():
        for item in items:
            if int(item["reminder_id"]) == int(reminder_id):
                return ledger.batches[batch_id], item
    return None


def _outcome_of(item: dict[str, Any]) -> str:
    """按“已核实 > 暂停已撤销 > 暂停成功 > 待确认”的口径给出该行当前状态。"""
    if item.get("_verified"):
        return VERIFIED
    if item.get("_revoked"):
        return REVOKED
    if item.get("_paused"):
        return PAUSED
    return PENDING


def _touch_outcome(item: dict[str, Any], outcome: str, reason: str) -> None:
    item["_verified"] = outcome == VERIFIED
    item["_paused"] = outcome == PAUSED
    item["_revoked"] = outcome == REVOKED
    item["status"] = outcome
    item["reason"] = reason


def _public_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "reminder_id": item["reminder_id"],
        "entry_id": item["entry_id"],
        "medicine_name": item["medicine_name"],
        "elder_id": item["elder_id"],
        "elder_name": _elder_name(item["elder_id"]),
        "status": _outcome_of(item),
        "reason": item.get("reason", ""),
        "pause": item.get("pause"),
        "verification": item.get("verification"),
        "correction": item.get("correction"),
        "delivery": item.get("delivery"),
        "selected": True,
    }


def _apply_pause(batch: dict[str, Any], item: dict[str, Any], source: str) -> bool:
    reminder = _medicine(int(item["reminder_id"]))
    if reminder is None:
        item["reason"] = "提醒记录不存在"
        return False
    if _is_paused(reminder):
        # 已暂停：重复处理时保留第一次的暂停回执
        item["pause"] = {
            "batch_id": reminder.get("暂停批次"),
            "receipt": reminder.get("暂停回执"),
            "at": reminder.get("暂停时间"),
            "source": "已有暂停",
        }
        _touch_outcome(item, PAUSED, "该提醒已在暂停中，保留原暂停结果")
        return False
    if str(reminder.get("status")) in UNPAUSABLE_STATUSES:
        item["reason"] = f"提醒当前状态「{reminder.get('status')}」不可暂停"
        return False

    previous = str(reminder.get("status", ""))
    reminder["原状态"] = previous
    reminder["暂停状态"] = "已暂停"
    reminder["暂停批次"] = batch["id"]
    reminder["暂停回执"] = batch["receipts"]["original"]
    reminder["暂停时间"] = _now()
    reminder["status"] = "已撤回"
    reminder["pending"] = False
    item["pause"] = {
        "batch_id": batch["id"],
        "receipt": batch["receipts"]["original"],
        "at": reminder["暂停时间"],
        "source": source,
        "previous_status": previous,
    }
    _add_pause_history(reminder, {
        "action": "暂停",
        "batch_id": batch["id"],
        "at": reminder["暂停时间"],
        "previous_status": previous,
        "source": source,
    })
    _touch_outcome(item, PAUSED, "暂停成功，回执已下发护理员")
    _ledger_for_store().log("提醒暂停", batch_id=batch["id"], reminder_id=item["reminder_id"])
    return True


def _existing_verification(reminder: dict[str, Any]) -> str:
    result = _safe(reminder.get("依从性核实"))
    return "" if _is_failure(result) else result


# ============================================================================
# 创建批次
# ============================================================================

def create_batch(
    *,
    elder_id: int | None = None,
    elder_ids: Any = None,
    operator: str = "",
    request_id: str | None = None,
    reminder_ids: Any = None,
    entry_ids: Any = None,
    names: Any = None,
    verification_visit_id: int | None = None,
    nurse: str = "护理员-原班",
    next_day_nurse: str = "护理员-次日班",
    note: str = "",
) -> dict[str, Any]:
    """按“本批明确选中”的范围创建一次批量暂停。

    - ``reminder_ids`` / ``entry_ids``：工作台里勾选的提醒，数字 id 或原编号
      （登记编号）都可以；
    - ``names``：按药品名称勾选，只在本批老人自己的提醒里匹配同名项，其他
      老人的同名提醒会进入 ``excluded``，不会被自动加入；
    - 同一批可以包含多位老人，但每一位都必须由明确选中的提醒带进来。

    重复提交同一个 ``request_id`` 会返回已经受理的批次，不会重复暂停。
    """
    ledger = _ledger_for_store()

    if request_id:
        for existing in ledger.batches.values():
            if existing["request_id"] == request_id:
                return {
                    "ok": True,
                    "message": "该暂停请求已受理，返回原批次结果",
                    "batch_id": existing["id"],
                    "request_id": existing["request_id"],
                    "elder_ids": existing["elder_ids"],
                    "elder_name": existing["elder_name"],
                    "scope": existing["reminder_ids"],
                    "excluded": existing["excluded"],
                    "receipts": {"original": existing["receipts"]["original"],
                                 "next_day": existing["receipts"]["next_day"]},
                    "voucher_id": existing["voucher_id"],
                    "items": [_public_item(item) for item in ledger.items[existing["id"]]],
                    "idempotent": True,
                }

    explicit_refs = _as_ref_list(reminder_ids) + _as_ref_list(entry_ids)
    wanted_names = _as_name_list(names)

    explicit_rows: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for ref in explicit_refs:
        row = _find_reminder_by_ref(ref)
        if row is None:
            missing.append({"ref": ref, "reason": "提醒不存在或已归档"})
        else:
            explicit_rows.append(row)

    # 本批老人：显式指定的 + 被明确选中的提醒带进来的
    scope_elders: list[int] = []
    for value in _as_int_list(elder_ids) + ([int(elder_id)] if elder_id else []):
        if value not in scope_elders:
            scope_elders.append(value)
    for row in explicit_rows:
        value = row.get("关联老人ID")
        if value is not None and int(value) not in scope_elders:
            scope_elders.append(int(value))

    if not explicit_rows and not wanted_names:
        return {"ok": False, "message": "本批没有明确选中的提醒，不能按范围外数据自动暂停"}

    if not scope_elders:
        for name in wanted_names:
            for row in _medicine_rows():
                value = row.get("关联老人ID")
                if str(row.get("药品名称", "")) == name and value is not None:
                    if int(value) not in scope_elders:
                        scope_elders.append(int(value))
                    break
    if not scope_elders:
        return {"ok": False, "message": "缺少本批暂停范围的老人，无法确认选中提醒"}

    selected: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = list(missing)
    seen: set[int] = set()

    def include(row: dict[str, Any]) -> None:
        rid = int(row.get("id", 0))
        if rid in seen:
            return
        seen.add(rid)
        if str(row.get("status")) in UNPAUSABLE_STATUSES and not _is_paused(row):
            excluded.append({
                "reminder_id": rid,
                "entry_id": _reminder_ref(row),
                "medicine_name": row.get("药品名称", ""),
                "elder_id": row.get("关联老人ID"),
                "reason": f"提醒状态「{row.get('status')}」不可暂停",
            })
            return
        selected.append(row)

    for row in explicit_rows:
        include(row)

    # 显式选中的同名提醒，若在其他老人名下出现过，明确列为范围外，
    # 让工作台能看出“没有自动加入其他人的同名提醒”。
    explicit_names = {str(row.get("药品名称", "")) for row in explicit_rows}
    for row in _medicine_rows():
        rid = int(row.get("id", 0))
        if rid in seen or str(row.get("药品名称", "")) not in explicit_names:
            continue
        if int(row.get("关联老人ID") or 0) not in scope_elders:
            seen.add(rid)
            excluded.append({
                "reminder_id": rid,
                "entry_id": _reminder_ref(row),
                "medicine_name": row.get("药品名称", ""),
                "elder_id": row.get("关联老人ID"),
                "reason": "同名提醒属于其他老人，未纳入本批暂停范围",
            })

    wanted = set(wanted_names)
    for row in _medicine_rows():
        rid = int(row.get("id", 0))
        if rid in seen or str(row.get("药品名称", "")) not in wanted:
            continue
        if int(row.get("关联老人ID") or 0) in scope_elders:
            include(row)
        else:
            seen.add(rid)
            excluded.append({
                "reminder_id": rid,
                "entry_id": _reminder_ref(row),
                "medicine_name": row.get("药品名称", ""),
                "elder_id": row.get("关联老人ID"),
                "reason": "同名提醒属于其他老人，未纳入本批暂停范围",
            })

    if not selected:
        return {
            "ok": False,
            "message": "本批没有选中任何属于该范围老人的用药提醒",
            "excluded": excluded,
        }

    elder_names = [_elder_name(value) for value in scope_elders]
    display_name = "、".join(name for name in elder_names if name) or "本批老人"

    batch_id = ledger.next_id("batch")
    original_receipt_id = ledger.next_id("receipt")
    next_receipt_id = ledger.next_id("receipt")
    voucher_id = f"VCH-{batch_id:04d}"
    selected_ids = [int(row["id"]) for row in selected]
    visit_key = str(verification_visit_id) if verification_visit_id is not None else f"ORIG-{batch_id}"

    batch: dict[str, Any] = {
        "id": batch_id,
        "request_id": request_id or f"MPR-{batch_id:04d}",
        "elder_id": scope_elders[0],
        "elder_ids": scope_elders,
        "elder_name": display_name,
        "operator": operator or "健康管理师",
        "status": "待核对",
        "created_at": _now(),
        "note": note,
        "verification_visit_id": verification_visit_id,
        "reminder_ids": selected_ids,
        "excluded": excluded,
        "receipts": {"original": original_receipt_id, "next_day": next_receipt_id},
        "voucher_id": voucher_id,
        "corrections": [],
        "accepted_at": None,
        "accepted_by": None,
        "handover_authorization": {"allowed": False, "by": None, "at": None},
        "followup": {
            "allowed": True,
            "original_visit": {"visit_id": verification_visit_id, "supplement": True},
            "next_day_visit": {"scheduled": False, "nurse": next_day_nurse},
        },
    }

    items: list[dict[str, Any]] = []
    for row in selected:
        rid = int(row.get("id", 0))
        item: dict[str, Any] = {
            "reminder_id": rid,
            "entry_id": _reminder_ref(row),
            "medicine_name": str(row.get("药品名称", "")),
            "elder_id": row.get("关联老人ID"),
            "status": PENDING,
            "reason": "等待逐条核对",
            "_paused": False,
            "_verified": False,
            "_revoked": False,
            "pause": None,
            "verification": None,
            "correction": None,
            "delivery": None,
        }
        existing = _existing_verification(row)
        if existing:
            # 已经办过核实的提醒直接保留核实结果，核销权归原有核实所在的回执
            item["verification"] = {
                "result": existing,
                "operator": "已有核实",
                "source": "暂停前已完成的核实",
                "visit_id": row.get("核实探访ID"),
                "voucher_id": None,
                "at": _now(),
                "failed": False,
            }
            _touch_outcome(item, VERIFIED, "该提醒已办过核实，保留原核实结果")
            ledger.settlement[rid] = {
                "reminder_id": rid,
                "receipt_id": original_receipt_id,
                "nurse": nurse,
                "shift": "原班",
                "at": _now(),
            }
        items.append(item)

    ledger.batches[batch_id] = batch
    ledger.items[batch_id] = items

    ledger.vouchers[voucher_id] = {
        "id": voucher_id,
        "batch_id": batch_id,
        "elder_ids": scope_elders,
        "visit_id": verification_visit_id,
        "items": selected_ids,
        "redeemed_by": None,
        "redeemed_at": None,
        "receipt_id": None,
        "redemptions": [],
        "status": "可用",
    }

    ledger.visits[visit_key] = {
        "key": visit_key,
        "kind": "原巡访",
        "batch_id": batch_id,
        "visit_id": verification_visit_id,
        "items": list(selected_ids),
        "voucher": voucher_id,
        "status": "可补办",
    }

    ledger.receipts[original_receipt_id] = {
        "id": original_receipt_id,
        "batch_id": batch_id,
        "kind": "原巡访",
        "ref": f"MPR-{batch_id:04d}-ORIG",
        "nurse": nurse,
        "shift": "原班",
        "visit_key": visit_key,
        "visit_id": verification_visit_id,
        "voucher_id": voucher_id,
        "items": list(selected_ids),
        "status": "待申领",
        "claim": None,
        "handover": None,
        "offline_signs": [],
        "deliveries": [],
        "verifications": [],
        "created_at": _now(),
    }

    ledger.receipts[next_receipt_id] = {
        "id": next_receipt_id,
        "batch_id": batch_id,
        "kind": "次日新探访",
        "ref": f"MPR-{batch_id:04d}-NEXT",
        "nurse": next_day_nurse,
        "shift": "次日班",
        "visit_key": None,
        "visit_id": None,
        "voucher_id": voucher_id,
        "items": list(selected_ids),
        "status": "待申领",
        "claim": None,
        "handover": None,
        "offline_signs": [],
        "deliveries": [],
        "verifications": [],
        "created_at": _now(),
    }

    ledger.log("创建批量暂停", batch_id=batch_id, elder_ids=scope_elders,
               reminder_ids=selected_ids, excluded=[e.get("reminder_id") for e in excluded])

    return {
        "ok": True,
        "message": f"已受理{display_name}的批量暂停，共 {len(selected)} 条待逐条核对",
        "batch_id": batch_id,
        "request_id": batch["request_id"],
        "elder_id": scope_elders[0],
        "elder_ids": scope_elders,
        "elder_name": display_name,
        "scope": selected_ids,
        "excluded": excluded,
        "receipts": {"original": original_receipt_id, "next_day": next_receipt_id},
        "voucher_id": voucher_id,
        "items": [_public_item(item) for item in items],
    }


# ============================================================================
# 受理与查询
# ============================================================================

def accept_batch(batch_id: int, operator: str = "", nurse: str | None = None,
                 next_day_nurse: str | None = None) -> dict[str, Any]:
    """健康管理师受理批次：逐条核对结果落定，并把暂停回执下发给护理员。"""
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return {"ok": False, "message": f"暂停批次 {batch_id} 不存在"}
    if batch["status"] == "已受理":
        return {
            "ok": True,
            "message": "该批次已受理，逐条结果保持不变",
            "batch_id": batch["id"],
            "items": [_public_item(item) for item in ledger.items[batch["id"]]],
            "counts": _count_by_status(batch["id"]),
            "receipts": [
                _public_receipt(ledger.receipts[batch["receipts"]["original"]]),
                _public_receipt(ledger.receipts[batch["receipts"]["next_day"]]),
            ],
            "idempotent": True,
        }

    batch["status"] = "已受理"
    batch["accepted_at"] = _now()
    batch["accepted_by"] = operator or batch["operator"]

    original = ledger.receipts[batch["receipts"]["original"]]
    next_day = ledger.receipts[batch["receipts"]["next_day"]]
    if nurse:
        original["nurse"] = nurse
    if next_day_nurse:
        next_day["nurse"] = next_day_nurse

    for item in ledger.items[batch["id"]]:
        outcome = _outcome_of(item)
        if outcome == PENDING:
            if not _apply_pause(batch, item, source="批量暂停受理"):
                # 无法暂停（例如已被撤回）的行保持待确认，交给护理员确认
                _touch_outcome(item, PENDING, item.get("reason") or "待护理员确认")
            continue
        if outcome == PAUSED and not item.get("pause"):
            _apply_pause(batch, item, source="批量暂停受理")

    ledger.log("受理批量暂停", batch_id=batch["id"], operator=batch["accepted_by"])

    return {
        "ok": True,
        "message": "批量暂停已受理，暂停回执已下发给负责核实的护理员",
        "batch_id": batch["id"],
        "items": [_public_item(item) for item in ledger.items[batch["id"]]],
        "counts": _count_by_status(batch["id"]),
        "receipts": [
            _public_receipt(original),
            _public_receipt(next_day),
        ],
        "receipt_targets": [
            {"receipt": original["id"], "nurse": original["nurse"], "kind": original["kind"]},
            {"receipt": next_day["id"], "nurse": next_day["nurse"], "kind": next_day["kind"]},
        ],
    }


def _public_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": receipt["id"],
        "ref": receipt["ref"],
        "batch_id": receipt["batch_id"],
        "kind": receipt["kind"],
        "nurse": receipt["nurse"],
        "shift": receipt["shift"],
        "visit_id": receipt["visit_id"],
        "voucher_id": receipt["voucher_id"],
        "items": list(receipt["items"]),
        "status": receipt["status"],
        "claim": receipt["claim"],
        "handover": receipt["handover"],
        "settlement": {str(rid): _settlement_view(rid) for rid in receipt["items"]},
        "offline_signs": list(receipt.get("offline_signs", [])),
        "deliveries": list(receipt.get("deliveries", [])),
        "created_at": receipt["created_at"],
    }


def _settlement_view(reminder_id: int) -> dict[str, Any]:
    holder = _ledger_for_store().settlement.get(int(reminder_id))
    if not holder:
        return {"can_redeem": True, "held_by": None, "receipt_id": None, "shift": None}
    return {
        "can_redeem": False,
        "held_by": holder["nurse"],
        "receipt_id": holder["receipt_id"],
        "shift": holder["shift"],
    }


def _count_by_status(batch_id: int) -> dict[str, int]:
    counts = {VERIFIED: 0, PAUSED: 0, PENDING: 0, REVOKED: 0}
    for item in _ledger_for_store().items.get(int(batch_id), []):
        outcome = _outcome_of(item)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def get_batch(batch_id: int) -> dict[str, Any] | None:
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return None
    return {
        **{key: value for key, value in batch.items() if key != "receipts"},
        "receipts": [_public_receipt(ledger.receipts[rid]) for rid in batch["receipts"].values()],
        "items": [_public_item(item) for item in ledger.items[batch["id"]]],
        "counts": _count_by_status(batch["id"]),
        "voucher": ledger.vouchers.get(batch["voucher_id"]),
        "corrections": [
            ledger.corrections[cid] for cid in batch["corrections"] if cid in ledger.corrections
        ],
    }


def list_batches(*, request_id: str | None = None, elder_id: int | None = None) -> dict[str, Any]:
    ledger = _ledger_for_store()
    batches = list(ledger.batches.values())
    if request_id:
        batches = [b for b in batches if b["request_id"] == request_id]
    if elder_id is not None:
        batches = [b for b in batches if int(elder_id) in b["elder_ids"]]
    items = [{
        "batch_id": batch["id"],
        "request_id": batch["request_id"],
        "elder_id": batch["elder_id"],
        "elder_ids": batch["elder_ids"],
        "elder_name": batch["elder_name"],
        "status": batch["status"],
        "created_at": batch["created_at"],
        "scope": batch["reminder_ids"],
        "count": len(batch["reminder_ids"]),
    } for batch in batches]
    return {"ok": True, "items": items, "total": len(items)}


def get_batch_items(batch_id: int) -> dict[str, Any] | None:
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return None
    return {
        "ok": True,
        "batch_id": batch["id"],
        "elder_id": batch["elder_id"],
        "elder_ids": batch["elder_ids"],
        "items": [_public_item(item) for item in ledger.items[batch["id"]]],
        "excluded": batch["excluded"],
        "counts": _count_by_status(batch["id"]),
    }


def reminder_pause_history(reminder_id: int) -> dict[str, Any] | None:
    """按原编号查看暂停历史；没有暂停历史时同样返回原已确认结果。"""
    reminder = _medicine(int(reminder_id))
    if reminder is None:
        return None
    ledger = _ledger_for_store()
    receipts = []
    for batch in ledger.batches.values():
        item = _item_by_reminder(batch["id"], reminder_id)
        if item is None:
            continue
        receipts.append({
            "batch_id": batch["id"],
            "request_id": batch["request_id"],
            "status": _outcome_of(item),
            "pause": item.get("pause"),
            "verification": item.get("verification"),
            "correction": item.get("correction"),
            "delivery": item.get("delivery"),
        })
    history = _pause_history(reminder)
    return {
        "ok": True,
        "entry_id": reminder.get("id"),
        "登记编号": _reminder_ref(reminder),
        "药品名称": reminder.get("药品名称"),
        "关联老人ID": reminder.get("关联老人ID"),
        "has_pause_history": bool(history) or bool(receipts),
        "pause_status": reminder.get("暂停状态") or "未暂停",
        "current_status": reminder.get("status"),
        "original_status": reminder.get("原状态") or reminder.get("status"),
        "original_verification": {
            "结果": reminder.get("依从性核实"),
            "探访ID": reminder.get("核实探访ID"),
        },
        "history": history,
        "receipts": receipts,
        "counts": {
            PAUSED: sum(1 for r in receipts if r["status"] == PAUSED),
            VERIFIED: sum(1 for r in receipts if r["status"] == VERIFIED),
            PENDING: sum(1 for r in receipts if r["status"] == PENDING),
            REVOKED: sum(1 for r in receipts if r["status"] == REVOKED),
        },
    }


# ============================================================================
# 逐条处理与更正
# ============================================================================

def process_item(
    batch_id: int,
    reminder_id: int,
    *,
    operator: str = "",
    verified_result: str | None = None,
    source: str = "逐条核对",
) -> dict[str, Any]:
    """处理单条暂停：可重复调用，已核实结果不会被抹掉。"""
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return {"ok": False, "message": f"暂停批次 {batch_id} 不存在"}
    item = _item_by_reminder(batch_id, reminder_id)
    if item is None:
        return {
            "ok": False,
            "message": f"提醒 {reminder_id} 不在本批暂停范围，不能在这里处理",
            "in_scope": False,
        }

    if verified_result is not None and not _is_failure(verified_result):
        _apply_pause(batch, item, source=source)
        outcome = mark_verified(batch_id, reminder_id, result=verified_result,
                                operator=operator or "健康管理师",
                                source="暂停处理时携带的核实")
        return {
            "ok": True,
            "message": f"提醒 {reminder_id} 已按核实结果登记",
            "status": outcome.get("status", VERIFIED),
            "item": _public_item(item),
        }

    current = _outcome_of(item)
    if current == VERIFIED:
        return {
            "ok": True,
            "message": "该提醒已核实，重复处理不会改变已核实结果",
            "status": VERIFIED,
            "item": _public_item(item),
        }
    if current == REVOKED:
        return {
            "ok": True,
            "message": "该提醒的暂停已被有效更正撤销，不再执行暂停",
            "status": REVOKED,
            "item": _public_item(item),
        }
    if current == PAUSED:
        return {
            "ok": True,
            "message": "该提醒已暂停成功，重复处理保持原结果",
            "status": PAUSED,
            "item": _public_item(item),
        }

    changed = _apply_pause(batch, item, source=source)
    message = "暂停成功" if changed else item.get("reason") or "暂停未执行"
    return {
        "ok": True,
        "message": f"提醒 {reminder_id}：{message}",
        "status": _outcome_of(item),
        "item": _public_item(item),
    }


def mark_verified(
    batch_id: int,
    reminder_id: int,
    *,
    result: str,
    operator: str = "",
    source: str = "护理员交回",
    visit_id: int | None = None,
    voucher_id: str | None = None,
) -> dict[str, Any]:
    """登记护理员交回的核实；失败结果只记录，不把该行置为已核实。"""
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return {"ok": False, "message": f"暂停批次 {batch_id} 不存在"}
    item = _item_by_reminder(batch_id, reminder_id)
    if item is None:
        return {"ok": False, "message": f"提醒 {reminder_id} 不在本批暂停范围", "in_scope": False}

    failed = _is_failure(result)
    record = {
        "result": result,
        "operator": operator,
        "source": source,
        "visit_id": visit_id,
        "voucher_id": voucher_id,
        "at": _now(),
        "failed": failed,
    }

    if failed and _outcome_of(item) == VERIFIED:
        # 已核实结果优先：后到的失败记录只作为补充说明，不覆盖本人已完成的核实
        item["failed_attempts"] = list(item.get("failed_attempts") or []) + [record]
        return {
            "ok": True,
            "message": f"提醒 {reminder_id} 已核实，失败记录作为补充，不改变已核实结果",
            "status": VERIFIED,
            "failed": True,
            "item": _public_item(item),
        }

    item["verification"] = record

    reminder = _medicine(int(reminder_id))
    if reminder is not None:
        if not (_outcome_of(item) == VERIFIED):
            reminder["依从性核实"] = result
        if visit_id is not None and not (_outcome_of(item) == VERIFIED):
            reminder["核实探访ID"] = visit_id

    if failed:
        if _outcome_of(item) != VERIFIED:
            item["reason"] = "核实未通过，可再次交回实际完成的核实记录"
        return {
            "ok": True,
            "message": f"提醒 {reminder_id} 核实未通过，已记录，可重新交回",
            "status": _outcome_of(item),
            "failed": True,
            "item": _public_item(item),
        }

    _touch_outcome(item, VERIFIED, "护理员已交回本人完成的核实")
    ledger.log("交回核实", batch_id=batch["id"], reminder_id=reminder_id,
               operator=operator, source=source)
    return {
        "ok": True,
        "message": f"提醒 {reminder_id} 已登记核实结果",
        "status": VERIFIED,
        "failed": False,
        "item": _public_item(item),
    }


def _legacy_verify(reminder: dict[str, Any], result: str,
                   visit_id: int | None = None) -> dict[str, Any]:
    """范围外提醒仍按原有核实流程办理。"""
    reminder["依从性核实"] = result
    if visit_id is not None:
        reminder["核实探访ID"] = visit_id
    found = _find_item_any_batch(int(reminder["id"]))
    if found is not None and not _is_failure(result):
        batch, _item = found
        mark_verified(batch["id"], int(reminder["id"]), result=result,
                      operator="上门探访", source="范围外核实", visit_id=visit_id)
    return {
        "reminder_id": int(reminder["id"]),
        "ok": True,
        "status": VERIFIED if not _is_failure(result) else PENDING,
        "in_scope": False,
        "message": "不在该回执暂停范围，已按原探访流程办理",
        "settlement": None,
    }


def create_correction(
    batch_id: int,
    *,
    revoke_item_ids: Any = None,
    revoke_reminder_ids: Any = None,
    valid: bool = True,
    followup_original: bool = True,
    followup_next_day: bool = True,
    operator: str = "家属",
    note: str = "",
) -> dict[str, Any]:
    """受理家属更正：仅撤销指定条目的暂停，其余条目保持原结果。

    更正单先交给健康管理师；撤销项必须都在本批范围内，否则整张更正单无效
    （不做部分生效）。已交回本人核实的行不会被撤销动作抹掉。
    """
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return {"ok": False, "message": f"暂停批次 {batch_id} 不存在"}

    targets = _as_int_list(revoke_item_ids) + _as_int_list(revoke_reminder_ids)
    correction_id = ledger.next_id("correction")

    if not valid:
        correction = {
            "id": correction_id,
            "batch_id": batch["id"],
            "status": "无效更正",
            "revoked": [],
            "issued_to": "健康管理师",
            "note": note or "更正单被判定无效",
            "at": _now(),
        }
        ledger.corrections[correction_id] = correction
        batch["corrections"].append(correction_id)
        return {
            "ok": False,
            "message": "更正单无效，暂停结果保持不变",
            "correction_id": correction_id,
            "issued_to": "健康管理师",
            "revoked": [],
        }

    if not targets:
        return {"ok": False, "message": "更正单未指定要撤销的暂停条目"}

    unknown = [rid for rid in targets if _item_by_reminder(batch["id"], rid) is None]
    if unknown:
        correction = {
            "id": correction_id,
            "batch_id": batch["id"],
            "status": "无效更正",
            "revoked": [],
            "invalid_items": unknown,
            "issued_to": "健康管理师",
            "note": "撤销条目不在本批暂停范围",
            "at": _now(),
        }
        ledger.corrections[correction_id] = correction
        batch["corrections"].append(correction_id)
        return {
            "ok": False,
            "message": "更正单包含本批暂停范围以外的条目，整张更正单无效",
            "correction_id": correction_id,
            "issued_to": "健康管理师",
            "invalid_items": unknown,
            "revoked": [],
        }

    revoked: list[int] = []
    restored: list[dict[str, Any]] = []
    retained: list[int] = []
    for rid in targets:
        item = _item_by_reminder(batch["id"], rid)
        assert item is not None
        if _outcome_of(item) == VERIFIED:
            item["correction"] = {
                "correction_id": correction_id,
                "revoked": False,
                "reason": "该行已核实，保留本人已完成的核实结果",
                "at": _now(),
            }
            retained.append(int(rid))
            continue
        _touch_outcome(item, REVOKED, "家属有效更正：撤销本条暂停")
        item["correction"] = {
            "correction_id": correction_id,
            "revoked": True,
            "at": _now(),
        }
        reminder = _medicine(rid)
        restored_status = None
        if reminder is not None:
            previous = reminder.get("原状态") or "已确认"
            reminder["暂停状态"] = "已撤销"
            reminder["status"] = previous
            reminder["pending"] = True
            reminder["暂停撤销批次"] = batch["id"]
            _add_pause_history(reminder, {
                "action": "撤销暂停",
                "batch_id": batch["id"],
                "correction_id": correction_id,
                "at": _now(),
                "restored_status": previous,
            })
            restored_status = previous
        ledger.settlement.pop(int(rid), None)
        revoked.append(int(rid))
        restored.append({"reminder_id": int(rid), "restored_status": restored_status})

    batch["followup"] = {
        "allowed": True,
        "original_visit": {
            "visit_id": batch.get("verification_visit_id"),
            "supplement": bool(followup_original),
        },
        "next_day_visit": {
            "scheduled": bool(followup_next_day),
            "nurse": ledger.receipts[batch["receipts"]["next_day"]]["nurse"],
        },
    }

    correction = {
        "id": correction_id,
        "batch_id": batch["id"],
        "status": "有效更正",
        "revoked": revoked,
        "retained_verified": retained,
        "restored": restored,
        "followup_original": bool(followup_original),
        "followup_next_day": bool(followup_next_day),
        "issued_to": "健康管理师",
        "note": note,
        "at": _now(),
    }
    ledger.corrections[correction_id] = correction
    batch["corrections"].append(correction_id)
    ledger.log("受理更正", batch_id=batch["id"], correction_id=correction_id, revoked=revoked)

    return {
        "ok": True,
        "message": f"更正单已交给健康管理师，仅撤销 {len(revoked)} 条暂停",
        "correction_id": correction_id,
        "issued_to": "健康管理师",
        "revoked": revoked,
        "not_revoked": [rid for rid in batch["reminder_ids"] if rid not in revoked],
        "retained_verified": retained,
        "restored": restored,
        "followup": {
            "original_visit_allowed": bool(followup_original),
            "next_day_visit_allowed": bool(followup_next_day),
        },
        "items": [_public_item(item) for item in ledger.items[batch["id"]]],
    }


# ============================================================================
# 探访、申领与核销
# ============================================================================

def schedule_visit(
    batch_id: int,
    *,
    kind: str = "次日新探访",
    nurse: str = "",
    date: str = "",
    visit_id: int | None = None,
    shift: str = "",
) -> dict[str, Any]:
    """为批次安排原巡访补办或次日新探访，并绑定对应回执。"""
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return {"ok": False, "message": f"暂停批次 {batch_id} 不存在"}

    followup = batch.get("followup") or {}

    if kind == "原巡访":
        original_visit = visit_id or batch.get("verification_visit_id")
        if original_visit is None:
            return {"ok": False, "message": "该批次没有可补办的原巡访，请改约次日新探访"}
        if followup.get("original_visit", {}).get("supplement") is False:
            return {"ok": False, "message": "家属更正后已不允许在原巡访补办"}
        visit_key = str(original_visit)
        ledger.visits.setdefault(visit_key, {
            "key": visit_key,
            "kind": "原巡访",
            "batch_id": batch["id"],
            "visit_id": int(original_visit),
            "items": list(batch["reminder_ids"]),
            "voucher": batch["voucher_id"],
            "status": "可补办",
        })
        ledger.visits[visit_key]["status"] = "可补办"
        receipt = ledger.receipts[batch["receipts"]["original"]]
        receipt["visit_key"] = visit_key
        receipt["visit_id"] = int(original_visit)
        batch["verification_visit_id"] = int(original_visit)
        if nurse:
            receipt["nurse"] = nurse
        ledger.log("安排原巡访补办", batch_id=batch["id"], visit_id=original_visit)
        return {
            "ok": True,
            "message": "已允许在原巡访补办核实",
            "visit_id": int(original_visit),
            "visit_key": visit_key,
            "receipt": _public_receipt(receipt),
        }

    new_id = visit_id
    if new_id is None:
        rows = store.rows("home_visit")
        new_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        default_nurse = nurse or ledger.receipts[batch["receipts"]["next_day"]]["nurse"]
        rows.append({
            "id": new_id,
            "status": "待确认",
            "pending": True,
            "abnormal": False,
            "探访日期": date or _now()[:10],
            "精神状态": "",
            "生活自理": "",
            "异常体征": "",
            "登记编号": f"HOME-{new_id:04d}",
            "负责人": default_nurse,
            "生效版本": "v1",
            "备注说明": f"用药暂停批次 {batch['id']} 的次日新探访",
            "关联老人ID": batch["elder_id"],
            "关联暂停批次": batch["id"],
        })
        batch["next_day_visit_id"] = new_id

    visit_key = f"NEXT-{new_id}"
    ledger.visits[visit_key] = {
        "key": visit_key,
        "kind": "次日新探访",
        "batch_id": batch["id"],
        "visit_id": int(new_id),
        "items": list(batch["reminder_ids"]),
        "voucher": batch["voucher_id"],
        "status": "可办理",
    }
    receipt = ledger.receipts[batch["receipts"]["next_day"]]
    receipt["visit_key"] = visit_key
    receipt["visit_id"] = int(new_id)
    if nurse:
        receipt["nurse"] = nurse
    if shift:
        receipt["shift"] = shift
    followup.setdefault("next_day_visit", {})
    followup["next_day_visit"].update({
        "scheduled": True,
        "visit_id": int(new_id),
        "nurse": receipt["nurse"],
    })
    batch["followup"] = followup
    ledger.log("安排次日新探访", batch_id=batch["id"], visit_id=new_id)

    return {
        "ok": True,
        "message": "已安排次日新探访",
        "visit_id": int(new_id),
        "visit_key": visit_key,
        "receipt": _public_receipt(receipt),
    }


def claim_receipt(
    receipt_id: int,
    *,
    nurse: str = "",
    shift: str = "",
    visit_id: int | None = None,
    items: Any = None,
) -> dict[str, Any]:
    """护理员申领回执。

    同一条提醒的核销权先到先得：后到的班次可以申领回执，但拿不到该条提醒
    的核销权，从而保证原班和次日新班不会都拿到同一张巡访凭据的核销权。
    """
    ledger = _ledger_for_store()
    receipt = ledger.receipts.get(int(receipt_id))
    if receipt is None:
        return {"ok": False, "message": f"暂停回执 {receipt_id} 不存在"}
    batch = ledger.batches[receipt["batch_id"]]

    handover = receipt.get("handover")
    if handover:
        if nurse and handover.get("to_nurse") and nurse != handover["to_nurse"]:
            return {
                "ok": False,
                "message": f"该回执已移交 {handover.get('to_shift')} {handover['to_nurse']}，原班不能继续申领",
                "handover": handover,
            }
        if shift and handover.get("to_shift") and shift != handover["to_shift"]:
            return {
                "ok": False,
                "message": f"该回执已移交 {handover.get('to_shift')}，{shift}不能申领",
                "handover": handover,
            }

    nurse = nurse or receipt["nurse"]
    shift = shift or receipt["shift"]
    if visit_id is not None:
        receipt["visit_id"] = int(visit_id)
    receipt["nurse"] = nurse
    receipt["shift"] = shift
    if items is not None:
        scope = [rid for rid in _as_int_list(items) if rid in [int(x) for x in receipt["items"]]]
    else:
        scope = [int(x) for x in receipt["items"]]
    if not scope:
        return {"ok": False, "message": "申领的提醒不在该回执暂停范围内"}

    claims: dict[str, Any] = {}
    for rid in scope:
        current_holder = ledger.settlement.get(int(rid))
        if current_holder is None or current_holder["receipt_id"] == receipt["id"]:
            ledger.settlement[int(rid)] = {
                "reminder_id": int(rid),
                "receipt_id": receipt["id"],
                "nurse": nurse,
                "shift": shift,
                "at": _now(),
            }
            claims[str(rid)] = {
                "can_redeem": True,
                "held_by": nurse,
                "receipt_id": receipt["id"],
                "blocked_by": None,
            }
        else:
            claims[str(rid)] = {
                "can_redeem": False,
                "held_by": current_holder["nurse"],
                "receipt_id": current_holder["receipt_id"],
                "blocked_by": current_holder["nurse"],
            }

    receipt["claim"] = {"nurse": nurse, "shift": shift, "at": _now(), "items": scope}
    receipt["status"] = "已申领"
    if batch["status"] != "已移交次日":
        batch["status"] = "核实中"

    ledger.log("申领暂停回执", receipt_id=receipt["id"], nurse=nurse, shift=shift)

    return {
        "ok": True,
        "message": f"{nurse} 已申领 {len(scope)} 条提醒的核实",
        "receipt_id": receipt["id"],
        "kind": receipt["kind"],
        "nurse": nurse,
        "shift": shift,
        "items": scope,
        "settlement": claims,
        "blocked": [rid for rid, value in claims.items() if not value["can_redeem"]],
        "receipt": _public_receipt(receipt),
    }


def authorize_handover(batch_id: int, *, operator: str = "健康管理师",
                       allowed: bool = True) -> dict[str, Any]:
    """健康管理师授权 / 收回“核销权随回执移交”。"""
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return {"ok": False, "message": f"暂停批次 {batch_id} 不存在"}
    batch["handover_authorization"] = {
        "allowed": bool(allowed),
        "by": operator or "健康管理师",
        "at": _now(),
    }
    return {
        "ok": True,
        "message": "健康管理师已授权核销权随回执移交" if allowed else "已收回移交授权",
        "batch_id": batch["id"],
        "handover_authorization": batch["handover_authorization"],
    }


def handover_receipt(
    receipt_id: int,
    *,
    to_nurse: str,
    to_shift: str = "次日班",
    reason: str = "",
    operator: str = "",
) -> dict[str, Any]:
    """把回执移交给次日新班；移交后原班不再持有核销权。"""
    ledger = _ledger_for_store()
    receipt = ledger.receipts.get(int(receipt_id))
    if receipt is None:
        return {"ok": False, "message": f"暂停回执 {receipt_id} 不存在"}
    if not to_nurse:
        return {"ok": False, "message": "必须指定接收移交的护理员"}
    batch = ledger.batches[receipt["batch_id"]]
    if not (batch.get("handover_authorization") or {}).get("allowed"):
        return {
            "ok": False,
            "message": "未获健康管理师授权，不能把核销权移交次日新班",
        }

    receipt["handover"] = {
        "from_nurse": (receipt.get("claim") or {}).get("nurse") or receipt["nurse"],
        "to_nurse": to_nurse,
        "to_shift": to_shift,
        "reason": reason,
        "at": _now(),
        "by": operator or "健康管理师",
    }
    receipt["nurse"] = to_nurse
    receipt["shift"] = to_shift
    receipt["status"] = "已移交"
    ledger.log("移交回执", receipt_id=receipt["id"], to_nurse=to_nurse)
    return {
        "ok": True,
        "message": f"回执已移交给 {to_shift} {to_nurse}",
        "receipt_id": receipt["id"],
        "handover": receipt["handover"],
        "receipt": _public_receipt(receipt),
    }


def redeem_voucher(
    voucher_id: str,
    *,
    receipt_id: int | None = None,
    nurse: str = "",
    visit_id: int | None = None,
    items: Any = None,
) -> dict[str, Any]:
    """核销巡访凭据：一张凭据只能核销一次。"""
    ledger = _ledger_for_store()
    voucher = ledger.vouchers.get(str(voucher_id))
    if voucher is None:
        return {"ok": False, "message": f"巡访凭据 {voucher_id} 不存在"}
    if voucher["redeemed_by"]:
        return {
            "ok": False,
            "message": f"巡访凭据 {voucher_id} 已由 {voucher['redeemed_by']} 核销，不能重复核销",
            "redeemed_by": voucher["redeemed_by"],
            "redeemed_at": voucher["redeemed_at"],
            "receipt_id": voucher.get("receipt_id"),
        }
    voucher["redeemed_by"] = nurse or "护理员"
    voucher["redeemed_at"] = _now()
    voucher["receipt_id"] = receipt_id
    voucher["visit_id"] = visit_id
    voucher["status"] = "已核销"
    voucher["redemptions"].append({
        "receipt_id": receipt_id,
        "nurse": nurse,
        "visit_id": visit_id,
        "items": _as_int_list(items) or list(voucher["items"]),
        "at": voucher["redeemed_at"],
    })
    ledger.log("核销巡访凭据", voucher_id=voucher_id, nurse=nurse, receipt_id=receipt_id)
    return {
        "ok": True,
        "message": f"巡访凭据 {voucher_id} 已核销",
        "voucher_id": voucher_id,
        "redeemed_by": voucher["redeemed_by"],
        "items": voucher["redemptions"][-1]["items"],
        "receipt_id": receipt_id,
    }


def deliver_receipt(
    receipt_id: int,
    *,
    nurse: str = "",
    visit_id: int | None = None,
    results: Any = None,
    voucher_id: str | None = None,
    source: str = "上门核实",
    offline_signed: bool = False,
) -> dict[str, Any]:
    """护理员交回上门核实结果。

    ``results`` 支持三种写法，方便工作台和接口按需组合：

    - ``[{"reminder_id": 1, "completed": true, "result": "按时服药"}]``
    - ``{"1": "按时服药", "2": "核实失败"}``
    - ``"1=按时服药,2=核实失败"``
    """
    ledger = _ledger_for_store()
    receipt = ledger.receipts.get(int(receipt_id))
    if receipt is None:
        return {"ok": False, "message": f"暂停回执 {receipt_id} 不存在"}
    batch = ledger.batches[receipt["batch_id"]]
    nurse = nurse or (receipt.get("claim") or {}).get("nurse") or receipt["nurse"]
    visit_id = visit_id if visit_id is not None else receipt.get("visit_id")

    entries = _normalise_results(results)
    if not entries:
        return {"ok": False, "message": "未提供任何核实结果"}

    delivered: list[dict[str, Any]] = []
    for reminder_id, completed, result in entries:
        note = result or ("已完成" if completed else "核实失败")
        item = _item_by_reminder(batch["id"], reminder_id)

        if item is None:
            reminder = _medicine(int(reminder_id))
            if reminder is None:
                delivered.append({
                    "reminder_id": reminder_id,
                    "ok": False,
                    "status": PENDING,
                    "in_scope": False,
                    "message": "提醒不存在或已归档",
                    "settlement": None,
                })
                continue
            delivered.append(_legacy_verify(reminder, note, visit_id))
            continue

        if not completed:
            outcome = mark_verified(
                batch["id"], reminder_id,
                result=note if _is_failure(note) else f"核实失败：{note}",
                operator=nurse, source=source, visit_id=visit_id,
            )
            delivered.append({
                "reminder_id": reminder_id,
                "ok": outcome.get("ok", False),
                "status": outcome.get("status", PENDING),
                "in_scope": True,
                "failed": True,
                "message": "核实未通过，可再次交回实际已完成的记录",
                "settlement": None,
            })
            continue

        holder = ledger.settlement.get(int(reminder_id))
        if holder and holder["receipt_id"] != receipt["id"]:
            delivered.append({
                "reminder_id": reminder_id,
                "ok": False,
                "status": _outcome_of(item),
                "in_scope": True,
                "message": f"该提醒的核销权已由 {holder['nurse']} 持有，不能重复核销",
                "settlement": _settlement_view(reminder_id),
            })
            continue

        if _outcome_of(item) == VERIFIED:
            existing = item.get("verification") or {}
            same_visit = existing.get("visit_id") == visit_id
            same_nurse = existing.get("operator") == nurse
            if not (same_visit and same_nurse):
                delivered.append({
                    "reminder_id": reminder_id,
                    "ok": False,
                    "status": VERIFIED,
                    "in_scope": True,
                    "message": "该提醒已有本人完成的核实，不能改写为另一次核实",
                    "settlement": _settlement_view(reminder_id),
                })
                continue

        redemption = None
        target_voucher = voucher_id or receipt.get("voucher_id")
        voucher = ledger.vouchers.get(str(target_voucher)) if target_voucher else None
        if voucher is not None:
            if voucher["redeemed_by"] and voucher.get("receipt_id") != receipt["id"]:
                delivered.append({
                    "reminder_id": reminder_id,
                    "ok": False,
                    "status": _outcome_of(item),
                    "in_scope": True,
                    "message": f"巡访凭据 {target_voucher} 已由 {voucher['redeemed_by']} 核销",
                    "settlement": _settlement_view(reminder_id),
                })
                continue
            if voucher["redeemed_by"]:
                # 同一回执的后续条目共用第一次核销，不再重复调用核销
                redemption = {
                    "ok": True,
                    "already_redeemed": True,
                    "voucher_id": target_voucher,
                    "redeemed_by": voucher["redeemed_by"],
                    "message": "同一巡访凭据只核销一次，本条并入首次核销",
                }
            else:
                redemption = redeem_voucher(
                    str(target_voucher), receipt_id=receipt["id"], nurse=nurse,
                    visit_id=visit_id, items=[reminder_id],
                )
            if not holder:
                ledger.settlement[int(reminder_id)] = {
                    "reminder_id": int(reminder_id),
                    "receipt_id": receipt["id"],
                    "nurse": nurse,
                    "shift": receipt.get("shift"),
                    "at": _now(),
                }

        outcome = mark_verified(
            batch["id"], reminder_id,
            result=note, operator=nurse, source=source, visit_id=visit_id,
            voucher_id=str(target_voucher) if target_voucher else None,
        )
        delivery = {
            "receipt_id": receipt["id"],
            "reminder_id": int(reminder_id),
            "nurse": nurse,
            "visit_id": visit_id,
            "voucher_id": target_voucher,
            "completed": True,
            "result": note,
            "source": source,
            "offline_signed": bool(offline_signed),
            "redemption": redemption,
            "at": _now(),
        }
        receipt["deliveries"].append(delivery)
        ledger.deliveries.append(delivery)
        item["delivery"] = delivery
        delivered.append({
            "reminder_id": reminder_id,
            "ok": bool(outcome.get("ok")),
            "status": outcome.get("status", VERIFIED),
            "in_scope": True,
            "message": outcome.get("message", ""),
            "settlement": _settlement_view(reminder_id),
            "redemption": redemption,
        })

    receipt["status"] = "已交回"
    ledger.log("交回上门核实", receipt_id=receipt["id"], nurse=nurse,
               visit_id=visit_id, source=source,
               items=[entry["reminder_id"] for entry in delivered])

    return {
        "ok": any(entry["ok"] for entry in delivered),
        "message": f"已处理 {len(delivered)} 条核实结果",
        "receipt_id": receipt["id"],
        "nurse": nurse,
        "visit_id": visit_id,
        "voucher_id": receipt.get("voucher_id"),
        "results": delivered,
        "items": [_public_item(item) for item in ledger.items[batch["id"]]],
    }


def _normalise_results(results: Any) -> list[tuple[int, bool, str]]:
    entries: list[tuple[int, bool, str]] = []
    if results is None:
        return entries
    if isinstance(results, str):
        for chunk in results.replace("，", ",").split(","):
            if not chunk.strip():
                continue
            if "=" in chunk:
                ref, value = chunk.split("=", 1)
                row = _find_reminder_by_ref(ref.strip())
                rid = int(row["id"]) if row else int(ref.strip())
                entries.append((rid, not _is_failure(value), value.strip()))
            else:
                row = _find_reminder_by_ref(chunk.strip())
                rid = int(row["id"]) if row else int(chunk.strip())
                entries.append((rid, True, "已完成"))
        return entries
    if isinstance(results, dict):
        for key, value in results.items():
            row = _find_reminder_by_ref(str(key).strip())
            rid = int(row["id"]) if row else int(key)
            if isinstance(value, dict):
                completed = bool(value.get("completed", not _is_failure(_safe(value.get("result")))))
                result = _safe(value.get("result") or value.get("note"))
            else:
                result = _safe(value)
                completed = not _is_failure(result)
            entries.append((rid, completed, result))
        return entries
    for raw in results:
        if not isinstance(raw, dict):
            continue
        ref = raw.get("reminder_id", raw.get("entry_id"))
        if ref is None:
            continue
        row = _find_reminder_by_ref(str(ref).strip())
        rid = int(row["id"]) if row else int(ref)
        result = _safe(raw.get("result") or raw.get("note"))
        completed = bool(raw.get("completed", not _is_failure(result)))
        entries.append((rid, completed, result))
    return entries


def record_offline_sign(
    receipt_id: int,
    *,
    nurse: str = "",
    items: Any = None,
    signed: bool = True,
    self_verified: bool = True,
    voucher_id: str | None = None,
    signature: str = "",
    note: str = "",
    result: str = "",
) -> dict[str, Any]:
    """登记离线签单。

    签单只有经本人核验才有效；未核验的签单保持“待确认”，不能拿去核销原
    巡访凭据。已被有效签单确认的条目保留“本人已完成”的核实结果。
    """
    ledger = _ledger_for_store()
    receipt = ledger.receipts.get(int(receipt_id))
    if receipt is None:
        return {"ok": False, "message": f"暂停回执 {receipt_id} 不存在"}
    batch = ledger.batches[receipt["batch_id"]]
    nurse = nurse or (receipt.get("claim") or {}).get("nurse") or receipt["nurse"]

    requested = _as_int_list(items) if items is not None else [int(x) for x in receipt["items"]]
    scope = [rid for rid in requested if rid in [int(x) for x in receipt["items"]]]
    if not scope:
        return {"ok": False, "message": "签单里没有属于该回执的提醒"}
    revoked_ids = {
        int(item["reminder_id"])
        for item in _ledger_for_store().items.get(batch["id"], [])
        if _outcome_of(item) == REVOKED
    }
    if all(rid in revoked_ids for rid in scope):
        return {
            "ok": False,
            "message": "签单里的提醒在更正后都已不在暂停范围，签单不再有效",
            "items": scope,
        }

    effective = bool(signed and self_verified)
    sign = {
        "receipt_id": receipt["id"],
        "nurse": nurse,
        "items": scope,
        "signed": bool(signed),
        "self_verified": bool(self_verified),
        "verified": effective,
        "voucher_id": voucher_id or receipt.get("voucher_id"),
        "signature": signature,
        "note": note,
        "at": _now(),
    }
    receipt["offline_signs"].append(sign)
    receipt["status"] = "已签单" if effective else "签单待核验"

    results = []
    for rid in scope:
        if not effective:
            results.append({
                "reminder_id": rid,
                "ok": False,
                "status": _outcome_of(_item_by_reminder(batch["id"], rid) or {}),
                "message": "签单未经本人核验，保持待确认",
            })
            continue

        item = _item_by_reminder(batch["id"], rid)
        if item is not None and _outcome_of(item) == VERIFIED and item.get("verification"):
            # 第一条已由本人完成核实，离线签单只做佐证，不改写原核实
            results.append({
                "reminder_id": rid,
                "ok": True,
                "status": VERIFIED,
                "message": "已保留本人完成的核实，离线签单作为补证",
                "sign": sign,
            })
            continue

        if self_verified and _is_failure(result):
            outcome = mark_verified(
                batch["id"], rid,
                result=result,
                operator=nurse, source="离线签单本人核验",
                visit_id=receipt.get("visit_id"),
                voucher_id=sign["voucher_id"],
            )
            results.append({
                "reminder_id": rid,
                "ok": outcome.get("ok", False),
                "status": outcome.get("status", PENDING),
                "failed": True,
                "message": outcome.get("message", ""),
            })
            continue

        outcome = mark_verified(
            batch["id"], rid,
            result=result or "离线签单：本人已完成核实",
            operator=nurse, source="离线签单本人核验",
            visit_id=receipt.get("visit_id"),
            voucher_id=sign["voucher_id"],
        )
        item = _item_by_reminder(batch["id"], rid)
        if item is not None:
            item["offline_sign"] = sign
        results.append({
            "reminder_id": rid,
            "ok": outcome.get("ok", False),
            "status": outcome.get("status", VERIFIED),
            "message": outcome.get("message", ""),
        })

    ledger.log("登记离线签单", receipt_id=receipt["id"], nurse=nurse,
               verified=effective, items=scope)

    return {
        "ok": effective,
        "message": (
            f"{nurse} 的离线签单已按本人核验登记"
            if effective else "签单未经本人核验，不能据此核销"
        ),
        "receipt_id": receipt["id"],
        "signed": bool(signed),
        "self_verified": bool(self_verified),
        "effective": effective,
        "items": scope,
        "results": results,
        "sign": sign,
        "receipt": _public_receipt(receipt),
    }


# ============================================================================
# 上门探访视角：依据暂停回执核对还能办理哪些提醒
# ============================================================================

def _item_followup(batch: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    reminder_id = int(item["reminder_id"])
    ledger = _ledger_for_store()
    rid = int(item["reminder_id"])
    holder = ledger.settlement.get(rid)
    original = ledger.receipts[batch["receipts"]["original"]]
    next_day = ledger.receipts[batch["receipts"]["next_day"]]
    handover = original.get("handover")
    followup = batch.get("followup") or {}
    supplement_allowed = followup.get("original_visit", {}).get("supplement", True)
    status = _outcome_of(item)

    held_by_original = bool(holder) and holder["receipt_id"] == original["id"]
    held_by_next = bool(holder) and holder["receipt_id"] == next_day["id"]

    if status == VERIFIED:
        location = None
        assigned_to = (item.get("verification") or {}).get("operator")
        shift = None
        can_supplement = False
    elif status == REVOKED:
        # 更正撤销后恢复为普通提醒：仍可在原巡访办理，也可随回执移交次日
        if held_by_next or handover:
            location = "next_day"
            assigned_to = holder["nurse"] if holder else handover.get("to_nurse")
            shift = holder["shift"] if holder else handover.get("to_shift")
            can_supplement = False
        else:
            location = "original"
            assigned_to = holder["nurse"] if holder else original["nurse"]
            shift = holder["shift"] if holder else original["shift"]
            can_supplement = True
    else:
        can_supplement = (
            supplement_allowed
            and handover is None
            and (holder is None or held_by_original)
        )
        if holder:
            location = "original" if held_by_original else "next_day"
            assigned_to = holder["nurse"]
            shift = holder["shift"]
        elif handover:
            location = "next_day"
            assigned_to = handover.get("to_nurse")
            shift = handover.get("to_shift")
        else:
            location = "original"
            assigned_to = original["nurse"]
            shift = original["shift"]

    settlement = _settlement_view(rid)
    if status == VERIFIED:
        # 已核实：无论核销权在谁手里，都不再产生核销权
        verification = item.get("verification") or {}
        settlement = {
            "can_redeem": False,
            "held_by": verification.get("operator") or settlement.get("held_by"),
            "receipt_id": settlement.get("receipt_id"),
            "shift": settlement.get("shift"),
            "verified": True,
        }

    return {
        "reminder_id": reminder_id,
        "medicine_name": item["medicine_name"],
        "elder_id": item["elder_id"],
        "elder_name": _elder_name(item["elder_id"]),
        "status": status,
        "in_pause_scope": status not in (REVOKED,),
        "verification": item.get("verification"),
        "delivery": item.get("delivery"),
        "original_visit": {
            "visit_id": batch.get("verification_visit_id"),
            "can_supplement": bool(can_supplement),
            "supplement_allowed": bool(supplement_allowed),
            "handover": handover,
        },
        "next_day_visit": {
            "visit_id": next_day.get("visit_id"),
            "scheduled": bool(next_day.get("visit_id")),
            "nurse": next_day.get("nurse"),
            "shift": next_day.get("shift"),
            "claimed": bool(next_day.get("claim")),
        },
        "location": location,
        "assigned_to": assigned_to,
        "shift": shift,
        "settlement": settlement,
    }


def followup_status(batch_id: int) -> dict[str, Any] | None:
    """核对每条提醒还能在原巡访补办，还是已经移交次日新探访。"""
    ledger = _ledger_for_store()
    batch = ledger.batches.get(int(batch_id))
    if batch is None:
        return None
    voucher = ledger.vouchers.get(batch["voucher_id"], {})
    return {
        "ok": True,
        "batch_id": batch["id"],
        "status": batch["status"],
        "items": [_item_followup(batch, item) for item in ledger.items[batch["id"]]],
        "voucher": {
            "id": voucher.get("id"),
            "status": voucher.get("status"),
            "redeemed_by": voucher.get("redeemed_by"),
            "redeemed_at": voucher.get("redeemed_at"),
            "redemptions": voucher.get("redemptions", []),
        },
        "receipts": [
            _public_receipt(ledger.receipts[batch["receipts"]["original"]]),
            _public_receipt(ledger.receipts[batch["receipts"]["next_day"]]),
        ],
        "counts": _count_by_status(batch["id"]),
    }


def visit_scope(visit_id: int, *, receipt_id: int | None = None) -> dict[str, Any]:
    """上门探访视角：依据关联暂停回执，列出本批未确认提醒和范围外可办理提醒。"""
    ledger = _ledger_for_store()
    keys = [key for key, visit in ledger.visits.items()
            if visit.get("visit_id") is not None and int(visit["visit_id"]) == int(visit_id)]
    receipts = [
        receipt for receipt in ledger.receipts.values()
        if receipt.get("visit_id") is not None and int(receipt["visit_id"]) == int(visit_id)
    ]
    if receipt_id is not None and int(receipt_id) in ledger.receipts:
        target = ledger.receipts[int(receipt_id)]
        receipts = [target] + [r for r in receipts if r["id"] != target["id"]]
        keys = sorted({key for key, visit in ledger.visits.items()
                       if visit["batch_id"] == target["batch_id"]} | set(keys))

    if not receipts:
        return {"ok": False, "message": f"探访 {visit_id} 没有关联的暂停回执"}

    in_scope: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    handled: list[dict[str, Any]] = []
    out_of_scope: list[dict[str, Any]] = []
    batches_done: set[int] = set()

    for receipt in receipts:
        batch = ledger.batches[receipt["batch_id"]]
        if batch["id"] in batches_done:
            continue
        batches_done.add(batch["id"])
        scope_ids = {int(rid) for rid in receipt["items"]}
        for item in ledger.items[batch["id"]]:
            info = _item_followup(batch, item)
            info["via_receipt"] = receipt["id"]
            info["pending_confirmation"] = _outcome_of(item) == PENDING
            in_scope.append(info)
            if _outcome_of(item) == PENDING:
                remaining.append(info)
            else:
                handled.append(info)

        # 本批老人名下、但没有被选进暂停范围的提醒：仍可按原流程办理
        for row in _medicine_rows():
            rid = int(row.get("id", 0))
            if int(row.get("关联老人ID") or 0) not in batch["elder_ids"]:
                continue
            if rid in scope_ids:
                continue
            out_of_scope.append({
                "reminder_id": rid,
                "entry_id": _reminder_ref(row),
                "medicine_name": row.get("药品名称", ""),
                "elder_id": row.get("关联老人ID"),
                "elder_name": _elder_name(row.get("关联老人ID")),
                "status": row.get("status"),
                "can_handle": str(row.get("status")) not in UNPAUSABLE_STATUSES,
                "reason": "不在本批暂停范围，仍可按原探访流程核实",
            })

    voucher_ids = sorted({r["voucher_id"] for r in receipts})
    vouchers = [ledger.vouchers.get(vid) for vid in voucher_ids if ledger.vouchers.get(vid)]
    return {
        "ok": True,
        "visit_id": int(visit_id),
        "batch_ids": sorted(batches_done),
        "receipts": [_public_receipt(r) for r in receipts],
        "items": in_scope,
        "pending_items": remaining,
        "completed_items": handled,
        "out_of_scope": out_of_scope,
        "vouchers": vouchers,
        "can_redeem_voucher": any(not v["redeemed_by"] for v in vouchers),
    }


def list_receipts(*, batch_id: int | None = None) -> dict[str, Any]:
    ledger = _ledger_for_store()
    receipts = list(ledger.receipts.values())
    if batch_id is not None:
        receipts = [r for r in receipts if r["batch_id"] == int(batch_id)]
    return {
        "ok": True,
        "items": [_public_receipt(receipt) for receipt in receipts],
        "total": len(receipts),
    }


def record_visit_verification(
    visit_id: int,
    *,
    results: Any = None,
    reminder_ids: Any = None,
    nurse: str = "",
    voucher_id: str | None = None,
    redeem: bool = True,
    source: str = "探访办理核实",
) -> dict[str, Any]:
    """从某一次探访办理核实。

    - ``results`` 为逐条结果（推荐），范围外的提醒仍按原流程办理；
    - 只给 ``reminder_ids`` 时按“全部完成”处理，便于现场快速登记。
    """
    ledger = _ledger_for_store()
    receipts = [
        receipt for receipt in ledger.receipts.values()
        if receipt.get("visit_id") is not None and int(receipt["visit_id"]) == int(visit_id)
    ]
    if not receipts:
        return {"ok": False, "message": f"探访 {visit_id} 没有关联的暂停回执"}
    receipt = receipts[0]
    batch = ledger.batches[receipt["batch_id"]]

    if results is None:
        ids = _as_int_list(reminder_ids)
        results = [
            {"reminder_id": rid, "completed": True, "result": "探访现场确认：按时服药"}
            for rid in ids
        ]

    entries = _normalise_results(results)
    delivered: list[dict[str, Any]] = []
    for reminder_id, completed, result in entries:
        item = _item_by_reminder(batch["id"], reminder_id)
        if item is None:
            reminder = _medicine(int(reminder_id))
            if reminder is None:
                delivered.append({
                    "reminder_id": reminder_id, "ok": False, "in_scope": False,
                    "status": PENDING, "message": "提醒不存在或已归档",
                })
                continue
            delivered.append(_legacy_verify(reminder, result or "已完成", visit_id))
            continue

        if not completed:
            outcome = mark_verified(
                batch["id"], reminder_id,
                result=result or "核实失败",
                operator=nurse or receipt["nurse"] or "护理员",
                source=source, visit_id=visit_id,
            )
            delivered.append({
                "reminder_id": reminder_id,
                "ok": outcome.get("ok", False),
                "in_scope": True,
                "failed": True,
                "status": outcome.get("status", PENDING),
                "message": outcome.get("message", ""),
            })
            continue

        holder = ledger.settlement.get(int(reminder_id))
        if holder and holder["receipt_id"] != receipt["id"]:
            delivered.append({
                "reminder_id": reminder_id,
                "ok": False,
                "in_scope": True,
                "status": _outcome_of(item),
                "message": f"该提醒的核销权已由 {holder['nurse']} 持有，不能重复核销",
                "settlement": _settlement_view(reminder_id),
            })
            continue

        target_voucher = voucher_id or receipt.get("voucher_id")
        redemption = None
        voucher = ledger.vouchers.get(str(target_voucher)) if target_voucher else None
        if redeem and voucher is not None and not voucher["redeemed_by"]:
            redemption = redeem_voucher(
                str(target_voucher), receipt_id=receipt["id"], nurse=nurse,
                visit_id=visit_id, items=[reminder_id],
            )
        elif voucher is not None and voucher["redeemed_by"] and voucher.get("receipt_id") != receipt["id"]:
            delivered.append({
                "reminder_id": reminder_id,
                "ok": False,
                "in_scope": True,
                "status": _outcome_of(item),
                "message": f"巡访凭据 {target_voucher} 已由 {voucher['redeemed_by']} 核销",
                "settlement": _settlement_view(reminder_id),
            })
            continue
        if not holder:
            ledger.settlement[int(reminder_id)] = {
                "reminder_id": int(reminder_id),
                "receipt_id": receipt["id"],
                "nurse": nurse or receipt["nurse"],
                "shift": receipt.get("shift"),
                "at": _now(),
            }
        outcome = mark_verified(
            batch["id"], reminder_id,
            result=result or "探访现场确认：按时服药",
            operator=nurse or receipt["nurse"] or "护理员",
            source=source, visit_id=visit_id,
            voucher_id=str(target_voucher) if target_voucher else None,
        )
        delivered.append({
            "reminder_id": reminder_id,
            "ok": outcome.get("ok", False),
            "in_scope": True,
            "status": outcome.get("status", VERIFIED),
            "message": outcome.get("message", ""),
            "redemption": redemption,
        })

    ledger.log("从探访办理核实", visit_id=visit_id, receipt_id=receipt["id"],
               nurse=nurse, items=[entry["reminder_id"] for entry in delivered])

    return {
        "ok": any(entry["ok"] for entry in delivered),
        "message": f"探访 {visit_id} 已处理 {len(delivered)} 条核实",
        "visit_id": int(visit_id),
        "batch_id": batch["id"],
        "receipt_id": receipt["id"],
        "voucher_id": receipt.get("voucher_id"),
        "results": delivered,
        "items": [_public_item(item) for item in ledger.items[batch["id"]]],
    }


# ============================================================================
# 与旧有核实流程的衔接
# ============================================================================

def sync_medication_verification(reminder_ids: list[int], visit_id: int | None,
                                 result: str) -> None:
    """原有 ``verify_medication_adherence`` 写入的核实，同步回暂停台账。"""
    for rid in reminder_ids:
        found = _find_item_any_batch(int(rid))
        if found is None:
            continue
        batch, item = found
        existing = (item.get("verification") or {}).get("result")
        if existing == result:
            continue
        mark_verified(batch["id"], int(rid), result=result,
                      operator="上门探访", source="原探访核实",
                      visit_id=visit_id)
