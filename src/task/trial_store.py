"""
trial_store.py

SQLite-backed trial run storage for parameter modification scenarios.
DB file: tasks/trial_runs.db (per-task or shared)

Tables:
  trial_runs(id TEXT PK, task_id TEXT, name TEXT, created_at TEXT, status TEXT)
  trial_params(trial_id TEXT, indicator_id TEXT, old_values_json TEXT, new_values_json TEXT)
  trial_results(trial_id TEXT, indicator_id TEXT, values_json TEXT)
  trial_diffs(trial_id TEXT, indicator_id TEXT, sheet TEXT, row INT, delta REAL, delta_pct REAL, depth INT)
"""

import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional


class TrialStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS trial_runs (
                    id         TEXT PRIMARY KEY,
                    task_id    TEXT NOT NULL,
                    name       TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status     TEXT DEFAULT 'completed'
                );
                CREATE INDEX IF NOT EXISTS idx_trial_task ON trial_runs(task_id);
                CREATE INDEX IF NOT EXISTS idx_trial_created ON trial_runs(created_at);

                CREATE TABLE IF NOT EXISTS trial_params (
                    trial_id      TEXT NOT NULL,
                    indicator_id  TEXT NOT NULL,
                    old_values_json TEXT,
                    new_values_json TEXT NOT NULL,
                    PRIMARY KEY (trial_id, indicator_id),
                    FOREIGN KEY (trial_id) REFERENCES trial_runs(id)
                );

                CREATE TABLE IF NOT EXISTS trial_results (
                    trial_id      TEXT NOT NULL,
                    indicator_id  TEXT NOT NULL,
                    values_json   TEXT NOT NULL,
                    PRIMARY KEY (trial_id, indicator_id),
                    FOREIGN KEY (trial_id) REFERENCES trial_runs(id)
                );

                CREATE TABLE IF NOT EXISTS trial_diffs (
                    trial_id      TEXT NOT NULL,
                    indicator_id  TEXT NOT NULL,
                    sheet         TEXT,
                    row           INTEGER,
                    old_val       REAL,
                    new_val       REAL,
                    delta         REAL,
                    delta_pct     REAL,
                    depth         INTEGER,
                    PRIMARY KEY (trial_id, indicator_id),
                    FOREIGN KEY (trial_id) REFERENCES trial_runs(id)
                );
                CREATE INDEX IF NOT EXISTS idx_diff_trial ON trial_diffs(trial_id);

                CREATE TABLE IF NOT EXISTS task_snapshots (
                    task_id       TEXT PRIMARY KEY,
                    snapshot_json TEXT NOT NULL,
                    created_at    TEXT NOT NULL
                );
            """)

    # ── Trial Runs ──────────────────────────────────────────────────────────────

    def create_trial(
        self,
        task_id: str,
        name: Optional[str] = None,
    ) -> str:
        """Create a new trial run and return its id."""
        trial_id = str(uuid.uuid4())
        now = datetime.now().isoformat(timespec="seconds")
        if name is None:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M")
            name = f"试算 {ts}"
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO trial_runs(id, task_id, name, created_at, status) VALUES (?,?,?,?,?)",
                (trial_id, task_id, name, now, "completed"),
            )
        return trial_id

    def get_trials(self, task_id: str) -> list[dict]:
        """Return all trials for a task, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, created_at, status FROM trial_runs "
                "WHERE task_id=? ORDER BY created_at DESC",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_trial(self, trial_id: str) -> Optional[dict]:
        """Return a single trial run."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, task_id, name, created_at, status FROM trial_runs WHERE id=?",
                (trial_id,),
            ).fetchone()
        return dict(row) if row else None

    def update_trial_name(self, trial_id: str, name: str):
        """Update the trial name."""
        with self._connect() as conn:
            conn.execute("UPDATE trial_runs SET name=? WHERE id=?", (name, trial_id))

    def delete_trial(self, trial_id: str):
        """Delete a trial and all associated data."""
        with self._connect() as conn:
            conn.execute("DELETE FROM trial_diffs WHERE trial_id=?", (trial_id,))
            conn.execute("DELETE FROM trial_results WHERE trial_id=?", (trial_id,))
            conn.execute("DELETE FROM trial_params WHERE trial_id=?", (trial_id,))
            conn.execute("DELETE FROM trial_runs WHERE id=?", (trial_id,))

    def trial_count(self, task_id: str) -> int:
        """Return the number of trials for a task."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM trial_runs WHERE task_id=?", (task_id,)
            ).fetchone()
        return row["cnt"] if row else 0

    # ── Trial Params ─────────────────────────────────────────────────────────────

    def save_params(self, trial_id: str, params: list[dict]):
        """
        Save modified parameters for a trial.
        params: [{"indicator_id": "...", "old_values": [...], "new_values": [...]}]
        """
        with self._connect() as conn:
            for p in params:
                conn.execute(
                    "INSERT OR REPLACE INTO trial_params(trial_id, indicator_id, old_values_json, new_values_json) "
                    "VALUES (?,?,?,?)",
                    (
                        trial_id,
                        p["indicator_id"],
                        json.dumps(p.get("old_values", []), ensure_ascii=False),
                        json.dumps(p["new_values"], ensure_ascii=False),
                    ),
                )

    def get_params(self, trial_id: str) -> list[dict]:
        """Return all modified parameters for a trial."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT indicator_id, old_values_json, new_values_json FROM trial_params WHERE trial_id=?",
                (trial_id,),
            ).fetchall()
        result = []
        for r in rows:
            result.append({
                "indicator_id": r["indicator_id"],
                "old_values": json.loads(r["old_values_json"] or "[]"),
                "new_values": json.loads(r["new_values_json"]),
            })
        return result

    # ── Trial Results ────────────────────────────────────────────────────────────

    def save_results(self, trial_id: str, results: dict[str, list]):
        """
        Save recalculated indicator values for a trial.
        results: {indicator_id: [value_year1, value_year2, ...]}
        """
        with self._connect() as conn:
            for ind_id, values in results.items():
                conn.execute(
                    "INSERT OR REPLACE INTO trial_results(trial_id, indicator_id, values_json) VALUES (?,?,?)",
                    (trial_id, ind_id, json.dumps(values, ensure_ascii=False)),
                )

    def get_results(self, trial_id: str) -> dict[str, list]:
        """Return all recalculated values for a trial."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT indicator_id, values_json FROM trial_results WHERE trial_id=?",
                (trial_id,),
            ).fetchall()
        result = {}
        for r in rows:
            result[r["indicator_id"]] = json.loads(r["values_json"])
        return result

    def get_result_for_indicator(self, trial_id: str, indicator_id: str) -> Optional[list]:
        """Return recalculated values for a single indicator."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT values_json FROM trial_results WHERE trial_id=? AND indicator_id=?",
                (trial_id, indicator_id),
            ).fetchone()
        if row:
            return json.loads(row["values_json"])
        return None

    # ── Trial Diffs ──────────────────────────────────────────────────────────────

    def save_diffs(self, trial_id: str, diffs: list[dict]):
        """
        Save difference report for a trial.
        diffs: [{"indicator_id", "sheet", "row", "old_val", "new_val", "delta", "delta_pct", "depth"}]
        """
        with self._connect() as conn:
            for d in diffs:
                conn.execute(
                    "INSERT OR REPLACE INTO trial_diffs("
                    "trial_id, indicator_id, sheet, row, old_val, new_val, delta, delta_pct, depth"
                    ") VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        trial_id,
                        d["indicator_id"],
                        d.get("sheet", ""),
                        d.get("row", 0),
                        d.get("old_val"),
                        d.get("new_val"),
                        d.get("delta"),
                        d.get("delta_pct"),
                        d.get("depth", -1),
                    ),
                )

    def get_diffs(self, trial_id: str) -> list[dict]:
        """Return all diffs for a trial, sorted by Excel row."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT indicator_id, sheet, row, old_val, new_val, delta, delta_pct, depth "
                "FROM trial_diffs WHERE trial_id=? ORDER BY sheet, row",
                (trial_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_diffs_by_sheet(self, trial_id: str) -> dict[str, list[dict]]:
        """Return diffs grouped by sheet."""
        diffs = self.get_diffs(trial_id)
        groups: dict[str, list] = {}
        for d in diffs:
            sheet = d.get("sheet") or "未分类"
            groups.setdefault(sheet, []).append(d)
        return groups

    # ── Comparison ────────────────────────────────────────────────────────────────

    def compare_trials(self, trial_ids: list[str], indicator_ids: Optional[list[str]] = None) -> list[dict]:
        """
        Compare multiple trials for given indicators.
        Returns: [{indicator_id, sheet, row, trial_id: {old_val, new_val, delta, delta_pct}}]
        """
        if not trial_ids:
            return []

        with self._connect() as conn:
            if indicator_ids:
                placeholders = ",".join("?" for _ in indicator_ids)
                rows = conn.execute(
                    f"SELECT trial_id, indicator_id, sheet, row, old_val, new_val, delta, delta_pct, depth "
                    f"FROM trial_diffs WHERE trial_id IN ({','.join('?'*len(trial_ids))}) "
                    f"AND indicator_id IN ({placeholders}) "
                    f"ORDER BY sheet, row",
                    trial_ids + indicator_ids,
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT trial_id, indicator_id, sheet, row, old_val, new_val, delta, delta_pct, depth "
                    f"FROM trial_diffs WHERE trial_id IN ({','.join('?'*len(trial_ids))}) "
                    f"ORDER BY sheet, row",
                    trial_ids,
                ).fetchall()

        grouped: dict[str, dict] = {}
        for r in rows:
            ind_id = r["indicator_id"]
            if ind_id not in grouped:
                grouped[ind_id] = {
                    "indicator_id": ind_id,
                    "sheet": r["sheet"],
                    "row": r["row"],
                    "trials": {},
                }
            grouped[ind_id]["trials"][r["trial_id"]] = {
                "old_val": r["old_val"],
                "new_val": r["new_val"],
                "delta": r["delta"],
                "delta_pct": r["delta_pct"],
                "depth": r["depth"],
            }

        result = list(grouped.values())
        result.sort(key=lambda x: (x.get("sheet", ""), x.get("row", 0)))
        return result

    def get_comparison_by_sheet(self, trial_ids: list[str]) -> dict[str, list[dict]]:
        """Return comparison results grouped by sheet."""
        comparison = self.compare_trials(trial_ids)
        groups: dict[str, list] = {}
        for c in comparison:
            sheet = c.get("sheet") or "未分类"
            groups.setdefault(sheet, []).append(c)
        return groups

    # ── Task Snapshot (original values backup) ───────────────────────────────────

    def save_snapshot(self, task_id: str, snapshot: dict[str, list]):
        """Save original values snapshot for a task."""
        now = datetime.now().isoformat(timespec="seconds")
        snapshot_json = json.dumps(snapshot, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO task_snapshots(task_id, snapshot_json, created_at) VALUES (?,?,?)",
                (task_id, snapshot_json, now),
            )

    def get_snapshot(self, task_id: str) -> Optional[dict[str, list]]:
        """Get original values snapshot for a task."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT snapshot_json FROM task_snapshots WHERE task_id=?",
                (task_id,),
            ).fetchone()
        if row:
            return json.loads(row["snapshot_json"])
        return None

    def has_snapshot(self, task_id: str) -> bool:
        """Check if a task has a snapshot."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM task_snapshots WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return row is not None

    def delete_snapshot(self, task_id: str):
        """Delete snapshot for a task."""
        with self._connect() as conn:
            conn.execute("DELETE FROM task_snapshots WHERE task_id=?", (task_id,))