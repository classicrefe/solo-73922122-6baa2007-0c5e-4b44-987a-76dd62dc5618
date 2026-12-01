"""Service-level tests for the anonymous ballot (终审不记名表决).

Each test runs against a fresh temporary SQLite database seeded with the
sample batch, so no live server is needed.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ballots, db, service  # noqa: E402
from app.seed import seed  # noqa: E402


class BallotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.init_db()
        seed()
        self.ballot = ballots.create_ballot("M3", ["R1", "R2", "R3", "R4"])
        self.codes = {v["reviewer_id"]: v["code"] for v in self.ballot["voters"]}

    def tearDown(self):
        db.DB_PATH = self._orig_path
        self.tmp.cleanup()

    # ------------------------------------------------------------- helpers
    def _votes_rows(self):
        conn = db.connect()
        try:
            return conn.execute("SELECT * FROM votes").fetchall()
        finally:
            conn.close()

    def _receipt_rows(self):
        conn = db.connect()
        try:
            return conn.execute("SELECT * FROM receipts").fetchall()
        finally:
            conn.close()


class CreateBallotTests(BallotTestCase):
    def test_codes_issued_per_voter(self):
        self.assertEqual(self.ballot["status"], "open")
        self.assertEqual(len(self.codes), 4)
        self.assertTrue(all(c.startswith("VC-") for c in self.codes.values()))
        self.assertEqual(len(set(self.codes.values())), 4)  # 一码一人

    def test_duplicate_ballot_rejected(self):
        with self.assertRaises(ValueError):
            ballots.create_ballot("M3", ["R1"])

    def test_unknown_manuscript_and_reviewer(self):
        with self.assertRaises(LookupError):
            ballots.create_ballot("M9", ["R1"])
        with self.assertRaises(LookupError):
            ballots.create_ballot("M4", ["R1", "R9"])

    def test_recused_reviewer_cannot_be_voter(self):
        service.register_recusal("R1", "M4")
        with self.assertRaises(ValueError):
            ballots.create_ballot("M4", ["R1", "R2"])

    def test_duplicate_voter_ids_are_deduplicated(self):
        b = ballots.create_ballot("M4", ["R1", "R1", "R2"])
        self.assertEqual([v["reviewer_id"] for v in b["voters"]], ["R1", "R2"])


class VoteTests(BallotTestCase):
    def test_cast_and_change_vote_issues_new_receipt_each_time(self):
        r1 = ballots.cast_vote("M3", self.codes["R4"], "disagree")
        self.assertFalse(r1["changed"])
        r2 = ballots.cast_vote("M3", self.codes["R4"], "agree")
        self.assertTrue(r2["changed"])
        self.assertNotEqual(r1["receipt"], r2["receipt"])  # 每次投票发新回执
        rows = self._votes_rows()
        self.assertEqual(len(rows), 1)  # 改投覆盖，仍是一人一票
        self.assertEqual(rows[0]["choice"], "agree")
        self.assertEqual(rows[0]["receipt"], r2["receipt"])
        self.assertEqual(len(self._receipt_rows()), 2)  # 两张回执都留痕待结算

    def test_invalid_code_and_choice_rejected(self):
        with self.assertRaises(LookupError):
            ballots.cast_vote("M3", "VC-DEADBEEF", "agree")
        with self.assertRaises(ValueError):
            ballots.cast_vote("M3", self.codes["R1"], "maybe")

    def test_recused_voter_cannot_vote(self):
        service.register_recusal("R2", "M3")
        with self.assertRaises(ValueError):
            ballots.cast_vote("M3", self.codes["R2"], "agree")

    def test_progress_reports_only_two_numbers(self):
        ballots.cast_vote("M3", self.codes["R1"], "agree")
        ballots.cast_vote("M3", self.codes["R2"], "disagree")
        p = ballots.progress("M3")
        self.assertEqual((p["cast"], p["eligible"]), (2, 4))
        # 回避登记后：未回避人数与有效已投同步减少
        service.register_recusal("R2", "M3")
        p = ballots.progress("M3")
        self.assertEqual((p["cast"], p["eligible"]), (1, 3))


class TallyTests(BallotTestCase):
    def _tally_setup(self):
        """R1/R3 同意，R2 反对（随后开票前回避），R4 先反对再改投同意。"""
        receipts = {
            "R1": ballots.cast_vote("M3", self.codes["R1"], "agree")["receipt"],
            "R2": ballots.cast_vote("M3", self.codes["R2"], "disagree")["receipt"],
            "R3": ballots.cast_vote("M3", self.codes["R3"], "agree")["receipt"],
            "R4_old": ballots.cast_vote("M3", self.codes["R4"], "disagree")["receipt"],
        }
        receipts["R4_new"] = ballots.cast_vote("M3", self.codes["R4"], "agree")["receipt"]
        service.register_recusal("R2", "M3")  # 开票前回避
        return receipts

    def test_tally_excludes_recused_and_replaced(self):
        receipts = self._tally_setup()
        result = ballots.tally("M3")
        # R2 开票前回避：其票剔除；未回避名单 3 人，同意 3 > 1.5 -> 建议录用
        self.assertEqual(result["agree"], 3)
        self.assertEqual(result["disagree"], 0)
        self.assertEqual(result["eligible"], 3)
        self.assertEqual(result["counted"], 3)
        self.assertEqual(result["conclusion"], "recommend_accept")
        # 回执核对：计入的 true；被替换的、回避者的 false
        self.assertTrue(ballots.verify_receipt("M3", receipts["R1"])["counted"])
        self.assertTrue(ballots.verify_receipt("M3", receipts["R4_new"])["counted"])
        self.assertFalse(ballots.verify_receipt("M3", receipts["R4_old"])["counted"])
        self.assertFalse(ballots.verify_receipt("M3", receipts["R2"])["counted"])

    def test_tally_is_atomic_and_clears_linking_records(self):
        self._tally_setup()
        ballots.tally("M3")
        self.assertEqual(self._votes_rows(), [])  # 当前票已整表删除
        for row in self._receipt_rows():
            self.assertIsNone(row["voter_id"])   # 回执不再连着投票人
            self.assertIsNone(row["choice"])     # 也不再连着选项
            self.assertIsNotNone(row["counted"])
        # 库里任何表都不再保存 投票人/投票码 -> 选项 的关联
        conn = db.connect()
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS c FROM votes").fetchone()["c"], 0)
            leaked = conn.execute(
                "SELECT COUNT(*) AS c FROM receipts"
                " WHERE voter_id IS NOT NULL OR choice IS NOT NULL"
            ).fetchone()["c"]
            self.assertEqual(leaked, 0)
        finally:
            conn.close()

    def test_tally_retry_returns_same_result_and_voting_closed(self):
        self._tally_setup()
        first = ballots.tally("M3")
        again = ballots.tally("M3")
        self.assertEqual(first, again)  # 重试开票返回原结果
        with self.assertRaises(ValueError):  # 开票后停收票
            ballots.cast_vote("M3", self.codes["R1"], "disagree")
        # 开票后结果与回执仍可查
        self.assertEqual(ballots.get_ballot("M3")["conclusion"], "recommend_accept")

    def test_strict_majority_of_non_recused_roster(self):
        # 4 名未回避，同意恰好 2 票 = 半数，未超过 -> 不建议录用
        ballots.cast_vote("M3", self.codes["R1"], "agree")
        ballots.cast_vote("M3", self.codes["R2"], "agree")
        ballots.cast_vote("M3", self.codes["R3"], "disagree")
        result = ballots.tally("M3")
        self.assertEqual((result["agree"], result["eligible"]), (2, 4))
        self.assertEqual(result["conclusion"], "recommend_reject")

    def test_failed_tally_keeps_votes_and_allows_retry(self):
        ballots.cast_vote("M3", self.codes["R1"], "agree")
        original = ballots.now
        ballots.now = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            with self.assertRaises(RuntimeError):
                ballots.tally("M3")
        finally:
            ballots.now = original
        # 开票失败：原票保留，仍可改投
        self.assertEqual(len(self._votes_rows()), 1)
        r = ballots.cast_vote("M3", self.codes["R1"], "disagree")
        self.assertTrue(r["changed"])
        # 故障恢复后重试开票成功
        result = ballots.tally("M3")
        self.assertEqual(result["disagree"], 1)
        self.assertEqual(result["conclusion"], "recommend_reject")

    def test_result_and_receipts_survive_restart(self):
        receipts = self._tally_setup()
        first = ballots.tally("M3")
        # 模拟进程重启：重新走启动流程（init_db 幂等），数据来自同一库文件
        db.init_db()
        after = ballots.get_ballot("M3")
        self.assertEqual(after["agree"], first["agree"])
        self.assertEqual(after["conclusion"], first["conclusion"])
        self.assertTrue(ballots.verify_receipt("M3", receipts["R1"])["counted"])
        self.assertFalse(ballots.verify_receipt("M3", receipts["R2"])["counted"])

    def test_verify_unknown_receipt(self):
        with self.assertRaises(LookupError):
            ballots.verify_receipt("M3", "RCPT-0000000000000000")
        # 未开票时回执可查但 counted 为 None
        receipt = ballots.cast_vote("M3", self.codes["R1"], "agree")["receipt"]
        self.assertIsNone(ballots.verify_receipt("M3", receipt)["counted"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
