"""模型决策服务：依赖 `simkit.ports.SimulationApiPort`，由评测进程注入具体环境。"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from simkit.ports import SimulationApiPort
from simkit.simulation_actions import haversine_km

# ============================================================
# 司机硬约束配置（从 drivers.json 提取，用于货物预过滤）
# ============================================================

# 禁选货物品类
DRIVER_FORBIDDEN_CATEGORIES: dict[str, set[str]] = {
    "D001": {"化工塑料", "煤炭矿产"},
    "D002": {"蔬菜"},
    "D003": set(),
    "D004": set(),
    "D005": set(),
    "D006": {"鲜活水产品"},
    "D007": {"机械设备"},
    "D008": {"食品饮料"},
    "D009": {"快递快运搬家"},
    "D010": {"服饰纺织皮革"},
}

# 运输距离上限 (km) —— 单笔货装货点→卸货点距离
# P3-2: D005 使用 85% 安全裕度（无罚金上限，防止 LLM 边界误判）
DRIVER_HAUL_LIMIT_KM: dict[str, float] = {
    "D005": 85.0,   # 实际限制 100km，15% 安全裕度
    "D006": 150.0,
    "D007": 180.0,
}

# 提货空驶距离上限 (km) —— 当前位置→装货点距离
# P3-2: D005 使用 85% 安全裕度
DRIVER_PICKUP_LIMIT_KM: dict[str, float] = {
    "D005": 75.0,   # 实际限制 90km，15% 安全裕度
    "D008": 50.0,
}

# D001 深圳市地理围栏
SHENZHEN_LAT = (22.42, 22.89)
SHENZHEN_LNG = (113.74, 114.66)

# D003 禁区
D003_FORBIDDEN_LAT, D003_FORBIDDEN_LNG = 23.30, 113.52
D003_FORBIDDEN_RADIUS_KM = 20.0

# 所有司机均为 4.2 米车
DRIVER_TRUCK_LENGTH = "4.2米"

# 每日禁行时段 (minute_of_day 范围, 0-1440, 跨午夜的分两段)
DRIVER_BAN_WINDOWS: dict[str, list[tuple[int, int]]] = {
    "D003": [(120, 300)],              # 02:00-05:00
    "D004": [(720, 780)],              # 12:00-13:00 午休
    "D005": [(1380, 1440), (0, 360)],  # 23:00-06:00
    "D007": [(1380, 1440), (0, 240)],  # 23:00-04:00
    "D009": [(1380, 1440), (0, 480)],  # 23:00-08:00
}

# 仿真纪元基准
_SIM_EPOCH = datetime(2026, 3, 1, 0, 0, 0)


def _time_str_to_minutes(text: str) -> int:
    """将 '%Y-%m-%d %H:%M:%S' 墙钟时间转为相对仿真纪元的分钟数。"""
    if not text or not str(text).strip():
        return 0
    dt = datetime.strptime(str(text).strip(), "%Y-%m-%d %H:%M:%S")
    return int((dt - _SIM_EPOCH).total_seconds() // 60)


def _overlaps_ban(sim_start: int, sim_end: int, driver_id: str) -> bool:
    """检查时间段 [start, end) 是否与该司机的每日禁行窗口重叠。"""
    bans = DRIVER_BAN_WINDOWS.get(driver_id, [])
    if not bans:
        return False
    step = max(1, min(15, (sim_end - sim_start) // 2)) if sim_end > sim_start else 15
    for t in range(int(sim_start), int(sim_end) + 1, step):
        mod = t % 1440
        for ban_start, ban_end in bans:
            if ban_start <= mod < ban_end:
                return True
    return False


def _in_shenzhen(lat: float, lng: float) -> bool:
    return SHENZHEN_LAT[0] <= lat <= SHENZHEN_LAT[1] and SHENZHEN_LNG[0] <= lng <= SHENZHEN_LNG[1]


def _in_forbidden_zone(lat: float, lng: float) -> bool:
    return (
        haversine_km(lat, lng, D003_FORBIDDEN_LAT, D003_FORBIDDEN_LNG)
        <= D003_FORBIDDEN_RADIUS_KM
    )


def _summarize_history(records: list[dict[str, Any]], driver_id: str) -> dict[str, Any]:
    """从历史记录中提取当前决策所需的关键统计量。

    records 结构（来自 simulation_orchestrator 输出）：
      step, driver_id, step_elapsed_minutes, query_scan_cost_minutes,
      action_exec_cost_minutes, position_before, position_after,
      simulation_end_time, action, token_usage, result
    其中 result 含 simulation_progress_minutes（步后仿真分钟数）。
    """
    if not records:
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

    # 当前仿真日
    last_end = int(records[-1].get("result", {}).get("simulation_progress_minutes", 0))
    current_day = last_end // 1440

    today_orders = 0
    today_first_order_before_noon: bool | None = None
    monthly_deadhead_km = 0.0
    taken_cargo_ids: set[str] = set()
    days_with_orders: set[int] = set()
    days_with_activity: set[int] = set()
    # P3-1: D010 到访日追踪 — 目标点 (23.13, 113.26) 半径 1km
    visit_days: set[int] = set()
    visit_target_lat, visit_target_lng = 23.13, 113.26

    for rec in records:
        action = rec.get("action", {})
        action_name = str(action.get("action", "")).strip().lower()
        result = rec.get("result", {})
        step_end = int(result.get("simulation_progress_minutes", 0))
        # 动作实际开始时刻 = 步结束 - 动作耗时（不含查询扫描）
        action_start = step_end - int(rec.get("action_exec_cost_minutes", 0))
        day_idx = step_end // 1440

        # 空驶累计（跨所有天）
        if action_name == "reposition":
            monthly_deadhead_km += float(result.get("distance_km", 0.0))
            days_with_activity.add(day_idx)
        elif action_name == "take_order" and bool(result.get("accepted", False)):
            monthly_deadhead_km += float(result.get("pickup_deadhead_km", 0.0))
            taken_cargo_ids.add(str((action.get("params") or {}).get("cargo_id", "")))
            days_with_orders.add(day_idx)
            days_with_activity.add(day_idx)

        # P3-1: D010 到访日 — 检查每步结束后位置是否在目标点 1km 内
        pos_after = rec.get("position_after", {})
        if isinstance(pos_after, dict):
            a_lat = float(pos_after.get("lat", 0))
            a_lng = float(pos_after.get("lng", 0))
            if haversine_km(a_lat, a_lng, visit_target_lat, visit_target_lng) <= 1.0:
                visit_days.add(day_idx)

        # 仅统计当日
        if day_idx != current_day:
            continue
        if action_name == "take_order" and bool(result.get("accepted", False)):
            today_orders += 1
            noon = current_day * 1440 + 12 * 60
            if today_first_order_before_noon is None:
                today_first_order_before_noon = action_start < noon

    # P2-1: 已完成日休息统计（不含今天，因为今天还没结束）
    rest_days_completed = sum(1 for d in range(current_day) if d not in days_with_orders)
    no_activity_days_completed = sum(1 for d in range(current_day) if d not in days_with_activity)

    return {
        "total_steps": len(records),
        "today_orders": today_orders,
        "today_first_order_before_noon": today_first_order_before_noon,
        "monthly_deadhead_km": round(monthly_deadhead_km, 2),
        "taken_cargo_ids": taken_cargo_ids,
        "days_with_orders": days_with_orders,
        "days_with_activity": days_with_activity,
        "rest_days_completed": rest_days_completed,
        "no_activity_days_completed": no_activity_days_completed,
        "current_day": current_day,
        "visit_days": visit_days,
    }


# ============================================================
# 休息日配额（P2-1: 休息日主动规划）
# ============================================================

# 需要"不接单休息日"的司机及所需天数
REST_DAY_QUOTA: dict[str, int] = {
    "D002": 4,  # 至少4个整天不接单
    "D007": 1,  # 至少1整天不接单
}

# 需要"完全不活动日"的司机及所需天数
NO_ACTIVITY_DAY_QUOTA: dict[str, int] = {
    "D006": 2,  # 至少2天既不接单也不空驶
    "D008": 2,  # 至少2天完全不接单也不空驶
}


def _should_force_rest_day(driver_id: str, history_summary: dict[str, Any]) -> bool:
    """检查今天是否应该强制作为休息日（不给候选货物）。"""
    current_day = history_summary["current_day"]
    days_left = 31 - current_day  # 包含今天在内的剩余天数
    today_orders = history_summary["today_orders"]

    # 今天已经接了单，不能强制休息
    if today_orders > 0:
        return False

    # D002/D007: 不接单休息日
    if driver_id in REST_DAY_QUOTA:
        quota = REST_DAY_QUOTA[driver_id]
        completed = history_summary["rest_days_completed"]
        needed = max(0, quota - completed)
        if needed >= days_left:  # 不休息就完不成了
            return True

    # D006/D008: 完全不活动日
    if driver_id in NO_ACTIVITY_DAY_QUOTA:
        quota = NO_ACTIVITY_DAY_QUOTA[driver_id]
        completed = history_summary["no_activity_days_completed"]
        needed = max(0, quota - completed)
        if needed >= days_left:
            return True

    return False


# ============================================================
# P2-3: 卸货地货物密度区域
# ============================================================

# 珠三角货物密集区（根据数据分析报告）
_CARGO_HOTSPOTS = [
    ("广州白云", 23.17, 113.27),
    ("广州番禺", 22.94, 113.36),
    ("广州天河", 23.12, 113.36),
    ("深圳龙岗", 22.72, 114.25),
    ("深圳宝安", 22.56, 113.88),
    ("深圳福田", 22.54, 114.05),
    ("东莞", 23.02, 113.75),
    ("佛山", 23.02, 113.12),
    ("中山", 22.52, 113.38),
]


def _get_destination_region(lat: float, lng: float) -> str:
    """判断坐标是否在货物密集区，返回区域名或空字符串。"""
    best_name = ""
    best_dist = float("inf")
    for name, hlat, hlng in _CARGO_HOTSPOTS:
        d = haversine_km(lat, lng, hlat, hlng)
        if d < best_dist:
            best_dist = d
            best_name = name
    return best_name if best_dist <= 30 else ""


# P3-3: 卸货地货物密度预估 — 基于到多个热点的距离
def _estimate_cargo_density(lat: float, lng: float) -> dict[str, Any]:
    """估算某坐标附近的货物密度（不额外调 API，基于热点距离）。"""
    nearby_count = 0
    min_dist = float("inf")
    nearest = ""
    for name, hlat, hlng in _CARGO_HOTSPOTS:
        d = haversine_km(lat, lng, hlat, hlng)
        if d < min_dist:
            min_dist = d
            nearest = name
        if d <= 30:
            nearby_count += 1

    if min_dist <= 10:
        level = "极高"
    elif min_dist <= 30:
        level = "高"
    elif min_dist <= 80:
        level = "中"
    else:
        level = "低"

    return {
        "density": level,
        "nearest_hotspot": nearest,
        "hotspot_km": round(min_dist, 1),
        "nearby_hotspot_count": nearby_count,
    }


# ============================================================
# P2-2: 时间窗口可行性检查
# ============================================================

# D009 家的坐标
D009_HOME_LAT, D009_HOME_LNG = 23.12, 113.28
# D010 配偶/老家坐标
D010_PICKUP_LAT, D010_PICKUP_LNG = 23.21, 113.37
D010_HOME_LAT, D010_HOME_LNG = 23.19, 113.36


def _check_cargo_feasibility(
    driver_id: str,
    current_lat: float,
    current_lng: float,
    cargo: dict[str, Any],
    pickup_km: float,
    sim_minutes: int,
) -> dict[str, Any]:
    """检查某个候选货物对特定司机的时间可行性。返回可行性标记 dict。"""
    result: dict[str, Any] = {}

    # 禁行时段重叠检查（适用于 D003/D004/D005/D007/D009）
    if driver_id in DRIVER_BAN_WINDOWS:
        cost = int(cargo.get("cost_time_minutes", 0))
        pickup_minutes_est = pickup_km  # 60 km/h 近似: 1 km ≈ 1 min
        transport_end = sim_minutes + pickup_minutes_est + cost

        # 装货窗是否在禁行时段
        load_time = cargo.get("load_time", [])
        if isinstance(load_time, list) and len(load_time) == 2:
            ws = _time_str_to_minutes(str(load_time[0]))
            we = _time_str_to_minutes(str(load_time[1]))
            if _overlaps_ban(ws, we, driver_id):
                result["ban_overlap"] = True
                result["ban_warning"] = "装货窗与每日禁行时段重叠，无法接此单"
                return result

        # 从出发到运输完成的整个过程是否跨越禁行时段
        if _overlaps_ban(sim_minutes, transport_end, driver_id):
            result["ban_overlap"] = True
            result["ban_warning"] = "运输/装货过程会跨越每日禁行时段，不可接此单"

    # D009: 每日 23:00 前必须到家
    if driver_id == "D009":
        start = cargo.get("start", {})
        end = cargo.get("end", {})
        s_lat, s_lng = float(start.get("lat", 0)), float(start.get("lng", 0))
        e_lat, e_lng = float(end.get("lat", 0)), float(end.get("lng", 0))
        haul_km = haversine_km(s_lat, s_lng, e_lat, e_lng)
        # 完单后从卸货地回家的空驶距离
        home_km = haversine_km(e_lat, e_lng, D009_HOME_LAT, D009_HOME_LNG)
        # 总里程: 当前→装货 + 运输 + 卸货→家
        total_km = pickup_km + haul_km + home_km
        # 按 60 km/h 估算总耗时(分钟)
        estimated_minutes = (total_km / 60.0) * 60 + int(cargo.get("cost_time_minutes", 0))
        minute_of_day = sim_minutes % 1440
        minutes_to_23 = 23 * 60 - minute_of_day
        if minutes_to_23 <= 0:
            # 已过 23:00，不能接任何需要移动的单
            result["home_feasible"] = False
            result["home_warning"] = "已过23:00，必须已在家！只能 wait 或接 home_km≈0 的单。"
            result["home_km"] = round(home_km, 1)
        elif estimated_minutes > minutes_to_23:
            result["home_feasible"] = False
            result["home_warning"] = f"完单后赶回家需约{estimated_minutes}min，但距23:00仅剩{minutes_to_23}min，不可接！"
            result["home_km"] = round(home_km, 1)
            result["est_total_min"] = estimated_minutes
        else:
            result["home_feasible"] = True
            result["home_km"] = round(home_km, 1)

    # D010: 3/10 家事窗口前不应接远离广州的长单
    if driver_id == "D010":
        # 3/10 10:00 = day 9, minute 600 (0-indexed)
        deadline = 9 * 1440 + 10 * 60  # 13560
        start = cargo.get("start", {})
        e_lat, e_lng = float(start.get("lat", 0)), float(start.get("lng", 0))
        if sim_minutes < deadline:
            # 计算完单后到配偶位置的距离
            dest_to_pickup = haversine_km(e_lat, e_lng, D010_PICKUP_LAT, D010_PICKUP_LNG)
            time_left = deadline - sim_minutes
            # 如果要花超过一半剩余时间才能赶回去，标风险
            if dest_to_pickup > 150:
                result["family_risk"] = True
                result["family_warning"] = f"完单后距配偶(3/10) {dest_to_pickup:.0f}km，家事窗口临近，慎接！"
            else:
                result["family_risk"] = False

    return result


class ModelDecisionService:
    """基于大模型的单步决策：拉取状态与候选货源，请求补全并解析为结构化动作。"""

    def __init__(self, api: SimulationApiPort) -> None:
        self._api = api
        self._logger = logging.getLogger("agent.decision_service")

    # 夜间禁行窗口 (小时范围, 对应分钟范围)
    _NIGHT_REST_WINDOWS: dict[str, tuple[int, int]] = {
        "D003": (2 * 60, 5 * 60),    # 02:00-05:00
        "D005": (23 * 60, 6 * 60),   # 23:00-06:00 (跨天)
        "D007": (23 * 60, 4 * 60),   # 23:00-04:00 (跨天)
        "D009": (23 * 60, 8 * 60),   # 23:00-08:00 (跨天)
    }

    def _minutes_to_night_rest_end(self, driver_id: str, sim_minutes: int) -> int:
        """若当前在夜间禁行窗口内，返回到窗口结束的剩余分钟数；否则返回 0。"""
        window = self._NIGHT_REST_WINDOWS.get(driver_id)
        if window is None:
            return 0
        start_min, end_min = window
        minute_of_day = sim_minutes % 1440
        if start_min <= end_min:
            # 非跨天窗口: start <= end
            if start_min <= minute_of_day < end_min:
                return end_min - minute_of_day
        else:
            # 跨天窗口: start > end (如 23:00-06:00)
            if minute_of_day >= start_min or minute_of_day < end_min:
                if minute_of_day >= start_min:
                    return (1440 - minute_of_day) + end_min
                else:
                    return end_min - minute_of_day
        return 0

    def decide(self, driver_id: str) -> dict[str, Any]:
        status = self._api.get_driver_status(driver_id)
        lat = float(status["current_lat"])
        lng = float(status["current_lng"])
        sim_minutes = int(status.get("simulation_progress_minutes", 0))

        history_resp = self._api.query_decision_history(driver_id, step=-1)
        history_records = history_resp.get("records", [])
        history_summary = _summarize_history(history_records, driver_id)

        # ---- 快路 1: 强制休息日 → 跳过 cargo 查询和 LLM 调用 ----
        if history_summary["today_orders"] == 0 and _should_force_rest_day(driver_id, history_summary):
            day_left = 1440 - (sim_minutes % 1440)
            self._logger.info(
                "fastpath rest_day driver_id=%s day=%s wait=%s",
                driver_id, history_summary["current_day"], day_left,
            )
            return {
                "reasoning": f"强制休息日(Day {history_summary['current_day'] + 1})，全天 wait {day_left}min。",
                "action": "wait",
                "params": {"duration_minutes": day_left},
            }

        # ---- 查询货物 & 过滤（只查一次） ----
        cargo_resp = self._api.query_cargo(driver_id=driver_id, latitude=lat, longitude=lng)
        items = cargo_resp.get("items", [])
        filtered_items = self._filter_cargo_items(
            driver_id, items, lat, lng,
            sim_minutes=sim_minutes,
            history_summary=history_summary,
        )
        self._logger.info(
            "cargo filter driver_id=%s before=%s after=%s",
            driver_id, len(items), len(filtered_items),
        )

        # ---- 快路 2: 夜间禁行 + 无有效候选 → 跳过 LLM ----
        night_remain = self._minutes_to_night_rest_end(driver_id, sim_minutes)
        if night_remain > 0 and not filtered_items:
            self._logger.info(
                "fastpath night_rest driver_id=%s wait=%s min",
                driver_id, night_remain,
            )
            return {
                "reasoning": f"禁行时段内无有效候选，wait {night_remain}min 穿过窗口。",
                "action": "wait",
                "params": {"duration_minutes": night_remain},
            }

        # ---- 正常路径: LLM 决策 ----
        prompt = self._build_prompt(
            driver_id=driver_id, status=status, items=filtered_items,
            history_summary=history_summary,
        )
        system_content = self._build_system_prompt(driver_id, status, history_summary)
        model_resp = self._api.model_chat_completion(
            {
                "messages": [
                    {"role": "system", "content": system_content},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
            }
        )
        action = self._parse_action(model_resp)
        self._logger.info(
            "decision output driver_id=%s action=%s params=%s reasoning=%s",
            driver_id, action.get("action"), action.get("params"),
            action.get("reasoning", "")[:120],
        )
        return action

    # ---- P0-1: 货物预过滤 ----

    def _filter_cargo_items(
        self,
        driver_id: str,
        items: list[dict[str, Any]],
        current_lat: float,
        current_lng: float,
        sim_minutes: int = 0,
        history_summary: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        # P2-1: 休息日强制 — 若今天应强制休息，直接返回空列表
        if history_summary and _should_force_rest_day(driver_id, history_summary):
            self._logger.info(
                "rest day forced driver_id=%s rest_completed=%s no_activity_completed=%s day=%s",
                driver_id,
                history_summary.get("rest_days_completed", 0),
                history_summary.get("no_activity_days_completed", 0),
                history_summary.get("current_day", 0),
            )
            return []

        forbidden_cats = DRIVER_FORBIDDEN_CATEGORIES.get(driver_id, set())
        haul_limit = DRIVER_HAUL_LIMIT_KM.get(driver_id)
        pickup_limit = DRIVER_PICKUP_LIMIT_KM.get(driver_id)
        is_d001 = driver_id == "D001"
        is_d003 = driver_id == "D003"
        is_d009 = driver_id == "D009"

        filtered: list[dict[str, Any]] = []
        for item in items:
            cargo = item.get("cargo", {})
            if not isinstance(cargo, dict):
                continue

            # 车长匹配
            cargo_lengths = cargo.get("truck_length", [])
            if isinstance(cargo_lengths, list) and DRIVER_TRUCK_LENGTH not in cargo_lengths:
                continue

            # 品类过滤
            cargo_name = str(cargo.get("cargo_name", ""))
            if cargo_name in forbidden_cats:
                continue

            # 起终点坐标
            start = cargo.get("start", {})
            end = cargo.get("end", {})
            s_lat = float(start.get("lat", 0))
            s_lng = float(start.get("lng", 0))
            e_lat = float(end.get("lat", 0))
            e_lng = float(end.get("lng", 0))

            # D001: 起终点均需在深圳市内
            if is_d001:
                if not (_in_shenzhen(s_lat, s_lng) and _in_shenzhen(e_lat, e_lng)):
                    continue

            # D003: 禁入禁区
            if is_d003:
                if _in_forbidden_zone(s_lat, s_lng) or _in_forbidden_zone(e_lat, e_lng):
                    continue

            # 运输距离过滤
            if haul_limit is not None:
                haul_km = haversine_km(s_lat, s_lng, e_lat, e_lng)
                if haul_km > haul_limit:
                    continue

            # 提货空驶距离过滤
            pickup_km = float(item.get("distance_km", 0.0))
            if pickup_limit is not None and pickup_km > pickup_limit:
                continue

            # P4-1: remove_time 安全过滤 — 已下架货物不应出现（simkit 已保证，此处防御）
            remove_time_str = str(cargo.get("remove_time", ""))
            if remove_time_str:
                remove_min = _time_str_to_minutes(remove_time_str)
                if remove_min > 0 and remove_min < sim_minutes:
                    continue

            # P4-2: load_time 装货窗预过滤 — 窗已关闭或赶到时窗已关闭的直接过滤
            load_time = cargo.get("load_time", [])
            if isinstance(load_time, list) and len(load_time) == 2:
                window_start = _time_str_to_minutes(str(load_time[0]))
                window_end = _time_str_to_minutes(str(load_time[1]))
                if window_end > 0 and sim_minutes > window_end:
                    # 装货窗已关闭
                    continue
                if window_end > 0:
                    # 赶到装货地是否在窗关闭前（60 km/h 估算: pickup_km 分钟）
                    pickup_minutes_est = pickup_km  # 1 km ≈ 1 min @ 60 km/h
                    if sim_minutes + pickup_minutes_est > window_end:
                        continue

            # P2-2 + P4-3: 时间可行性检查（D009回家 + 禁行时段重叠）
            if is_d009 or driver_id in DRIVER_BAN_WINDOWS:
                feas = _check_cargo_feasibility(driver_id, current_lat, current_lng, cargo, pickup_km, sim_minutes)
                if feas.get("home_feasible") is False or feas.get("ban_overlap"):
                    self._logger.info(
                        "feasibility filtered cargo_id=%s driver=%s warning=%s",
                        cargo.get("cargo_id"),
                        driver_id,
                        feas.get("home_warning") or feas.get("ban_warning", ""),
                    )
                    continue

            filtered.append(item)

        return filtered

    # ---- P1: 策略提示生成 ----

    def _get_strategy_hints(
        self,
        driver_id: str,
        history_summary: dict[str, Any],
        sim_minutes: int,
    ) -> list[str]:
        """针对司机类型生成关键策略提示（精简版）。"""
        hints: list[str] = []

        # 通用
        hints.append("选 ppk(price/(pickup+haul)) 最高的货。")
        hints.append("禁行时段必须 wait，不可接单/空驶。")
        hints.append("检查 lw.c(窗关剩余min)>0 且 lw.w(到达后需等min) 可接受；若 pickup 时间超过 lw.c 则赶到窗已关。")

        # 休息捆绑
        night_rest_drivers = {
            "D003": "02:00-05:00", "D005": "23:00-06:00",
            "D007": "23:00-04:00", "D009": "23:00-08:00",
        }
        if driver_id in night_rest_drivers:
            hints.append(f"【休息捆绑】禁行 {night_rest_drivers[driver_id]} 内 wait 同时计为休息。接单前必须检查运输过程是否跨越禁行时段（bo=true 的货不可接）。")

        # D003
        if driver_id == "D003":
            r = max(0.0, 100.0 - history_summary["monthly_deadhead_km"])
            hints.append(f"【空驶预算】本月剩 {r:.1f}/100km！禁入 (23.30,113.52) r=20km。")

        # D004
        if driver_id == "D004":
            if history_summary["today_orders"] >= 3:
                hints.append("【已达上限】今日 3 单已满，不能再接！")
            elif history_summary["today_orders"] == 0 and sim_minutes % 1440 >= 12 * 60:
                hints.append("【首单超时】已过12:00且今日未接，今天不应再接。")
            if history_summary["today_orders"] >= 2:
                hints.append("【接单名额】今日仅剩 1 单名额，务必选 ppk 最高的！")

        # D005
        if driver_id == "D005":
            hints.append("【严格距离】运输≤100km、空驶≤90km，无罚金上限！")

        # D008
        if driver_id == "D008":
            hints.append("【严格空驶】提货空驶≤50km，优先选 pk 最小的货。")

        # D009
        if driver_id == "D009":
            hints.append("【每日回家】23:00前回到 (23.12,113.28) 1km内！接单前算 hk2(卸货地到家距离)。")
            taken = history_summary.get("taken_cargo_ids", set())
            if "240646" not in taken:
                hints.append("【紧急·熟货】240646 (韶关 24.81,113.58) 3/3 14:43-16:08 必须接！漏接罚 ¥10,000。")

        # D010
        if driver_id == "D010":
            cd = sim_minutes // 1440
            dtf = 9 - cd
            if 0 <= dtf <= 3:
                hints.append(f"【家事倒计时】距 3/10 仅剩 {dtf} 天！只接广州/东莞/佛山短途。")
            elif dtf < 0 and cd < 13:
                hints.append("【家事窗口】3/10-3/13，确保在老家 (23.19,113.36) 待到 3/13 22:00。")
            else:
                hints.append("【家事 3/10-3/13】需接配偶(23.21,113.37 停≥10min)→回老家(23.19,113.36)。")
            vc = len(history_summary.get("visit_days", set()))
            vn = max(0, 5 - vc)
            if vn > 0:
                hints.append(f"【到访配额】还需到访 (23.13,113.26) {vn}/5 天，剩 {max(0,31-cd)} 天。")

        # 休息日进度
        if driver_id in REST_DAY_QUOTA:
            q = REST_DAY_QUOTA[driver_id]
            c = history_summary.get("rest_days_completed", 0)
            n = max(0, q - c)
            cd = history_summary.get("current_day", sim_minutes // 1440)
            dl = max(0, 31 - cd)
            if n > 0:
                hints.append(f"【休息配额】还需 {n}/{q} 天不接单，剩 {dl} 天。{'⚠️今日必须休息！' if n >= dl else ''}")
        if driver_id in NO_ACTIVITY_DAY_QUOTA:
            q = NO_ACTIVITY_DAY_QUOTA[driver_id]
            c = history_summary.get("no_activity_days_completed", 0)
            n = max(0, q - c)
            cd = history_summary.get("current_day", sim_minutes // 1440)
            dl = max(0, 31 - cd)
            if n > 0:
                hints.append(f"【歇息配额】还需 {n}/{q} 天不活动，剩 {dl} 天。{'⚠️今日强制休息！' if n >= dl else ''}")

        return hints

    # ---- P0-2: 定制化系统提示词 ----

    def _build_system_prompt(
        self,
        driver_id: str,
        status: dict[str, Any],
        history_summary: dict[str, Any],
    ) -> str:
        preferences = status.get("preferences", [])
        driver_name = status.get("name", driver_id)
        sim_minutes = int(status.get("simulation_progress_minutes", 0))

        lines = [
            f"你是{driver_name}({driver_id})，目标是最大化月度净收入（总收入 - 里程成本 - 偏好罚金）。",
            "",
            "## 约束（违反将罚）:",
        ]

        for p in preferences:
            if isinstance(p, dict):
                content = p.get("content", "")
                penalty = p.get("penalty_amount", 0)
                cap = p.get("penalty_cap")
                cap_s = f" 上限¥{cap}" if cap is not None else " 无上限"
                if content:
                    lines.append(f"- {content}（¥{penalty}{cap_s}）")
            elif isinstance(p, str):
                lines.append(f"- {p}")

        # 追踪状态
        lines.append("")
        lines.append("## 追踪:")
        lines.append(f"- 月空驶: {history_summary['monthly_deadhead_km']}km | 今日单: {history_summary['today_orders']}")
        if history_summary["today_first_order_before_noon"] is not None:
            noon = "是" if history_summary["today_first_order_before_noon"] else "否"
            lines.append(f"- 今日首单≤12:00: {noon}")

        if driver_id in REST_DAY_QUOTA:
            lines.append(f"- 不接单休息日: {history_summary.get('rest_days_completed', 0)}/{REST_DAY_QUOTA[driver_id]}")
        if driver_id in NO_ACTIVITY_DAY_QUOTA:
            lines.append(f"- 完全不活动日: {history_summary.get('no_activity_days_completed', 0)}/{NO_ACTIVITY_DAY_QUOTA[driver_id]}")
        if driver_id == "D010":
            lines.append(f"- 到访(23.13,113.26): {len(history_summary.get('visit_days', set()))}/5天")

        # 策略提示
        strategy_hints = self._get_strategy_hints(driver_id, history_summary, sim_minutes)
        if strategy_hints:
            lines.append("")
            lines.append("## 策略:")
            for hint in strategy_hints:
                lines.append(f"- {hint}")

        # 紧凑 CoT 格式 + 货字段说明
        lines.append("")
        lines.append("## 输出:")
        lines.append("先推理，再动作。JSON: {\"r\":\"推理\",\"a\":\"take_order|reposition|wait\",\"p\":{...}}")
        lines.append("take_order: p={\"cid\":\"...\"}; reposition: p={\"la\":...,\"lo\":...}; wait: p={\"dm\":分钟}")
        lines.append("货字段: id=货号 n=品类 p=价格 pk=提货km hk=运输km ppk=¥/km cost=耗时min lw=装货窗{o:窗开剩余min c:窗关剩余min w:等待min}")
        lines.append("urg=紧急(!=30min内 ~=2h内) hk2=卸货地到家km fr=家事风险 bo=禁行冲突 s=起点 e=终点")
        lines.append("禁止 markdown，只输出 JSON。")

        return "\n".join(lines)

    # ---- Prompt 构建 ----

    def _build_prompt(
        self,
        driver_id: str,
        status: dict[str, Any],
        items: list[dict[str, Any]],
        history_summary: dict[str, Any],
    ) -> str:
        sim_minutes = int(status.get("simulation_progress_minutes", 0))
        wall_time = status.get("simulation_wall_time", "")
        current_lat = float(status.get("current_lat", 0))
        current_lng = float(status.get("current_lng", 0))

        cargo_candidates: list[dict[str, Any]] = []
        for item in items[:10]:  # 从 20 减到 10，token 减半
            cargo = item.get("cargo", {})
            start = cargo.get("start", {})
            end = cargo.get("end", {})
            pickup_km = float(item.get("distance_km", 0.0))
            price = float(cargo.get("price", 0))
            s_lat, s_lng = float(start.get("lat", 0)), float(start.get("lng", 0))
            e_lat, e_lng = float(end.get("lat", 0)), float(end.get("lng", 0))
            haul_km = haversine_km(s_lat, s_lng, e_lat, e_lng)
            total_km = pickup_km + haul_km
            ppk = round(price / total_km, 2) if total_km > 0 else 0.0

            # P2-4: 紧急度 — 仅 critical(≤30min) 和 high(≤120min) 才标注
            urgency_label = None
            remove_time_str = str(cargo.get("remove_time", ""))
            if remove_time_str:
                remove_minutes = _time_str_to_minutes(remove_time_str)
                if remove_minutes > 0:
                    urgency_minutes = remove_minutes - sim_minutes
                    if urgency_minutes <= 30:
                        urgency_label = "!"  # critical
                    elif urgency_minutes <= 120:
                        urgency_label = "~"  # high

            # P4-4: 装货窗分析 — 转为分钟数供 LLM 直接使用
            load_win: dict[str, Any] | None = None
            load_time = cargo.get("load_time", [])
            if isinstance(load_time, list) and len(load_time) == 2:
                ws = _time_str_to_minutes(str(load_time[0]))
                we = _time_str_to_minutes(str(load_time[1]))
                pickup_min = pickup_km  # 1 km ≈ 1 min @ 60 km/h
                arrival_min = sim_minutes + pickup_min
                load_win = {
                    "o": max(0, ws - sim_minutes),   # 窗还有多久开（0=已开）
                    "c": we - sim_minutes,             # 窗还有多久关
                    "w": round(max(0, ws - arrival_min), 1),  # 到达后需等多久
                }

            # 紧凑格式
            candidate: dict[str, Any] = {
                "id": cargo.get("cargo_id"),
                "n": cargo.get("cargo_name"),
                "p": price,
                "pk": round(pickup_km, 2),
                "hk": round(haul_km, 2),
                "ppk": ppk,
                "cost": cargo.get("cost_time_minutes"),
                "s": [s_lat, s_lng],
                "e": [e_lat, e_lng],
            }
            if load_win:
                candidate["lw"] = load_win

            if urgency_label:
                candidate["urg"] = urgency_label

            # D009: home_km + 回家可行性
            if driver_id == "D009":
                feas = _check_cargo_feasibility(driver_id, current_lat, current_lng, cargo, pickup_km, sim_minutes)
                hk = feas.get("home_km")
                if hk is not None:
                    candidate["hk2"] = hk
                if feas.get("home_feasible") is False:
                    candidate["hf"] = False  # 不满足回家约束（预过滤已筛掉，防御）

            # D010: 家事风险标记
            if driver_id == "D010":
                feas = _check_cargo_feasibility(driver_id, current_lat, current_lng, cargo, pickup_km, sim_minutes)
                if feas.get("family_risk"):
                    candidate["fr"] = True

            # 禁行时段司机: 标注是否与禁行时段冲突
            if driver_id in DRIVER_BAN_WINDOWS:
                feas = _check_cargo_feasibility(driver_id, current_lat, current_lng, cargo, pickup_km, sim_minutes)
                if feas.get("ban_overlap"):
                    candidate["bo"] = True

            cargo_candidates.append(candidate)

        # P1-3: 时间上下文
        day_of_month = sim_minutes // 1440 + 1
        minute_of_day = sim_minutes % 1440
        minutes_to_midnight = 1440 - minute_of_day

        decision_context: dict[str, Any] = {
            "did": driver_id,
            "sim": sim_minutes,
            "t": {
                "wall": wall_time,
                "dom": day_of_month,
                "hod": minute_of_day // 60,
                "moh": minute_of_day % 60,
                "tmn": minutes_to_midnight,
                "dlm": 31 - day_of_month + 1,
            },
            "pos": [current_lat, current_lng],
            "trk": {
                "tod": history_summary["today_orders"],
                "ddh": history_summary["monthly_deadhead_km"],
            },
            "cc": cargo_candidates,
        }
        return json.dumps(decision_context, ensure_ascii=False)

    # ---- 响应解析 ----

    def _parse_action(self, model_resp: dict[str, Any]) -> dict[str, Any]:
        choices = model_resp.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("模型返回缺少 choices")
        message = choices[0].get("message", {})
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型返回 content 为空")
        raw: dict[str, Any] = json.loads(content)
        if not isinstance(raw, dict):
            raise ValueError("模型返回动作不是JSON对象")

        # 兼容新旧两种格式: {a/p/r} vs {action/params/reasoning}
        action_name = str(raw.get("a") or raw.get("action", "")).strip().lower()
        params: Any = raw.get("p") or raw.get("params")
        reasoning = str(raw.get("r") or raw.get("reasoning", "")).strip()

        if action_name not in {"take_order", "reposition", "wait"}:
            raise ValueError(f"模型返回未知action: {action_name}")
        if not isinstance(params, dict):
            raise ValueError("模型返回 params(p) 必须是对象")

        result: dict[str, Any] = {"reasoning": reasoning}
        if action_name == "take_order":
            # 兼容 cid / cargo_id
            cargo_id = str(params.get("cid") or params.get("cargo_id", "")).strip()
            if not cargo_id:
                raise ValueError("take_order 缺少有效 cargo_id(cid)")
            result["action"] = "take_order"
            result["params"] = {"cargo_id": cargo_id}
            return result
        if action_name == "reposition":
            # 兼容 la,lo / latitude,longitude
            latitude = float(params.get("la") or params["latitude"])
            longitude = float(params.get("lo") or params["longitude"])
            result["action"] = "reposition"
            result["params"] = {"latitude": latitude, "longitude": longitude}
            return result
        # wait
        duration_minutes = int(params.get("dm") or params["duration_minutes"])
        if duration_minutes <= 0:
            raise ValueError("wait.duration_minutes(dm) 必须为正整数")
        result["action"] = "wait"
        result["params"] = {"duration_minutes": duration_minutes}
        return result
