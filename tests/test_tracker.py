import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import theo_doi_ve_may_bay as tracker  # noqa: E402


class TestFlightTracker(unittest.TestCase):
    def test_load_routes_config_supports_one_way_and_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "routes.json"
            cfg.write_text(
                json.dumps(
                    {
                        "defaults": {"currency": "VND", "days_ahead": 45},
                        "routes": [
                            {
                                "id": "han-sgn",
                                "origin": "han",
                                "destination": "sgn",
                                "trip_type": "one_way",
                            },
                            {
                                "id": "han-dad-rt",
                                "origin": "HAN",
                                "destination": "DAD",
                                "trip_type": "round-trip",
                                "trip_days": 4,
                                "airlines": ["vn", "qh"],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            routes = tracker.load_routes_config(cfg)
            self.assertEqual(len(routes), 2)
            self.assertEqual(routes[0].origin, "HAN")
            self.assertEqual(routes[0].days_ahead, 45)
            self.assertEqual(routes[1].trip_type, "round_trip")
            self.assertEqual(routes[1].trip_days, 4)
            self.assertEqual(routes[1].airlines, ("VN", "QH"))

    def test_load_routes_config_rejects_round_trip_without_trip_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "routes.json"
            cfg.write_text(
                json.dumps(
                    {
                        "routes": [
                            {
                                "origin": "HAN",
                                "destination": "DAD",
                                "trip_type": "round_trip",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                tracker.load_routes_config(cfg)

    def test_meets_drop_threshold_any_and_all(self) -> None:
        route_any = tracker.RouteConfig(
            id="r1",
            name="R1",
            origin="HAN",
            destination="SGN",
            min_drop_amount=100_000,
            min_drop_percent=5.0,
            drop_match_mode="any",
        )
        # 2.000.000 -> 1.900.000: giảm đúng 100.000đ (5%)
        self.assertTrue(tracker.meets_drop_threshold(2_000_000, 1_900_000, route_any))
        # 1.000.000 -> 940.000: giảm 60.000đ nhưng 6% (>= 5%) => đạt theo 'any'
        self.assertTrue(tracker.meets_drop_threshold(1_000_000, 940_000, route_any))
        # 2.000.000 -> 1.950.000: giảm 50.000đ (2.5%) => không đạt
        self.assertFalse(tracker.meets_drop_threshold(2_000_000, 1_950_000, route_any))
        # Tăng giá => không báo
        self.assertFalse(tracker.meets_drop_threshold(1_500_000, 1_800_000, route_any))

        route_all = tracker.RouteConfig(
            id="r2",
            name="R2",
            origin="HAN",
            destination="SGN",
            min_drop_amount=100_000,
            min_drop_percent=5.0,
            drop_match_mode="all",
        )
        self.assertFalse(tracker.meets_drop_threshold(1_000_000, 940_000, route_all))
        self.assertTrue(tracker.meets_drop_threshold(1_500_000, 1_350_000, route_all))

    def test_evaluate_first_run_and_subsequent_drop_and_prune(self) -> None:
        route = tracker.RouteConfig(
            id="han-sgn",
            name="Hà Nội → TP.HCM",
            origin="HAN",
            destination="SGN",
            min_drop_amount=100_000,
            min_drop_percent=5.0,
            init_preview_count=2,
            target_price=1_200_000,
        )
        obs_day1 = [
            tracker.PriceObservation("2026-12-20", 1_800_000, "VND"),
            tracker.PriceObservation("2026-12-21", 1_500_000, "VND"),
            tracker.PriceObservation("2026-12-22", 2_100_000, "VND"),
        ]
        res1 = tracker.evaluate_route_prices(
            route,
            obs_day1,
            prev_route_state=None,
            today_str="2026-12-18",
            now_iso="2026-12-18T10:00:00+07:00",
        )
        self.assertTrue(res1.is_first_run)
        self.assertEqual(len(res1.sections), 1)
        self.assertIn("Khởi tạo theo dõi", res1.sections[0][0])
        self.assertEqual(len(res1.sections[0][1]), 2)
        self.assertIn("1.500.000₫", res1.sections[0][1][0])

        # Ngày hôm sau (2026-12-21) qua khứ bị prune; 2026-12-21 giảm còn 1.300.000;
        # 2026-12-22 tăng lên 2.200.000 (không báo); 2026-12-23 ngày mới vào cửa sổ <= target_price
        obs_day2 = [
            tracker.PriceObservation("2026-12-21", 1_300_000, "VND"),
            tracker.PriceObservation("2026-12-22", 2_200_000, "VND"),
            tracker.PriceObservation("2026-12-23", 1_150_000, "VND"),
        ]
        res1.updated_state["dates"]["2026-12-15"] = {"price": 999_000, "lowest_price": 999_000}
        res2 = tracker.evaluate_route_prices(
            route,
            obs_day2,
            prev_route_state=res1.updated_state,
            today_str="2026-12-19",
            now_iso="2026-12-19T10:00:00+07:00",
        )
        self.assertFalse(res2.is_first_run)
        self.assertEqual(res2.drops_count, 1)
        self.assertEqual(res2.targets_count, 1)
        self.assertNotIn("2026-12-15", res2.updated_state["dates"])
        self.assertEqual(res2.updated_state["dates"]["2026-12-21"]["lowest_price"], 1_300_000)

    def test_build_message_chunks_splits_long_lists(self) -> None:
        items = [f"{i}. Tuyến mẫu — <b>1.500.000₫</b>" for i in range(1, 200)]
        chunks = tracker.build_message_chunks([("<b>Header</b>", items)])
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), tracker.TELEGRAM_LIMIT)

    def test_dry_run_does_not_write_state_or_send_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = tmp_path / "routes.json"
            state_path = tmp_path / "state.json"
            cfg.write_text(
                json.dumps(
                    {
                        "routes": [
                            {
                                "id": "han-sgn",
                                "origin": "HAN",
                                "destination": "SGN",
                                "trip_type": "one_way",
                                "days_ahead": 3,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            fake_obs = [tracker.PriceObservation("2026-12-25", 1_650_000, "VND")]
            with (
                patch.object(tracker, "fetch_route_prices", return_value=fake_obs),
                patch.object(tracker, "send_telegram_messages") as mock_send,
            ):
                rc = tracker.main(
                    ["--dry-run", "--config", str(cfg), "--state", str(state_path)]
                )
            self.assertEqual(rc, 0)
            mock_send.assert_not_called()
            self.assertFalse(state_path.exists())


if __name__ == "__main__":
    unittest.main()
