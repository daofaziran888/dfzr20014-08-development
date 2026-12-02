"""签收回执领域服务：登记交付件数与签收件数，签收确认后更新运单签收状态。

收货状态（已签收 / 部分签收）与异常结案分开：签收单上的普通备注只做说明，
待定货件必须通过异议处置单按件结案，不能凭一段备注自动结案。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.flow_utils import (
    as_text,
    find_row,
    merge_piece_results,
    now_text,
    parse_pieces,
    to_int,
)
from app.store import store

RECEIVED_STATUSES = {"未签收", "待签收", "部分签收", "已签收"}


class ReceiptService(BaseModuleService):
    MODULE = "receipt"
    ENTITY = "签收单"
    OPERATION_TERM = "确认签收"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "运单号", "收货人", "签收时间", "异常备注", "交付件数", "签收件数",
        "待定件数", "待定件号", "破损件数", "破损件号", "收货状态", "交接凭证", "处置关联异议",
        "按件核处结果",
        "更正记录", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["运单号", "收货人", "签收时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "提交签收": "待确认",
        "提交确认": "待确认",
        "确认签收": "已确认",
        "撤回记录": "已撤回",
        "补交交接凭证": "草稿",
    }
    ACTION_ALIASES = {
        "提交收货": "提交签收",
        "登记签收": "提交签收",
        "收货确认": "确认签收",
        "签收确认": "确认签收",
        "撤回签收": "撤回记录",
        "补交凭证": "补交交接凭证",
        "补交交接单": "补交交接凭证",
        "补交交接记录": "补交交接凭证",
    }
    FIELD_ALIASES = {
        "件数": "交付件数",
        "交付数量": "交付件数",
        "签收数量": "签收件数",
        "已签收件数": "签收件数",
        "已收件数": "签收件数",
        "未定件号": "待定件号",
        "异常件号": "待定件号",
        "破损件号": "待定件号",
        "破损件数": "待定件数",
        "交接凭证号": "交接凭证",
        "交接单号": "交接凭证",
    }
    STATUS_PRESERVING_ACTIONS = {"补交交接凭证"}
    FINAL_STATUSES = ("已确认", "已撤回")
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ── 创建：按件拆分交付、签收与待定 ──

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        for field in ("交付件数", "签收件数", "待定件数", "破损件数"):
            raw = values.get(field)
            if raw in (None, ""):
                continue
            number = to_int(raw)
            if number is None or number < 0:
                return f"{field}必须为有效非负整数"
        delivered = to_int(values.get("交付件数"))
        signed = to_int(values.get("签收件数"))
        pending = to_int(values.get("待定件数") or values.get("破损件数"))
        if signed is not None and pending is not None:
            confirmed = signed + pending
            if delivered is not None and confirmed > delivered:
                return "签收件数与待定件数之和不能大于交付件数"
        elif delivered is not None and signed is not None and signed > delivered:
            return "签收件数不能大于交付件数"
        elif delivered is not None and pending is not None and pending > delivered:
            return "待定件数不能大于交付件数"
        state = as_text(values.get("收货状态"))
        if state and state not in RECEIVED_STATUSES:
            return "收货状态必须为未签收、待签收、部分签收或已签收"
        return None

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        if not entry.get("登记编号"):
            entry["登记编号"] = f"RECE-{entry['id']:04d}"
        pending_pieces = parse_pieces(values.get("待定件号") or values.get("破损件号"))
        pending = to_int(values.get("待定件数") or values.get("破损件数"))
        delivered = to_int(values.get("交付件数"))
        signed = to_int(values.get("签收件数"))
        if pending is None and pending_pieces:
            pending = len(pending_pieces)
        if signed is None and delivered is not None:
            signed = max(delivered - (pending or 0), 0)
        if delivered is None and signed is not None and pending is not None:
            delivered = signed + pending
        if delivered is None and signed is None and pending:
            delivered = pending
        entry["交付件数"] = delivered
        entry["签收件数"] = signed
        entry["已签收件数"] = signed  # 兼容“已签收件数”的叫法
        entry["待定件数"] = pending or 0
        entry["待定件号"] = ",".join(pending_pieces) or None
        entry["破损件数"] = to_int(values.get("破损件数")) or (len(pending_pieces) if pending_pieces else None)
        entry["破损件号"] = ",".join(pending_pieces) or None
        entry["交接凭证"] = values.get("交接凭证")
        entry["按件核处结果"] = values.get("按件核处结果") or []
        entry["更正记录"] = values.get("更正记录") or []
        entry["收货状态"] = as_text(values.get("收货状态")) or self.derive_received_state(entry)

    # ── 收货状态与签收动作 ──

    def derive_received_state(self, entry: dict[str, Any]) -> str:
        delivered = to_int(entry.get("交付件数"))
        signed = to_int(entry.get("签收件数"))
        pending = to_int(entry.get("待定件数"))
        if delivered is None:
            explicit = as_text(entry.get("收货状态"))
            if explicit:
                return explicit
            return "已签收" if signed else "待签收"
        pending = pending or 0
        signed = signed or 0
        if signed >= delivered and pending == 0:
            return "已签收"
        if signed > 0 or pending > 0:
            return "部分签收"
        return "待签收"

    def _record_action(self, entry: dict[str, Any], action: str, values: dict[str, Any]) -> None:
        if values.get("签收件数") not in (None, ""):
            entry["签收件数"] = to_int(values.get("签收件数"))
            entry["已签收件数"] = entry["签收件数"]
        if values.get("交付件数") not in (None, ""):
            entry["交付件数"] = to_int(values.get("交付件数"))
        if values.get("待定件号"):
            pieces = parse_pieces(values.get("待定件号"))
            entry["待定件号"] = ",".join(pieces) or None
            entry["待定件数"] = to_int(values.get("待定件数")) or len(pieces)
        elif values.get("待定件数") not in (None, ""):
            entry["待定件数"] = to_int(values.get("待定件数"))
        if action == "补交交接凭证":
            certificate = as_text(
                values.get("交接凭证") or values.get("交接凭证号") or values.get("凭证编号")
            )
            if not certificate:
                # 允许只留凭证说明，但至少要有一条可核查的信息。
                certificate = as_text(values.get("remark")) or "司机补交交接凭证"
            records = list(entry.get("交接凭证记录") or [])
            records.append({
                "凭证": certificate,
                "提交人": as_text(values.get("提交人") or values.get("司机") or entry.get("负责人")),
                "提交时间": as_text(values.get("提交时间")) or now_text(),
            })
            entry["交接凭证记录"] = records
            existing = as_text(entry.get("交接凭证"))
            entry["交接凭证"] = f"{existing}；{certificate}" if existing else certificate
            return
        entry["收货状态"] = self.derive_received_state(entry)
        if action == "确认签收" and entry.get("待定件数"):
            # 签收只确认实际收到的件数；普通备注不会清空待定件，
            # 异常结案由异议处置单按件办理。
            entry["收货状态"] = "部分签收"

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str,
                                  values: dict[str, Any] | None = None) -> None:
        """确认签收后更新运单签收状态；部分签收单独标记。"""
        if action == "确认签收" and entry.get("status") == "已确认":
            waybill_id = str(entry.get("运单号", ""))
            with store.edit("waybill"):
                waybill_rows = store.rows("waybill")
                for wb in waybill_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        state = entry.get("收货状态") or "已签收"
                        wb["签收状态"] = {
                            "部分签收": "部分签收", "待签收": "未签收", "未签收": "未签收",
                        }.get(state, "已签收")
                        if entry.get("异常备注"):
                            wb["异常备注"] = entry.get("异常备注", "")
                            wb["abnormal"] = True
                        break

    # ── 签收更正与按件核处回写 ──

    def corrections_for(self, entry: dict[str, Any] | None) -> list[dict[str, Any]]:
        if not entry:
            return []
        references = {as_text(entry.get("id")), as_text(entry.get("登记编号"))} - {""}
        return [
            correction for correction in store.rows("receipt_correction")
            if as_text(correction.get("原签收编号")) in references
        ]

    def get_entry(self, entry_id):
        entry = store.find(self.MODULE, entry_id)
        if entry is not None:
            # “签收更正原编号仍可查”：更正记录始终保留原签收编号，
            # 查询签收单时一并返回，便于按原编号追溯。
            entry = dict(entry)
            entry["签收更正"] = self.corrections_for(entry)
        return entry

    def apply_dispute_results(self, receipt_reference: Any, dispute: dict[str, Any]) -> dict[str, Any] | None:
        """结案后把按件核处结果写回原签收单，收货状态保持不变。"""
        with store.edit(self.MODULE):
            receipt = find_row(store.rows(self.MODULE), receipt_reference)
            if receipt is None:
                return None
            results = dispute.get("按件核处结果") or []
            if isinstance(results, dict):
                results = [
                    {"件号": piece, "核处结果": result, "处置状态": "已结案"}
                    for piece, result in results.items()
                ]
            receipt["按件核处结果"] = merge_piece_results(receipt.get("按件核处结果"), results)
            linked = list(receipt.get("处置关联异议") or [])
            dispute_number = as_text(dispute.get("登记编号")) or str(dispute.get("id", ""))
            if dispute_number and dispute_number not in linked:
                linked.append(dispute_number)
            receipt["处置关联异议"] = linked
            resolved = {as_text(item.get("件号")) for item in results if item.get("件号")}
            dispute_pieces = [
                piece for piece in parse_pieces(dispute.get("涉及件号"))
                if as_text(piece) not in resolved
            ]
            pending_pieces = [
                piece for piece in parse_pieces(receipt.get("待定件号"))
                if as_text(piece) not in resolved
            ]
            for piece in dispute_pieces:
                if piece not in pending_pieces:
                    pending_pieces.append(piece)
            receipt["待定件号"] = ",".join(pending_pieces) or None
            pending = to_int(receipt.get("待定件数")) or 0
            receipt["待定件数"] = max(pending - len(resolved), len(pending_pieces), 0)
            if resolved and receipt["待定件数"] == 0 and not receipt.get("待定件号"):
                receipt["异常结案"] = True
            receipt["收货状态"] = self.derive_received_state(receipt)
            receipt["最后处置时间"] = as_text(dispute.get("结案时间")) or now_text()
            return receipt
