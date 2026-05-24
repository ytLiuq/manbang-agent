"""Incremental decision-history summaries for driver strategy."""

from __future__ import annotations

from typing import Any

from simkit.simulation_actions import haversine_km


def empty_history_summary() -> dict[str, Any]:
    return {
        "total_steps": 0,
        "today_orders": 0,
        "today_first_order_before_noon": None,
        "monthly_deadhead_km": 0.0,
        "taken_cargo_ids": set(),
        "days_with_orders": set(),
        "days_with_activity": set(),
        "rest_days_completed": 0,
        "no_activity_days_completed": 0,
        "current_day": 0,
        "visit_days": set(),
    }


class IncrementalHistorySummary:
    """Maintains the same summary shape as the old full-history scan."""

    def __init__(self) -> None:
        self.total_steps = 0
        self.last_end = 0
        self.monthly_deadhead_km = 0.0
        self.taken_cargo_ids: set[str] = set()
        self.days_with_orders: set[int] = set()
        self.days_with_activity: set[int] = set()
        self.orders_by_day: dict[int, int] = {}
        self.first_order_before_noon_by_day: dict[int, bool] = {}
        self.visit_days: set[int] = set()

    def extend(self, records: list[dict[str, Any]]) -> None:
        for rec in records:
            self.add_record(rec)

    def add_record(self, rec: dict[str, Any]) -> None:
        self.total_steps += 1
        action = rec.get("action", {})
        action_name = str(action.get("action", "")).strip().lower()
        result = rec.get("result", {})
        step_end = int(result.get("simulation_progress_minutes", self.last_end) or self.last_end)
        self.last_end = max(self.last_end, step_end)
        action_start = step_end - int(rec.get("action_exec_cost_minutes", 0) or 0)
        day_idx = step_end // 1440

        if action_name == "reposition":
            self.monthly_deadhead_km += float(result.get("distance_km", 0.0) or 0.0)
            self.days_with_activity.add(day_idx)
        elif action_name == "take_order" and bool(result.get("accepted", False)):
            self.monthly_deadhead_km += float(result.get("pickup_deadhead_km", 0.0) or 0.0)
            self.taken_cargo_ids.add(str((action.get("params") or {}).get("cargo_id", "")))
            self.days_with_orders.add(day_idx)
            self.days_with_activity.add(day_idx)
            self.orders_by_day[day_idx] = self.orders_by_day.get(day_idx, 0) + 1
            if day_idx not in self.first_order_before_noon_by_day:
                noon = day_idx * 1440 + 12 * 60
                self.first_order_before_noon_by_day[day_idx] = action_start < noon

        pos_after = rec.get("position_after", {})
        if isinstance(pos_after, dict):
            a_lat = float(pos_after.get("lat", 0) or 0)
            a_lng = float(pos_after.get("lng", 0) or 0)
            if haversine_km(a_lat, a_lng, 23.13, 113.26) <= 1.0:
                self.visit_days.add(day_idx)

    def snapshot(self) -> dict[str, Any]:
        current_day = self.last_end // 1440
        rest_days_completed = sum(1 for d in range(current_day) if d not in self.days_with_orders)
        no_activity_days_completed = sum(1 for d in range(current_day) if d not in self.days_with_activity)
        return {
            "total_steps": self.total_steps,
            "today_orders": self.orders_by_day.get(current_day, 0),
            "today_first_order_before_noon": self.first_order_before_noon_by_day.get(current_day),
            "monthly_deadhead_km": round(self.monthly_deadhead_km, 2),
            "taken_cargo_ids": set(self.taken_cargo_ids),
            "days_with_orders": set(self.days_with_orders),
            "days_with_activity": set(self.days_with_activity),
            "rest_days_completed": rest_days_completed,
            "no_activity_days_completed": no_activity_days_completed,
            "current_day": current_day,
            "visit_days": set(self.visit_days),
        }
