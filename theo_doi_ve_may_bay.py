"""Theo dõi giá vé máy bay tuyến cố định trên Google Flights trong 1-2 tháng, gửi cảnh báo qua Telegram."""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

warnings.filterwarnings("ignore", category=FutureWarning, module=r"fli\.core\.currency")

from fli.core.builders import build_flight_segments  # noqa: E402
from fli.core.links import google_flights_url  # noqa: E402
from fli.models import (  # noqa: E402
    Airline,
    Airport,
    DateSearchFilters,
    MaxStops,
    PassengerInfo,
    SeatType,
    TripType,
)
from fli.search import SearchDates  # noqa: E402

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional fallback if dotenv is absent
    load_dotenv = None

SCRIPT_DIR = Path(__file__).resolve().parent
TELEGRAM_LIMIT = 3800
MAX_DAYS_AHEAD = 93
ZERO_DECIMAL_CURRENCIES = {"VND", "JPY", "KRW", "IDR", "TWD"}
WEEKDAY_VI = ("T2", "T3", "T4", "T5", "T6", "T7", "CN")

STOP_MAP: dict[str, MaxStops] = {
    "any": MaxStops.ANY,
    "non_stop": MaxStops.NON_STOP,
    "one_stop_or_fewer": MaxStops.ONE_STOP_OR_FEWER,
    "two_or_fewer_stops": MaxStops.TWO_OR_FEWER_STOPS,
}

SEAT_MAP: dict[str, SeatType] = {
    "economy": SeatType.ECONOMY,
    "premium_economy": SeatType.PREMIUM_ECONOMY,
    "business": SeatType.BUSINESS,
    "first": SeatType.FIRST,
}


@dataclass(frozen=True)
class RouteConfig:
    id: str
    name: str
    origin: str
    destination: str
    trip_type: str = "one_way"
    trip_days: int | None = None
    days_ahead: int = 60
    start_offset_days: int = 1
    adults: int = 1
    stops: str = "any"
    seat_type: str = "economy"
    airlines: tuple[str, ...] = ()
    currency: str = "VND"
    language: str = "vi"
    country: str = "VN"
    min_drop_amount: float = 100_000.0
    min_drop_percent: float = 5.0
    drop_match_mode: str = "any"
    target_price: float | None = None
    init_preview_count: int = 5
    enabled: bool = True


@dataclass(frozen=True)
class PriceObservation:
    departure_date: str
    price: float
    currency: str
    return_date: str | None = None


@dataclass(frozen=True)
class PriceDrop:
    observation: PriceObservation
    old_price: float
    drop_amount: float
    drop_percent: float
    lowest_seen: float


@dataclass
class RouteEvalResult:
    sections: list[tuple[str, list[str]]] = field(default_factory=list)
    updated_state: dict[str, Any] = field(default_factory=dict)
    drops_count: int = 0
    targets_count: int = 0
    is_first_run: bool = False


def resolve_input_path(raw_path: str, *, must_exist: bool = False) -> Path:
    """Resolve config/state paths relative to CWD first, then the script directory."""
    candidate = Path(raw_path)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    script_candidate = SCRIPT_DIR / candidate
    if script_candidate.exists() or not must_exist:
        return script_candidate
    return candidate


def _normalize_trip_type(raw: str) -> str:
    normalized = raw.strip().lower().replace("-", "_")
    if normalized not in {"one_way", "round_trip"}:
        raise ValueError(f"trip_type không hợp lệ: {raw!r} (chỉ hỗ trợ 'one_way' hoặc 'round_trip').")
    return normalized


def _validate_airport(code: str) -> str:
    upper = code.strip().upper()
    if upper not in Airport.__members__:
        raise ValueError(f"Mã sân bay IATA không hợp lệ: {code!r}.")
    return upper


def _validate_airlines(raw_airlines: Any) -> tuple[str, ...]:
    if not raw_airlines:
        return ()
    if not isinstance(raw_airlines, list):
        raise ValueError("'airlines' phải là danh sách mã hãng 2 ký tự (ví dụ ['VN', 'VJ']).")
    codes: list[str] = []
    for item in raw_airlines:
        code = str(item).strip().upper()
        if code not in Airline.__members__:
            raise ValueError(f"Mã hãng hàng không IATA không hợp lệ: {item!r}.")
        if code not in codes:
            codes.append(code)
    return tuple(codes)


def load_routes_config(path: Path) -> list[RouteConfig]:
    """Đọc và kiểm tra tính hợp lệ của file cấu hình tuyến bay JSON."""
    if not path.exists():
        raise FileNotFoundError(f"Không tìm thấy file cấu hình tuyến bay: {path}")

    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        defaults: dict[str, Any] = {}
        raw_routes = raw
    elif isinstance(raw, dict):
        defaults = raw.get("defaults") or {}
        raw_routes = raw.get("routes") or []
    else:
        raise ValueError("File cấu hình tuyến bay phải là JSON object hoặc array.")

    if not isinstance(raw_routes, list) or not raw_routes:
        raise ValueError("Danh sách 'routes' trong file cấu hình đang trống.")

    routes: list[RouteConfig] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_routes, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"Route #{idx} phải là JSON object.")

        merged = {**defaults, **entry}
        origin = _validate_airport(str(merged.get("origin", "")))
        destination = _validate_airport(str(merged.get("destination", "")))
        if origin == destination:
            raise ValueError(f"Route #{idx}: sân bay đi và đến không thể trùng nhau ({origin}).")

        trip_type = _normalize_trip_type(str(merged.get("trip_type", "one_way")))
        trip_days_raw = merged.get("trip_days")
        trip_days: int | None = None
        if trip_type == "round_trip":
            if trip_days_raw is None or int(trip_days_raw) < 1:
                raise ValueError(f"Route #{idx} ({origin}-{destination}): khứ hồi cần 'trip_days' >= 1.")
            trip_days = int(trip_days_raw)

        days_ahead = int(merged.get("days_ahead", 60))
        if not 1 <= days_ahead <= MAX_DAYS_AHEAD:
            raise ValueError(f"Route #{idx}: 'days_ahead' phải nằm trong khoảng 1..{MAX_DAYS_AHEAD}.")

        start_offset_days = int(merged.get("start_offset_days", 1))
        if start_offset_days < 0:
            raise ValueError(f"Route #{idx}: 'start_offset_days' không được âm.")

        stops = str(merged.get("stops", "any")).strip().lower()
        if stops not in STOP_MAP:
            raise ValueError(f"Route #{idx}: 'stops' không hợp lệ ({stops!r}).")

        seat_type = str(merged.get("seat_type", "economy")).strip().lower()
        if seat_type not in SEAT_MAP:
            raise ValueError(f"Route #{idx}: 'seat_type' không hợp lệ ({seat_type!r}).")

        drop_match_mode = str(merged.get("drop_match_mode", "any")).strip().lower()
        if drop_match_mode not in {"any", "all"}:
            raise ValueError(f"Route #{idx}: 'drop_match_mode' chỉ nhận 'any' hoặc 'all'.")

        default_id = f"{origin.lower()}-{destination.lower()}-{trip_type}"
        if trip_days:
            default_id = f"{default_id}-{trip_days}d"
        route_id = str(merged.get("id") or default_id).strip()
        if route_id in seen_ids:
            raise ValueError(f"Trùng route id {route_id!r} trong file cấu hình.")
        seen_ids.add(route_id)

        arrow = "↔" if trip_type == "round_trip" else "→"
        suffix = f" (Khứ hồi {trip_days} ngày)" if trip_type == "round_trip" else " (Một chiều)"
        name = str(merged.get("name") or f"{origin} {arrow} {destination}{suffix}").strip()

        target_raw = merged.get("target_price")
        target_price = float(target_raw) if target_raw is not None else None

        routes.append(
            RouteConfig(
                id=route_id,
                name=name,
                origin=origin,
                destination=destination,
                trip_type=trip_type,
                trip_days=trip_days,
                days_ahead=days_ahead,
                start_offset_days=start_offset_days,
                adults=max(1, int(merged.get("adults", 1))),
                stops=stops,
                seat_type=seat_type,
                airlines=_validate_airlines(merged.get("airlines")),
                currency=str(merged.get("currency", "VND")).strip().upper(),
                language=str(merged.get("language", "vi")).strip(),
                country=str(merged.get("country", "VN")).strip().upper(),
                min_drop_amount=max(0.0, float(merged.get("min_drop_amount", 100_000.0))),
                min_drop_percent=max(0.0, float(merged.get("min_drop_percent", 5.0))),
                drop_match_mode=drop_match_mode,
                target_price=target_price,
                init_preview_count=max(1, int(merged.get("init_preview_count", 5))),
                enabled=bool(merged.get("enabled", True)),
            )
        )

    return routes


def fetch_route_prices(
    route: RouteConfig,
    *,
    today: date | None = None,
    searcher: SearchDates | None = None,
) -> list[PriceObservation]:
    """Quét giá thấp nhất từng ngày cho một tuyến bay trên Google Flights."""
    base_day = today or date.today()
    start_date = base_day + timedelta(days=route.start_offset_days)
    end_date = start_date + timedelta(days=route.days_ahead - 1)

    start_str = start_date.isoformat()
    end_str = end_date.isoformat()
    return_str = (
        (start_date + timedelta(days=route.trip_days)).isoformat()
        if route.trip_type == "round_trip" and route.trip_days is not None
        else None
    )

    segments, trip_enum = build_flight_segments(
        Airport[route.origin],
        Airport[route.destination],
        start_str,
        return_date=return_str,
    )
    airlines = [Airline[code] for code in route.airlines] if route.airlines else None

    filters = DateSearchFilters(
        trip_type=trip_enum,
        passenger_info=PassengerInfo(adults=route.adults),
        flight_segments=segments,
        stops=STOP_MAP[route.stops],
        seat_type=SEAT_MAP[route.seat_type],
        airlines=airlines,
        from_date=start_str,
        to_date=end_str,
        duration=route.trip_days if trip_enum == TripType.ROUND_TRIP else None,
    )

    client = searcher or SearchDates()
    results = client.search(
        filters,
        currency=route.currency,
        language=route.language,
        country=route.country,
    )
    if not results:
        return []

    observations: list[PriceObservation] = []
    for item in results:
        dep = item.date[0].strftime("%Y-%m-%d")
        ret = item.date[1].strftime("%Y-%m-%d") if len(item.date) > 1 else None
        observations.append(
            PriceObservation(
                departure_date=dep,
                return_date=ret,
                price=float(item.price),
                currency=(item.currency or route.currency).upper(),
            )
        )
    observations.sort(key=lambda o: o.departure_date)
    return observations


def load_state(path: Path) -> dict[str, Any]:
    """Đọc trạng thái đã lưu từ JSON; trả về khung rỗng nếu chưa có hoặc lỗi định dạng."""
    if not path.exists():
        return {"routes": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"routes": {}}

    if isinstance(raw, dict) and isinstance(raw.get("routes"), dict):
        return raw
    return {"routes": {}}


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Lưu trạng thái ra JSON với UTF-8."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def meets_drop_threshold(old_price: float, new_price: float, route: RouteConfig) -> bool:
    """Kiểm tra mức giảm giá có đạt ngưỡng cấu hình hay không."""
    if new_price >= old_price:
        return False

    drop_amount = old_price - new_price
    drop_percent = (drop_amount / old_price) * 100.0 if old_price > 0 else 0.0

    checks: list[bool] = []
    if route.min_drop_amount > 0:
        checks.append(drop_amount >= route.min_drop_amount)
    if route.min_drop_percent > 0:
        checks.append(drop_percent >= route.min_drop_percent)

    if not checks:
        return True
    return all(checks) if route.drop_match_mode == "all" else any(checks)


def format_money(amount: float, currency: str) -> str:
    """Định dạng số tiền dễ đọc (VND dùng dấu chấm hàng nghìn + ₫)."""
    code = currency.upper()
    if code == "VND":
        return f"{round(amount):,}".replace(",", ".") + "₫"
    if code in ZERO_DECIMAL_CURRENCIES:
        return f"{round(amount):,} {code}"
    return f"{amount:,.2f} {code}"


def format_vi_date(iso_date: str, include_year: bool = True) -> str:
    """Định dạng YYYY-MM-DD thành 'T6 25/12/2026' hoặc 'T6 25/12'."""
    dt = datetime.strptime(iso_date, "%Y-%m-%d")
    wd = WEEKDAY_VI[dt.weekday()]
    fmt = "%d/%m/%Y" if include_year else "%d/%m"
    return f"{wd} {dt.strftime(fmt)}"


def _build_flight_link(route: RouteConfig, obs: PriceObservation) -> str:
    return google_flights_url(
        route.origin,
        route.destination,
        obs.departure_date,
        obs.return_date,
        currency=obs.currency,
        language=route.language,
        country=route.country,
    )


def _format_date_label(obs: PriceObservation) -> str:
    if obs.return_date:
        dep = format_vi_date(obs.departure_date, include_year=False)
        ret = format_vi_date(obs.return_date, include_year=True)
        return f"{dep} → {ret}"
    return format_vi_date(obs.departure_date, include_year=True)


def _format_observation_line(index: int, route: RouteConfig, obs: PriceObservation) -> str:
    url = html.escape(_build_flight_link(route, obs), quote=True)
    label = html.escape(_format_date_label(obs))
    price_text = html.escape(format_money(obs.price, obs.currency))
    return f'{index}. <a href="{url}">{label}</a> — <b>{price_text}</b>'


def _format_drop_line(index: int, route: RouteConfig, drop: PriceDrop) -> str:
    obs = drop.observation
    url = html.escape(_build_flight_link(route, obs), quote=True)
    label = html.escape(_format_date_label(obs))
    new_text = html.escape(format_money(obs.price, obs.currency))
    old_text = html.escape(format_money(drop.old_price, obs.currency))
    diff_text = html.escape(format_money(drop.drop_amount, obs.currency))
    return (
        f'{index}. <a href="{url}">{label}</a> — '
        f"<b>{new_text}</b> <s>{old_text}</s> (-{diff_text} | -{drop.drop_percent:.1f}%)"
    )


def evaluate_route_prices(
    route: RouteConfig,
    observations: list[PriceObservation],
    prev_route_state: dict[str, Any] | None,
    *,
    today_str: str,
    now_iso: str,
) -> RouteEvalResult:
    """So sánh giá mới với state cũ, tạo nội dung thông báo và cập nhật state tuyến bay."""
    prev_dates_raw = (prev_route_state or {}).get("dates", {})
    prev_dates = (
        {k: v for k, v in prev_dates_raw.items() if k >= today_str and isinstance(v, dict)}
        if isinstance(prev_dates_raw, dict)
        else {}
    )
    is_first_run = len(prev_dates) == 0

    new_dates: dict[str, dict[str, Any]] = dict(prev_dates)
    drops: list[PriceDrop] = []
    target_hits: list[PriceObservation] = []

    for obs in observations:
        prev_entry = prev_dates.get(obs.departure_date)
        old_price = float(prev_entry["price"]) if prev_entry and prev_entry.get("price") is not None else None
        prev_lowest = (
            float(prev_entry["lowest_price"])
            if prev_entry and prev_entry.get("lowest_price") is not None
            else obs.price
        )
        lowest_seen = min(prev_lowest, obs.price)

        if not is_first_run and old_price is not None and meets_drop_threshold(old_price, obs.price, route):
            drop_amount = old_price - obs.price
            drop_percent = (drop_amount / old_price) * 100.0 if old_price > 0 else 0.0
            drops.append(
                PriceDrop(
                    observation=obs,
                    old_price=old_price,
                    drop_amount=drop_amount,
                    drop_percent=drop_percent,
                    lowest_seen=lowest_seen,
                )
            )
        elif (
            not is_first_run
            and route.target_price is not None
            and obs.price <= route.target_price
            and (old_price is None or old_price > route.target_price)
        ):
            target_hits.append(obs)

        new_dates[obs.departure_date] = {
            "price": obs.price,
            "lowest_price": lowest_seen,
            "return_date": obs.return_date,
            "updated_at": now_iso,
        }

    sections: list[tuple[str, list[str]]] = []
    safe_name = html.escape(route.name)

    if is_first_run and observations:
        cheapest = sorted(observations, key=lambda o: (o.price, o.departure_date))[: route.init_preview_count]
        lines = [_format_observation_line(i, route, obs) for i, obs in enumerate(cheapest, 1)]
        header = (
            f"<b>✅ Khởi tạo theo dõi {safe_name}</b> "
            f"({len(observations)} ngày tới — top {len(cheapest)} giá rẻ nhất):"
        )
        sections.append((header, lines))
    else:
        if drops:
            best_drop = min(drops, key=lambda d: (d.observation.price, d.observation.departure_date))
            best_str = html.escape(format_money(best_drop.observation.price, best_drop.observation.currency))
            drop_lines = [_format_drop_line(i, route, d) for i, d in enumerate(drops, 1)]
            header = (
                f"<b>📉 {safe_name}: {len(drops)} ngày giảm giá</b> "
                f"(Rẻ nhất: {html.escape(_format_date_label(best_drop.observation))} — {best_str}):"
            )
            sections.append((header, drop_lines))

        if target_hits:
            target_str = html.escape(format_money(route.target_price or 0.0, route.currency))
            target_lines = [_format_observation_line(i, route, obs) for i, obs in enumerate(target_hits, 1)]
            header = f"<b>🎯 {safe_name}: {len(target_hits)} ngày chạm giá mục tiêu (≤ {target_str}):</b>"
            sections.append((header, target_lines))

    updated_state = {
        "name": route.name,
        "origin": route.origin,
        "destination": route.destination,
        "trip_type": route.trip_type,
        "currency": route.currency,
        "last_checked": now_iso,
        "dates": dict(sorted(new_dates.items())),
    }

    return RouteEvalResult(
        sections=sections,
        updated_state=updated_state,
        drops_count=len(drops),
        targets_count=len(target_hits),
        is_first_run=is_first_run,
    )


def build_message_chunks(sections: list[tuple[str, list[str]]]) -> list[str]:
    """Gộp các mục thành ít tin nhắn nhất, tự tách khi vượt giới hạn Telegram."""
    lines: list[str] = []
    for header, items in sections:
        if not items:
            continue
        if lines:
            lines.append("")
        lines.append(header)
        lines.extend(items)

    if not lines:
        return []

    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > TELEGRAM_LIMIT and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def send_telegram_messages(
    session: requests.Session,
    bot_token: str,
    chat_id: str,
    messages: list[str],
) -> None:
    """Gửi các tin nhắn HTML tới Telegram Bot API với retry nhẹ khi lỗi mạng."""
    api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    for text in messages:
        last_err: Exception | None = None
        for attempt in range(1, 4):
            try:
                resp = session.post(
                    api_url,
                    json={
                        "chat_id": chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                    timeout=20,
                )
                resp.raise_for_status()
                data = resp.json()
                if not data.get("ok"):
                    raise RuntimeError(f"Telegram API trả về lỗi: {data}")
                last_err = None
                break
            except (requests.RequestException, RuntimeError) as exc:
                last_err = exc
                if attempt < 3:
                    time.sleep(2 * attempt)
        if last_err is not None:
            raise last_err


def main(argv: list[str] | None = None) -> int:
    if load_dotenv is not None:
        env_path = SCRIPT_DIR / ".env"
        load_dotenv(env_path if env_path.exists() else None)

    parser = argparse.ArgumentParser(
        description="Theo dõi giá vé máy bay Google Flights trong 1-2 tháng và gửi thông báo Telegram."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chỉ quét giá và in ra console, không gửi Telegram và không ghi đè state file.",
    )
    parser.add_argument(
        "--config",
        default=os.getenv("ROUTES_CONFIG", "routes.json"),
        help="Đường dẫn file JSON cấu hình tuyến bay (mặc định: routes.json).",
    )
    parser.add_argument(
        "--state",
        default=os.getenv("STATE_FILE", "da_thay_gia_ve.json"),
        help="Đường dẫn file JSON lưu trạng thái giá cũ (mặc định: da_thay_gia_ve.json).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help=f"Ghi đè số ngày quét tới (1..{MAX_DAYS_AHEAD}), tiện khi test nhanh.",
    )
    parser.add_argument(
        "--route",
        default=None,
        help="Chỉ kiểm tra một route id cụ thể trong file cấu hình.",
    )
    parser.add_argument(
        "--preview-top",
        type=int,
        default=None,
        help="Ghi đè số ngày rẻ nhất hiển thị khi khởi tạo tuyến mới.",
    )
    args = parser.parse_args(argv)

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    chat_id = os.getenv("CHAT_ID", "").strip()
    if not args.dry_run and (not bot_token or not chat_id):
        print("Lỗi: Thiếu biến môi trường BOT_TOKEN hoặc CHAT_ID.", file=sys.stderr)
        return 1

    config_path = resolve_input_path(args.config, must_exist=True)
    state_path = resolve_input_path(args.state, must_exist=False)

    try:
        routes = load_routes_config(config_path)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"Lỗi đọc cấu hình ({config_path}): {exc}", file=sys.stderr)
        return 1

    active_routes = [r for r in routes if r.enabled]
    if args.route:
        active_routes = [r for r in routes if r.id == args.route]
        if not active_routes:
            print(f"Lỗi: Không tìm thấy route id {args.route!r} trong {config_path}.", file=sys.stderr)
            return 1

    if not active_routes:
        print("Không có tuyến bay nào đang bật (enabled: true).")
        return 0

    if args.days is not None and not 1 <= args.days <= MAX_DAYS_AHEAD:
        print(f"Lỗi: --days phải nằm trong khoảng 1..{MAX_DAYS_AHEAD}.", file=sys.stderr)
        return 1

    state = load_state(state_path)
    routes_state: dict[str, Any] = state.setdefault("routes", {})
    today_date = date.today()
    today_str = today_date.isoformat()
    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

    searcher = SearchDates()
    all_sections: list[tuple[str, list[str]]] = []
    failed_routes: list[str] = []
    succeeded_count = 0

    for route in active_routes:
        effective_route = RouteConfig(
            **{
                **route.__dict__,
                "days_ahead": args.days if args.days is not None else route.days_ahead,
                "init_preview_count": (
                    max(1, args.preview_top)
                    if args.preview_top is not None
                    else route.init_preview_count
                ),
            }
        )
        print(
            f"Đang quét: {effective_route.name} "
            f"({effective_route.origin}->{effective_route.destination}, {effective_route.days_ahead} ngày)..."
        )
        try:
            observations = fetch_route_prices(effective_route, today=today_date, searcher=searcher)
        except Exception as exc:  # noqa: BLE001 - lỗi 1 tuyến không làm dừng các tuyến khác
            print(f"Lỗi khi quét tuyến {effective_route.id}: {exc}", file=sys.stderr)
            failed_routes.append(effective_route.id)
            continue

        if not observations:
            print(f"Cảnh báo: Không tìm thấy chuyến nào cho tuyến {effective_route.id}.", file=sys.stderr)
            continue

        succeeded_count += 1
        eval_res = evaluate_route_prices(
            effective_route,
            observations,
            routes_state.get(effective_route.id),
            today_str=today_str,
            now_iso=now_iso,
        )
        routes_state[effective_route.id] = eval_res.updated_state
        all_sections.extend(eval_res.sections)
        print(
            f"  -> Đã lấy {len(observations)} ngày | "
            f"Khởi tạo: {eval_res.is_first_run} | Giảm giá: {eval_res.drops_count} | Mục tiêu: {eval_res.targets_count}"
        )

    messages = build_message_chunks(all_sections)

    if args.dry_run:
        if messages:
            for idx, msg in enumerate(messages, 1):
                print(f"\n--- Tin nhắn Telegram #{idx} ({len(msg)} ký tự) ---")
                print(msg)
        else:
            print("Không có biến động giảm giá nào đạt ngưỡng.")
        return 1 if failed_routes and succeeded_count == 0 else 0

    if messages:
        with requests.Session() as session:
            send_telegram_messages(session, bot_token, chat_id, messages)
        print(f"Đã gửi {len(messages)} tin nhắn Telegram.")
    else:
        print("Không có biến động giảm giá nào đạt ngưỡng.")

    if succeeded_count > 0:
        save_state(state_path, state)
        print(f"Đã cập nhật trạng thái vào {state_path}.")

    return 1 if failed_routes else 0


if __name__ == "__main__":
    raise SystemExit(main())
