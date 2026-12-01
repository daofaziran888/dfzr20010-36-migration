"""赛程时间线领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

「确认节点」需出示该场次检录通知的续领判定回执：按回执核实该场已送达后，
才在节点上登记检录通知已送达；属于其他场次或已失去领取资格的回执不能推进节点。
"""
from __future__ import annotations

from typing import Any

from app.dispatch_feature import verify_delivery_receipt
from app.services.base import BaseModuleService
from app.store import store


class TimelineService(BaseModuleService):
    MODULE = "timeline"
    ENTITY = "时间节点"
    OPERATION_TERM = "确认节点"
    ACTION_HOLD = None
    LIST_FIELDS = ["节点名称", "开始时间", "结束时间", "关联场次", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["节点名称", "开始时间", "结束时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认节点": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str,
                   receipt: dict | None = None) -> tuple[dict[str, Any] | None, str]:
        if action != "确认节点":
            return super().run_action(entry_id, action)
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        record, error = self._verify_checkin(entry, receipt)
        if record is None:
            return None, error
        with store.edit(self.MODULE):
            result, message = self._run_action(entry_id, action)
            if result is not None:
                # 核实回执后登记：该场检录通知已送达
                result["检录通知"] = "已送达"
                result["检录通知编号"] = record["reference"]
                result["检录班次"] = record["shift"]
            return result, message

    @staticmethod
    def _verify_checkin(entry: dict[str, Any],
                        receipt: dict | None) -> tuple[dict | None, str]:
        session = (entry.get("关联场次") or "").strip()
        if not isinstance(receipt, dict) or not receipt:
            return None, "确认节点需出示该场次检录通知的续领判定回执"
        return verify_delivery_receipt(
            reference=str(receipt.get("reference") or ""),
            token=str(receipt.get("token") or ""),
            shift=receipt.get("shift"),
            session=session,
        )
