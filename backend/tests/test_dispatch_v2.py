"""回执协议第二版：通知编号与班次核验、跨版本幂等、迁移升级与重启核对、时间线联动。"""

import importlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from app.dispatch_feature import (
    Delivery,
    Lease,
    Receipt,
    acknowledge,
    claim,
    enqueue,
    jobs,
    receipt,
    verify_delivery_receipt,
)
from fastapi import HTTPException


class ProtocolV2Tests(unittest.TestCase):
    """第二版回执按领取记录核对通知编号与班次；新旧客户端并行。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.db = str(Path(temp) / "deliveries.db")
        self.enterContext(patch.dict(os.environ, {"DISPATCH_DB": self.db}))

    def test_v2_receipt_verifies_reference_and_shift(self):
        notice = enqueue(Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        lease = claim(Lease(worker="node-02", shift="乙班", session="男子100米"))
        self.assertEqual(lease["version"], 2)
        self.assertEqual(lease["shift"], "乙班")
        self.assertEqual(lease["session"], "男子100米")
        # 通知编号与领取记录不符
        with self.assertRaises(HTTPException) as error:
            acknowledge(notice["id"], Receipt(token=lease["token"], reference="CHK-OTHER", shift="乙班"))
        self.assertEqual(error.exception.status_code, 409)
        # 班次与领取记录不符
        with self.assertRaises(HTTPException) as error:
            acknowledge(notice["id"], Receipt(token=lease["token"], reference="CHK-100M", shift="甲班"))
        self.assertEqual(error.exception.status_code, 409)
        # 编号、班次、token 一致 → 送达
        result = acknowledge(notice["id"], Receipt(token=lease["token"], reference="CHK-100M", shift="乙班"))
        self.assertEqual(result["state"], "已完成")
        self.assertEqual(result["shift"], "乙班")
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["renewal"], "无需续领")

    def test_double_claim_blocked_by_active_lease(self):
        """切换时同一通知两次领取尝试：旧班租约未到期，新班按场次领取被拒。"""
        notice = enqueue(Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        lease = claim(Lease(worker="甲班"))  # 旧班第一版领取，租约一分钟
        with self.assertRaises(HTTPException) as error:
            claim(Lease(worker="乙班", shift="乙班", session="男子100米"))
        self.assertEqual(error.exception.status_code, 409)
        # 旧客户端提交确认（第一版回执）
        result = acknowledge(notice["id"], Receipt(token=lease["token"]))
        self.assertEqual(result["shift"], "甲班")
        self.assertEqual(result["version"], 1)
        # 已送达后新班仍领不到该场通知
        with self.assertRaises(HTTPException):
            claim(Lease(worker="乙班", shift="乙班", session="男子100米"))
        # 核对该场通知由谁办完
        record = receipt(notice["id"])
        self.assertEqual(record["shift"], "甲班")
        self.assertEqual(record["version"], 1)

    def test_cross_version_replay_is_idempotent(self):
        """跨版本再次提交已成功的回执：不回到待送达，不触发第二次检录通知。"""
        notice = enqueue(Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        lease = claim(Lease(worker="甲班"))
        first = acknowledge(notice["id"], Receipt(token=lease["token"]))
        replay_v1 = acknowledge(notice["id"], Receipt(token=lease["token"]))
        replay_v2 = acknowledge(notice["id"], Receipt(token=lease["token"], reference="CHK-100M", shift="甲班"))
        self.assertEqual(replay_v1["acked"], first["acked"])
        self.assertEqual(replay_v2["acked"], first["acked"])
        self.assertEqual(replay_v2["version"], 1)  # 回执版本保持首次核销时的记录
        self.assertEqual(jobs()[0]["state"], "已完成")
        # 重复投递同一通知不触发第二次检录通知
        again = enqueue(Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        self.assertEqual(again["state"], "已完成")
        self.assertEqual(len(jobs()), 1)
        with sqlite3.connect(self.db) as conn:
            delivered = conn.execute(
                "SELECT COUNT(*) FROM claims WHERE acked_at IS NOT NULL"
            ).fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]
        self.assertEqual(delivered, 1)
        self.assertEqual(total, 1)
        # 声明其他班次的跨版本回执仍被拒绝
        with self.assertRaises(HTTPException):
            acknowledge(notice["id"], Receipt(token=lease["token"], reference="CHK-100M", shift="乙班"))

    def test_unclaimed_notice_dispatches_immediately(self):
        """没有领取过的通知能立即派出。"""
        enqueue(Delivery(reference="CHK-JUMP", message="女子跳远检录", session="女子跳远"))
        lease = claim(Lease(worker="乙班", shift="乙班", session="女子跳远"))
        self.assertEqual(lease["session"], "女子跳远")
        result = acknowledge(lease["id"], Receipt(token=lease["token"], reference="CHK-JUMP", shift="乙班"))
        self.assertEqual(result["version"], 2)
        self.assertEqual(receipt(lease["id"])["shift"], "乙班")

    def test_receipt_query_requires_delivery(self):
        notice = enqueue(Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        with self.assertRaises(HTTPException) as error:
            receipt(notice["id"])
        self.assertEqual(error.exception.status_code, 404)

    def test_superseded_lease_loses_eligibility(self):
        """租约到期被接续领取后，旧 token 失去领取资格。"""
        notice = enqueue(Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        old = claim(Lease(worker="甲班"))
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE deliveries SET expires=? WHERE id=?", (time.time() - 1, notice["id"]))
        new = claim(Lease(worker="乙班", shift="乙班", session="男子100米"))
        with self.assertRaises(HTTPException) as error:
            acknowledge(notice["id"], Receipt(token=old["token"]))
        self.assertEqual(error.exception.status_code, 409)
        acknowledge(notice["id"], Receipt(token=new["token"], reference="CHK-100M", shift="乙班"))
        record, error = verify_delivery_receipt(
            reference="CHK-100M", token=old["token"], shift="甲班", session="男子100米")
        self.assertIsNone(record)
        self.assertIn("领取资格", error)
        record, error = verify_delivery_receipt(
            reference="CHK-100M", token=new["token"], shift="乙班", session="男子100米")
        self.assertIsNotNone(record)
        self.assertEqual(record["shift"], "乙班")

    def test_rollback_old_schema_queries_still_work(self):
        """回滚环境：旧版读写（不含新列）对升级后的库仍然可用。"""
        enqueue(Delivery(reference="CHK-1", message="检录", session="男子100米"))
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO deliveries(reference,message) VALUES ('CHK-2','检录2') "
                "ON CONFLICT(reference) DO NOTHING"
            )
        notice = next(j for j in jobs() if j["reference"] == "CHK-2")
        self.assertEqual(notice["version"], 1)
        self.assertIsNone(notice["session"])
        first = claim(Lease(worker="甲班"))
        self.assertEqual(first["reference"], "CHK-1")
        # 旧版 SQL 写入的记录升级后仍可被领取
        lease = claim(Lease(worker="甲班"))
        self.assertEqual(lease["reference"], "CHK-2")


class MigrationTests(unittest.TestCase):
    """第一版旧库原地升级：历史回执保留原班次归属，未到期租约接续有效。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.db = str(Path(temp) / "deliveries.db")
        self.enterContext(patch.dict(os.environ, {"DISPATCH_DB": self.db}))
        # 构造第一版库：无场次/班次/版本列，无领取记录表
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "CREATE TABLE deliveries (id INTEGER PRIMARY KEY, "
                "reference TEXT UNIQUE NOT NULL, message TEXT NOT NULL, "
                "worker TEXT, token TEXT, expires REAL, done INTEGER NOT NULL DEFAULT 0)"
            )
            conn.execute(
                "INSERT INTO deliveries VALUES (1,'CHK-OLD','检录通知','甲班','tok-old',?,1)",
                (time.time() - 3600,),
            )
            conn.execute(
                "INSERT INTO deliveries VALUES (2,'CHK-LIVE','检录通知','甲班','tok-live',?,0)",
                (time.time() + 60,),
            )

    def test_history_receipt_keeps_shift_after_upgrade_and_restart(self):
        """切换前已送达的通知：重启后仍可查原回执，新版本不改写班次归属。"""
        record = receipt(1)
        self.assertEqual(record["shift"], "甲班")
        self.assertEqual(record["version"], 1)
        self.assertEqual(record["token"], "tok-old")
        # 旧 token 仍只核销原通知（幂等回放）
        result = acknowledge(1, Receipt(token="tok-old"))
        self.assertEqual(result["shift"], "甲班")
        self.assertEqual(result["version"], 1)
        # 新版回执声明其他班次 → 拒绝，且原归属不被改写
        with self.assertRaises(HTTPException) as error:
            acknowledge(1, Receipt(token="tok-old", reference="CHK-OLD", shift="乙班"))
        self.assertEqual(error.exception.status_code, 409)
        record = receipt(1)
        self.assertEqual(record["shift"], "甲班")
        self.assertEqual(record["version"], 1)

    def test_live_lease_survives_upgrade(self):
        """交班前领取、租约未到期：升级后旧客户端仍可确认，新班无法抢占。"""
        with self.assertRaises(HTTPException):
            claim(Lease(worker="乙班", shift="乙班"))
        result = acknowledge(2, Receipt(token="tok-live"))
        self.assertEqual(result["state"], "已完成")
        self.assertEqual(result["shift"], "甲班")
        self.assertEqual(result["version"], 1)


class TimelineCheckinTests(unittest.TestCase):
    """赛程时间线确认节点：按续领判定回执核实该场已送达后才登记。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.dispatch_db = str(Path(temp) / "dispatch.db")
        self.enterContext(patch.dict(os.environ, {
            "DISPATCH_DB": self.dispatch_db,
            "WORKBENCH_DB": str(Path(temp) / "workbench.db"),
        }))
        self.timeline, self.dispatch = self._rebuild()

    @staticmethod
    def _rebuild():
        """以当前环境变量重建 store 与服务（模拟切换部署环境后重启）。"""
        for key in list(sys.modules):
            if key.startswith("app.") or key == "app":
                del sys.modules[key]
        import app.store as mod_store
        mod_store.store = mod_store.Store()
        import app.dispatch_feature as mod_dispatch
        import app.services.timeline as mod_timeline
        importlib.reload(mod_timeline)
        return mod_timeline.TimelineService(), mod_dispatch

    def test_confirm_node_requires_delivered_receipt(self):
        d = self.dispatch
        # 未出示回执 → 拒绝
        entry, message = self.timeline.run_action(2, "确认节点")
        self.assertIsNone(entry)
        self.assertIn("回执", message)
        # 通知已领取但尚未送达 → 拒绝
        d.enqueue(d.Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        lease = d.claim(d.Lease(worker="甲班"))
        entry, message = self.timeline.run_action(2, "确认节点", receipt={
            "reference": "CHK-100M", "token": lease["token"], "shift": "甲班"})
        self.assertIsNone(entry)
        self.assertIn("尚未送达", message)
        # 送达后凭续领判定回执确认节点，登记检录通知已送达
        ack = d.acknowledge(lease["id"], d.Receipt(token=lease["token"]))
        entry, message = self.timeline.run_action(2, "确认节点", receipt=ack)
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")
        self.assertEqual(entry["检录通知"], "已送达")
        self.assertEqual(entry["检录通知编号"], "CHK-100M")
        self.assertEqual(entry["检录班次"], "甲班")

    def test_receipt_from_other_session_cannot_advance(self):
        d = self.dispatch
        d.enqueue(d.Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        lease = d.claim(d.Lease(worker="甲班"))
        ack = d.acknowledge(lease["id"], d.Receipt(token=lease["token"]))
        # 男子100米的回执不能确认女子跳远节点
        entry, message = self.timeline.run_action(3, "确认节点", receipt=ack)
        self.assertIsNone(entry)
        self.assertIn("场次", message)
        node = self.timeline.get_entry(3)
        self.assertEqual(node["status"], "待确认")
        self.assertNotIn("检录通知", node)

    def test_ineligible_receipt_cannot_advance_node(self):
        d = self.dispatch
        d.enqueue(d.Delivery(reference="CHK-DIVE", message="女子跳水检录", session="女子跳水"))
        old = d.claim(d.Lease(worker="甲班"))
        # 旧租约到期，新班接续领取并送达
        with sqlite3.connect(self.dispatch_db) as conn:
            conn.execute("UPDATE deliveries SET expires=? WHERE id=?", (time.time() - 1, old["id"]))
        new = d.claim(d.Lease(worker="乙班", shift="乙班", session="女子跳水"))
        d.acknowledge(new["id"], d.Receipt(token=new["token"], reference="CHK-DIVE", shift="乙班"))
        # 旧班已失去领取资格的回执不能推进节点（节点 5：女子跳水）
        entry, message = self.timeline.run_action(5, "确认节点", receipt={
            "reference": "CHK-DIVE", "token": old["token"], "shift": "甲班"})
        self.assertIsNone(entry)
        self.assertIn("领取资格", message)
        # 新班的有效回执可以推进
        entry, message = self.timeline.run_action(5, "确认节点", receipt={
            "reference": "CHK-DIVE", "token": new["token"], "shift": "乙班"})
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["检录班次"], "乙班")

    def test_switchover_handover_end_to_end(self):
        """切换场景：旧班租约未到期时启动第二版，旧客户端确认，新班按场次领取。"""
        d = self.dispatch
        # 切换前：旧班按第一版领取检录通知，租约一分钟未到期
        d.enqueue(d.Delivery(reference="CHK-100M", message="男子100米检录", session="男子100米"))
        lease = d.claim(d.Lease(worker="甲班"))
        # 启动第二版：新班按场次领取同一通知 → 旧租约未到期，拒绝
        with self.assertRaises(HTTPException):
            d.claim(d.Lease(worker="乙班", shift="乙班", session="男子100米"))
        # 旧客户端提交确认（第一版回执）
        ack = d.acknowledge(lease["id"], d.Receipt(token=lease["token"]))
        self.assertEqual(ack["shift"], "甲班")
        self.assertEqual(ack["version"], 1)
        # 新班再次尝试 → 通知已送达，无可领取
        with self.assertRaises(HTTPException):
            d.claim(d.Lease(worker="乙班", shift="乙班", session="男子100米"))
        # 核对该场通知由谁办完：旧班甲班，回执版本 1
        record = d.receipt(lease["id"])
        self.assertEqual((record["shift"], record["version"]), ("甲班", 1))
        # 时间线凭续领判定回执登记检录通知已送达
        entry, message = self.timeline.run_action(2, "确认节点", receipt=ack)
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["检录班次"], "甲班")
        # 没有领取过的通知能立即派出
        d.enqueue(d.Delivery(reference="CHK-JUMP", message="女子跳远检录", session="女子跳远"))
        lease2 = d.claim(d.Lease(worker="乙班", shift="乙班", session="女子跳远"))
        ack2 = d.acknowledge(lease2["id"], d.Receipt(
            token=lease2["token"], reference="CHK-JUMP", shift="乙班"))
        self.assertEqual(ack2["version"], 2)
        # 男子100米的回执不能推进女子跳远节点
        entry, message = self.timeline.run_action(3, "确认节点", receipt=ack)
        self.assertIsNone(entry)
        # 女子跳远节点凭本场回执确认
        entry, message = self.timeline.run_action(3, "确认节点", receipt=ack2)
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["检录班次"], "乙班")
        # 切换部署环境重启后：通知、回执版本与节点登记仍可核对
        timeline2, d2 = self._rebuild()
        node = timeline2.get_entry(2)
        self.assertEqual(node["status"], "已确认")
        self.assertEqual(node["检录班次"], "甲班")
        record = d2.receipt(lease["id"])
        self.assertEqual((record["shift"], record["version"]), ("甲班", 1))
        record2 = d2.receipt(lease2["id"])
        self.assertEqual((record2["shift"], record2["version"]), ("乙班", 2))


if __name__ == "__main__":
    unittest.main()
