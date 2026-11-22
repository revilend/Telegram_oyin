"""«Faqat Tepaga!» run API'si: start/finish/state/leaderboard va anti-cheat.

Testlar jarayon xotirasidagi iqtisod bilan ishlaydi (`SUPABASE_*` bo'sh) va
vaqtni `now` parametri orqali boshqaradi, shuning uchun kunlik shift va run
muddati kabi qoidalar haqiqiy kutishsiz tekshiriladi.
"""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
os.environ.setdefault("MINI_APP_URL", "https://revilend.games")
os.environ.setdefault("BOT_USERNAME", "revilend_gamesbot")

from api.server import app  # noqa: E402
from core.economy import EconomyStore  # noqa: E402
from core.onlyup import (  # noqa: E402
    MAX_HEIGHT,
    OnlyUpLimit,
    OnlyUpRejected,
    OnlyUpStore,
    daily_coin_cap,
    max_coins,
    set_onlyup_store,
)
from core.rate_limit import reset_rate_limits  # noqa: E402

BASE_ENV = {
    "ALLOW_GUEST_AUTH": "true",
    "SUPABASE_URL": "",
    "SUPABASE_KEY": "",
    "SUPABASE_SERVICE_ROLE_KEY": "",
    "BOT_TOKEN": "",
    "ONLYUP_RUN_SECRET": "test-secret",
    "ONLYUP_AWARD_ENABLED": "true",
    "ONLYUP_DAILY_COIN_CAP": "3000",
}


class StoreTestCase(unittest.TestCase):
    """To'g'ridan-to'g'ri store testlari uchun umumiy sozlama."""

    def setUp(self) -> None:
        self.env = patch.dict(os.environ, dict(BASE_ENV))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.economy = EconomyStore(url="", key="")
        self.store = OnlyUpStore(economy=self.economy)
        self.t0 = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)

    def start(self, user_id: int, when: datetime | None = None) -> dict:
        return self.store.start_run(user_id, "classic", now=when or self.t0)

    def finish(
        self,
        user_id: int,
        run: dict,
        *,
        height: float,
        coins: int,
        duration: float,
        when: datetime | None = None,
        **kwargs,
    ) -> dict:
        moment = when or (self.t0 + timedelta(seconds=duration + 30))
        return self.store.finish_run(
            user_id,
            run["run_id"],
            run["token"],
            height=height,
            coins=coins,
            duration=duration,
            now=moment,
            **kwargs,
        )


class OnlyUpStoreRulesTest(StoreTestCase):
    def test_coin_cap_truncates_instead_of_rejecting(self) -> None:
        run = self.start(9001)
        result = self.finish(
            9001, run, height=1000, coins=5000, duration=110, when=self.t0 + timedelta(seconds=200)
        )
        cap = max_coins(1000, 110)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["coins_added"], cap)
        self.assertTrue(result["coins_capped"])
        self.assertTrue(result["suspect"])
        self.assertEqual(self.economy.get_user(9001).coins, 100 + cap)

    def test_daily_coin_cap_applies_across_runs(self) -> None:
        with patch.dict(os.environ, {"ONLYUP_DAILY_COIN_CAP": "100"}):
            first = self.start(9002)
            first_result = self.finish(
                9002,
                first,
                height=100,
                coins=1000,
                duration=120,
                when=self.t0 + timedelta(seconds=130),
            )
            self.assertEqual(first_result["coins_added"], 100)
            self.assertEqual(self.store.earned_today(9002, self.t0), 100)

            later = self.t0 + timedelta(hours=1)
            second = self.start(9002, later)
            second_result = self.finish(
                9002,
                second,
                height=100,
                coins=1000,
                duration=120,
                when=later + timedelta(seconds=130),
            )
        self.assertEqual(second_result["coins_added"], 0)
        self.assertTrue(second_result["coins_capped"])
        self.assertEqual(second_result["daily_left"], 0)
        self.assertEqual(self.economy.get_user(9002).coins, 200)

    def test_best_is_monotonic(self) -> None:
        first = self.start(9003)
        self.finish(
            9003, first, height=500, coins=10, duration=120, when=self.t0 + timedelta(seconds=200)
        )
        later = self.t0 + timedelta(hours=1)
        second = self.start(9003, later)
        second_result = self.finish(
            9003,
            second,
            height=100,
            coins=10,
            duration=60,
            when=later + timedelta(seconds=90),
        )
        self.assertFalse(second_result["new_record"])
        self.assertEqual(second_result["best"], 500.0)
        self.assertEqual(self.store.state(9003, later)["best"], 500.0)

    def test_shadow_mode_awards_no_coins_but_keeps_record(self) -> None:
        with patch.dict(os.environ, {"ONLYUP_AWARD_ENABLED": "false"}):
            run = self.start(9004)
            result = self.finish(9004, run, height=200, coins=250, duration=60)
            state = self.store.state(9004, self.t0 + timedelta(hours=1))
        self.assertEqual(result["coins_added"], 0)
        self.assertFalse(result["award_enabled"])
        self.assertEqual(self.economy.get_user(9004).coins, 100)
        self.assertEqual(state["best"], 200.0)
        self.assertEqual(state["earned_today"], 0)

    def test_finish_is_idempotent(self) -> None:
        run = self.start(9005)
        first = self.finish(9005, run, height=150, coins=100, duration=60)
        second = self.finish(9005, run, height=150, coins=100, duration=60)
        self.assertEqual(first["coins_added"], second["coins_added"])
        self.assertEqual(first["best"], second["best"])
        self.assertEqual(self.economy.get_user(9005).coins, 100 + first["coins_added"])
        self.assertEqual(self.store.ledger_size(), 1)
        self.assertEqual(self.store.state(9005, self.t0)["runs"], 1)

    def test_impossible_height_and_speed_are_rejected(self) -> None:
        run = self.start(9006)
        with self.assertRaises(OnlyUpRejected):
            self.finish(9006, run, height=MAX_HEIGHT + 1, coins=0, duration=300)
        self.assertEqual(self.store.run_record(run["run_id"])["status"], "rejected")

        run = self.start(9007)
        with self.assertRaises(OnlyUpRejected):
            self.finish(9007, run, height=1000, coins=0, duration=20)
        self.assertEqual(self.store.run_record(run["run_id"])["status"], "rejected")

    def test_expired_run_is_rejected(self) -> None:
        run = self.start(9008)
        late = self.t0 + timedelta(seconds=6 * 3600)
        with self.assertRaises(OnlyUpRejected):
            self.finish(9008, run, height=100, coins=10, duration=60, when=late)

    def test_foreign_user_and_bad_token_are_forbidden(self) -> None:
        run = self.start(9009)
        from core.onlyup import OnlyUpForbidden

        with self.assertRaises(OnlyUpForbidden):
            self.store.finish_run(
                9010,
                run["run_id"],
                run["token"],
                height=100,
                coins=10,
                duration=60,
                now=self.t0 + timedelta(seconds=90),
            )
        with self.assertRaises(OnlyUpForbidden):
            self.store.finish_run(
                9009,
                run["run_id"],
                "0" * 64,
                height=100,
                coins=10,
                duration=60,
                now=self.t0 + timedelta(seconds=90),
            )

    def test_daily_run_limit(self) -> None:
        with patch.dict(os.environ, {"ONLYUP_DAILY_RUN_LIMIT": "2"}):
            self.start(9011, self.t0)
            self.start(9011, self.t0 + timedelta(minutes=1))
            with self.assertRaises(OnlyUpLimit):
                self.start(9011, self.t0 + timedelta(minutes=2))

    def test_daily_cap_default(self) -> None:
        self.assertEqual(daily_coin_cap(), 3000)


class OnlyUpApiTest(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        set_onlyup_store(self.store)
        self.addCleanup(set_onlyup_store, None)
        reset_rate_limits()
        self.addCleanup(reset_rate_limits)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _start(self, user_id: int, mode: str = "classic"):
        return self.client.post(
            "/api/onlyup/run/start", json={"user_id": user_id, "mode": mode}
        )

    def _finish(self, user_id: int, run: dict, **overrides):
        body = {
            "user_id": user_id,
            "run_id": run["run_id"],
            "token": run["token"],
            "height": 40,
            "coins": 10,
            "duration": 6,
        }
        body.update(overrides)
        return self.client.post("/api/onlyup/run/finish", json=body)

    def test_start_requires_initdata(self) -> None:
        with patch.dict(os.environ, {"ALLOW_GUEST_AUTH": "false"}):
            response = self.client.post("/api/onlyup/run/start", json={})
        self.assertEqual(response.status_code, 401)

    def test_start_finish_and_state(self) -> None:
        started = self._start(9101)
        self.assertEqual(started.status_code, 200)
        run = started.json()
        self.assertIn("token", run)
        response = self._finish(9101, run, coins=50)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["accepted"])
        self.assertEqual(payload["coins_added"], 50)

        state = self.client.get("/api/onlyup/state", params={"user_id": 9101})
        self.assertEqual(state.status_code, 200)
        state_payload = state.json()
        self.assertEqual(state_payload["best"], 40.0)
        self.assertEqual(state_payload["earned_today"], 50)
        self.assertEqual(state_payload["coins"], 150)

    def test_finish_twice_adds_coins_once(self) -> None:
        run = self._start(9102).json()
        first = self._finish(9102, run, coins=40).json()
        second = self._finish(9102, run, coins=40).json()
        self.assertEqual(first["coins_added"], second["coins_added"])
        self.assertEqual(self.economy.get_user(9102).coins, 100 + 40)

    def test_foreign_run_is_rejected(self) -> None:
        run = self._start(9103).json()
        response = self._finish(9104, run)
        self.assertEqual(response.status_code, 403)

    def test_height_over_limit_marks_run_rejected(self) -> None:
        run = self._start(9105).json()
        response = self._finish(9105, run, height=5000, duration=400)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.store.run_record(run["run_id"])["status"], "rejected")

    def test_impossible_speed_is_rejected(self) -> None:
        run = self._start(9106).json()
        response = self._finish(9106, run, height=1000, duration=20)
        self.assertEqual(response.status_code, 422)

    def test_leaderboard_orders_by_best(self) -> None:
        low = self._start(9107).json()
        self.assertEqual(self._finish(9107, low, height=60, duration=10).status_code, 200)
        high = self._start(9108).json()
        self.assertEqual(self._finish(9108, high, height=120, duration=20).status_code, 200)

        response = self.client.get("/api/onlyup/leaderboard")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        ids = [item["user_id"] for item in payload["top"]]
        self.assertEqual(ids[:2], [9108, 9107])
        self.assertEqual(payload["total"], 2)

    def test_rate_limit_blocks_rapid_starts(self) -> None:
        statuses = [self._start(9109).status_code for _ in range(3)]
        self.assertEqual(statuses[:2], [200, 200])
        self.assertEqual(statuses[2], 429)

    def test_bad_period_returns_422(self) -> None:
        response = self.client.get(
            "/api/onlyup/leaderboard", params={"period": "month"}
        )
        self.assertEqual(response.status_code, 422)


class OnlyUpSchemaTest(unittest.TestCase):
    def test_schema_has_onlyup_tables_and_columns(self) -> None:
        schema = (Path(__file__).resolve().parent.parent / "core" / "schema.sql").read_text(
            encoding="utf-8"
        )
        for fragment in (
            "onlyup_best",
            "onlyup_speedrun",
            "onlyup_runs",
            "onlyup_coins_lifetime",
            "create table if not exists public.onlyup_runs",
            "create table if not exists public.coin_transactions",
            "unique (source, ref)",
        ):
            self.assertIn(fragment, schema)


if __name__ == "__main__":
    unittest.main()
