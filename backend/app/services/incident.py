"""异常事件领域服务：记录运输异常事件，确认后标记关联运单为异常。

处理货损事件时按件登记破损照片、封签号和件数，并关联仓库能使用的
临时隔离凭证；证物登记交给货件证物服务，避免同一件货重复生成可赔事件。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.flow_utils import as_text, correction_gate, parse_pieces, to_int
from app.store import store


class IncidentService(BaseModuleService):
    MODULE = "incident"
    ENTITY = "事件记录"
    OPERATION_TERM = "提交事件"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "事件类型", "关联运单", "关联签收单", "发生时间", "处理措施",
        "件数", "破损件号", "照片", "封签号", "临时隔离凭证",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["事件类型", "关联运单", "发生时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交事件": "已确认", "提交确认": "待确认", "撤回记录": "已撤回",
                    "登记货损": "已确认"}
    ACTION_ALIASES = {
        "登记事件": "提交事件",
        "处理事件": "提交事件",
        "提交异常": "提交事件",
        "处理货损": "登记货损",
        "提交货损": "登记货损",
    }
    FIELD_ALIASES = {
        "运单号": "关联运单",
        "签收单编号": "关联签收单",
        "破损照片": "照片",
        "照片URL": "照片",
        "封签编号": "封签号",
        "铅封号": "封签号",
        "破损件号": "破损件号",
        "件号": "破损件号",
        "隔离凭证": "临时隔离凭证",
        "隔离凭证编号": "临时隔离凭证",
    }
    FINAL_STATUSES = ("已确认", "已撤回")
    NEGATIVE_ACTIONS = ["撤回记录"]

    VALID_TYPES = {"延误", "货损", "丢失", "拒收", "其他"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        event_type = str(values.get("事件类型", "")).strip()
        if event_type and event_type not in self.VALID_TYPES:
            valid_str = "、".join(sorted(self.VALID_TYPES))
            return f"事件类型必须为{valid_str}之一"
        if event_type == "货损":
            count = values.get("件数")
            if count not in (None, "") and (to_int(count) is None or to_int(count) <= 0):
                return "货损件数必须为有效正整数"
            pieces = parse_pieces(values.get("破损件号"))
            if pieces and count not in (None, "") and len(pieces) != to_int(count):
                return "破损件数与破损件号数量不一致"
        return None

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        if not entry.get("登记编号"):
            entry["登记编号"] = f"INCI-{entry['id']:04d}"
        pieces = parse_pieces(values.get("破损件号"))
        count = to_int(values.get("件数"))
        if pieces and not count:
            count = len(pieces)
        if not pieces and count:
            pieces = [str(index) for index in range(1, count + 1)]
        entry["破损件号"] = ",".join(pieces) or None
        entry["件数"] = count or (len(pieces) if pieces else None)
        entry["照片"] = ",".join(parse_pieces(values.get("照片"))) or None
        entry["封签号"] = ",".join(parse_pieces(values.get("封签号"))) or None
        entry["临时隔离凭证"] = as_text(values.get("临时隔离凭证")) or None
        entry["证物登记"] = []

    def _pre_action_check(self, entry, action, values=None):
        if action == "登记货损":
            if as_text(entry.get("事件类型")) not in {"货损", ""}:
                return "登记货损仅适用于货损类事件"
            if not entry.get("破损件号") and not entry.get("件数"):
                return "货损事件需按件登记件数或破损件号"
            if not entry.get("照片"):
                return "货损事件需提供破损照片"
            if not entry.get("封签号"):
                return "货损事件需登记封签号"
        return None

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str,
                                  values: dict[str, Any] | None = None) -> None:
        if action in {"提交事件", "登记货损"} and entry.get("status") == "已确认":
            waybill_id = str(entry.get("关联运单", ""))
            with store.edit("waybill"):
                wb_rows = store.rows("waybill")
                for wb in wb_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        wb["abnormal"] = True
                        break
            if as_text(entry.get("事件类型")) == "货损":
                self._retain_evidence(entry, values or {})

    def _retain_evidence(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        """按件把照片、封签号和临时隔离凭证登记为货件证物。"""
        from app.services.evidence import EvidenceService

        # 事件可显式关联签收单；否则按运单匹配收货中的签收单，
        # 让证物在隔离入库时能够核对签收更正门禁。
        linked_receipt = as_text(entry.get("关联签收单")) or self.linked_receipt(entry)
        payload = dict(entry)
        payload["关联签收单"] = linked_receipt or None
        retained = EvidenceService().retain_for_incident(payload, linked_receipt)
        with store.edit("incident"):
            target = store.find(self.MODULE, entry["id"])
            if target is not None:
                target["证物登记"] = [e.get("登记编号") for e in retained if e]
                target["关联签收单"] = linked_receipt or target.get("关联签收单")

    @staticmethod
    def linked_receipt(entry: dict[str, Any]) -> str:
        return next(
            (
                as_text(receipt.get("id")) for receipt in store.rows("receipt")
                if as_text(receipt.get("运单号")) == as_text(entry.get("关联运单"))
                and as_text(receipt.get("status")) != "已撤回"
            ),
            "",
        )

    def count_incidents(self, waybill_id: int) -> int:
        """返回指定运单的异常事件数量。"""
        rows = store.rows(self.MODULE)
        return sum(1 for r in rows if str(r.get("关联运单")) == str(waybill_id))
