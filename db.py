"""SQLite persistence, scoring, winner calculation, superlatives, and word-cloud aggregation."""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

DEFAULT_CATEGORIES = ["Inventiveness", "Taste", "Presentation"]
VALID_THEMES = {"speakeasy", "neon", "tiki"}

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "bit", "but", "by", "cocktail",
    "drink", "for", "from", "had", "has", "have", "i", "in", "into", "is", "it",
    "its", "just", "like", "little", "lot", "maybe", "me", "more", "most", "much",
    "my", "nice", "not", "of", "on", "one", "or", "out", "quite", "really", "so",
    "some", "super", "that", "the", "their", "them", "then", "there", "these",
    "they", "this", "to", "too", "very", "was", "we", "were", "what", "when",
    "which", "who", "will", "with", "would", "you", "your",
}

_TOKEN_RE = re.compile(r"[a-zA-Z0-9']+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def extract_word_cloud(notes_list: List[str], limit: int = 24) -> List[Dict[str, Any]]:
    """Tokenise free-text tasting notes into ranked word-cloud entries."""
    counts: Counter[str] = Counter()
    for note in notes_list:
        for raw in _TOKEN_RE.findall(note.lower()):
            word = raw.strip("'")
            if len(word) < 2 or word in STOPWORDS or word.isdigit():
                continue
            counts[word] += 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [{"word": w, "count": c} for w, c in ranked]


class Database:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    sort_order INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS cocktails (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    maker TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    has_alcohol INTEGER NOT NULL DEFAULT 1,
                    image_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS votes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cocktail_id INTEGER NOT NULL REFERENCES cocktails(id) ON DELETE CASCADE,
                    voter_token TEXT NOT NULL,
                    voter_name TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE(cocktail_id, voter_token)
                );

                CREATE TABLE IF NOT EXISTS vote_scores (
                    vote_id INTEGER NOT NULL REFERENCES votes(id) ON DELETE CASCADE,
                    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                    score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 5),
                    PRIMARY KEY (vote_id, category_id)
                );

                CREATE TABLE IF NOT EXISTS crowns (
                    voter_token TEXT PRIMARY KEY,
                    cocktail_id INTEGER NOT NULL REFERENCES cocktails(id) ON DELETE CASCADE,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(cocktails)").fetchall()
            }
            if "has_alcohol" not in cols:
                conn.execute(
                    "ALTER TABLE cocktails ADD COLUMN has_alcohol INTEGER NOT NULL DEFAULT 1"
                )

            defaults = {
                "title": "Home Cocktail Competition",
                "voting_open": "1",
                "guest_submissions": "1",
                "tv_mode": "tasting",
                "tv_theme": "speakeasy",
                "reveal_step": "4",
                "tunnel_url": "",
                "seeded_categories": "0",
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (k, v),
                )

            seeded = conn.execute(
                "SELECT value FROM settings WHERE key = 'seeded_categories'"
            ).fetchone()["value"]
            cat_count = conn.execute("SELECT COUNT(*) AS c FROM categories").fetchone()["c"]
            if seeded != "1" and cat_count == 0:
                for idx, name in enumerate(DEFAULT_CATEGORIES, start=1):
                    conn.execute(
                        "INSERT INTO categories (name, sort_order) VALUES (?, ?)",
                        (name, idx),
                    )
                conn.execute(
                    "UPDATE settings SET value = '1' WHERE key = 'seeded_categories'"
                )

    # ── Settings ─────────────────────────────────────────────────────────────

    def get_settings(self) -> Dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        raw = {r["key"]: r["value"] for r in rows}
        theme = raw.get("tv_theme", "speakeasy")
        if theme not in VALID_THEMES:
            theme = "speakeasy"
        try:
            reveal_step = max(1, min(4, int(raw.get("reveal_step", "4"))))
        except ValueError:
            reveal_step = 4
        return {
            "title": raw.get("title", "Home Cocktail Competition"),
            "voting_open": raw.get("voting_open", "1") == "1",
            "guest_submissions": raw.get("guest_submissions", "1") == "1",
            "tv_mode": raw.get("tv_mode", "tasting"),
            "tv_theme": theme,
            "reveal_step": reveal_step,
            "tunnel_url": raw.get("tunnel_url", ""),
        }

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {"title", "voting_open", "guest_submissions", "tv_mode", "tv_theme", "reveal_step", "tunnel_url"}
        with self.connect() as conn:
            for key, val in patch.items():
                if key not in allowed:
                    continue
                if key in ("voting_open", "guest_submissions"):
                    sval = "1" if bool(val) else "0"
                elif key == "tv_mode":
                    sval = "reveal" if val == "reveal" else "tasting"
                elif key == "tv_theme":
                    sval = val if val in VALID_THEMES else "speakeasy"
                elif key == "reveal_step":
                    sval = str(max(1, min(4, int(val))))
                else:
                    sval = str(val).strip()
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, sval),
                )
        return self.get_settings()

    # ── Categories ───────────────────────────────────────────────────────────

    def list_categories(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, name, sort_order FROM categories ORDER BY sort_order ASC, id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def add_category(self, name: str) -> Dict[str, Any]:
        clean = name.strip()
        if not clean:
            raise ValueError("Category name cannot be empty.")
        with self.connect() as conn:
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) AS m FROM categories"
            ).fetchone()["m"]
            cur = conn.execute(
                "INSERT INTO categories (name, sort_order) VALUES (?, ?)",
                (clean, max_order + 1),
            )
            row = conn.execute(
                "SELECT id, name, sort_order FROM categories WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        return dict(row)

    def update_category(self, category_id: int, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, name, sort_order FROM categories WHERE id = ?",
                (category_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"Category {category_id} not found.")
            name = str(patch.get("name", row["name"])).strip()
            if not name:
                raise ValueError("Category name cannot be empty.")
            sort_order = int(patch.get("sort_order", row["sort_order"]))
            conn.execute(
                "UPDATE categories SET name = ?, sort_order = ? WHERE id = ?",
                (name, sort_order, category_id),
            )
            updated = conn.execute(
                "SELECT id, name, sort_order FROM categories WHERE id = ?",
                (category_id,),
            ).fetchone()
        return dict(updated)

    def delete_category(self, category_id: int) -> None:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
            if cur.rowcount == 0:
                raise KeyError(f"Category {category_id} not found.")

    # ── Cocktails ────────────────────────────────────────────────────────────

    @staticmethod
    def _parse_bool(val: Any, default: bool = True) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            s = val.strip().lower()
            if s in {"0", "false", "no", "off", ""}:
                return False
            if s in {"1", "true", "yes", "on"}:
                return True
        return default

    def list_cocktails(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT c.id, c.name, c.maker, c.description, c.has_alcohol, c.created_at,
                       COUNT(v.id) AS vote_count
                FROM cocktails c
                LEFT JOIN votes v ON v.cocktail_id = c.id
                GROUP BY c.id
                ORDER BY c.id ASC
                """
            ).fetchall()
            note_rows = conn.execute(
                "SELECT cocktail_id, notes FROM votes WHERE TRIM(notes) != '' ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            crown_rows = conn.execute(
                "SELECT cocktail_id, COUNT(*) AS cnt FROM crowns GROUP BY cocktail_id"
            ).fetchall()
            score_rows = conn.execute(
                """
                SELECT v.cocktail_id, AVG(vs.score) AS avg_score
                FROM votes v
                JOIN vote_scores vs ON vs.vote_id = v.id
                GROUP BY v.cocktail_id
                """
            ).fetchall()

        notes_map: Dict[int, List[str]] = {}
        for nr in note_rows:
            notes_map.setdefault(nr["cocktail_id"], []).append(nr["notes"])

        crowns_map: Dict[int, int] = {cr["cocktail_id"]: int(cr["cnt"]) for cr in crown_rows}
        avg_map: Dict[int, float] = {
            sr["cocktail_id"]: round(float(sr["avg_score"]), 2)
            for sr in score_rows
            if sr["avg_score"] is not None
        }

        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["has_alcohol"] = bool(item.get("has_alcohol", 1))
            item["recent_notes"] = notes_map.get(item["id"], [])[:5]
            item["crown_count"] = crowns_map.get(item["id"], 0)
            item["overall_average"] = avg_map.get(item["id"])
            out.append(item)
        return out

    def add_cocktail(
        self,
        name: str,
        maker: str,
        description: str = "",
        has_alcohol: Any = True,
    ) -> Dict[str, Any]:
        clean_name = name.strip()
        clean_maker = maker.strip()
        if not clean_name or not clean_maker:
            raise ValueError("Cocktail name and maker are required.")
        alc_int = 1 if self._parse_bool(has_alcohol, default=True) else 0
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO cocktails (name, maker, description, has_alcohol, image_path, created_at) "
                "VALUES (?, ?, ?, ?, '', ?)",
                (clean_name, clean_maker, description.strip(), alc_int, _now_iso()),
            )
            row = conn.execute(
                "SELECT id, name, maker, description, has_alcohol, created_at FROM cocktails WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        res = dict(row)
        res["has_alcohol"] = bool(res["has_alcohol"])
        res["vote_count"] = 0
        res["recent_notes"] = []
        return res

    def update_cocktail(self, cocktail_id: int, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM cocktails WHERE id = ?", (cocktail_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Cocktail {cocktail_id} not found.")
            name = str(patch.get("name", row["name"])).strip()
            maker = str(patch.get("maker", row["maker"])).strip()
            if not name or not maker:
                raise ValueError("Cocktail name and maker are required.")
            description = str(patch.get("description", row["description"])).strip()
            if "has_alcohol" in patch:
                has_alcohol = 1 if self._parse_bool(patch["has_alcohol"], default=True) else 0
            else:
                has_alcohol = int(row["has_alcohol"])
            conn.execute(
                "UPDATE cocktails SET name = ?, maker = ?, description = ?, has_alcohol = ? WHERE id = ?",
                (name, maker, description, has_alcohol, cocktail_id),
            )
            updated = conn.execute(
                "SELECT id, name, maker, description, has_alcohol, created_at FROM cocktails WHERE id = ?",
                (cocktail_id,),
            ).fetchone()
        res = dict(updated)
        res["has_alcohol"] = bool(res["has_alcohol"])
        return res

    def delete_cocktail(self, cocktail_id: int) -> None:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM cocktails WHERE id = ?", (cocktail_id,))
            if cur.rowcount == 0:
                raise KeyError(f"Cocktail {cocktail_id} not found.")

    # ── Votes ────────────────────────────────────────────────────────────────

    def submit_vote(
        self,
        cocktail_id: int,
        voter_token: str,
        scores: Dict[str, int],
        voter_name: str = "",
        notes: str = "",
    ) -> Dict[str, Any]:
        token = voter_token.strip()
        if not token:
            raise ValueError("Missing voter_token.")

        clean_voter_name = voter_name.strip()
        if not clean_voter_name:
            raise ValueError("Your name is required to vote.")

        settings = self.get_settings()
        if not settings["voting_open"]:
            raise PermissionError("Voting is currently closed.")

        categories = self.list_categories()
        if not categories:
            raise ValueError("No voting categories are configured.")

        normalized_scores: Dict[int, int] = {}
        for cat in categories:
            cid = cat["id"]
            raw_val = scores.get(str(cid), scores.get(cid))  # type: ignore[arg-type]
            if raw_val is None:
                raise ValueError(f"Missing score for category '{cat['name']}'.")
            val = int(raw_val)
            if val < 1 or val > 5:
                raise ValueError(f"Score for '{cat['name']}' must be between 1 and 5.")
            normalized_scores[cid] = val

        with self.connect() as conn:
            cocktail = conn.execute(
                "SELECT id, maker FROM cocktails WHERE id = ?", (cocktail_id,)
            ).fetchone()
            if not cocktail:
                raise KeyError(f"Cocktail {cocktail_id} not found.")
            if cocktail["maker"].strip().casefold() == clean_voter_name.casefold():
                raise PermissionError("You cannot vote for your own cocktail.")

            now = _now_iso()
            conn.execute(
                """
                INSERT INTO votes (cocktail_id, voter_token, voter_name, notes, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cocktail_id, voter_token) DO UPDATE SET
                    voter_name = excluded.voter_name,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (cocktail_id, token, clean_voter_name, notes.strip(), now),
            )
            vote_id = conn.execute(
                "SELECT id FROM votes WHERE cocktail_id = ? AND voter_token = ?",
                (cocktail_id, token),
            ).fetchone()["id"]

            conn.execute("DELETE FROM vote_scores WHERE vote_id = ?", (vote_id,))
            for cid, score in normalized_scores.items():
                conn.execute(
                    "INSERT INTO vote_scores (vote_id, category_id, score) VALUES (?, ?, ?)",
                    (vote_id, cid, score),
                )

        return {"vote_id": vote_id, "cocktail_id": cocktail_id, "scores": normalized_scores}

    def get_voter_votes(self, voter_token: str) -> Dict[int, Dict[str, Any]]:
        token = voter_token.strip()
        if not token:
            return {}
        with self.connect() as conn:
            votes = conn.execute(
                "SELECT id, cocktail_id, voter_name, notes, updated_at FROM votes WHERE voter_token = ?",
                (token,),
            ).fetchall()
            out: Dict[int, Dict[str, Any]] = {}
            for v in votes:
                score_rows = conn.execute(
                    "SELECT category_id, score FROM vote_scores WHERE vote_id = ?",
                    (v["id"],),
                ).fetchall()
                out[v["cocktail_id"]] = {
                    "voter_name": v["voter_name"],
                    "notes": v["notes"],
                    "updated_at": v["updated_at"],
                    "scores": {str(sr["category_id"]): sr["score"] for sr in score_rows},
                }
        return out

    def set_crown(self, voter_token: str, cocktail_id: int, voter_name: str = "") -> Dict[str, Any]:
        token = voter_token.strip()
        if not token:
            raise ValueError("Missing voter_token.")
        clean_voter_name = voter_name.strip()
        if not clean_voter_name:
            raise ValueError("Your name is required to vote.")
        settings = self.get_settings()
        if not settings["voting_open"]:
            raise PermissionError("Voting is currently closed.")
        with self.connect() as conn:
            cocktail = conn.execute(
                "SELECT id, maker FROM cocktails WHERE id = ?", (cocktail_id,)
            ).fetchone()
            if not cocktail:
                raise KeyError(f"Cocktail {cocktail_id} not found.")
            if cocktail["maker"].strip().casefold() == clean_voter_name.casefold():
                raise PermissionError("You cannot crown your own cocktail.")
            conn.execute(
                """
                INSERT INTO crowns (voter_token, cocktail_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(voter_token) DO UPDATE SET
                    cocktail_id = excluded.cocktail_id,
                    updated_at = excluded.updated_at
                """,
                (token, cocktail_id, _now_iso()),
            )
        return {"cocktail_id": cocktail_id}

    def get_voter_crown(self, voter_token: str) -> Optional[int]:
        token = voter_token.strip()
        if not token:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT cocktail_id FROM crowns WHERE voter_token = ?", (token,)
            ).fetchone()
        return int(row["cocktail_id"]) if row else None

    def get_recent_activity(self, limit: int = 12) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT v.id, v.voter_name, v.notes, v.updated_at, c.name AS cocktail_name
                FROM votes v
                JOIN cocktails c ON c.id = v.cocktail_id
                ORDER BY v.updated_at DESC, v.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "voter_name": r["voter_name"] or "A guest",
                "cocktail_name": r["cocktail_name"],
                "notes": r["notes"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def reset_votes(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM vote_scores")
            conn.execute("DELETE FROM votes")

    # ── Results & State ──────────────────────────────────────────────────────

    def compute_results(self) -> Dict[str, Any]:
        categories = self.list_categories()
        cocktails = self.list_cocktails()

        with self.connect() as conn:
            score_rows = conn.execute(
                """
                SELECT v.cocktail_id, vs.category_id, AVG(vs.score) AS avg_score, COUNT(vs.score) AS n
                FROM votes v
                JOIN vote_scores vs ON vs.vote_id = v.id
                GROUP BY v.cocktail_id, vs.category_id
                """
            ).fetchall()
            per_vote_rows = conn.execute(
                """
                SELECT v.cocktail_id, v.id AS vote_id, AVG(vs.score) AS vote_avg
                FROM votes v
                JOIN vote_scores vs ON vs.vote_id = v.id
                GROUP BY v.id
                """
            ).fetchall()
            note_rows = conn.execute(
                "SELECT cocktail_id, notes FROM votes WHERE TRIM(notes) != '' ORDER BY id ASC"
            ).fetchall()

        cat_avg_map: Dict[int, Dict[str, Optional[float]]] = {
            c["id"]: {str(cat["id"]): None for cat in categories} for c in cocktails
        }
        all_scores_by_cocktail: Dict[int, List[float]] = {c["id"]: [] for c in cocktails}

        for r in score_rows:
            cid = r["cocktail_id"]
            cat_id = str(r["category_id"])
            if cid in cat_avg_map and cat_id in cat_avg_map[cid]:
                avg_val = round(float(r["avg_score"]), 2)
                cat_avg_map[cid][cat_id] = avg_val
                all_scores_by_cocktail[cid].extend([float(r["avg_score"])] * int(r["n"]))

        vote_avgs_by_cocktail: Dict[int, List[float]] = {c["id"]: [] for c in cocktails}
        for pvr in per_vote_rows:
            if pvr["cocktail_id"] in vote_avgs_by_cocktail:
                vote_avgs_by_cocktail[pvr["cocktail_id"]].append(float(pvr["vote_avg"]))

        notes_by_cocktail: Dict[int, List[str]] = {c["id"]: [] for c in cocktails}
        for nr in note_rows:
            if nr["cocktail_id"] in notes_by_cocktail:
                notes_by_cocktail[nr["cocktail_id"]].append(nr["notes"])

        leaderboard: List[Dict[str, Any]] = []
        for c in cocktails:
            cid = c["id"]
            raw_scores = all_scores_by_cocktail[cid]
            overall = round(sum(raw_scores) / len(raw_scores), 2) if raw_scores else None
            v_avgs = vote_avgs_by_cocktail[cid]
            spread = 0.0
            min_vote = None
            if len(v_avgs) >= 2:
                mean_v = sum(v_avgs) / len(v_avgs)
                spread = math.sqrt(sum((x - mean_v) ** 2 for x in v_avgs) / len(v_avgs))
                min_vote = min(v_avgs)
            elif len(v_avgs) == 1:
                min_vote = v_avgs[0]
            leaderboard.append(
                {
                    **c,
                    "overall_average": overall,
                    "category_averages": cat_avg_map[cid],
                    "word_cloud": extract_word_cloud(notes_by_cocktail[cid]),
                    "notes": notes_by_cocktail[cid],
                    "_spread": round(spread, 3),
                    "_min_vote": round(min_vote, 2) if min_vote is not None else None,
                }
            )

        ranked = sorted(
            [item for item in leaderboard if item["overall_average"] is not None],
            key=lambda x: (-x["overall_average"], -x["vote_count"], x["name"].lower()),
        )

        category_winners: List[Dict[str, Any]] = []
        for cat in categories:
            cat_key = str(cat["id"])
            contenders = [
                item for item in leaderboard
                if item["category_averages"].get(cat_key) is not None
            ]
            if not contenders:
                category_winners.append(
                    {"category_id": cat["id"], "category_name": cat["name"], "score": None, "winners": []}
                )
                continue
            top_score = max(item["category_averages"][cat_key] for item in contenders)
            winners = [
                {"id": item["id"], "name": item["name"], "maker": item["maker"]}
                for item in contenders
                if item["category_averages"][cat_key] == top_score
            ]
            category_winners.append(
                {
                    "category_id": cat["id"],
                    "category_name": cat["name"],
                    "score": top_score,
                    "winners": winners,
                }
            )

        overall_winners: List[Dict[str, Any]] = []
        if ranked:
            top_overall = ranked[0]["overall_average"]
            overall_winners = [item for item in ranked if item["overall_average"] == top_overall]

        # Cheeky superlatives
        superlatives: List[Dict[str, Any]] = []
        multi_vote = [item for item in leaderboard if item["vote_count"] >= 2]
        if multi_vote:
            polar = max(multi_vote, key=lambda x: (x["_spread"], x["vote_count"]))
            if polar["_spread"] > 0:
                superlatives.append({
                    "award": "Most Divisive",
                    "cocktail_name": polar["name"],
                    "maker": polar["maker"],
                    "detail": f"Score spread ±{polar['_spread']:.2f}",
                })
            pleaser = max(multi_vote, key=lambda x: (x["_min_vote"] or 0.0, x["overall_average"] or 0.0))
            superlatives.append({
                "award": "Crowd Pleaser",
                "cocktail_name": pleaser["name"],
                "maker": pleaser["maker"],
                "detail": f"Lowest rating: {pleaser['_min_vote']:.2f} / 5",
            })

        crowned = [item for item in leaderboard if item.get("crown_count", 0) > 0]
        if crowned:
            king = max(crowned, key=lambda x: (x["crown_count"], x["overall_average"] or 0.0))
            n_c = king["crown_count"]
            superlatives.append({
                "award": "People's Crown",
                "cocktail_name": king["name"],
                "maker": king["maker"],
                "detail": f"{n_c} {('crown' if n_c == 1 else 'crowns')}",
            })

        return {
            "leaderboard": ranked,
            "all_cocktails": leaderboard,
            "overall_winners": overall_winners,
            "category_winners": category_winners,
            "superlatives": superlatives,
        }

    def get_public_state(self, include_results: bool = False) -> Dict[str, Any]:
        settings = self.get_settings()
        categories = self.list_categories()
        cocktails = self.list_cocktails()
        total_votes = sum(c["vote_count"] for c in cocktails)
        with self.connect() as conn:
            total_voters = int(
                conn.execute(
                    """
                    SELECT COUNT(DISTINCT voter_token) AS cnt FROM (
                        SELECT voter_token FROM votes
                        UNION
                        SELECT voter_token FROM crowns
                    )
                    """
                ).fetchone()["cnt"]
            )
        state: Dict[str, Any] = {
            "settings": settings,
            "categories": categories,
            "cocktails": cocktails,
            "total_votes": total_votes,
            "total_voters": total_voters,
            "recent_activity": self.get_recent_activity(),
        }
        if include_results or settings["tv_mode"] == "reveal":
            state["results"] = self.compute_results()
        return state
