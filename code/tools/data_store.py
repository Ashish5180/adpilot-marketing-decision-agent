"""Read-only parameterized SQLite, CSV, and campaign brief data store."""

from __future__ import annotations

import csv
import re
import sqlite3
from pathlib import Path
from typing import Any

from config import DATASET_DIR
from models.schemas import MarketingRequest


class DataStore:
    """Thread-safe read-only access to all challenge databases, briefs, and request CSVs."""

    DB_FILES = (
        "ads.sqlite",
        "case_scopes.sqlite",
        "delivery_report.sqlite",
        "outcome_reports.sqlite",
        "secondary_reports.sqlite",
        "ad_limits.sqlite",
        "ab_tests.sqlite",
        "video_segment_metrics.sqlite",
    )

    def __init__(self, dataset_dir: Path = DATASET_DIR) -> None:
        self.dataset_dir = Path(dataset_dir)
        self._briefs: dict[str, dict[str, str]] = {}
        self._load_briefs()

    def _connect(self, db_name: str) -> sqlite3.Connection:
        db_path = self.dataset_dir / db_name
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _query(self, db_name: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self._connect(db_name)
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def _load_briefs(self) -> None:
        briefs_dir = self.dataset_dir / "campaign_briefs"
        for p in sorted(briefs_dir.glob("*.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"`(campaign_\d+)`", text)
            if m:
                self._briefs[m.group(1)] = {
                    "campaign_id": m.group(1),
                    "file": f"campaign_briefs/{p.name}",
                    "text": text.strip(),
                }

    # ---- Requests & Briefs ----

    def load_requests(self, filename: str = "marketing_requests.csv") -> list[MarketingRequest]:
        path = self.dataset_dir / filename
        reqs: list[MarketingRequest] = []
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                reqs.append(
                    MarketingRequest(
                        case_id=row["case_id"].strip(),
                        campaign_id=row["campaign_id"].strip(),
                        question=row["question"].strip(),
                        as_of=row["as_of"].strip(),
                        decision_deadline=row["decision_deadline"].strip(),
                        budget_usd=float(row["budget_usd"]),
                        objective=row["objective"].strip(),  # type: ignore[arg-type]
                        success_event=row["success_event"].strip(),
                        outcome_value_usd=float(row["outcome_value_usd"]) if row["outcome_value_usd"].strip() else None,
                        incentive_cost_usd=float(row["incentive_cost_usd"]) if row["incentive_cost_usd"].strip() else 0.0,
                        secondary_metric=row["secondary_metric"].strip(),
                        secondary_operator=row["secondary_operator"].strip(),  # type: ignore[arg-type]
                        secondary_limit_pct=float(row["secondary_limit_pct"]),
                    )
                )
        return reqs

    def get_campaign_brief(self, campaign_id: str) -> dict[str, str]:
        return self._briefs.get(campaign_id, {"campaign_id": campaign_id, "file": "", "text": ""})

    # ---- Scopes & Ads ----

    def get_case_scopes(self, case_id: str) -> list[dict[str, Any]]:
        return self._query(
            "case_scopes.sqlite",
            "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
            (case_id,),
        )

    def get_scope(self, scope_id: str) -> dict[str, Any] | None:
        rows = self._query("case_scopes.sqlite", "SELECT * FROM case_scopes WHERE scope_id = ?", (scope_id,))
        return rows[0] if rows else None

    def get_campaign_ads(self, campaign_id: str) -> list[dict[str, Any]]:
        return self._query(
            "ads.sqlite",
            "SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_source, ad_id",
            (campaign_id,),
        )

    def get_ads_by_ids(self, ad_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ad_ids:
            return {}
        placeholders = ",".join("?" for _ in ad_ids)
        rows = self._query("ads.sqlite", f"SELECT * FROM ads WHERE ad_id IN ({placeholders})", tuple(ad_ids))
        return {r["ad_id"]: r for r in rows}

    # ---- Deliveries & Reports ----

    def get_deliveries_for_scopes(self, scope_ids: list[str]) -> list[dict[str, Any]]:
        if not scope_ids:
            return []
        placeholders = ",".join("?" for _ in scope_ids)
        return self._query(
            "delivery_report.sqlite",
            f"SELECT * FROM delivery_report WHERE scope_id IN ({placeholders}) ORDER BY scope_id, ad_id, delivery_date, delivery_id",
            tuple(scope_ids),
        )

    def get_deliveries_by_ids(self, delivery_ids: list[str]) -> list[dict[str, Any]]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "delivery_report.sqlite",
            f"SELECT * FROM delivery_report WHERE delivery_id IN ({placeholders}) ORDER BY delivery_id",
            tuple(delivery_ids),
        )

    def get_peer_deliveries_for_campaign(self, campaign_id: str) -> list[dict[str, Any]]:
        peer_ads = self._query(
            "ads.sqlite",
            "SELECT ad_id FROM ads WHERE campaign_id = ? AND ad_source = 'peer'",
            (campaign_id,),
        )
        ad_ids = [r["ad_id"] for r in peer_ads]
        if not ad_ids:
            return []
        placeholders = ",".join("?" for _ in ad_ids)
        return self._query(
            "delivery_report.sqlite",
            f"SELECT * FROM delivery_report WHERE ad_id IN ({placeholders}) ORDER BY delivery_date, delivery_id",
            tuple(ad_ids),
        )

    def get_outcome_reports(self, delivery_ids: list[str]) -> list[dict[str, Any]]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "outcome_reports.sqlite",
            f"SELECT * FROM outcome_reports WHERE delivery_id IN ({placeholders}) ORDER BY delivery_id, event, reported_on, report_id",
            tuple(delivery_ids),
        )

    def get_secondary_reports(self, delivery_ids: list[str]) -> list[dict[str, Any]]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "secondary_reports.sqlite",
            f"SELECT * FROM secondary_reports WHERE delivery_id IN ({placeholders}) ORDER BY delivery_id, metric, reported_on, report_id",
            tuple(delivery_ids),
        )

    def get_ad_limits(self, scope_ids: list[str]) -> list[dict[str, Any]]:
        if not scope_ids:
            return []
        placeholders = ",".join("?" for _ in scope_ids)
        return self._query(
            "ad_limits.sqlite",
            f"SELECT * FROM ad_limits WHERE scope_id IN ({placeholders}) ORDER BY scope_id, ad_id, effective_on, reported_on, limit_id",
            tuple(scope_ids),
        )

    def get_ab_tests_for_deliveries(self, delivery_ids: list[str]) -> list[dict[str, Any]]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        comp_rows = self._query(
            "ab_tests.sqlite",
            f"SELECT DISTINCT comparison_id FROM ab_tests WHERE delivery_id IN ({placeholders})",
            tuple(delivery_ids),
        )
        comp_ids = [r["comparison_id"] for r in comp_rows]
        if not comp_ids:
            return []
        c_ph = ",".join("?" for _ in comp_ids)
        return self._query(
            "ab_tests.sqlite",
            f"SELECT * FROM ab_tests WHERE comparison_id IN ({c_ph}) ORDER BY comparison_id, arm_id, delivery_id",
            tuple(comp_ids),
        )

    def get_video_segment_metrics(self, delivery_ids: list[str]) -> list[dict[str, Any]]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        return self._query(
            "video_segment_metrics.sqlite",
            f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({placeholders}) ORDER BY delivery_id, segment_start_ms, reported_on",
            tuple(delivery_ids),
        )

    # ---- Source ID validation index (used by independent evaluator) ----

    def get_all_valid_source_ids_for_case(self, req: MarketingRequest) -> set[str]:
        """Return every genuine source ID belonging to this case/campaign (for anti-hallucination audit)."""
        valid: set[str] = {req.case_id, req.campaign_id}
        brief = self.get_campaign_brief(req.campaign_id)
        if brief.get("file"):
            valid.add(brief["file"])
            valid.add(Path(brief["file"]).name)

        scopes = self.get_case_scopes(req.case_id)
        scope_ids = [s["scope_id"] for s in scopes]
        valid.update(scope_ids)

        ads = self.get_campaign_ads(req.campaign_id)
        for a in ads:
            valid.add(a["ad_id"])
            if a.get("media_path"):
                valid.add(a["media_path"])

        dels = self.get_deliveries_for_scopes(scope_ids) + self.get_peer_deliveries_for_campaign(req.campaign_id)
        # Also include any delivery explicitly referenced in question text
        for m in re.findall(r"\bdelivery_\d+\b", req.question):
            valid.add(m)
        del_ids = list({d["delivery_id"] for d in dels} | set(re.findall(r"\bdelivery_\d+\b", req.question)))
        valid.update(del_ids)
        for d in self.get_deliveries_by_ids(del_ids):
            valid.add(d["scope_id"])
            valid.add(d["ad_id"])

        for r in self.get_outcome_reports(del_ids):
            if r["reported_on"] <= req.as_of:
                valid.add(r["report_id"])
        for r in self.get_secondary_reports(del_ids):
            if r["reported_on"] <= req.as_of:
                valid.add(r["report_id"])
        for r in self.get_ad_limits(scope_ids):
            if r["reported_on"] <= req.as_of:
                valid.add(r["limit_id"])
        for r in self.get_ab_tests_for_deliveries(del_ids):
            if r["reported_on"] <= req.as_of:
                valid.add(r["comparison_id"])
                valid.add(r["delivery_id"])
        for r in self.get_video_segment_metrics(del_ids):
            if r["reported_on"] <= req.as_of:
                valid.add(r["segment_report_id"])

        return valid
