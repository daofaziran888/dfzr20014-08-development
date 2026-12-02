"""签收更正领域服务：收货方对原签收单提出更正，办理期间保留原签收编号。

更正未确认时，货主仍可为同一交付发起异议处置，但货损件不得隔离到待处置货位，
也不得办理争议结案；确认后按更正件数回写原签收单。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.flow_utils import (
    as_text,
    find_row,
    now_text,
    parse_pieces,
    to_int,
)
from app.store import store


class ReceiptCorrectionService(BaseModuleService):
    MODULE = "receipt_correction"
    ENTITY = "签收更正"
    OPERATION_TERM = "提交更正"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "原签收编号", "运单号", "更正类型", "原签收件数", "更正件数",
        "更正件号", "更正说明", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["原签收编号", "更正类型"]
    STATUS_ORDER = ["草稿", "办理中", "已确认", "已撤回"]
    ACTION_RULES = {
        "提交更正": "办理中",
        "受理更正": "办理中",
        "确认更正": "已确认",
        "撤回记录": "已撤回",
    }
    ACTION_ALIASES = {
        "提交签收更正": "提交更正",
        "发起更正": "提交更正",
        "受理签收更正": "受理更正",
        "确认签收更正": "确认更正",
        "撤销更正": "撤回记录",
        "收货方确认更正": "确认更正",
    }
    FIELD_ALIASES = {
        "原签收单编号": "原签收编号",
        "原编号": "原签收编号",
        "签收单编号": "原签收编号",
        "更正类型": "更正类型",
        "更正后件数": "更正件数",
        "件号": "更正件号",
    }
    FINAL_STATUSES = ("已确认", "已撤回")
    NEGATIVE_ACTIONS = ["撤回记录"]
    CORRECTION_TYPES = {"件数更正", "件号更正", "收货状态更正", "签收时间更正", "其他"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        correction_type = as_text(values.get("更正类型"))
        if correction_type and correction_type not in self.CORRECTION_TYPES:
            valid = "、".join(sorted(self.CORRECTION_TYPES))
            return f"更正类型必须为{valid}之一"
        original = as_text(values.get("原签收编号"))
        if original and not find_row(store.rows("receipt"), original):
            return f"原签收单「{original}」不存在"
        for field in ("原签收件数", "更正件数"):
            raw = values.get(field)
            if raw in (None, ""):
                continue
            if to_int(raw) is None or to_int(raw) < 0:
                return f"{field}必须为有效非负整数"
        return None

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        if not entry.get("登记编号"):
            entry["登记编号"] = f"CORR-{entry['id']:04d}"
        receipt = find_row(store.rows("receipt"), entry.get("原签收编号"))
        entry["原签收编号"] = as_text(entry.get("原签收编号"))
        entry["运单号"] = as_text(values.get("运单号")) or (as_text(receipt.get("运单号")) if receipt else "")
        entry["原签收件数"] = to_int(values.get("原签收件数"))
        entry["更正件数"] = to_int(values.get("更正件数"))
        entry["更正件号"] = ",".join(parse_pieces(values.get("更正件号"))) or None
        entry["更正说明"] = values.get("更正说明")
        entry["受理时间"] = now_text()

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str,
                                  values: dict[str, Any] | None = None) -> None:
        """确认更正后按更正件数回写原签收单，但保留原编号以便追溯。"""
        if action != "确认更正" or entry.get("status") != "已确认":
            return
        with store.edit("receipt"):
            receipt = find_row(store.rows("receipt"), entry.get("原签收编号"))
            if receipt is None:
                return
            if entry.get("更正件数") is not None:
                receipt["签收件数"] = entry["更正件数"]
                receipt["已签收件数"] = entry["更正件数"]
            if entry.get("更正件号"):
                pieces = parse_pieces(entry.get("更正件号"))
                receipt["待定件号"] = ",".join(pieces) or None
                receipt["待定件数"] = len(pieces)
            records = list(receipt.get("更正记录") or [])
            records.append({
                "更正编号": entry.get("登记编号"),
                "原签收编号": entry.get("原签收编号"),
                "更正类型": entry.get("更正类型"),
                "更正件数": entry.get("更正件数"),
                "确认时间": now_text(),
            })
            receipt["更正记录"] = records
            service = _receipt_service()
            receipt["收货状态"] = service.derive_received_state(receipt)


def _receipt_service():
    from app.services.receipt import ReceiptService

    return ReceiptService()
