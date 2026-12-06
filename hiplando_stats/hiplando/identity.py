"""Horse and rider identity resolution.

Matching order, strongest evidence first:
  1. a known external id (FEI id, or the source's own id) -> certain match
  2. an exact normalized name (or a known alias) with a compatible country -> match
  3. a fuzzy name match above `auto_merge_threshold` with the same country -> match, alias recorded
  4. otherwise a new entity is created; if a fuzzy candidate scored above
     `review_threshold`, the pair goes to identity_review_queue for a human.

Merges never delete rows: the merged entity keeps `merged_into_id`, so history and
attributions remain traceable.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import List, Optional, Tuple

from . import normalize as N

TABLES = {"rider": "riders", "horse": "horses"}


@dataclass
class Resolution:
    entity_id: int
    method: str  # external_id | exact | alias | fuzzy | created
    score: float = 1.0
    review_candidate: Optional[int] = None


@dataclass
class IdentityConfig:
    auto_merge_threshold: float = 0.95
    review_threshold: float = 0.85


def similarity(a: str, b: str) -> float:
    """Name similarity robust to word order ("john smith" vs "smith john")."""
    if not a or not b:
        return 0.0
    direct = SequenceMatcher(None, a, b).ratio()
    sorted_ = SequenceMatcher(None, N.token_sort_key(a), N.token_sort_key(b)).ratio()
    return max(direct, sorted_)


def canonical_id(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> int:
    table = TABLES[entity_type]
    seen = set()
    while True:
        row = conn.execute(f"SELECT merged_into_id FROM {table} WHERE id = ?", (entity_id,)).fetchone()
        if row is None or row["merged_into_id"] is None or entity_id in seen:
            return entity_id
        seen.add(entity_id)
        entity_id = row["merged_into_id"]


class IdentityResolver:
    def __init__(self, conn: sqlite3.Connection, config: Optional[IdentityConfig] = None):
        self.conn = conn
        self.config = config or IdentityConfig()

    # -- public -------------------------------------------------------------

    def resolve_rider(self, name: str, country: Optional[str], source_id: int,
                      fei_id: Optional[str] = None, source_ref: Optional[str] = None) -> Resolution:
        norm = N.normalize_person_name(name)
        country = N.normalize_country(country)
        return self._resolve("rider", norm, N.display_person_name(name), country, source_id, fei_id, source_ref)

    def resolve_horse(self, name: str, source_id: int, fei_id: Optional[str] = None,
                      source_ref: Optional[str] = None, birth_year: Optional[int] = None) -> Resolution:
        norm = N.normalize_horse_name(name)
        res = self._resolve("horse", norm, N.display_horse_name(name), None, source_id, fei_id, source_ref)
        if birth_year:
            self.conn.execute("UPDATE horses SET birth_year = COALESCE(birth_year, ?) WHERE id = ?",
                              (birth_year, res.entity_id))
        return res

    def merge(self, entity_type: str, duplicate_id: int, keep_id: int) -> None:
        """Fold `duplicate_id` into `keep_id`, re-pointing results and aliases."""
        table = TABLES[entity_type]
        keep_id = canonical_id(self.conn, entity_type, keep_id)
        duplicate_id = canonical_id(self.conn, entity_type, duplicate_id)
        if keep_id == duplicate_id:
            return
        col = f"{entity_type}_id"
        other = "horse_id" if entity_type == "rider" else "rider_id"
        dup_results = self.conn.execute(
            f"SELECT id, class_id, {other} AS other FROM results WHERE {col} = ?", (duplicate_id,)
        ).fetchall()
        for r in dup_results:
            clash = self.conn.execute(
                f"SELECT id FROM results WHERE class_id = ? AND {col} = ? AND {other} = ?",
                (r["class_id"], keep_id, r["other"]),
            ).fetchone()
            if clash:
                # The same result was recorded under both identities: keep one row and
                # carry the attributions across so no source is lost.
                self.conn.execute(
                    "INSERT OR IGNORE INTO result_attributions(result_id, source_id, raw_record_id, import_run_id, agrees)"
                    " SELECT ?, source_id, raw_record_id, import_run_id, agrees FROM result_attributions WHERE result_id = ?",
                    (clash["id"], r["id"]),
                )
                self.conn.execute("DELETE FROM result_attributions WHERE result_id = ?", (r["id"],))
                self.conn.execute("DELETE FROM results WHERE id = ?", (r["id"],))
            else:
                self.conn.execute(f"UPDATE results SET {col} = ? WHERE id = ?", (keep_id, r["id"]))
        self.conn.execute(
            "UPDATE OR IGNORE entity_aliases SET entity_id = ? WHERE entity_type = ? AND entity_id = ?",
            (keep_id, entity_type, duplicate_id),
        )
        self.conn.execute(
            "UPDATE OR IGNORE external_ids SET entity_id = ? WHERE entity_type = ? AND entity_id = ?",
            (keep_id, entity_type, duplicate_id),
        )
        dup = self.conn.execute(f"SELECT fei_id FROM {table} WHERE id = ?", (duplicate_id,)).fetchone()
        if dup and dup["fei_id"]:
            self.conn.execute(f"UPDATE {table} SET fei_id = NULL WHERE id = ?", (duplicate_id,))
            self.conn.execute(f"UPDATE {table} SET fei_id = COALESCE(fei_id, ?) WHERE id = ?", (dup["fei_id"], keep_id))
        self.conn.execute(f"UPDATE {table} SET merged_into_id = ? WHERE id = ?", (keep_id, duplicate_id))
        self.conn.execute(
            "UPDATE identity_review_queue SET status = 'merged', resolved_at = strftime('%Y-%m-%dT%H:%M:%SZ','now')"
            " WHERE entity_type = ? AND status = 'open' AND"
            " ((new_entity_id = ? AND candidate_entity_id = ?) OR (new_entity_id = ? AND candidate_entity_id = ?))",
            (entity_type, duplicate_id, keep_id, keep_id, duplicate_id),
        )

    def reject_review(self, review_id: int) -> None:
        self.conn.execute(
            "UPDATE identity_review_queue SET status = 'rejected', resolved_at = strftime('%Y-%m-%dT%H:%M:%SZ','now')"
            " WHERE id = ?",
            (review_id,),
        )

    # -- internals ----------------------------------------------------------

    def _resolve(self, entity_type: str, norm: str, display: str, country: Optional[str], source_id: int,
                 fei_id: Optional[str], source_ref: Optional[str]) -> Resolution:
        if not norm:
            raise ValueError(f"empty {entity_type} name")
        table = TABLES[entity_type]

        if fei_id:
            row = self.conn.execute(f"SELECT id FROM {table} WHERE fei_id = ?", (fei_id,)).fetchone()
            if row:
                eid = canonical_id(self.conn, entity_type, row["id"])
                self._remember(entity_type, eid, norm, country, source_id, source_ref)
                return Resolution(eid, "external_id")
        if source_ref:
            row = self.conn.execute(
                "SELECT entity_id FROM external_ids WHERE entity_type = ? AND source_id = ? AND external_id = ?",
                (entity_type, source_id, source_ref),
            ).fetchone()
            if row:
                eid = canonical_id(self.conn, entity_type, row["entity_id"])
                self._remember(entity_type, eid, norm, country, source_id, None, fei_id)
                return Resolution(eid, "external_id")

        exact = [e for e in self._exact_candidates(entity_type, norm, country) if self._fei_compatible(table, e, fei_id)]
        if len(exact) == 1:
            eid = exact[0]
            self._remember(entity_type, eid, norm, country, source_id, source_ref, fei_id)
            return Resolution(eid, "exact")

        best_id, best_score = self._best_fuzzy(entity_type, norm, country)
        if best_id is not None and not self._fei_compatible(table, best_id, fei_id):
            best_id, best_score = None, 0.0
        if best_id is not None and best_score >= self.config.auto_merge_threshold and not exact:
            self._remember(entity_type, best_id, norm, country, source_id, source_ref, fei_id)
            return Resolution(best_id, "fuzzy", best_score)

        new_id = self._create(entity_type, display, norm, country, fei_id)
        self._remember(entity_type, new_id, norm, country, source_id, source_ref)
        review = None
        # Several exact homonyms (e.g. same name, unknown country) are ambiguous by definition.
        candidates: List[Tuple[int, float, str]] = [(e, 1.0, "ambiguous exact name") for e in exact]
        if best_id is not None and best_score >= self.config.review_threshold:
            candidates.append((best_id, best_score, "similar name"))
        for cand, score, reason in candidates:
            self.conn.execute(
                "INSERT OR IGNORE INTO identity_review_queue(entity_type, new_entity_id, candidate_entity_id, score, reason)"
                " VALUES (?,?,?,?,?)",
                (entity_type, new_id, cand, round(score, 4), reason),
            )
            review = review or cand
        return Resolution(new_id, "created", best_score if best_id else 0.0, review)

    def _fei_compatible(self, table: str, entity_id: int, fei_id: Optional[str]) -> bool:
        """Two different FEI ids mean two different animals/people, whatever the names say."""
        if not fei_id:
            return True
        row = self.conn.execute(f"SELECT fei_id FROM {table} WHERE id = ?", (entity_id,)).fetchone()
        return row is None or row["fei_id"] in (None, fei_id)

    def _exact_candidates(self, entity_type: str, norm: str, country: Optional[str]) -> List[int]:
        rows = self.conn.execute(
            "SELECT DISTINCT entity_id, country FROM entity_aliases WHERE entity_type = ? AND alias_normalized = ?",
            (entity_type, norm),
        ).fetchall()
        ids = {}
        for r in rows:
            eid = canonical_id(self.conn, entity_type, r["entity_id"])
            if entity_type == "rider" and country and r["country"] and r["country"] != country:
                continue
            ids[eid] = True
        if entity_type == "rider" and country:
            # Prefer riders whose recorded country agrees over country-less aliases.
            agreeing = [
                e for e in ids
                if self.conn.execute("SELECT country FROM riders WHERE id = ?", (e,)).fetchone()["country"] in (country, None)
            ]
            return agreeing
        return list(ids)

    def _best_fuzzy(self, entity_type: str, norm: str, country: Optional[str]) -> Tuple[Optional[int], float]:
        table = TABLES[entity_type]
        # Cheap prefilter on the first letter of any token keeps this tractable for large tables.
        initials = {t[0] for t in norm.split() if t}
        rows = self.conn.execute(
            f"SELECT id, normalized_name{', country' if entity_type == 'rider' else ''} FROM {table}"
            " WHERE merged_into_id IS NULL"
        ).fetchall()
        best_id, best = None, 0.0
        for r in rows:
            if entity_type == "rider" and country and r["country"] and r["country"] != country:
                continue
            cand = r["normalized_name"]
            if not initials & {t[0] for t in cand.split() if t}:
                continue
            score = similarity(norm, cand)
            if score > best:
                best_id, best = r["id"], score
        return best_id, best

    def _create(self, entity_type: str, display: str, norm: str, country: Optional[str], fei_id: Optional[str]) -> int:
        if entity_type == "rider":
            cur = self.conn.execute(
                "INSERT INTO riders(display_name, normalized_name, country, fei_id) VALUES (?,?,?,?)",
                (display, norm, country, fei_id),
            )
        else:
            cur = self.conn.execute(
                "INSERT INTO horses(display_name, normalized_name, fei_id) VALUES (?,?,?)", (display, norm, fei_id)
            )
        return cur.lastrowid

    def _remember(self, entity_type: str, eid: int, norm: str, country: Optional[str], source_id: int,
                  source_ref: Optional[str], fei_id: Optional[str] = None) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO entity_aliases(entity_type, entity_id, alias_normalized, country, source_id)"
            " VALUES (?,?,?,?,?)",
            (entity_type, eid, norm, country or "", source_id),
        )
        if source_ref:
            self.conn.execute(
                "INSERT OR IGNORE INTO external_ids(entity_type, entity_id, source_id, external_id) VALUES (?,?,?,?)",
                (entity_type, eid, source_id, source_ref),
            )
        table = TABLES[entity_type]
        if fei_id:
            taken = self.conn.execute(f"SELECT id FROM {table} WHERE fei_id = ?", (fei_id,)).fetchone()
            if not taken:
                self.conn.execute(f"UPDATE {table} SET fei_id = ? WHERE id = ? AND fei_id IS NULL", (fei_id, eid))
        if entity_type == "rider" and country:
            self.conn.execute("UPDATE riders SET country = ? WHERE id = ? AND country IS NULL", (country, eid))
