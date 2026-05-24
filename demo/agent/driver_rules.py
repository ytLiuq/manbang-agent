"""Driver rule configuration used by the decision service."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DriverRule:
    forbidden_categories: set[str] = field(default_factory=set)
    soft_avoid_categories: dict[str, float] = field(default_factory=dict)
    haul_limit_km: float | None = None
    pickup_limit_km: float | None = None
    ban_windows: list[tuple[int, int]] = field(default_factory=list)
    hard_max_daily_orders: int | None = None
    must_start_before_minute: int | None = None
    force_city_box: tuple[tuple[float, float], tuple[float, float]] | None = None
    forbidden_zone: tuple[float, float, float] | None = None
    rest_day_quota: int | None = None
    no_activity_day_quota: int | None = None


TRUCK_LENGTH = "4.2米"

SHENZHEN_BOX = ((22.42, 22.89), (113.74, 114.66))
D003_FORBIDDEN_ZONE = (23.30, 113.52, 20.0)

D009_PRIORITY_CARGO_ID = "240646"
D009_HOME = (23.12, 113.28)

D010_PICKUP = (23.21, 113.37)
D010_HOME = (23.19, 113.36)
D010_FAMILY_START_MIN = 9 * 1440 + 10 * 60
D010_HOME_DEADLINE_MIN = 9 * 1440 + 22 * 60
D010_FAMILY_END_MIN = 12 * 1440 + 22 * 60
D010_STOP_MINUTES = 10


DRIVER_RULES: dict[str, DriverRule] = {
    "D001": DriverRule(
        forbidden_categories={"化工塑料", "煤炭矿产"},
        force_city_box=SHENZHEN_BOX,
    ),
    "D002": DriverRule(
        forbidden_categories={"蔬菜"},
        rest_day_quota=4,
    ),
    "D003": DriverRule(
        pickup_limit_km=100.0,
        ban_windows=[(120, 300)],
        forbidden_zone=D003_FORBIDDEN_ZONE,
    ),
    "D004": DriverRule(
        ban_windows=[(720, 780)],
        hard_max_daily_orders=3,
        must_start_before_minute=12 * 60,
    ),
    "D005": DriverRule(
        haul_limit_km=85.0,
        pickup_limit_km=75.0,
        ban_windows=[(1380, 1440), (0, 360)],
    ),
    "D006": DriverRule(
        forbidden_categories={"鲜活水产品"},
        haul_limit_km=150.0,
        no_activity_day_quota=2,
    ),
    "D007": DriverRule(
        forbidden_categories={"机械设备"},
        haul_limit_km=180.0,
        ban_windows=[(1380, 1440), (0, 240)],
        rest_day_quota=1,
    ),
    "D008": DriverRule(
        soft_avoid_categories={"食品饮料": 200.0},
        pickup_limit_km=50.0,
        no_activity_day_quota=2,
    ),
    "D009": DriverRule(
        forbidden_categories={"快递快运搬家"},
        ban_windows=[(1380, 1440), (0, 480)],
    ),
    "D010": DriverRule(
        soft_avoid_categories={"服饰纺织皮革": 240.0},
    ),
}


def get_rule(driver_id: str) -> DriverRule:
    return DRIVER_RULES.get(driver_id, DriverRule())


def rest_day_quota_map() -> dict[str, int]:
    return {did: rule.rest_day_quota for did, rule in DRIVER_RULES.items() if rule.rest_day_quota}


def no_activity_day_quota_map() -> dict[str, int]:
    return {did: rule.no_activity_day_quota for did, rule in DRIVER_RULES.items() if rule.no_activity_day_quota}
