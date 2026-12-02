"""模块服务基类：共享查询、登记、动作和统计骨架。跨模块副作用在事务提交后执行。"""
from __future__ import annotations

from typing import Any

from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    # 兼容现场口语化的动作名和字段名，统一归一到模块的动作与字段。
    ACTION_ALIASES: dict[str, str] = {}
    FIELD_ALIASES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    # 只记录资料、不改变办理状态的动作（如补充交接凭证、移交证物）。
    STATUS_PRESERVING_ACTIONS: set[str] = set()
    # 终态：办理到此结束。子类可通过 SETTLED_STATUSES 区分“受理/提交”等中间态。
    FINAL_STATUSES: tuple[str, ...] = ("已确认", "已结案", "已解除", "已撤回")
    # 计入“已办结”的状态；未列出的终态（如受理前的中间态）仍算待处理。
    SETTLED_STATUSES: tuple[str, ...] = FINAL_STATUSES
    # 若设置，异常标记跟随当前状态，而不是只看动作是否属于负面动作。
    ABNORMAL_STATUSES: set[str] | None = None
    ACTION_HOLD = None

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [r for r in rows if expected.casefold() in str(r.get(field, "")).casefold()]
        if keyword and self.LIST_FIELDS:
            needle = keyword.casefold()
            rows = [
                r for r in rows
                if any(needle in str(r.get(f, "")).casefold() for f in self.LIST_FIELDS)
            ]
        if status:
            rows = [r for r in rows if r.get("status") == status]
        total = len(rows)
        return rows[(page - 1) * size: (page - 1) * size + size], total

    def get_entry(self, entry_id):
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values):
        values = self._normalise_values(dict(values))
        with store.edit(self.MODULE):
            missing = [f for f in self.REQUIRED_FIELDS if values.get(f) is None or str(values.get(f)).strip() == ""]
            if missing:
                return None, missing
            err = self._validate_business(values)
            if err:
                return None, [err]
            err = self._duplicate_check(values)
            if err:
                return None, [err]
            return self._create_entry(values)

    def _duplicate_check(self, values):
        """子类可重写：同一编号/同一件货的重复登记检查。"""
        return None

    def _normalise_values(self, values):
        """把现场常用同义字段名归一到模块字段，未知字段直接忽略。"""
        for alias, field in self.FIELD_ALIASES.items():
            if field not in values and alias in values:
                values[field] = values[alias]
        return values

    def _validate_business(self, values):
        return None

    def _create_entry(self, values):
        rows = store.rows(self.MODULE)
        eid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {"id": eid}
        for f in self.LIST_FIELDS:
            entry[f] = values.get(f)
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        self._on_created(entry, values)
        rows.append(entry)
        return entry, []

    def _on_created(self, entry, values):
        pass

    def run_action(self, entry_id, action, values=None):
        action = self._resolve_action(action)
        result = None
        msg = ""
        with store.edit(self.MODULE):
            result, msg = self._run_action(entry_id, action, values or {})
        if result is not None:
            self._cross_module_side_effect(result, action, values or {})
        return result, msg

    def _resolve_action(self, action):
        return self.ACTION_ALIASES.get(action, action)

    def _run_action(self, entry_id, action, values=None):
        values = self._normalise_values(dict(values or {}))
        action = self._resolve_action(action)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        hold = self.ACTION_HOLD
        if hold and action == hold['action']:
            f = hold['match_field']
            if not entry.get(f):
                return None, f"缺少{f}，无法核验"
            if any(r.get(f) == entry[f] and r['status'] == hold['source_status'] for r in store.rows(hold['source'])):
                return None, hold['message']
        err = self._pre_action_check(entry, action, values)
        if err:
            return None, err
        if action in self.STATUS_PRESERVING_ACTIONS:
            self._record_action(entry, action, values)
            return entry, f"{self.ENTITY}已{action}"
        entry["status"] = target
        resolved = target in self.SETTLED_STATUSES
        entry["pending"] = not resolved
        if self.ABNORMAL_STATUSES is not None:
            entry["abnormal"] = target in self.ABNORMAL_STATUSES
        else:
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        self._record_action(entry, action, values)
        return entry, f"{self.ENTITY}已{action}"

    def _record_action(self, entry, action, values):
        """子类可重写：把动作参数写回记录（结构化核处结果、凭证等）。"""
        pass

    def _pre_action_check(self, entry, action, values=None):
        return None

    def _cross_module_side_effect(self, entry, action, values=None):
        """子类可重写：动作完成后的跨模块副作用（在事务提交后执行）。"""
        pass

    def domain_snapshot(self):
        rows = store.rows(self.MODULE)
        return {
            "module": self.MODULE, "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录", "count": len(rows),
            "by_status": {s: sum(1 for r in rows if r.get("status") == s) for s in self.STATUS_ORDER},
            "abnormal": sum(1 for r in rows if r.get("abnormal")),
        }