"""异议处置单领域服务：用一张处置单衔接运输异常事件与收货确认。

交接完成但货损待处置时，货主可为同一交付中的部分货件发起异议；
收货状态与异常结案分开，异议结案只按件办理，面向收货方确认或授权的异常处理人。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.flow_utils import (
    as_text,
    closure_results,
    correction_gate,
    find_row,
    now_text,
    parse_pieces,
    pieces_overlap,
    resolve_receipt,
    to_int,
)
from app.store import store


class DisputeService(BaseModuleService):
    MODULE = "dispute"
    ENTITY = "异议处置单"
    OPERATION_TERM = "提起异议"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "关联运单", "关联签收单", "关联异常事件", "异议类型", "涉及件号",
        "涉及件数", "异议说明", "处置状态", "结案方式", "结案人",
        "结案时间", "按件核处结果", "登记编号", "负责人", "生效版本",
        "备注说明",
    ]
    REQUIRED_FIELDS = ["异议类型"]
    STATUS_ORDER = ["草稿", "待受理", "处置中", "待结案", "已结案", "已撤回"]
    ACTION_RULES = {
        "提起异议": "待受理",
        "受理异议": "处置中",
        "登记隔离": "待结案",
        "申请结案": "待结案",
        "确认结案": "已结案",
        "收货方确认结案": "已结案",
        "补登异常事件": "待受理",
        "撤回记录": "已撤回",
    }
    ACTION_ALIASES = {
        "发起异议": "提起异议",
        "发起异常处置": "提起异议",
        "提交异议": "提起异议",
        "申请异常处置": "提起异议",
        "异常处置": "提起异议",
        "接收异议": "受理异议",
        "隔离货件": "登记隔离",
        "隔离到待处置货位": "登记隔离",
        "移交证物": "登记隔离",
        "申请办结": "申请结案",
        "办结": "确认结案",
        "结案": "确认结案",
        "确认办结": "确认结案",
        "收货方核处结案": "收货方确认结案",
        "授权办结": "确认结案",
    }
    FIELD_ALIASES = {
        "运单号": "关联运单",
        "签收单编号": "关联签收单",
        "原签收编号": "关联签收单",
        "异常事件编号": "关联异常事件",
        "事件编号": "关联异常事件",
        "件号": "涉及件号",
        "货件号": "涉及件号",
        "破损件号": "涉及件号",
        "件数": "涉及件数",
        "处置说明": "异议说明",
    }
    STATUS_PRESERVING_ACTIONS = {"补登异常事件"}
    FINAL_STATUSES = ("已结案", "已撤回")
    NEGATIVE_ACTIONS = ["撤回记录"]
    ABNORMAL_STATUSES = {"待受理", "处置中", "待结案"}
    # 结案动作需要事件与收货确认都已完成；隔离还要求签收更正已确认。
    CLOSURE_ACTIONS = {"确认结案", "收货方确认结案"}

    # ── 登记 ──

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        receipt_reference = values.get("关联签收单")
        receipt = resolve_receipt(receipt_reference) if receipt_reference else None
        if receipt_reference and receipt is None:
            return f"关联签收单「{receipt_reference}」不存在"
        waybill = as_text(values.get("关联运单")) or as_text(
            receipt.get("运单号") if receipt else ""
        )
        if not waybill:
            return "关联运单不能为空"
        event_reference = values.get("关联异常事件")
        if event_reference:
            event = find_row(store.rows("incident"), event_reference)
            if event is None:
                return f"关联异常事件「{event_reference}」不存在"
            if as_text(event.get("事件类型")) not in {"货损", ""}:
                return "异议处置只能关联货损类运输异常事件"
            if receipt and as_text(event.get("关联运单")) not in {
                as_text(receipt.get("运单号")), as_text(receipt.get("id")), ""
            }:
                return "关联异常事件与签收单不属于同一运单"
        pieces = parse_pieces(values.get("涉及件号"))
        count = values.get("涉及件数")
        if pieces and count not in (None, "") and len(pieces) != to_int(count):
            return "涉及件数与涉及件号数量不一致"
        return self._duplicate_value_check(values, receipt, pieces)

    @staticmethod
    def _duplicate_value_check(values: dict[str, Any], receipt: dict[str, Any] | None,
                               pieces: list[str]) -> str | None:
        """同一件货的同一场异议只允许一张处置单，避免重复生成可赔事件。"""
        event_reference = as_text(values.get("关联异常事件"))
        if not event_reference:
            return None
        receipt_reference = as_text(values.get("关联签收单"))
        if not receipt_reference and receipt:
            receipt_reference = as_text(receipt.get("id"))
        for existing in store.rows("dispute"):
            if as_text(existing.get("status")) == "已撤回":
                continue
            if as_text(existing.get("关联异常事件")) != event_reference:
                continue
            other_receipt = as_text(existing.get("关联签收单"))
            if other_receipt and receipt_reference and other_receipt != receipt_reference:
                continue
            other_pieces = parse_pieces(existing.get("涉及件号"))
            if pieces and other_pieces and pieces_overlap(pieces, other_pieces):
                return (
                    f"同一件货的同一场异议已存在处置单"
                    f"「{existing.get('登记编号') or existing.get('id')}」，不能重复生成可赔事件"
                )
        return None

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        if not entry.get("登记编号"):
            entry["登记编号"] = f"DISP-{entry['id']:04d}"
        receipt = resolve_receipt(entry.get("关联签收单"))
        entry["关联运单"] = as_text(entry.get("关联运单")) or as_text(
            receipt.get("运单号") if receipt else ""
        )
        pieces = parse_pieces(entry.get("涉及件号"))
        entry["涉及件号"] = ",".join(pieces) or None
        entry["涉及件数"] = to_int(entry.get("涉及件数")) or len(pieces)
        entry["处置状态"] = "待受理"
        entry["status"] = "待受理"
        entry["pending"] = True
        entry["abnormal"] = True
        entry["按件核处结果"] = []
        entry["隔离状态"] = "待隔离"
        entry["提起时间"] = now_text()
        entry["签收状态快照"] = as_text(receipt.get("收货状态")) if receipt else ""
        entry["已签收件数快照"] = receipt.get("签收件数") if receipt else None
        entry["待定件号快照"] = receipt.get("待定件号") if receipt else None

    # ── 办理 ──

    def _pre_action_check(self, entry, action, values=None):
        values = values or {}
        if action == "补登异常事件":
            reference = as_text(values.get("关联异常事件") or values.get("异常事件编号"))
            if not reference:
                return "补登异常事件需填写异常事件编号"
            event = find_row(store.rows("incident"), reference)
            if event is None:
                return f"关联异常事件「{reference}」不存在"
            if as_text(event.get("事件类型")) != "货损":
                return "异议处置只能关联货损类运输异常事件"
        if action in {"受理异议", "登记隔离", "申请结案", *self.CLOSURE_ACTIONS}:
            if as_text(entry.get("status")) == "已撤回":
                return "异议处置单已撤回，不能继续办理"
        if action == "登记隔离":
            if as_text(entry.get("处置状态")) not in {"处置中", "待结案"}:
                return "请先受理异议，再办理货件隔离"
            gate = correction_gate(entry.get("关联签收单") or entry.get("关联运单"))
            if gate:
                return gate
            certificate = as_text(
                values.get("隔离凭证") or values.get("临时隔离凭证") or values.get("凭证编号")
                or entry.get("隔离凭证")
            )
            warehouse = as_text(values.get("隔离货位") or values.get("待处置货位"))
            if not certificate and not warehouse:
                return "隔离货件需登记仓库临时隔离凭证或待处置货位"
        if action in self.CLOSURE_ACTIONS:
            if as_text(entry.get("处置状态")) not in {"处置中", "待结案"}:
                return "异议尚未受理处置，不能结案"
            gate = correction_gate(entry.get("关联签收单") or entry.get("关联运单"))
            if gate:
                return gate
            if not as_text(entry.get("隔离凭证")) and not as_text(entry.get("隔离货位")):
                return "货件尚未隔离到待处置货位，不能结案"
            event_reference = as_text(entry.get("关联异常事件"))
            if not event_reference:
                return "缺少关联异常事件，运输异常事件尚未确认，不能结案"
            event = find_row(store.rows("incident"), event_reference)
            if event is None or as_text(event.get("status")) != "已确认":
                return "关联异常事件尚未确认，不能结案"
        if action == "收货方确认结案":
            confirmer = as_text(
                values.get("确认人") or values.get("收货方") or values.get("结案人")
            )
            if not confirmer:
                return "收货方确认结案需填写确认人"
        elif action == "确认结案":
            handler = as_text(
                values.get("结案人") or values.get("授权经办") or values.get("异常处理人")
            )
            if not handler:
                return "授权确认结案需填写授权的异常处理人"
            authorization = as_text(
                values.get("授权凭证") or values.get("授权编号") or values.get("授权人")
            )
            if not authorization and not entry.get("授权凭证"):
                return "授权确认结案需提供授权凭证或授权人"
        return None

    def _record_action(self, entry: dict[str, Any], action: str, values: dict[str, Any]) -> None:
        if action == "补登异常事件":
            entry["关联异常事件"] = as_text(
                values.get("关联异常事件") or values.get("异常事件编号")
            ) or entry.get("关联异常事件")
            entry["异常事件补登时间"] = now_text()
        if action == "受理异议":
            entry["处置状态"] = "处置中"
            entry["受理人"] = as_text(values.get("受理人") or values.get("经办人")) or "运营"
            entry["受理时间"] = now_text()
        elif action == "登记隔离":
            entry["处置状态"] = "待结案"
            entry["隔离凭证"] = as_text(
                values.get("隔离凭证") or values.get("临时隔离凭证") or values.get("凭证编号")
            ) or entry.get("隔离凭证")
            entry["隔离货位"] = as_text(values.get("隔离货位") or values.get("待处置货位"))
            entry["隔离件号"] = ",".join(parse_pieces(values.get("隔离件号") or entry.get("涉及件号")))
            entry["隔离时间"] = now_text()
            entry["隔离状态"] = "已隔离至待处置货位"
        elif action == "申请结案":
            entry["处置状态"] = "待结案"
            entry["结案申请时间"] = now_text()
        elif action in self.CLOSURE_ACTIONS:
            pieces = parse_pieces(entry.get("涉及件号"))
            entry["处置状态"] = "已结案"
            entry["结案方式"] = "收货方确认" if action == "收货方确认结案" else "授权异常处理人"
            entry["结案人"] = as_text(
                values.get("确认人") or values.get("结案人") or values.get("授权经办")
            ) or entry.get("负责人")
            entry["授权凭证"] = as_text(
                values.get("授权凭证") or values.get("授权编号") or values.get("授权人")
            ) or entry.get("授权凭证")
            entry["结案时间"] = now_text()
            entry["按件核处结果"] = closure_results(values, pieces)
            entry["隔离状态"] = "处置完毕"

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str,
                                  values: dict[str, Any] | None = None) -> None:
        """结案后把按件核处结果写回原签收，并关闭对应证物的可赔资格。"""
        if action not in self.CLOSURE_ACTIONS or entry.get("status") != "已结案":
            return
        from app.services.evidence import EvidenceService
        from app.services.receipt import ReceiptService

        ReceiptService().apply_dispute_results(
            entry.get("关联签收单") or entry.get("关联运单"), entry
        )
        EvidenceService().close_evidence(
            entry.get("关联异常事件"), entry.get("涉及件号"), entry.get("登记编号")
        )

    # ── 查询 ──

    def get_entry(self, entry_id):
        entry = store.find(self.MODULE, entry_id)
        if entry is not None:
            entry = dict(entry)
            entry["关联签收"] = resolve_receipt(entry.get("关联签收单"))
        return entry

    def open_for_receipt(self, receipt_reference: Any) -> list[dict[str, Any]]:
        """返回同一签收单下尚未结案的异议处置单。"""
        receipt = resolve_receipt(receipt_reference)
        references = {as_text(receipt_reference)}
        if receipt:
            references |= {as_text(receipt.get("id")), as_text(receipt.get("登记编号"))}
        references.discard("")
        return [
            dispute for dispute in store.rows(self.MODULE)
            if as_text(dispute.get("关联签收单")) in references
            and as_text(dispute.get("status")) not in {"已结案", "已撤回"}
        ]
