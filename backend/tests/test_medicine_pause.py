"""用药提醒批量暂停的端到端业务场景测试。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.services import medicine_pause as pause


@pytest.fixture
def api(client, seed_store):
    pause.reset_ledger()
    return client


def _create(api: TestClient, **payload):
    resp = api.post("/api/medicine-pause/batches", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestScope:
    """按确认范围逐条核对，不让同名提醒串范围。"""

    def test_two_elders_same_name_only_selected_are_paused(self, api):
        # 老人 1 有两条硝苯地平（1 号自己和 15 号同名跨老人）——
        # 只勾选 1 号，15 号（老人 10）不能被自动带入。
        result = _create(api, reminder_ids=[1], request_id="REQ-A")
        assert result["ok"] is True
        assert result["scope"] == [1]
        assert any(item["reminder_id"] == 13 for item in result["excluded"])

        accepted = api.post(f"/api/medicine-pause/batches/{result['batch_id']}/accept", json={}).json()
        assert accepted["ok"] is True
        statuses = {item["reminder_id"]: item["status"] for item in accepted["items"]}
        assert statuses[1] == "暂停成功"

        # 其他老人的同名提醒保持原状态
        other = api.get("/api/medicine_rem/13").json()
        assert other["status"] == "已确认"

    def test_names_only_match_scope_elder(self, api):
        result = _create(api, elder_id=3, names=["阿司匹林"])
        assert result["ok"] is True
        # 老人 3 有两条阿司匹林：6 号（已确认）和 16 号（已撤回）
        assert 6 in result["scope"]
        assert all(item["reminder_id"] != 16 for item in result["excluded"]
                   if item["reason"].startswith("同名")) or 16 not in result["scope"]

    def test_out_of_scope_item_excluded_from_processing(self, api):
        result = _create(api, reminder_ids=[1])
        batch_id = result["batch_id"]
        resp = api.post(f"/api/medicine-pause/batches/{batch_id}/items/13/process", json={})
        body = resp.json()
        assert body["ok"] is False
        assert body["in_scope"] is False


class TestThreeOutcomes:
    """已核实、暂停成功、待确认三种口径互不覆盖。"""

    def test_verified_before_accept_survives_repeat_processing(self, api):
        # 一条已办过核实、一条正常、一条范围外（同名别家老人）
        result = _create(api, reminder_ids=[1, 2], request_id="REQ-B")
        batch_id = result["batch_id"]
        # 先在原探访里核实第 1 条
        api.post("/api/business/verify-medication-adherence", params={
            "visit_id": 1, "medicine_rem_ids": "1", "result": "按时服药"})
        accepted = api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()
        statuses = {item["reminder_id"]: item["status"] for item in accepted["items"]}
        assert statuses[1] == "已核实"
        assert statuses[2] == "暂停成功"

        # 待确认行重复处理，不会抹掉已核实结果
        for _ in range(2):
            again = api.post(f"/api/medicine-pause/batches/{batch_id}/items/2/process", json={}).json()
            assert again["status"] == "暂停成功"
        repeat = api.post(f"/api/medicine-pause/batches/{batch_id}/items/1/process", json={}).json()
        assert repeat["status"] == "已核实"

        detail = api.get(f"/api/medicine-pause/batches/{batch_id}/items").json()
        counts = detail["counts"]
        assert counts["已核实"] == 1
        assert counts["暂停成功"] == 1

    def test_failed_verification_keeps_row_reopenable(self, api):
        result = _create(api, reminder_ids=[1, 2])
        batch_id = result["batch_id"]
        receipt = result["receipts"]["original"]
        acc = api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()
        assert acc["ok"] is True

        fail = api.post(f"/api/medicine-pause/receipts/{receipt}/deliver", json={
            "nurse": "护理员-原班",
            "results": [{"reminder_id": 1, "completed": False, "result": "未完成"}],
        }).json()
        rows = {row["reminder_id"]: row for row in fail["results"]}
        assert rows[1]["failed"] is True
        assert rows[1]["status"] != "已核实"

        items = api.get(f"/api/medicine-pause/batches/{batch_id}/items").json()
        first = next(item for item in items["items"] if item["reminder_id"] == 1)
        assert first["status"] == "暂停成功"  # 原暂停结果保留

        # 之后可以交回实际完成的记录
        retry = api.post(f"/api/medicine-pause/receipts/{receipt}/deliver", json={
            "nurse": "护理员-原班",
            "results": [{"reminder_id": 1, "completed": True, "result": "补交：确认按时服药"}],
        }).json()
        rows = {row["reminder_id"]: row for row in retry["results"]}
        assert rows[1]["status"] == "已核实"


class TestOldReminder:
    """旧提醒没有暂停历史时仍按原编号办理。"""

    def test_history_without_pause_uses_entry_id(self, api):
        api.post("/api/business/verify-medication-adherence", params={
            "visit_id": 2, "medicine_rem_ids": "17", "result": "按时服药"})
        history = api.get("/api/medicine-pause/reminders/17/history").json()
        assert history["has_pause_history"] is False
        assert history["登记编号"] == "MEDI-0017"
        assert history["current_status"] == "已确认"
        assert history["original_verification"]["结果"] == "按时服药"

        by_entry = api.get("/api/medicine-pause/reminders/by-entry/MEDI-0017/history").json()
        assert by_entry["entry_id"] == 17
        assert by_entry["original_status"] == "已确认"


class TestVoucherAndShifts:
    """原班与次日新班不能同时拿到同一张凭据的核销权。"""

    def test_same_visit_offline_sign_first_done_second_not(self, api):
        result = _create(api, reminder_ids=[1, 2], verification_visit_id=3)
        batch_id = result["batch_id"]
        orig = result["receipts"]["original"]
        next_rec = result["receipts"]["next_day"]
        api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()

        # 护理员离线签单已由本人核验，第一条完成、第二条未办
        sign = api.post(f"/api/medicine-pause/receipts/{orig}/offline-sign", json={
            "nurse": "护理员-原班",
            "items": [1],
            "self_verified": True,
            "signed": True,
            "result": "本人核验：已完成第一条",
        }).json()
        assert sign["ok"] is True
        assert sign["results"][0]["status"] == "已核实"

        # 同一张巡访凭据只能核销一次
        voucher = result["voucher_id"]
        first = api.post(f"/api/medicine-pause/vouchers/{voucher}/redeem", json={
            "receipt_id": orig, "nurse": "护理员-原班"}).json()
        assert first["ok"] is True
        second = api.post(f"/api/medicine-pause/vouchers/{voucher}/redeem", json={
            "receipt_id": next_rec, "nurse": "护理员-次日班"}).json()
        assert second["ok"] is False
        assert "不能重复核销" in second["message"]

    def test_handover_keeps_first_done_verification(self, api):
        result = _create(api, reminder_ids=[1, 2, 3], verification_visit_id=3,
                         nurse="护理员-原班", next_day_nurse="护理员-次日班")
        batch_id = result["batch_id"]
        orig = result["receipts"]["original"]
        next_rec = result["receipts"]["next_day"]
        api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()

        # 第一条由本人核验完成
        api.post(f"/api/medicine-pause/receipts/{orig}/offline-sign", json={
            "nurse": "护理员-原班", "items": [1], "self_verified": True}).json()

        # 受理更正单：只撤销第二条；允许原巡访补办或次日新探访
        correction = api.post(f"/api/medicine-pause/batches/{batch_id}/corrections", json={
            "revoke_item_ids": [2],
            "followup_original": True,
            "followup_next_day": True,
        }).json()
        assert correction["ok"] is True
        assert correction["issued_to"] == "健康管理师"
        assert correction["revoked"] == [2]

        items = {item["reminder_id"]: item for item in correction["items"]}
        assert items[1]["status"] == "已核实"
        assert items[2]["status"] == "暂停已撤销"
        assert items[3]["status"] == "暂停成功"

        # 次日新探访已排班
        sched = api.post(f"/api/medicine-pause/batches/{batch_id}/followup", json={
            "kind": "次日新探访", "nurse": "护理员-次日班", "date": "2025-12-01"}).json()
        assert sched["ok"] is True
        next_visit = sched["visit_id"]

        # 原班和新班分别申领第二条
        # 撤销后第二条已恢复，本批不再包含它，申领会提示不在范围
        claim_new = api.post(f"/api/medicine-pause/receipts/{next_rec}/claim", json={
            "nurse": "护理员-次日班", "shift": "次日班", "visit_id": next_visit}).json()
        assert claim_new["ok"] is True

        # 核对第二条归属：已撤销，不能在原巡访补办
        follow = api.get(f"/api/medicine-pause/batches/{batch_id}/followup").json()
        row2 = next(r for r in follow["items"] if r["reminder_id"] == 2)
        assert row2["status"] == "暂停已撤销"
        assert row2["original_visit"]["can_supplement"] is False

        # 第一条保留本人已完成的核实
        row1 = next(r for r in follow["items"] if r["reminder_id"] == 1)
        assert row1["status"] == "已核实"
        assert row1["verification"]["source"] == "离线签单本人核验"

    def test_original_and_next_shift_cannot_both_settle(self, api):
        result = _create(api, reminder_ids=[1, 2, 3], verification_visit_id=4,
                         nurse="护理员-原班", next_day_nurse="护理员-次日班")
        batch_id = result["batch_id"]
        orig = result["receipts"]["original"]
        next_rec = result["receipts"]["next_day"]
        api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()
        sched = api.post(f"/api/medicine-pause/batches/{batch_id}/followup", json={
            "kind": "次日新探访", "nurse": "护理员-次日班"}).json()

        # 更正：只撤销第二条
        api.post(f"/api/medicine-pause/batches/{batch_id}/corrections", json={
            "revoke_item_ids": [2]}).json()

        # 原班和新班分别申领，同一条提醒的核销权先到先得
        api.post(f"/api/medicine-pause/receipts/{orig}/claim", json={
            "nurse": "护理员-原班", "shift": "原班", "visit_id": 4}).json()
        claim_new = api.post(f"/api/medicine-pause/receipts/{next_rec}/claim", json={
            "nurse": "护理员-次日班", "shift": "次日班", "visit_id": sched["visit_id"]}).json()
        # 第二条已撤销，次日班申领不到任何条目
        assert claim_new["settlement"] == {} or all(
            value["can_redeem"] is False for value in claim_new.get("settlement", {}).values())

        # 原班完成第一条，拿到核销权
        done = api.post(f"/api/medicine-pause/receipts/{orig}/deliver", json={
            "nurse": "护理员-原班", "results": [
                {"reminder_id": 1, "completed": True, "result": "按时服药"}]}).json()
        row1 = next(r for r in done["results"] if r["reminder_id"] == 1)
        assert row1["status"] == "已核实"

        # 次日班再去完成同一条：被核销权挡住
        blocked = api.post(f"/api/medicine-pause/receipts/{next_rec}/deliver", json={
            "nurse": "护理员-次日班", "results": [
                {"reminder_id": 1, "completed": True, "result": "重复核销"}]}).json()
        blocked_row = next(r for r in blocked["results"] if r["reminder_id"] == 1)
        assert blocked_row["ok"] is False
        assert "核销权" in blocked_row["message"]

        follow = api.get(f"/api/medicine-pause/batches/{batch_id}/followup").json()
        row1 = next(r for r in follow["items"] if r["reminder_id"] == 1)
        assert row1["status"] == "已核实"
        assert row1["settlement"]["can_redeem"] is False
        assert row1["settlement"]["held_by"] == "护理员-原班"

    def test_correction_outside_scope_invalidates_whole_sheet(self, api):
        result = _create(api, reminder_ids=[1, 2])
        batch_id = result["batch_id"]
        bad = api.post(f"/api/medicine-pause/batches/{batch_id}/corrections", json={
            "revoke_item_ids": [2, 13]}).json()
        assert bad["ok"] is False
        assert 13 in bad["invalid_items"]

        items = api.get(f"/api/medicine-pause/batches/{batch_id}/items").json()
        statuses = {item["reminder_id"]: item["status"] for item in items["items"]}
        assert statuses[2] == "待确认"  # 整张无效，没有任何条目被撤销


class TestVisitScope:
    """上门探访依据暂停回执核对未确认提醒。"""

    def test_visit_scope_lists_pending_and_out_of_scope(self, api):
        result = _create(api, reminder_ids=[1, 2], verification_visit_id=5)
        batch_id = result["batch_id"]
        api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()

        scope = api.get("/api/medicine-pause/visits/5/scope").json()
        assert scope["ok"] is True
        pending_ids = {item["reminder_id"] for item in scope["pending_items"]}
        assert pending_ids == set()  # 受理后都已暂停成功
        handled_ids = {item["reminder_id"] for item in scope["completed_items"]}
        assert handled_ids == {1, 2}
        # 老人 1 名下还有 15（老人 10 的同名项不算）、11? 15 是老人10
        out_ids = {item["reminder_id"] for item in scope["out_of_scope"]}
        assert 3 not in out_ids  # 3 属于老人 2，不在本批老人 1 范围
        assert scope["can_redeem_voucher"] is True

    def test_deliver_out_of_scope_still_allowed(self, api):
        result = _create(api, reminder_ids=[1, 2])
        batch_id = result["batch_id"]
        receipt = result["receipts"]["original"]
        api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()

        # 3 号不在本批暂停范围，但同一老人可照常办理
        resp = api.post(f"/api/medicine-pause/receipts/{receipt}/deliver", json={
            "nurse": "护理员-原班",
            "results": [{"reminder_id": 3, "completed": True, "result": "按时服药"}]}).json()
        row = resp["results"][0]
        assert row["in_scope"] is False
        assert row["status"] == "已核实"
        reminder = api.get("/api/medicine_rem/3").json()
        assert reminder["依从性核实"] == "按时服药"


class TestIdempotency:
    """重复请求不会重复暂停。"""

    def test_same_request_id_returns_same_batch(self, api):
        first = _create(api, reminder_ids=[1], request_id="REQ-SAME")
        second = _create(api, reminder_ids=[1], request_id="REQ-SAME")
        assert second["batch_id"] == first["batch_id"]
        assert second["idempotent"] is True

    def test_accept_is_idempotent(self, api):
        result = _create(api, reminder_ids=[1, 2])
        batch_id = result["batch_id"]
        a = api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()
        b = api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()
        assert a["counts"] == b["counts"]


class TestCombinedScenario:
    """把“批量暂停 + 更正 + 两班申领 + 离线签单 + 双探访”串起来。"""

    def test_full_scenario(self, api):
        seed_store_reset = api
        # 1. 护理员交回原有核实（第一条），同时批量暂停三条提醒
        api.post("/api/business/verify-medication-adherence", params={
            "visit_id": 4, "medicine_rem_ids": "1", "result": "按时服药"})
        created = _create(api, reminder_ids=[1, 2, 3], verification_visit_id=4,
                          nurse="护理员-原班", next_day_nurse="护理员-次日班",
                          request_id="REQ-FULL")
        batch_id = created["batch_id"]
        orig = created["receipts"]["original"]
        next_rec = created["receipts"]["next_day"]
        voucher = created["voucher_id"]

        accepted = api.post(f"/api/medicine-pause/batches/{batch_id}/accept", json={}).json()
        statuses = {i["reminder_id"]: i["status"] for i in accepted["items"]}
        # 第一条已核实，其余两条暂停成功
        assert statuses == {1: "已核实", 2: "暂停成功", 3: "暂停成功"}

        # 2. 更正单先交给健康管理师：仅撤销第二条
        correction = api.post(f"/api/medicine-pause/batches/{batch_id}/corrections", json={
            "revoke_item_ids": [2], "followup_original": True, "followup_next_day": True}).json()
        assert correction["issued_to"] == "健康管理师"
        assert correction["revoked"] == [2]

        # 3. 原班和新班分别申领第二条；先申领者拿到核销权
        #    （更正已把第二条恢复为普通提醒，两班都可申请，但只有一人能核销）
        sched = api.post(f"/api/medicine-pause/batches/{batch_id}/followup", json={
            "kind": "次日新探访", "nurse": "护理员-次日班", "date": "2025-12-01"}).json()
        new_visit = sched["visit_id"]
        claim_new = api.post(f"/api/medicine-pause/receipts/{next_rec}/claim", json={
            "nurse": "护理员-次日班", "shift": "次日班", "visit_id": new_visit,
            "items": [2]}).json()
        assert claim_new["ok"] is True
        assert claim_new["settlement"]["2"]["can_redeem"] is True

        # 原班再申领同一条：拿不到核销权
        claim_orig = api.post(f"/api/medicine-pause/receipts/{orig}/claim", json={
            "nurse": "护理员-原班", "shift": "原班", "visit_id": 4, "items": [2]}).json()
        assert claim_orig["settlement"]["2"]["can_redeem"] is False
        assert claim_orig["settlement"]["2"]["held_by"] == "护理员-次日班"

        # 4. 传回第一条的离线签单：保留本人已经完成的那一次核实
        sign = api.post(f"/api/medicine-pause/receipts/{orig}/offline-sign", json={
            "nurse": "护理员-原班", "items": [1], "self_verified": True}).json()
        assert sign["ok"] is True
        assert sign["results"][0]["status"] == "已核实"

        follow = api.get(f"/api/medicine-pause/batches/{batch_id}/followup").json()
        row1 = next(r for r in follow["items"] if r["reminder_id"] == 1)
        row2 = next(r for r in follow["items"] if r["reminder_id"] == 2)
        row3 = next(r for r in follow["items"] if r["reminder_id"] == 3)
        # 第二条已移交次日，不能在原巡访补办
        assert row2["location"] == "next_day"
        assert row2["original_visit"]["can_supplement"] is False
        assert row2["settlement"]["held_by"] == "护理员-次日班"
        # 第一条保留本人完成的那一次核实（原有核实不被离线签单改写）
        assert row1["status"] == "已核实"
        assert row1["verification"]["result"] == "按时服药"
        assert row1["verification"]["visit_id"] == 4
        assert row3["status"] == "暂停成功"
        assert row3["location"] == "original"

        # 5. 从原探访办理第三条的核实；凭据只能核销一次
        from_new = api.post(f"/api/medicine-pause/visits/{new_visit}/verify", json={
            "nurse": "护理员-次日班",
            "results": [{"reminder_id": 2, "completed": True, "result": "次日补办：按时服药"}],
        }).json()
        assert from_new["ok"] is True
        first_redeem = from_new["results"][0]["redemption"]
        assert first_redeem["ok"] is True

        from_orig = api.post("/api/medicine-pause/visits/4/verify", json={
            "nurse": "护理员-原班",
            "results": [{"reminder_id": 3, "completed": True, "result": "原探访确认"}],
        }).json()
        third = next(r for r in from_orig["results"] if r["reminder_id"] == 3)
        # 凭据已被次日班核销，原班不能再拿同一张凭据核销
        assert third["ok"] is False
        assert "已由" in third["message"]

        # 6. 范围外的提醒仍可办理
        outside = api.post("/api/medicine-pause/visits/4/verify", json={
            "nurse": "护理员-原班",
            "results": [{"reminder_id": 15, "completed": True, "result": "范围外正常核实"}],
        }).json()
        outside_row = next(r for r in outside["results"] if r["reminder_id"] == 15)
        assert outside_row["in_scope"] is False
        assert outside_row["status"] == "已核实"

        # 7. 第一条和第二条的核销权不可能同时被两班拿到
        assert row1["settlement"]["can_redeem"] is False
        assert row2["settlement"]["held_by"] == "护理员-次日班"
