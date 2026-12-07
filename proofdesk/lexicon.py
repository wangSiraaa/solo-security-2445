"""教学词条、合成例句与本地外校练习词典的构建侧。

这个模块只做“从书库已落稿的修订里提取材料”和“按来源、教研许可、持有期、
发布范围决定哪些词条真正可分发”。它不重复委托链的判定：一个修订能否落稿由
:mod:`proofdesk.authz` / :mod:`proofdesk.library` 决定；这里只用落稿结果里已经
留痕的代表作者、实际操作者和办理依据。

几个边界是刻意分开的：

* 修订已获准用于教学，不等于它可以把内容签成外校训练素材。词条需要同时满足
  ``source``（真实落稿）与 ``teaching``（教研许可）两个独立事实。
* “可校字”（能改这本书的正文）不等于“可发布”（能把同一句话交给外校）。
  两者分别落在 ``actions`` 与 ``distribution`` 上。
* 同一句例句无论从多少份材料里提取，都只计一次预算。
* 措辞不同但落在同一底文上的材料，仍视为同一句底文，按底文身份去重。
* 当期准用资格失效时，该版本及其词条停止使用相应材料，旧练习记录不因此被判无效。
"""

from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .common import now_iso, parse_iso, read_json, write_json_atomic

# ---------------------------------------------------------------------------
# 许可与版本模型
# ---------------------------------------------------------------------------

# 发布范围从窄到宽。``internal`` 只在编制侧可见；``external`` 才允许交给外校；
# ``restricted_external`` 允许外校使用，但不能继续分发导出。
DISTRIBUTION_RANK = {
    "internal": 0,
    "restricted_external": 1,
    "external": 2,
}

# 外校练习词典允许带出的发布范围。
EXTERNAL_DISTRIBUTIONS = {"external", "restricted_external"}

AUTHORITY_MODES = {"author_self", "editor_self", "portable_pass", "hosted_station"}


def _now(at: datetime | None) -> datetime:
    return at or datetime.now(timezone.utc)


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat(timespec="seconds")


def digest_text(text: str) -> str:
    normalized = re.sub(r"\s+", "", text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SourceFacts:
    """一条材料（书库修订）自带的、可追溯到落稿留痕的事实。"""

    rev_id: str
    mode: str
    represented_author: dict[str, str]
    actual_operator: dict[str, str]
    revisions: tuple[tuple[str, str], ...] = ()
    granted_actions: tuple[str, ...] = ("chapter.edit",)
    provenance: str = "library_revision"

    @classmethod
    def from_revision(cls, revision: dict[str, Any]) -> "SourceFacts":
        mode = revision.get("mode", "unknown")
        basis = []
        for item in revision.get("basis", []) or []:
            kind = item.get("kind")
            ident = item.get("id")
            if kind and ident:
                basis.append((str(kind), str(ident)))
        actions = ["chapter.edit"]
        if mode in AUTHORITY_MODES:
            actions.append("chapter.proofread")
        return cls(
            rev_id=revision["rev_id"],
            mode=mode,
            represented_author=dict(revision.get("represented_author") or {}),
            actual_operator=dict(revision.get("actual_operator") or {}),
            revisions=tuple(basis),
            granted_actions=tuple(dict.fromkeys(actions)),
            provenance="library_revision",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev_id": self.rev_id,
            "mode": self.mode,
            "represented_author": self.represented_author,
            "actual_operator": self.actual_operator,
            "revisions": [{"kind": k, "id": i} for k, i in self.revisions],
            "granted_actions": list(self.granted_actions),
            "provenance": self.provenance,
        }


@dataclass
class TeachingLicense:
    """教研许可：由作者签发的独立事实，与“能否落稿”无关。"""

    license_id: str
    granted_by: str
    expires_at: str | None
    distribution: str
    actions: tuple[str, ...]
    supersedes: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "license_id": self.license_id,
            "granted_by": self.granted_by,
            "expires_at": self.expires_at,
            "distribution": self.distribution,
            "actions": list(self.actions),
            "supersedes": self.supersedes,
        }


@dataclass
class LexiconVersion:
    """词条的一个版本：不可变内容 + 一份对外可见的元数据。"""

    version: int
    teaching_license_id: str
    distribution: str
    holdings_until: str | None
    entries: tuple[str, ...]
    recording_eligible: bool
    _digest: str = field(default="", repr=False)

    def as_content(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "entries": list(self.entries),
            "recording_eligible": self.recording_eligible,
        }

    def content_digest(self) -> str:
        return digest_text(repr(self.as_content()))


class InstitutionalLexicon:
    """编制侧词库：记录来源、许可、持有期、发布范围并生成版本。

    版本一旦生成即冻结。被拒的修订、越底本的“候签/待合并”件、以及以不同
    代理人名义重复拿来的同一底文，都不会进入条目。
    """

    state_path: Path

    def __init__(
        self, state_path: Path, *, book_id: str = "qingdengji", owner_id: str = "alin",
    ):
        self.state_path = Path(state_path)
        self.book_id = book_id
        self.owner_id = owner_id
        self.state: dict[str, Any] = read_json(self.state_path, default={}) or {}
        self._init_state()

    # -- 持久化 ---------------------------------------------------------

    def _init_state(self) -> None:
        defaults: dict[str, Any] = {
            "schema": 1,
            "book_id": self.book_id,
            "owner_id": self.owner_id,
            "authority_generation": 0,
            "authority_invalidations": [],
            "teaching_licenses": {},
            "entries": {},
            "imported_revisions": [],
            "rejected_materials": [],
            "example_budget": [],
            "excluded_duplicates": [],
            "quarantined": [],
            "current_version": None,
            "next_version": 1,
        }
        for key, value in defaults.items():
            self.state.setdefault(key, copy.deepcopy(value))
        self._save()

    def _save(self) -> None:
        write_json_atomic(self.state_path, self.state)

    # -- 教研许可 / 来源登记 --------------------------------------------

    def register_teaching_license(
        self,
        *,
        license_id: str,
        distribution: str,
        expires_at: str | None = None,
        actions: Iterable[str] = ("teaching.compile", "teaching.publish"),
        granted_by: str | None = None,
        supersedes: str | None = None,
    ) -> TeachingLicense:
        if distribution not in DISTRIBUTION_RANK:
            raise ValueError(f"unknown distribution: {distribution}")
        license_obj = TeachingLicense(
            license_id=license_id,
            granted_by=granted_by or self.owner_id,
            expires_at=expires_at,
            distribution=distribution,
            actions=tuple(dict.fromkeys(actions)),
            supersedes=supersedes,
        )
        self.state["teaching_licenses"][license_id] = license_obj.to_dict()
        self._save()
        return license_obj

    def _license_is_live(self, license_id: str, at: datetime) -> bool:
        doc = self.state["teaching_licenses"].get(license_id)
        if doc is None:
            return False
        expires_at = doc.get("expires_at")
        if expires_at and at >= parse_iso(expires_at):
            return False
        return True

    def effective_license(self, entry_license_id: str, at: datetime) -> dict[str, Any] | None:
        """返回词条在当前时点应使用的许可（含授予链上的后继版本）。"""
        licenses = self.state["teaching_licenses"]
        seen: set[str] = set()
        current = entry_license_id
        while current and current not in seen:
            seen.add(current)
            doc = licenses.get(current)
            if doc is None:
                return None
            newer = [
                other_id for other_id, other in licenses.items()
                if other.get("supersedes") == current
            ]
            # 只看同时生效的后继版本；已过期的后继不改变现状。
            live_newer = [i for i in newer if self._license_is_live(i, at)]
            if live_newer:
                current = live_newer[-1]
                continue
            if not self._license_is_live(current, at):
                return None
            return doc
        return None

    # -- 材料提取 -------------------------------------------------------

    def import_library(self, library) -> dict[str, Any]:
        """从已落稿的修订中提取可校核的教学词条证明。

        * 被书库拒收/待合并的提交不采信（``rejected_materials`` 留痕）。
        * 同一句底文（即使换了代表人或措辞的窗口句）只登记一次；以不同代理人
          名义反复拿来的同一底文进 ``excluded_duplicates`` 并拒绝重复预算。
        * 当期准用资格失效后再次提取，会把旧代号条目替换为新代号条目，而不是
          让已被作废的材料混入新版本。
        """
        results: dict[str, Any] = {"imported": [], "rejected": [], "duplicates": []}
        revisions = [
            rev for rev in library.revision_report()
            if rev.get("status", "landed") == "landed"
        ]
        generation = self.state["authority_generation"]
        stale = [
            row for row in self.state["imported_revisions"]
            if row.get("authority_generation", 0) != generation
        ]
        for row in stale:
            for example_id in row.get("example_ids", []):
                self.state["entries"].pop(example_id, None)
                self.state["example_budget"] = [
                    b for b in self.state["example_budget"]
                    if b.get("example_id") != example_id
                ]
        if stale:
            self.state["imported_revisions"] = [
                row for row in self.state["imported_revisions"]
                if row.get("authority_generation", 0) == generation
            ]
        imported_ids = {row["rev_id"] for row in self.state["imported_revisions"]}

        for rev in revisions:
            if rev["rev_id"] in imported_ids:
                continue
            facts = SourceFacts.from_revision(rev)
            replacements = rev.get("replacements", []) or []
            # 一条修订可能带多句替换；每句都做底文去重。
            accepted: list[dict[str, Any]] = []
            for order, repl in enumerate(replacements):
                example = self._build_example(library, rev, repl, facts, order)
                if example is None:
                    continue
                if any(
                    prior["source_digest"] == example["source_digest"]
                    for prior in accepted
                ):
                    continue
                dup = self._example_duplicate(example)
                if dup:
                    prior_source = dup.get("source", {})
                    self.state["excluded_duplicates"].append({
                        "digest": example["source_digest"],
                        "rev_id": rev["rev_id"],
                        "representing": facts.represented_author.get("id"),
                        "actual_operator": facts.actual_operator.get("id"),
                        "duplicate_of": dup["example_id"],
                        "duplicate_rev_id": dup.get("rev_id"),
                        "different_operator": (
                            prior_source.get("actual_operator", {}).get("id")
                            != facts.actual_operator.get("id")
                        ),
                        "reason": "same_source_text_different_representative",
                    })
                    results["duplicates"].append({
                        "rev_id": rev["rev_id"],
                        "duplicate_of": dup["example_id"],
                    })
                    continue
                budget_key = example["source_digest"]
                if budget_key in {b["budget_key"] for b in self.state["example_budget"]}:
                    continue
                self.state["example_budget"].append({
                    "budget_key": budget_key,
                    "example_id": example["example_id"],
                    "rev_id": rev["rev_id"],
                    "counted_at": now_iso(),
                })
                example["authority_generation"] = generation
                self.state["entries"][example["example_id"]] = example
                accepted.append(example)

            if accepted:
                self.state["imported_revisions"].append({
                    "rev_id": rev["rev_id"],
                    "book_id": self.state["book_id"],
                    "chapter_id": rev.get("chapter_id"),
                    "mode": rev.get("mode"),
                    "authority_generation": generation,
                    "example_ids": [e["example_id"] for e in accepted],
                    "source": facts.to_dict(),
                    "source_digest": [e["source_digest"] for e in accepted],
                    "extracted_at": now_iso(),
                })
                results["imported"].append({
                    "rev_id": rev["rev_id"],
                    "example_ids": [e["example_id"] for e in accepted],
                })

        # 留痕被拒收/待合并的材料，说明它们为什么不改正文、也不进词库。
        for submission in library.state.get("submissions", []):
            if submission.get("status") == "landed":
                continue
            if any(r.get("package_id") == submission.get("package_id")
                   for r in self.state["rejected_materials"]):
                continue
            self.state["rejected_materials"].append({
                "package_id": submission.get("package_id"),
                "mode": submission.get("mode"),
                "status": submission.get("status"),
                "code": submission.get("outcome", {}).get("code")
                or submission.get("reason_code"),
                "reason_codes": submission.get("reason_codes", []),
                "recorded_at": now_iso(),
            })
            results["rejected"].append(self.state["rejected_materials"][-1])

        self._save()
        return results

    def _build_example(
        self, library, rev: dict[str, Any], repl: dict[str, str],
        facts: SourceFacts, order: int,
    ) -> dict[str, Any] | None:
        chapter_id = rev.get("chapter_id")
        text_before = rev.get("text_before")
        text_after = rev.get("text_after")
        chapter = library.state["book"]["chapters"].get(chapter_id)
        if text_after is None and chapter:
            text_after = chapter["text"]
        if text_before is None and chapter:
            text_before = chapter["text"]
        new = repl.get("new")
        if not new or not text_after:
            return None
        # Prefer the whole sentence; when the target crosses sentence
        # punctuation (e.g. a quote opening), fall back to the base sentence
        # before the change so equivalent wordings stay one source text.
        sentence = _sentence_containing(text_after, new)
        if sentence is None and text_before:
            sentence = _sentence_containing(text_before, repl.get("old", ""))
        if sentence is None:
            sentence = _window_around(text_after, new)
        if not sentence:
            return None
        source_digest = digest_text(sentence)
        # 底文身份按“去掉待换词后的骨架”算：同一句只换个说法时仍判为同一底文，
        # 这正是“换代理人名义反复拿来同一底文”的判据。
        source_key = digest_text(sentence.replace(new, "\x00TARGET\x00"))
        # 例句身份取底文身份；同一底文在不同修订号下仍是同一句，跨版本可复看。
        example_id = "ex-" + source_key[:10]
        return {
            "example_id": example_id,
            "entry_id": f"entry::{source_key[:16]}",
            "rev_id": rev["rev_id"],
            "book_id": self.state["book_id"],
            "chapter_id": chapter_id,
            "sentence": sentence,
            "target": new,
            "source_digest": source_key,
            "source_sentence_digest": source_digest,
            "source": facts.to_dict(),
            "granted_actions": sorted(set(facts.granted_actions)),
            "extracted_at": now_iso(),
            "teaching_license_id": None,
            "status": "pending_teaching_license",
        }

    def _example_duplicate(self, example: dict[str, Any]) -> dict[str, Any] | None:
        """同一底文只要登记过一次，之后的任何再来件都不再计预算。

        重点是“不同代理人名义”的情形：同一句话被另一个实际操作者/代表
        链再次送来时，仍以底文身份判重，拒收重复预算。
        """
        digest = example["source_digest"]
        for existing in self.state["entries"].values():
            if existing.get("source_digest") == digest:
                return existing
        return None

    # -- 词条许可 / 发布范围 --------------------------------------------

    def assign_teaching_license(
        self, example_ids: Iterable[str], license_id: str,
    ) -> list[str]:
        if license_id not in self.state["teaching_licenses"]:
            raise ValueError(f"unknown teaching license: {license_id}")
        assigned: list[str] = []
        for example_id in example_ids:
            entry = self.state["entries"].get(example_id)
            if entry is None:
                continue
            entry["teaching_license_id"] = license_id
            entry["status"] = "licensed"
            assigned.append(example_id)
        self._save()
        return assigned

    def set_entry_distribution(self, example_id: str, distribution: str) -> None:
        if distribution not in DISTRIBUTION_RANK:
            raise ValueError(f"unknown distribution: {distribution}")
        entry = self.state["entries"].get(example_id)
        if entry is None:
            raise KeyError(example_id)
        entry["distribution_override"] = distribution
        self._save()

    def record_practice(self, example_id: str, *, learner: str) -> dict[str, Any]:
        """记一条学员练习记录；版本切换不清空、不重算既有记录。"""
        entry = self.state["entries"].get(example_id)
        if entry is None:
            raise KeyError(example_id)
        record = {
            "example_id": example_id,
            "learner": learner,
            "source_digest": entry["source_digest"],
            "recorded_at": now_iso(),
        }
        self.state.setdefault("practice_records", []).append(record)
        self._save()
        return record

    def entry_distribution(self, entry: dict[str, Any], at: datetime) -> str | None:
        override = entry.get("distribution_override")
        if override:
            return override
        license_id = entry.get("teaching_license_id")
        license_doc = self.effective_license(license_id, at) if license_id else None
        if license_doc is None:
            return None
        return license_doc.get("distribution")

    # -- 修订授权失效 ---------------------------------------------------

    def invalidate_authority(self, *, reason: str, revocation_id: str | None = None) -> int:
        """登记“当期准用资格失效”。

        词条按来源修订的 ``authority_generation`` 绑定；失效后该代及以前生成
        的词条不再能用于新的练习，但已存在的练习记录不被判无效。
        """
        self.state["authority_generation"] += 1
        row = {
            "generation": self.state["authority_generation"],
            "reason": reason,
            "revocation_id": revocation_id,
            "at": now_iso(),
        }
        self.state["authority_invalidations"].append(row)
        # 只把“当期准用资格”作废：此前提取、仍打旧代号的词条不再进入新版本，
        # 但已存在的练习记录不被判无效，下一次重新提取的材料将打上新代号。
        self._save()
        return self.state["authority_generation"]

    def quarantine_version(self, version: int, *, reason: str) -> dict[str, Any]:
        """停止某个已发布版本使用相应材料，并保留下架凭据。"""
        current = self.state.get("current_version")
        if not current or current.get("version") != version:
            raise KeyError(f"version {version} is not current")
        history = self.state.setdefault("version_history", [])
        current["status"] = "quarantined"
        current["quarantined_at"] = now_iso()
        current["quarantine_reason"] = reason
        history.append(copy.deepcopy(current))
        self.state["quarantined"].append({
            "version": version,
            "reason": reason,
            "at": now_iso(),
        })
        self.state["current_version"] = None
        # 已经分发给学员的练习记录保持可复看；只是不再从该版本取新材料。
        self._save()
        return copy.deepcopy(current)

    # -- 版本构建 -------------------------------------------------------

    def _live_entry(self, entry: dict[str, Any], at: datetime) -> dict[str, Any] | None:
        license_id = entry.get("teaching_license_id")
        license_doc = self.effective_license(license_id, at) if license_id else None
        if license_doc is None:
            return None
        distribution = self.entry_distribution(entry, at)
        if distribution not in EXTERNAL_DISTRIBUTIONS:
            return None
        actions = set(entry.get("granted_actions", []))
        if "teaching.publish" not in set(license_doc.get("actions", ())):
            return None
        if self.state["authority_generation"] != entry.get(
            "authority_generation", self.state["authority_generation"]
        ):
            # 提取后被明确撤回当期准用资格的词条，不再分发。
            return None
        # 来源必须取自实际落稿的修订；“可校字”这一动作要单独存在，托管与
        # 编辑本人处理只留痕实际操作者，不把代表权变成外校发布权。
        source = entry.get("source", {})
        if source.get("mode") not in AUTHORITY_MODES:
            return None
        if "chapter.proofread" not in set(source.get("granted_actions", ())):
            return None
        # 按底文身份去重，确保同句只进一次。
        return {**entry, "_effective_license": license_doc, "_distribution": distribution,
                "_actions": sorted(actions)}

    def build_version(
        self,
        *,
        at: datetime | None = None,
        teaching_license_ids: Iterable[str] | None = None,
        allow_quarantine_current: bool = True,
    ) -> LexiconVersion:
        """开启新版本：以当前有效材料与当前许可重建可分发条目。

        与旧版本的重叠许可在此核算：只有仍活着的许可能让旧词条留在新版本里。
        """
        at = _now(at)
        if self.state.get("current_version") and allow_quarantine_current:
            self.quarantine_version(
                self.state["current_version"]["version"],
                reason="superseded by compatible rebuild",
            )
        version = int(self.state["next_version"])
        self.state["next_version"] = version + 1

        allowed_ids = set(teaching_license_ids) if teaching_license_ids else None
        selected: list[dict[str, Any]] = []
        seen_digests: set[str] = set()
        for entry in sorted(self.state["entries"].values(), key=lambda e: e["example_id"]):
            if allowed_ids is not None and entry.get("teaching_license_id") not in allowed_ids:
                continue
            live = self._live_entry(entry, at)
            if live is None:
                continue
            if live["source_digest"] in seen_digests:
                continue
            seen_digests.add(live["source_digest"])
            selected.append(live)

        if not selected:
            raise ValueError("没有同时满足来源、教研许可、持有期与发布范围的词条，无法编定外校版本")

        # 持有期取所有参与许可里最早的到期时间；没有到期的则为 None。
        expiries = [
            e["_effective_license"].get("expires_at")
            for e in selected
            if e["_effective_license"].get("expires_at")
        ]
        holdings_until = min(expiries) if expiries else None
        # 版本只记录可在“正式”范围分发的条目；restricted 也允许外校使用，
        # 但导出动作被标记（见 export_policy）。
        recording_eligible = all(
            "teaching.publish" in set(e["_effective_license"].get("actions", []))
            for e in selected
        )
        license_ids = sorted({e["teaching_license_id"] for e in selected})
        version_obj = LexiconVersion(
            version=version,
            teaching_license_id=",".join(license_ids),
            distribution=max(
                (e["_distribution"] for e in selected),
                key=lambda d: DISTRIBUTION_RANK[d],
            ),
            holdings_until=holdings_until,
            entries=tuple(sorted(e["example_id"] for e in selected)),
            recording_eligible=recording_eligible,
        )

        proof = self._build_proof(version_obj, selected, at)
        record = {
            "version": version,
            "status": "active",
            "built_at": _iso(at),
            "source_count": len(selected),
            "source_rev_ids": sorted({e["rev_id"] for e in selected}),
            "source_digests": sorted({e["source_digest"] for e in selected}),
            "teaching_license_ids": license_ids,
            "distribution": version_obj.distribution,
            "holdings_until": holdings_until,
            "recording_eligible": recording_eligible,
            "content_digest": version_obj.content_digest(),
            "proof": proof,
            "export_policy": {
                "external": {
                    e["example_id"]: e["_distribution"] for e in selected
                }
            },
            "accounts": self._accounts(selected, version_obj, at),
        }
        self.state["current_version"] = record
        self._save()
        return version_obj

    def _accounts(
        self, selected: list[dict[str, Any]], version_obj: LexiconVersion,
        at: datetime,
    ) -> dict[str, Any]:
        """把重叠许可、切换缺词代价与既有练习记录怎样核算一次写清。"""
        previous = [
            v for v in self.state.get("version_history", [])
            if v.get("status") == "quarantined"
        ]
        previous_entries: set[str] = set()
        previous_example_ids: set[str] = set()
        if previous:
            last = previous[-1]
            previous_entries = set(last.get("source_digests", []))
            previous_example_ids = {
                e["example_id"] for e in last.get("proof", {}).get("entries", [])
            }
        current_digests = {e["source_digest"] for e in selected}
        current_example_ids = {e["example_id"] for e in selected}
        overlap = previous_entries & current_digests
        dropped = previous_entries - current_digests
        # 学员已有的合法练习记录：以例句身份为准，跨版本仍然可复看，不因
        # 版本切换被重新计费或判无效。
        practice_records = self.state.get("practice_records", [])
        carried = [
            pr for pr in practice_records
            if pr.get("example_id") in current_example_ids
            or pr.get("example_id") in previous_example_ids
        ]
        return {
            "overlapping_examples": sorted(overlap),
            "overlap_count": len(overlap),
            "dropped_on_switch": sorted(dropped),
            "dropped_count": len(dropped),
            "carried_entries": sorted(current_example_ids & previous_example_ids),
            "existing_practice_records_kept_valid": len(carried),
            "practice_records_total": len(practice_records),
            "version_holdings_until": version_obj.holdings_until,
            "note": (
                "同一句底文的重叠许可只计一次预算；切换后因不再分发而缺的词"
                "记录在 dropped_on_switch，学员既有练习记录保持有效、可复看。"
            ),
        }

    def _build_proof(
        self, version_obj: LexiconVersion, selected: list[dict[str, Any]],
        at: datetime,
    ) -> dict[str, Any]:
        """每处同源关系：词条 → 书库修订 → 实际落稿留痕 → 教研许可。"""
        entries: list[dict[str, Any]] = []
        for e in selected:
            entries.append({
                "example_id": e["example_id"],
                "entry_id": e["entry_id"],
                "sentence": e["sentence"],
                "target": e["target"],
                "rev_id": e["rev_id"],
                "chapter_id": e["chapter_id"],
                "source_digest": e["source_digest"],
                "source": e["source"],
                "granted_actions": e["granted_actions"],
                "distribution": e["_distribution"],
                "teaching_license": e["_effective_license"],
                "same_source_relation": (
                    f"{e['rev_id']} -> {e['source']['actual_operator'].get('name', '?')}"
                    f" ({e['source']['actual_operator'].get('id', '?')})"
                    f" / 代表作者 {e['source']['represented_author'].get('name', '?')}"
                ),
            })
        return {
            "version": version_obj.version,
            "checked_at": _iso(at),
            "content_digest": version_obj.content_digest(),
            "entries": entries,
        }

    # -- 导出 -----------------------------------------------------------

    def export_practice_dictionary(self, path: Path, *, version: int | None = None) -> dict[str, Any]:
        """写出一份能在线下查询的本地外校练习词典（不联网）。"""
        record = self.state.get("current_version")
        if record is None:
            raise ValueError("没有可用版本；先 build_version")
        if version is not None and record["version"] != version:
            raise ValueError(f"version {version} is not current")
        export = {
            "schema": 1,
            "kind": "local_external_practice_dictionary",
            "version": record["version"],
            "built_at": record["built_at"],
            "book_id": self.state["book_id"],
            "distribution": record["distribution"],
            "holdings_until": record["holdings_until"],
            "content_digest": record["content_digest"],
            "query": {
                "by_sentence": {e["sentence"]: e["example_id"] for e in record["proof"]["entries"]},
                "by_target": _group(record["proof"]["entries"], "target"),
                "by_example_id": {e["example_id"]: e for e in record["proof"]["entries"]},
            },
            "entries": record["proof"]["entries"],
            "accounts": record["accounts"],
        }
        write_json_atomic(Path(path), export)
        return export

    @staticmethod
    def query_local(export: dict[str, Any], text: str) -> list[dict[str, Any]]:
        """离线查询：按句子/目标词查词条，不访问任何网络。"""
        hits: list[dict[str, Any]] = []
        by_sentence = export.get("query", {}).get("by_sentence", {})
        if text in by_sentence:
            hits.append(export["query"]["by_example_id"][by_sentence[text]])
        for e in export.get("entries", []):
            if text == e.get("target") and e not in hits:
                hits.append(e)
        return hits


def _group(rows: list[dict[str, Any]], key: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in rows:
        out.setdefault(row.get(key, ""), []).append(row["example_id"])
    return out


_SENTENCE_END = set("。！？!?")
_QUOTE_PAIRS = {"“": "”", "‘": "’", "「": "」", "『": "』", "（": "）", "(": ")"}


def split_sentences(text: str) -> list[str]:
    """按句末标点断句，但不把引号/括号内部的句号当断点。"""
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in text:
        buf.append(ch)
        if ch in _QUOTE_PAIRS:
            depth += 1
        elif ch in _QUOTE_PAIRS.values() and depth > 0:
            depth -= 1
        elif ch in _SENTENCE_END and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return [p for p in parts if p]


def _sentence_containing(text: str, needle: str) -> str | None:
    if not needle:
        return None
    for sentence in split_sentences(text):
        if needle in sentence:
            return sentence
    return None


def _window_around(text: str, needle: str, radius: int = 18) -> str:
    index = text.find(needle)
    if index < 0:
        return ""
    start = max(0, index - radius)
    end = min(len(text), index + len(needle) + radius)
    return text[start:end].strip()
