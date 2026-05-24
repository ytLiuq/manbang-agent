"""Cargo candidate feature extraction, filtering and local scoring."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from simkit.simulation_actions import haversine_km

from .driver_rules import TRUCK_LENGTH, DriverRule, get_rule

_SIM_EPOCH = datetime(2026, 3, 1, 0, 0, 0)


def time_str_to_minutes(text: str) -> int:
    if not text or not str(text).strip():
        return 0
    dt = datetime.strptime(str(text).strip(), "%Y-%m-%d %H:%M:%S")
    return int((dt - _SIM_EPOCH).total_seconds() // 60)


def overlaps_windows(sim_start: int, sim_end: int, windows: list[tuple[int, int]]) -> bool:
    if not windows:
        return False
    step = max(1, min(15, (sim_end - sim_start) // 2)) if sim_end > sim_start else 15
    for t in range(int(sim_start), int(sim_end) + 1, step):
        mod = t % 1440
        for ban_start, ban_end in windows:
            if ban_start <= mod < ban_end:
                return True
    return False


def in_box(lat: float, lng: float, box: tuple[tuple[float, float], tuple[float, float]]) -> bool:
    lat_box, lng_box = box
    return lat_box[0] <= lat <= lat_box[1] and lng_box[0] <= lng <= lng_box[1]


def in_zone(lat: float, lng: float, zone: tuple[float, float, float]) -> bool:
    z_lat, z_lng, radius_km = zone
    return haversine_km(lat, lng, z_lat, z_lng) <= radius_km


def build_cargo_features(
    driver_id: str,
    item: dict[str, Any],
    current_lat: float,
    current_lng: float,
    sim_minutes: int,
) -> dict[str, Any] | None:
    cargo = item.get("cargo", {})
    if not isinstance(cargo, dict):
        return None
    start = cargo.get("start", {})
    end = cargo.get("end", {})
    s_lat = float(start.get("lat", 0) or 0)
    s_lng = float(start.get("lng", 0) or 0)
    e_lat = float(end.get("lat", 0) or 0)
    e_lng = float(end.get("lng", 0) or 0)
    pickup_km = float(item.get("distance_km", 0.0) or 0.0)
    haul_km = haversine_km(s_lat, s_lng, e_lat, e_lng)
    price = float(cargo.get("price", 0) or 0)
    total_km = pickup_km + haul_km
    ppk = round(price / total_km, 2) if total_km > 0 else 0.0

    remove_minutes = 0
    urgency_label = None
    remove_time_str = str(cargo.get("remove_time", ""))
    if remove_time_str:
        remove_minutes = time_str_to_minutes(remove_time_str)
        urgency_minutes = remove_minutes - sim_minutes
        if urgency_minutes <= 30:
            urgency_label = "!"
        elif urgency_minutes <= 120:
            urgency_label = "~"

    load_win: dict[str, Any] | None = None
    load_time = cargo.get("load_time", [])
    if isinstance(load_time, list) and len(load_time) == 2:
        ws = time_str_to_minutes(str(load_time[0]))
        we = time_str_to_minutes(str(load_time[1]))
        arrival_min = sim_minutes + pickup_km
        load_win = {
            "o": max(0, ws - sim_minutes),
            "c": we - sim_minutes,
            "w": round(max(0, ws - arrival_min), 1),
            "ws": ws,
            "we": we,
        }

    rule = get_rule(driver_id)
    feasibility = check_cargo_feasibility(
        driver_id, rule, cargo, pickup_km, haul_km, current_lat, current_lng, sim_minutes
    )
    soft_penalty = float(rule.soft_avoid_categories.get(str(cargo.get("cargo_name", "")), 0.0))

    return {
        "cargo": cargo,
        "start": start,
        "end": end,
        "s_lat": s_lat,
        "s_lng": s_lng,
        "e_lat": e_lat,
        "e_lng": e_lng,
        "pickup_km": pickup_km,
        "haul_km": haul_km,
        "price": price,
        "ppk": ppk,
        "remove_minutes": remove_minutes,
        "urgency_label": urgency_label,
        "load_win": load_win,
        "feasibility": feasibility,
        "soft_penalty": soft_penalty,
        "start_city": start.get("city", ""),
        "end_city": end.get("city", ""),
    }


def check_cargo_feasibility(
    driver_id: str,
    rule: DriverRule,
    cargo: dict[str, Any],
    pickup_km: float,
    haul_km: float,
    current_lat: float,
    current_lng: float,
    sim_minutes: int,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if rule.ban_windows:
        cost = int(cargo.get("cost_time_minutes", 0) or 0)
        transport_end = int(sim_minutes + pickup_km + cost)
        load_time = cargo.get("load_time", [])
        if isinstance(load_time, list) and len(load_time) == 2:
            ws = time_str_to_minutes(str(load_time[0]))
            we = time_str_to_minutes(str(load_time[1]))
            if overlaps_windows(ws, we, rule.ban_windows):
                result["ban_overlap"] = True
                return result
        if overlaps_windows(sim_minutes, transport_end, rule.ban_windows):
            result["ban_overlap"] = True

    if driver_id == "D009":
        end = cargo.get("end", {})
        e_lat, e_lng = float(end.get("lat", 0)), float(end.get("lng", 0))
        home_km = haversine_km(e_lat, e_lng, 23.12, 113.28)
        estimated_minutes = pickup_km + haul_km + home_km + int(cargo.get("cost_time_minutes", 0) or 0)
        minutes_to_23 = 23 * 60 - (sim_minutes % 1440)
        result["home_km"] = round(home_km, 1)
        if minutes_to_23 <= 0 or estimated_minutes > minutes_to_23:
            result["home_feasible"] = False
        else:
            result["home_feasible"] = True

    if driver_id == "D010" and sim_minutes < 9 * 1440 + 10 * 60:
        end = cargo.get("end", {})
        e_lat, e_lng = float(end.get("lat", 0)), float(end.get("lng", 0))
        dest_to_pickup = haversine_km(e_lat, e_lng, 23.21, 113.37)
        if dest_to_pickup > 150:
            result["family_risk"] = True

    return result


def filter_and_rank_cargo(
    driver_id: str,
    items: list[dict[str, Any]],
    current_lat: float,
    current_lng: float,
    sim_minutes: int,
    history_summary: dict[str, Any],
) -> list[dict[str, Any]]:
    rule = get_rule(driver_id)
    filtered: list[dict[str, Any]] = []

    for item in items:
        features = build_cargo_features(driver_id, item, current_lat, current_lng, sim_minutes)
        if features is None:
            continue
        cargo = features["cargo"]

        cargo_lengths = cargo.get("truck_length", [])
        if isinstance(cargo_lengths, list) and TRUCK_LENGTH not in cargo_lengths:
            continue

        cargo_name = str(cargo.get("cargo_name", ""))
        if cargo_name in rule.forbidden_categories:
            continue

        if rule.force_city_box is not None:
            if not (
                in_box(features["s_lat"], features["s_lng"], rule.force_city_box)
                and in_box(features["e_lat"], features["e_lng"], rule.force_city_box)
            ):
                continue

        if rule.forbidden_zone is not None:
            if in_zone(features["s_lat"], features["s_lng"], rule.forbidden_zone) or in_zone(
                features["e_lat"], features["e_lng"], rule.forbidden_zone
            ):
                continue

        if rule.haul_limit_km is not None and float(features["haul_km"]) > rule.haul_limit_km:
            continue
        if rule.pickup_limit_km is not None and float(features["pickup_km"]) > rule.pickup_limit_km:
            continue

        remove_min = int(features.get("remove_minutes", 0) or 0)
        if remove_min > 0 and remove_min < sim_minutes:
            continue

        load_win = features.get("load_win")
        if isinstance(load_win, dict):
            window_end = int(load_win.get("we", 0) or 0)
            if window_end > 0 and sim_minutes > window_end:
                continue
            if window_end > 0 and sim_minutes + float(features["pickup_km"]) > window_end:
                continue

        feas = features.get("feasibility", {})
        if feas.get("home_feasible") is False or feas.get("ban_overlap") or feas.get("family_risk"):
            continue

        score = local_score(driver_id, features, history_summary)
        enriched = dict(item)
        enriched["_features"] = features
        enriched["_score"] = score
        filtered.append(enriched)

    filtered.sort(key=lambda x: float(x.get("_score", 0.0)), reverse=True)
    return filtered


def local_score(driver_id: str, features: dict[str, Any], history_summary: dict[str, Any]) -> float:
    cost_per_km = 1.5
    pickup_km = float(features["pickup_km"])
    haul_km = float(features["haul_km"])
    price = float(features["price"])
    soft_penalty = float(features.get("soft_penalty", 0.0) or 0.0)
    score = price - (pickup_km + haul_km) * cost_per_km - soft_penalty
    score += float(features["ppk"]) * 10.0

    if features.get("urgency_label") == "!":
        score += 500.0
    elif features.get("urgency_label") == "~":
        score += 200.0

    if driver_id == "D004" and history_summary.get("today_orders", 0) >= 2:
        score -= 300.0
    if driver_id == "D003":
        remaining = max(0.0, 100.0 - float(history_summary.get("monthly_deadhead_km", 0.0)))
        if pickup_km > remaining:
            score -= (pickup_km - remaining) * 20.0
    return score
