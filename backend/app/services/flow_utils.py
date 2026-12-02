"""异议流转共享工具：引用解析、按件解析、签收更正门禁。

异议处置单、货件证物、临时隔离凭证和签收更正是同一交付上的协作记录，
它们都需要按“运单号 / 签收单编号 / 件号”互相定位，这里集中这些解析逻辑。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable

from app.store import store

_PIECE_SEPARATORS = re.compile(r"[,，、;；/|\s]+")
_PIECE_PREFIX = re.compile(r"^(?:涉及件号|破损件号|件号|货件号|货件|第)\s*")
_PIECE_SUFFIX = re.compile(r"\s*(?:号件|件|号)$")


def as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def to_int(value: Any) -> int | None:
    """把现场表单里的“2”“2件”“两”解析成整数；无法解析返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = as_text(value)
    chinese = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
               "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if text in chinese:
        return chinese[text]
    match = re.search(r"-?\d+", text)
    return int(match.group()) if match else None


def normalise_piece(token: Any) -> str:
    text = as_text(token)
    if not text:
        return ""
    text = _PIECE_PREFIX.sub("", text)
    text = _PIECE_SUFFIX.sub("", text)
    return text.strip()


def parse_pieces(value: Any) -> list[str]:
    """把“1,2”“件号1、第2件”或列表解析成去重后的件号列表。"""
    if value is None or value == "":
        return []
    if isinstance(value, dict):
        raw: Iterable[Any] = value.keys()
    elif isinstance(value, (list, tuple, set)):
        raw = value
    else:
        raw = _PIECE_SEPARATORS.split(as_text(value))
    pieces: list[str] = []
    for token in raw:
        piece = normalise_piece(token)
        if piece and piece not in pieces:
            pieces.append(piece)
    return pieces


def pieces_overlap(left: Any, right: Any) -> list[str]:
    return [piece for piece in parse_pieces(left) if piece in set(parse_pieces(right))]


def reference_match(row: dict[str, Any], reference: Any) -> bool:
    """按数据库 id 或业务登记编号匹配记录。"""
    if not isinstance(row, dict):
        return False
    reference_text = as_text(reference)
    if not reference_text:
        return False
    if as_text(row.get("id")) == reference_text:
        return True
    return as_text(row.get("登记编号")) == reference_text


def find_row(rows: list[dict[str, Any]], reference: Any) -> dict[str, Any] | None:
    return next((row for row in rows if reference_match(row, reference)), None)


def resolve_receipt(reference: Any) -> dict[str, Any] | None:
    return find_row(store.rows("receipt"), reference)


def receipt_references(receipt: dict[str, Any] | None) -> set[str]:
    if not receipt:
        return set()
    return {as_text(receipt.get("id")), as_text(receipt.get("登记编号"))} - {""}


def _correction_belongs(correction: dict[str, Any], receipt: dict[str, Any] | None,
                        raw_reference: Any) -> bool:
    original = as_text(correction.get("原签收编号"))
    if not original:
        return False
    if receipt is not None and original in receipt_references(receipt):
        return True
    return original == as_text(raw_reference)


OPEN_CORRECTION_STATUSES = {"办理中", "待确认"}


def open_corrections(receipt_reference: Any, receipt: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """返回该签收单上仍在办理中的签收更正（草稿尚未送达，不构成门禁）。"""
    receipt = receipt or resolve_receipt(receipt_reference)
    corrections = store.rows("receipt_correction")
    return [
        correction for correction in corrections
        if _correction_belongs(correction, receipt, receipt_reference)
        and as_text(correction.get("status")) in OPEN_CORRECTION_STATUSES
    ]


def receipts_for(reference: Any) -> list[dict[str, Any]]:
    """按签收单编号或运单号找到相关签收单。"""
    receipts = store.rows("receipt")
    direct = find_row(receipts, reference)
    if direct is not None:
        return [direct]
    return [row for row in receipts if as_text(row.get("运单号")) == as_text(reference)]


def correction_gate(receipt_reference: Any, receipt: dict[str, Any] | None = None) -> str | None:
    """签收更正未确认时，不得把货损件隔离到待处置货位或办理争议结案。"""
    if receipt is None:
        for candidate in receipts_for(receipt_reference):
            gate = correction_gate(candidate.get("id"), candidate)
            if gate:
                return gate
        if not receipts_for(receipt_reference):
            pending = open_corrections(receipt_reference)
            return _gate_message(pending)
        return None
    return _gate_message(open_corrections(receipt_reference, receipt))


def _gate_message(pending: list[dict[str, Any]]) -> str | None:
    if not pending:
        return None
    numbers = "、".join(
        as_text(correction.get("登记编号")) or f"#{correction.get('id')}"
        for correction in pending
    )
    return f"签收更正（{numbers}）尚未确认，暂不能将货损件隔离到待处置货位或办理争议结案"


def resolve_dispute(reference: Any) -> dict[str, Any] | None:
    return find_row(store.rows("dispute"), reference)


def dispute_receipt_reference(dispute: dict[str, Any] | None) -> Any:
    if not dispute:
        return ""
    return dispute.get("关联签收单") or dispute.get("关联运单") or ""


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def closure_results(values: dict[str, Any], pieces: list[str],
                    default: str = "已处置结案") -> list[dict[str, str]]:
    """把结案动作里的核处结果按件展开，兼容字典、列表和整段文本。"""
    raw = (
        values.get("按件核处结果")
        or values.get("核处结果")
        or values.get("处置结果")
        or values.get("remark")
    )
    result_by_piece: dict[str, str] = {}
    if isinstance(raw, dict):
        for piece, result in raw.items():
            key = normalise_piece(piece)
            if key:
                result_by_piece[key] = as_text(result) or default
    elif isinstance(raw, (list, tuple)):
        free_results: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                piece = normalise_piece(
                    item.get("件号") or item.get("货件号") or item.get("piece")
                )
                result = as_text(
                    item.get("核处结果") or item.get("结果") or item.get("result")
                ) or default
                if piece:
                    result_by_piece[piece] = result
                else:
                    free_results.append(result)
            else:
                free_results.append(as_text(item) or default)
        for index, result in enumerate(free_results):
            if index < len(pieces) and pieces[index] not in result_by_piece:
                result_by_piece[pieces[index]] = result
    elif raw:
        result_by_piece = {piece: as_text(raw) for piece in pieces}
    return [
        {
            "件号": piece,
            "核处结果": result_by_piece.get(piece, default),
            "处置状态": "已结案",
        }
        for piece in pieces
    ]


def merge_piece_results(existing: Any, updates: list[dict[str, str]]) -> list[dict[str, str]]:
    """按件合并核处结果，同一件号以最新结果覆盖，保持既有顺序。"""
    current: list[dict[str, str]] = []
    if isinstance(existing, list):
        for item in existing:
            if isinstance(item, dict):
                piece = normalise_piece(item.get("件号") or item.get("货件号"))
                if piece:
                    current.append({**item, "件号": piece})
            elif item:
                current.append({"件号": normalise_piece(item), "核处结果": "", "处置状态": "已结案"})
    elif isinstance(existing, dict):
        for piece, result in existing.items():
            current.append({"件号": normalise_piece(piece), "核处结果": as_text(result), "处置状态": "已结案"})
    merged = list(current)
    for update in updates:
        piece = normalise_piece(update.get("件号"))
        match = next((item for item in merged if item.get("件号") == piece), None)
        if match is None:
            merged.append({**update, "件号": piece})
        else:
            match.update({key: value for key, value in update.items() if key != "件号"})
    return merged