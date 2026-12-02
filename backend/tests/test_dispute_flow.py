"""异议流转业务测试：部分货损签收、按件证物、签收更正门禁与按件结案回写。"""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import closing
from pathlib import Path
import unittest

from app.seed import SEED_ROWS


class TestDisputeFlow(unittest.TestCase):
    """每个用例使用独立临时数据库，保留 21 个模块的完整示例数据。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from app.store import _txn_ctx, store

        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

    def tearDown(self):
        from app.store import _txn_ctx

        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 辅助 ──

    def _receipt(self, **values):
        from app.services.receipt import ReceiptService

        payload = {"运单号": "1", "收货人": "刘建", "签收时间": "2026-12-02 10:00"}
        payload.update(values)
        entry, missing = ReceiptService().create_entry(payload)
        self.assertEqual(missing, [])
        return ReceiptService(), entry

    def _cargo_event(self, **values):
        from app.services.incident import IncidentService

        payload = {
            "事件类型": "货损", "关联运单": "1", "发生时间": "2026-12-02 11:00",
            "件数": 2, "破损件号": "3,4",
            "照片": "IMG-A,IMG-B", "封签号": "SEAL-A,SEAL-B",
        }
        payload.update(values)
        entry, missing = IncidentService().create_entry(payload)
        self.assertEqual(missing, [])
        return IncidentService(), entry

    def _dispute(self, receipt, event, **values):
        from app.services.dispute import DisputeService

        payload = {
            "关联运单": "1", "关联签收单": receipt["登记编号"],
            "关联异常事件": event["登记编号"], "异议类型": "货损异议",
            "涉及件号": "3,4",
        }
        payload.update(values)
        entry, missing = DisputeService().create_entry(payload)
        self.assertEqual(missing, [])
        return DisputeService(), entry

    # ── 收货状态与异常结案分开 ──

    def test_partial_receipt_keeps_signed_and_pending_pieces(self):
        svc, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        self.assertEqual(receipt["交付件数"], 10)
        self.assertEqual(receipt["签收件数"], 8)
        self.assertEqual(receipt["待定件数"], 2)
        self.assertEqual(receipt["待定件号"], "3,4")
        self.assertEqual(receipt["收货状态"], "部分签收")
        self.assertEqual(svc.run_action(receipt["id"], "确认签收")[1], "签收单已确认签收")
        saved = svc.get_entry(receipt["id"])
        self.assertEqual(saved["status"], "已确认")
        # 已收的八件仍算签收，两件仍未定。
        self.assertEqual(saved["签收件数"], 8)
        self.assertEqual(saved["待定件数"], 2)
        self.assertNotEqual(saved["收货状态"], "已签收")

    def test_plain_remark_does_not_close_pending_pieces(self):
        svc, receipt = self._receipt(
            交付件数=10, 签收件数=8, 待定件号="3,4", 异常备注="外包装轻微破损"
        )
        svc.run_action(receipt["id"], "确认签收", {"remark": "备注：两件已处理"})
        saved = svc.get_entry(receipt["id"])
        self.assertEqual(saved["待定件数"], 2)
        self.assertFalse(saved.get("异常结案"))
        self.assertEqual(saved["收货状态"], "部分签收")

    def test_waybill_receives_partial_state(self):
        from app.store import store

        svc, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        svc.run_action(receipt["id"], "确认签收")
        waybill = store.find("waybill", int(receipt["运单号"]))
        self.assertEqual(waybill["签收状态"], "部分签收")

    # ── 运输事件按件登记 ──

    def test_incident_registers_pieces_photos_and_seals(self):
        incident_svc, event = self._cargo_event()
        self.assertEqual(event["破损件号"], "3,4")
        self.assertEqual(event["件数"], 2)
        self.assertEqual(event["照片"], "IMG-A,IMG-B")
        self.assertEqual(event["封签号"], "SEAL-A,SEAL-B")
        incident_svc.run_action(event["id"], "登记货损")
        from app.store import store

        retained = [row for row in store.rows("evidence")
                    if row.get("关联异常事件") == event["登记编号"]]
        self.assertEqual({row["件号"] for row in retained}, {"3", "4"})
        self.assertTrue(all(row["证物状态"] == "已保留" for row in retained))
        self.assertTrue(all(row["破损照片"] and row["封签号"] for row in retained))

    def test_incident_cargo_damage_requires_photo_seal_and_count(self):
        from app.services.incident import IncidentService

        svc = IncidentService()
        for missing_field in ("件数", "照片", "封签号"):
            with self.subTest(field=missing_field):
                values = {
                    "事件类型": "货损", "关联运单": "1", "发生时间": "2026-12-02 11:00",
                    "件数": 2, "照片": "IMG-A", "封签号": "SEAL-A",
                }
                values.pop(missing_field)
                entry, missing = svc.create_entry(values)
                self.assertEqual(missing, [])
                result, message = svc.run_action(entry["id"], "登记货损")
                self.assertIsNone(result)
                self.assertIn(missing_field if missing_field != "件数" else "按件", message)

    def test_evidence_duplicate_piece_not_compensable_twice(self):
        from app.services.evidence import EvidenceService

        svc = EvidenceService()
        base = {
            "关联运单": "2", "关联异常事件": "INCI-0002", "件号": "7",
            "破损照片": "IMG-C", "封签号": "SEAL-C",
        }
        entry, missing = svc.create_entry(base)
        self.assertEqual(missing, [])
        duplicate, duplicate_missing = svc.create_entry(dict(base))
        self.assertIsNone(duplicate)
        self.assertIn("不能重复生成可赔事件", duplicate_missing[0])

    def test_evidence_requires_photo_and_seal(self):
        from app.services.evidence import EvidenceService

        svc = EvidenceService()
        for field in ("破损照片", "封签号"):
            with self.subTest(field=field):
                values = {"关联运单": "1", "件号": "3", "破损照片": "IMG-C", "封签号": "SEAL-C"}
                values.pop(field)
                entry, missing = svc.create_entry(values)
                self.assertIsNone(entry)
                self.assertIn(field, missing[0])
        entry, _ = svc.create_entry({
            "关联运单": "2", "关联异常事件": "INCI-0002", "件号": "9",
            "破损照片": "IMG-C", "封签号": "SEAL-C",
        })
        self.assertEqual(entry["证物状态"], "待保留")

    # ── 异议登记与去重 ──

    def test_same_piece_same_event_rejects_second_dispute(self):
        from app.services.dispute import DisputeService

        receipt_svc, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        incident_svc, event = self._cargo_event()
        incident_svc.run_action(event["id"], "登记货损")
        _, first = self._dispute(receipt, event)
        second, missing = DisputeService().create_entry({
            "关联运单": "1", "关联签收单": receipt["登记编号"],
            "关联异常事件": event["登记编号"], "异议类型": "货损异议",
            "涉及件号": "3",
        })
        self.assertIsNone(second)
        self.assertIn("不能重复生成可赔事件", missing[0])
        # 不同件号仍可正常登记。
        other, missing = DisputeService().create_entry({
            "关联运单": "1", "关联签收单": receipt["登记编号"],
            "关联异常事件": event["登记编号"], "异议类型": "货损异议",
            "涉及件号": "5",
        })
        self.assertEqual(missing, [])
        self.assertIsNotNone(other)

    def test_dispute_snapshots_receipt_state(self):
        _, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        _, event = self._cargo_event()
        _, dispute = self._dispute(receipt, event)
        self.assertEqual(dispute["签收状态快照"], "部分签收")
        self.assertEqual(dispute["已签收件数快照"], 8)
        self.assertEqual(dispute["待定件号快照"], "3,4")
        self.assertEqual(dispute["status"], "待受理")

    # ── 签收更正门禁 ──

    def test_correction_gate_blocks_isolation_and_closure_until_confirmed(self):
        from app.services.dispute import DisputeService
        from app.services.receipt_correction import ReceiptCorrectionService
        from app.store import store

        _, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        incident_svc, event = self._cargo_event()
        incident_svc.run_action(event["id"], "登记货损")
        DisputeService_svc, dispute = self._dispute(receipt, event)
        DisputeService_svc.run_action(dispute["id"], "受理异议")

        correction, missing = ReceiptCorrectionService().create_entry({
            "原签收编号": receipt["登记编号"],
            "更正类型": "件数更正", "更正件数": 8, "更正件号": "3,4",
            "更正说明": "两件破损件的签收口径待收货方确认",
        })
        self.assertEqual(missing, [])
        ReceiptCorrectionService().run_action(correction["id"], "提交更正")
        self.assertTrue(any(
            row.get("原签收编号") == receipt["登记编号"]
            for row in store.rows("receipt_correction")
        ))

        isolate, isolate_msg = DisputeService_svc.run_action(
            dispute["id"], "登记隔离", {"临时隔离凭证": "TEMP-9", "隔离货位": "待处置-01"}
        )
        self.assertIsNone(isolate)
        self.assertIn("尚未确认", isolate_msg)
        self.assertIn("隔离到待处置货位", isolate_msg)

        close, close_msg = DisputeService_svc.run_action(
            dispute["id"], "收货方确认结案", {"确认人": "刘建"}
        )
        self.assertIsNone(close)
        self.assertIn("尚未确认", close_msg)

        ReceiptCorrectionService().run_action(correction["id"], "确认更正")
        isolate, msg = DisputeService_svc.run_action(
            dispute["id"], "登记隔离", {"临时隔离凭证": "TEMP-9", "隔离货位": "待处置-01"}
        )
        self.assertIsNotNone(isolate)
        self.assertEqual(isolate["隔离状态"], "已隔离至待处置货位")
        self.assertEqual(isolate["隔离凭证"], "TEMP-9")

    def test_original_correction_number_stays_queryable(self):
        from app.services.receipt import ReceiptService
        from app.services.receipt_correction import ReceiptCorrectionService

        receipt_svc, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        correction_svc = ReceiptCorrectionService()
        correction, _ = correction_svc.create_entry({
            "原签收编号": receipt["登记编号"],
            "更正类型": "件数更正", "更正件数": 8,
        })
        saved = receipt_svc.get_entry(receipt["id"])
        self.assertTrue(saved["签收更正"])
        self.assertEqual(saved["签收更正"][0]["原签收编号"], receipt["登记编号"])
        # 更正确认后，原编号仍保留在更正记录上。
        corrected, _ = correction_svc.create_entry({
            "原签收编号": receipt["登记编号"], "更正类型": "件数更正", "更正件数": 8,
        })
        correction_svc.run_action(corrected["id"], "确认更正")
        refreshed = receipt_svc.get_entry(receipt["id"])
        self.assertTrue(any(
            record.get("原签收编号") == receipt["登记编号"]
            for record in refreshed.get("更正记录", [])
        ))

    # ── 按件结案与回写 ──

    def test_dispute_closes_per_piece_and_writes_back_receipt(self):
        from app.services.dispute import DisputeService
        from app.services.receipt_correction import ReceiptCorrectionService
        from app.store import store

        receipt_svc, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        receipt_svc.run_action(receipt["id"], "确认签收")
        _, event = self._cargo_event()
        from app.services.incident import IncidentService

        IncidentService().run_action(event["id"], "登记货损")

        dispute_svc, dispute = self._dispute(receipt, event)
        dispute_svc.run_action(dispute["id"], "受理异议", {"受理人": "运营-王"})

        correction, _ = ReceiptCorrectionService().create_entry({
            "原签收编号": receipt["登记编号"], "更正类型": "件数更正", "更正件数": 8,
        })
        ReceiptCorrectionService().run_action(correction["id"], "确认更正")

        isolate, _ = dispute_svc.run_action(
            dispute["id"], "登记隔离", {"临时隔离凭证": "TEMP-9", "隔离货位": "待处置-01"}
        )
        self.assertIsNotNone(isolate)

        closed, message = dispute_svc.run_action(
            dispute["id"], "收货方确认结案",
            {"确认人": "刘建", "按件核处结果": {"3": "退回换货", "4": "折价收货"}},
        )
        self.assertIsNotNone(closed)
        self.assertEqual(closed["status"], "已结案")
        self.assertEqual(closed["结案方式"], "收货方确认")
        self.assertEqual(closed["结案人"], "刘建")
        self.assertEqual({row["件号"]: row["核处结果"] for row in closed["按件核处结果"]},
                         {"3": "退回换货", "4": "折价收货"})

        final_receipt = receipt_svc.get_entry(receipt["id"])
        # 签收状态与处置状态分开：八件仍算签收，收货状态保持部分签收。
        self.assertEqual(final_receipt["收货状态"], "部分签收")
        self.assertEqual(final_receipt["签收件数"], 8)
        self.assertEqual(final_receipt["待定件数"], 0)
        self.assertFalse(final_receipt.get("待定件号"))
        self.assertTrue(final_receipt.get("异常结案"))
        # 收件人查询时能按原签收编号追溯到更正记录。
        self.assertTrue(final_receipt.get("签收更正"))
        self.assertIn(dispute["登记编号"], final_receipt["处置关联异议"])
        self.assertEqual(
            {row["件号"]: row["核处结果"] for row in final_receipt["按件核处结果"]},
            {"3": "退回换货", "4": "折价收货"},
        )
        evidence = [row for row in store.rows("evidence")
                    if row.get("关联异常事件") == event["登记编号"]]
        self.assertTrue(all(row["证物状态"] == "已结案" for row in evidence))
        self.assertTrue(all(row.get("可赔") is False for row in evidence))

    def test_authorized_handler_must_supply_authorization(self):
        from app.services.dispute import DisputeService

        _, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        incident_svc, event = self._cargo_event()
        incident_svc.run_action(event["id"], "登记货损")
        svc, dispute = self._dispute(receipt, event)
        svc.run_action(dispute["id"], "受理异议")
        svc.run_action(dispute["id"], "登记隔离",
                       {"临时隔离凭证": "TEMP-9", "隔离货位": "待处置-01"})

        closed, message = svc.run_action(dispute["id"], "确认结案", {"结案人": "赵"})
        self.assertIsNone(closed)
        self.assertIn("授权", message)

        closed, message = svc.run_action(
            dispute["id"], "确认结案",
            {"结案人": "异常处理人-赵", "授权凭证": "AUTH-0001"},
        )
        self.assertIsNotNone(closed)
        self.assertEqual(closed["结案方式"], "授权异常处理人")
        self.assertEqual(closed["授权凭证"], "AUTH-0001")

    def test_closure_requires_confirmed_event_and_isolation(self):
        from app.services.dispute import DisputeService

        _, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        _, event = self._cargo_event()
        svc, dispute = self._dispute(receipt, event)
        svc.run_action(dispute["id"], "受理异议")

        closed, message = svc.run_action(
            dispute["id"], "确认结案",
            {"结案人": "异常处理人-赵", "授权凭证": "AUTH-0001"},
        )
        self.assertIsNone(closed)
        self.assertIn("隔离", message)

        svc.run_action(dispute["id"], "登记隔离",
                       {"临时隔离凭证": "TEMP-9", "隔离货位": "待处置-01"})
        # 事件仍是草稿，须先确认运输异常事件。
        closed, message = svc.run_action(
            dispute["id"], "确认结案",
            {"结案人": "异常处理人-赵", "授权凭证": "AUTH-0001"},
        )
        self.assertIsNone(closed)
        self.assertIn("异常事件", message)

    def test_driver_can_resubmit_handover_certificate(self):
        svc, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        svc.run_action(receipt["id"], "提交签收")
        svc.run_action(receipt["id"], "确认签收")
        entry, message = svc.run_action(
            receipt["id"], "补交交接凭证",
            {"提交人": "司机-王", "交接凭证": "HAND-0002"},
        )
        self.assertIsNotNone(entry)
        # 补交凭证是资料补充，不改变已签收状态。
        self.assertEqual(entry["status"], "已确认")
        self.assertIn("HAND-0002", entry["交接凭证"])
        self.assertEqual(entry["交接凭证记录"][-1]["提交人"], "司机-王")

    def test_dispute_cannot_start_isolation_before_acceptance(self):
        from app.services.dispute import DisputeService

        _, receipt = self._receipt(交付件数=10, 签收件数=8, 待定件号="3,4")
        _, event = self._cargo_event()
        svc, dispute = self._dispute(receipt, event)
        isolated, message = svc.run_action(
            dispute["id"], "登记隔离", {"临时隔离凭证": "TEMP-9"}
        )
        self.assertIsNone(isolated)
        self.assertIn("受理", message)


if __name__ == "__main__":
    unittest.main()
