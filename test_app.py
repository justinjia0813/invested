import tempfile
import unittest
from pathlib import Path

from app import (
    ValidationError,
    connect,
    create_asset,
    create_evidence,
    create_review,
    create_snapshot,
    export_all,
    get_overview,
    get_theses,
    init_db,
    update_thesis_status,
)


class InvestmentLedgerTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        init_db(self.db_path)
        self.connection = connect(self.db_path)

    def tearDown(self):
        self.connection.close()
        self.temp_dir.cleanup()

    def test_full_tracking_loop(self):
        asset_id = create_asset(
            self.connection,
            {
                "name": "测试标的",
                "market_type": "secondary",
                "investment_date": "2026-01-02",
                "currency": "CNY",
                "invested_cost": "100",
                "position_text": "10 股",
                "current_value": "110",
                "core_thesis": "收入增长可以转化为自由现金流",
                "invalidation": "连续两个报告期自由现金流恶化",
                "next_review_date": "2026-08-01",
            },
        )
        thesis = get_theses(self.connection)[0]
        evidence_id = create_evidence(
            self.connection,
            {
                "asset_id": str(asset_id),
                "thesis_id": str(thesis["id"]),
                "title": "监管披露",
                "source_url": "https://example.com/filing",
                "source_date": "2026-07-29",
                "source_type": "regulatory",
                "evidence_grade": "A",
                "boundary": "fact",
                "stance": "supports",
                "note": "只覆盖本报告期",
            },
        )
        update_thesis_status(self.connection, thesis["id"], {"status": "supported"})
        create_snapshot(
            self.connection,
            {
                "asset_id": str(asset_id),
                "snapshot_date": "2026-07-29",
                "value": "125",
                "basis": "报告期收盘价",
                "source_url": "https://example.com/price",
            },
        )
        create_review(
            self.connection,
            {
                "asset_id": str(asset_id),
                "review_date": "2026-07-29",
                "decision": "hold",
                "summary": "证据继续支持，但仍需观察现金流质量。",
                "next_review_date": "2026-09-01",
            },
        )

        overview = get_overview(self.connection)
        exported = export_all(self.connection)
        self.assertEqual(overview["totals"][0]["invested"], 100)
        self.assertEqual(overview["totals"][0]["current_value"], 125)
        self.assertEqual(overview["assets"][0]["supported_count"], 1)
        self.assertEqual(exported["evidence"][0]["id"], evidence_id)
        self.assertEqual(exported["reviews"][0]["decision"], "hold")
        self.assertEqual(len(exported["snapshots"]), 2)

    def test_rejects_invalid_source_url(self):
        asset_id = create_asset(
            self.connection,
            {
                "name": "测试标的",
                "market_type": "primary",
                "investment_date": "2026-01-02",
                "currency": "USD",
                "invested_cost": "100",
                "position_text": "1%",
                "current_value": "",
                "core_thesis": "客户续约率会提升",
                "invalidation": "续约率连续下降",
                "next_review_date": "2026-08-01",
            },
        )
        with self.assertRaises(ValidationError):
            create_evidence(
                self.connection,
                {
                    "asset_id": str(asset_id),
                    "thesis_id": "",
                    "title": "无效来源",
                    "source_url": "not-a-url",
                    "source_date": "2026-07-29",
                    "source_type": "media",
                    "evidence_grade": "C",
                    "boundary": "pending",
                    "stance": "neutral",
                },
            )
        with self.assertRaises(ValidationError):
            create_snapshot(
                self.connection,
                {
                    "asset_id": str(asset_id),
                    "snapshot_date": "2026-07-29",
                    "value": "nan",
                    "basis": "无效估值",
                    "source_url": "",
                },
            )


if __name__ == "__main__":
    unittest.main()
