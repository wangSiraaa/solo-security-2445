"""教学词条提取、教研许可、版本切换与本地外校练习词典的回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from proofdesk.environment import BOOK_ID, DeskEnvironment
from proofdesk.lexicon import InstitutionalLexicon
from proofdesk.scenario import run_lexicon_story


def _tomorrow_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="seconds")


class ExtractionTests(unittest.TestCase):
    def test_landed_revisions_extract_and_pending_does_not_become_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_lexicon_story(Path(tmp))

            # 五条真实落稿全部采信。
            self.assertEqual(len(result["extracted"]["imported"]), 5)
            self.assertEqual(len(result["entry_ids"]), 5)
            # 候签/待合并件只排队，不改正文，也不自动变成可读材料。
            self.assertFalse(result["pending_merge"]["became_readable"])
            self.assertEqual(result["pending_merge"]["merge_id"], "merge-001")
            self.assertIn(
                "stale_base_revision",
                result["pending_merge"]["reasons"],
            )

    def test_unlicensed_entries_do_not_build_external_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = DeskEnvironment(Path(tmp))
            env.author_desk.submit_self_edit(
                book_id=BOOK_ID, chapter_id="ch2", base_rev_id="rev-0000",
                replacements=[{"old": "鞋尖还是湿了", "new": "衣角却先湿了"}],
                summary="作者改字",
            )
            env.deliver_to_library()
            lex = env.lexicon
            lex.import_library(env.library)
            self.assertTrue(lex.state["entries"])
            # 没有教研许可：即使来源真实落稿，也不能编出外校版本。
            with self.assertRaises(ValueError):
                lex.build_version()

    def test_rejected_revision_is_not_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_lexicon_story(Path(tmp))
            rejected_codes = {code for _status, code in result["extracted"]["rejected"]}
            self.assertIn("portable_pass_ok", rejected_codes)
            # 被书库拒收的那笔不在采信修订号里。
            imported = set(result["extracted"]["imported"])
            self.assertNotIn("pkg", imported)


class DistributionAndSwitchTests(unittest.TestCase):
    def test_expiring_license_drops_only_its_entries_on_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_lexicon_story(Path(tmp))
            v1 = result["version_one"]
            v2 = result["version_two"]
            # 旧版五条里一条许可翌日到期；切换后仅该条被替换掉。
            self.assertEqual(v1["entry_count"], 5)
            self.assertEqual(v2["entry_count"], 4)
            self.assertEqual(v2["accounts"]["dropped_count"], 1)
            self.assertEqual(v2["accounts"]["overlap_count"], 4)
            # 学员已有的合法练习记录不因当日切换被判无效。
            self.assertEqual(v2["accounts"]["existing_practice_records_kept_valid"], 5)
            self.assertIsNotNone(v1["holdings_until"])

    def test_changing_authorization_tier_changes_distributable_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_lexicon_story(Path(tmp))
            effect = result["authorization_tier_effect"]
            self.assertEqual(effect["before"], 4)
            self.assertEqual(effect["after_internal"], 3)
            self.assertTrue(effect["removed"])

    def test_authority_invalidation_stops_version_and_blocks_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_lexicon_story(Path(tmp))
            self.assertEqual(result["rebuild_after_invalidation"], "blocked_no_material")
            self.assertEqual(result["practice_records_kept"], 5)

    def test_query_local_dictionary_returns_valid_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_lexicon_story(Path(tmp))
            self.assertTrue(result["query_hit"])


class _StubLibrary:
    """只暴露词库需要的两个面：落稿修订与提交状态。"""

    def __init__(self, revisions):
        self._revisions = revisions
        self.state = {"book": {"chapters": {}}, "submissions": []}

    def revision_report(self):
        return list(self._revisions)


def _revision(rev_id, operator, sentence, old, new):
    return {
        "rev_id": rev_id,
        "status": "landed",
        "mode": "portable_pass",
        "chapter_id": "ch1",
        "replacements": [{"old": old, "new": new}],
        "text_before": sentence.replace(new, old),
        "text_after": sentence,
        "represented_author": {"id": "alin", "name": "林岚"},
        "actual_operator": {"id": operator, "name": operator},
        "base_rev_id": "rev-0000",
    }


class DuplicateBudgetTests(unittest.TestCase):
    def test_same_source_text_from_other_representative_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            lex = InstitutionalLexicon(Path(tmp) / "lexicon.json")
            same_sentence = "灯市如昼，人声鼎沸。"
            other_sentence = "她在桥头停下脚步，听见卖灯人说：“今夜的灯，只照归人。”"
            stub = _StubLibrary([
                _revision("rev-0001", "alin", same_sentence, "人声顶沸", "人声鼎沸"),
                _revision("rev-0002", "chenmo", same_sentence, "人声顶沸", "人声鼎沸"),
                _revision("rev-0003", "ezhou", other_sentence, "桥头停住", "桥头停下脚步"),
            ])
            out = lex.import_library(stub)

            self.assertTrue(out["duplicates"])
            excluded = lex.state["excluded_duplicates"]
            self.assertTrue(excluded)
            self.assertEqual(excluded[0]["duplicate_rev_id"], "rev-0001")
            self.assertTrue(excluded[0]["different_operator"])
            # 同一句底文只计一次预算、只登记一个条目。
            budget_keys = [row["budget_key"] for row in lex.state["example_budget"]]
            self.assertEqual(len(budget_keys), len(set(budget_keys)))
            self.assertEqual(len(budget_keys), 2)
            self.assertEqual(len(lex.state["entries"]), 2)


if __name__ == "__main__":
    unittest.main()
