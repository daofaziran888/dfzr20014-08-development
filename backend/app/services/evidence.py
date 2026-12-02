"""货件证物领域服务：运营按件保留货损证物（破损照片、封签号）。

每件货在同一场运输异常事件下只能登记一份可赔证物；证物可关联仓库能使用的
临时隔离凭证，隔离入库时服从签收更正门禁，异议结案后关闭可赔资格。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.flow_utils import (
    as_text,
    correction_gate,
    find_row,
    normalise_piece,
    now_text,
    parse_pieces,
    resolve_receipt,
)
from app.store import store


class EvidenceService(BaseModuleService):
    MODULE = "evidence"
    ENTITY = "货件证物"
    OPERATION_TERM = "保留证物"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "关联运单", "关联异常事件", "关联异议", "关联签收单", "件号", "破损照片",
        "封签号", "临时隔离凭证", "隔离货位", "证物状态", "保留人",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联运单", "件号"]
    STATUS_ORDER = ["待保留", "已保留", "已隔离", "已结案", "已解除", "已撤回"]
    ACTION_RULES = {
        "保留证物": "已保留",
        "提交确认": "待保留",
        "隔离入库": "已隔离",
        "结案": "已结案",
        "解除隔离": "已解除",
        "撤回记录": "已撤回",
    }
    ACTION_ALIASES = {
        "按件保留": "保留证物",
        "登记证物": "保留证物",
        "移交证物": "保留证物",
        "隔离到待处置货位": "隔离入库",
        "证物结案": "结案",
        "处置结案": "结案",
    }
    FIELD_ALIASES = {
        "运单号": "关联运单",
        "异常事件编号": "关联异常事件",
        "事件编号": "关联异常事件",
        "异议编号": "关联异议",
        "破损件号": "件号",
        "货件号": "件号",
        "照片": "破损照片",
        "破损照片URL": "破损照片",
        "封签编号": "封签号",
        "铅封号": "封签号",
        "隔离凭证": "临时隔离凭证",
        "临时隔离凭证编号": "临时隔离凭证",
    }
    FINAL_STATUSES = ("已结案", "已解除", "已撤回")
    ABNORMAL_STATUSES = {"待保留", "已保留"}

    # ── 登记证物 ──

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        piece = normalise_piece(values.get("件号"))
        if not piece:
            return "件号不能为空"
        photos = parse_pieces(values.get("破损照片"))
        if not photos:
            return "货损证物需提供至少一张破损照片"
        seals = parse_pieces(values.get("封签号"))
        if not seals:
            return "货损证物需登记封签号"
        event_reference = as_text(values.get("关联异常事件"))
        if event_reference and find_row(store.rows("incident"), event_reference) is None:
            return f"关联异常事件「{event_reference}」不存在"
        return self._duplicate_value_check(values, piece, event_reference)

    @staticmethod
    def _duplicate_value_check(values: dict[str, Any], piece: str, event_reference: str) -> str | None:
        """同一件货在同一场事件中只能有一份可赔证物。"""
        if not event_reference:
            return None
        waybill = as_text(values.get("关联运单"))
        for existing in store.rows("evidence"):
            if as_text(existing.get("status")) in {"已解除", "已撤回"}:
                continue
            if as_text(existing.get("关联异常事件")) != event_reference:
                continue
            if waybill and as_text(existing.get("关联运单")) not in {"", waybill}:
                continue
            if normalise_piece(existing.get("件号")) == piece:
                return (
                    f"同一件货的同一场异议已登记证物"
                    f"「{existing.get('登记编号') or existing.get('id')}」，不能重复生成可赔事件"
                )
        return None

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        if not entry.get("登记编号"):
            entry["登记编号"] = f"EVID-{entry['id']:04d}"
        entry["件号"] = normalise_piece(entry.get("件号"))
        entry["破损照片"] = ",".join(parse_pieces(values.get("破损照片")))
        entry["封签号"] = ",".join(parse_pieces(values.get("封签号")))
        entry["临时隔离凭证"] = as_text(values.get("临时隔离凭证")) or None
        entry["隔离货位"] = as_text(values.get("隔离货位")) or None
        entry["保留人"] = as_text(values.get("保留人") or values.get("质检员") or values.get("负责人"))
        entry["关联签收单"] = as_text(values.get("关联签收单")) or None
        entry["可赔"] = True
        entry["证物状态"] = "待保留"
        entry["status"] = "待保留"
        entry["pending"] = True
        entry["abnormal"] = True
        entry["保留时间"] = now_text()

    # ── 保留、隔离、结案 ──

    def _record_action(self, entry: dict[str, Any], action: str, values: dict[str, Any]) -> None:
        if action == "保留证物":
            entry["证物状态"] = "已保留"
            entry["保留人"] = as_text(
                values.get("保留人") or values.get("质检员")
            ) or entry.get("保留人")
            entry["保留时间"] = as_text(values.get("保留时间")) or now_text()
        elif action == "隔离入库":
            entry["临时隔离凭证"] = as_text(
                values.get("临时隔离凭证") or values.get("隔离凭证") or values.get("凭证编号")
            ) or entry.get("临时隔离凭证")
            entry["隔离货位"] = as_text(
                values.get("隔离货位") or values.get("待处置货位")
            ) or entry.get("隔离货位")
            entry["隔离时间"] = now_text()
            entry["证物状态"] = "已隔离"
        elif action == "结案":
            entry["证物状态"] = "已结案"
            entry["核处结果"] = as_text(values.get("核处结果") or values.get("remark")) or "已处置结案"
            entry["结案时间"] = now_text()
            entry["可赔"] = False

    def _pre_action_check(self, entry, action, values=None):
        values = values or {}
        if action == "隔离入库":
            if not (as_text(values.get("临时隔离凭证") or values.get("隔离凭证"))
                    or as_text(entry.get("临时隔离凭证"))):
                return "隔离入库需关联仓库能使用的临时隔离凭证"
            gate = self._correction_gate(entry)
            if gate:
                return gate
        return None

    @staticmethod
    def _correction_gate(entry: dict[str, Any]) -> str | None:
        # 证物记录本身不带签收单时，把运单号交给门禁按收货中的签收单核验。
        return correction_gate(entry.get("关联签收单") or entry.get("关联运单"))

    # ── 跨模块 ──

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str,
                                  values: dict[str, Any] | None = None) -> None:
        if action == "结案" and entry.get("status") == "已结案":
            self.close_evidence(
                entry.get("关联异常事件"), entry.get("件号"), entry.get("关联异议")
            )

    def close_evidence(self, event_reference: Any, pieces: Any, dispute_number: Any) -> None:
        """异议结案后把同一事件下对应货件的证物关结，避免重复可赔。"""
        piece_list = parse_pieces(pieces)
        event_text = as_text(event_reference)
        with store.edit(self.MODULE):
            for evidence in store.rows(self.MODULE):
                if as_text(evidence.get("status")) in {"已结案", "已解除", "已撤回"}:
                    continue
                if event_text and as_text(evidence.get("关联异常事件")) != event_text:
                    continue
                if piece_list and normalise_piece(evidence.get("件号")) not in piece_list:
                    continue
                evidence["证物状态"] = "已结案"
                evidence["可赔"] = False
                evidence["结案时间"] = now_text()
                evidence["关联异议"] = as_text(dispute_number) or evidence.get("关联异议")

    def retain_for_incident(self, incident: dict[str, Any],
                            receipt_reference: Any = None) -> list[dict[str, Any]]:
        """处理运输事件时按件保留证物，照片、封签和隔离凭证随事件写入。"""
        pieces = parse_pieces(incident.get("破损件号"))
        photos = parse_pieces(incident.get("照片"))
        seals = parse_pieces(incident.get("封签号"))
        if not pieces:
            return []
        retained: list[dict[str, Any]] = []
        for index, piece in enumerate(pieces):
            values = {
                "关联运单": incident.get("关联运单"),
                "关联异常事件": as_text(incident.get("登记编号")) or as_text(incident.get("id")),
                "件号": piece,
                "破损照片": photos[min(index, len(photos) - 1)] if photos else "",
                "封签号": seals[min(index, len(seals) - 1)] if seals else "",
                "临时隔离凭证": incident.get("临时隔离凭证"),
                "隔离货位": incident.get("隔离货位"),
                "关联签收单": receipt_reference or incident.get("关联签收单"),
                "保留人": incident.get("负责人"),
            }
            entry, _missing = self.create_entry(values)
            if entry is None:
                # 同一件货的同一场异议已经留有证物：保留动作按件去重，
                # 不重复生成可赔事件，也不影响其他货件继续登记。
                continue
            entry, _ = self.run_action(entry["id"], "保留证物", {"保留人": incident.get("负责人")})
            retained.append(entry)
        return retained


def find_evidence(reference: Any) -> dict[str, Any] | None:
    return find_row(store.rows("evidence"), reference)


def evidence_for_event(event_reference: Any) -> list[dict[str, Any]]:
    event_text = as_text(event_reference)
    if not event_text:
        return []
    return [
        row for row in store.rows("evidence")
        if as_text(row.get("关联异常事件")) == event_text
    ]


def resolve_evidence_receipt(evidence: dict[str, Any] | None) -> dict[str, Any] | None:
    if not evidence:
        return None
    return resolve_receipt(evidence.get("关联签收单"))
