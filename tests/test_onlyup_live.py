"""«Faqat Tepaga!» onlayn rejimi: umumiy maydon va WebSocket kanali.

Testlar server tomonidagi yordamchilarni (ism tozalash, koordinata
chegaralari, identifikatsiya) va ikkita o'yinchi orasidagi broadcast
oqimini tekshiradi.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
os.environ.setdefault("MINI_APP_URL", "https://revilend.games")
os.environ.setdefault("BOT_USERNAME", "revilend_gamesbot")

from api.routers.onlyup_live import (  # noqa: E402
    MAX_NAME_LENGTH,
    clamp_position,
    onlyup_live,
    resolve_player,
    sanitize_name,
)
from api.server import app  # noqa: E402


class OnlyUpLiveHelpersTest(unittest.TestCase):
    def test_sanitize_name_trims_and_limits(self) -> None:
        self.assertEqual(sanitize_name("  Ali   Valiyev \n", "x"), "Ali Valiyev")
        self.assertEqual(len(sanitize_name("a" * 60, "x")), MAX_NAME_LENGTH)
        self.assertEqual(sanitize_name("   ", "O'yinchi 7"), "O'yinchi 7")
        self.assertEqual(sanitize_name(None, "O'yinchi 7"), "O'yinchi 7")

    def test_clamp_position_bounds(self) -> None:
        self.assertEqual(clamp_position(5000, 9999, -5000), (120.0, 2100.0, -120.0))
        self.assertEqual(clamp_position("nan", "x", None), (0.0, 0.0, 0.0))
        self.assertEqual(clamp_position(-3, 12.5, 4), (-3.0, 12.5, 4.0))

    def test_resolve_player_requires_identity_when_guests_disabled(self) -> None:
        with patch.dict(os.environ, {"ALLOW_GUEST_AUTH": "false"}):
            self.assertIsNone(resolve_player("", 1001, "Ali"))

    def test_resolve_player_guest_name(self) -> None:
        with patch.dict(os.environ, {"ALLOW_GUEST_AUTH": "true"}):
            self.assertEqual(resolve_player("", 1001, "  Ali  "), (1001, "Ali"))
            self.assertEqual(
                resolve_player("", 1002, ""), (1002, "O'yinchi 1002")
            )


class OnlyUpLiveSocketTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(
            os.environ,
            {"ALLOW_GUEST_AUTH": "true", "BOT_TOKEN": "", "ONLYUP_IDLE_TIMEOUT": "2"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(app)

    def test_two_players_see_each_other(self) -> None:
        with self.client.websocket_connect(
            "/api/onlyup/live?user_id=5001&name=Ali"
        ) as first:
            welcome = first.receive_json()
            self.assertEqual(welcome["type"], "welcome")
            self.assertEqual(welcome["me"]["name"], "Ali")
            self.assertEqual(welcome["online"], 1)
            self.assertEqual(welcome["players"], [])

            with self.client.websocket_connect(
                "/api/onlyup/live?user_id=5002&name=Vali"
            ) as second:
                joined = first.receive_json()
                self.assertEqual(joined["type"], "join")
                self.assertEqual(joined["player"]["name"], "Vali")
                self.assertEqual(joined["online"], 2)

                second_welcome = second.receive_json()
                self.assertEqual(second_welcome["type"], "welcome")
                names = [player["name"] for player in second_welcome["players"]]
                self.assertIn("Ali", names)

                second.send_json({"type": "move", "x": 12.5, "y": 30, "z": -4, "ry": 1.5})
                moved = first.receive_json()
                self.assertEqual(moved["type"], "move")
                self.assertEqual(moved["id"], 5002)
                self.assertAlmostEqual(moved["x"], 12.5)
                self.assertAlmostEqual(moved["y"], 30.0)
                self.assertAlmostEqual(moved["ry"], 1.5)

            left = first.receive_json()
            self.assertEqual(left["type"], "leave")
            self.assertEqual(left["id"], 5002)
            self.assertEqual(left["online"], 1)

    def test_move_is_clamped(self) -> None:
        with self.client.websocket_connect(
            "/api/onlyup/live?user_id=5003&name=Ali"
        ) as first:
            first.receive_json()
            with self.client.websocket_connect(
                "/api/onlyup/live?user_id=5004&name=Vali"
            ) as second:
                first.receive_json()
                second.receive_json()
                second.send_json({"type": "move", "x": 9999, "y": 9999, "z": -9999, "ry": 0})
                moved = first.receive_json()
                self.assertEqual(moved["x"], 120.0)
                self.assertEqual(moved["y"], 2100.0)
                self.assertEqual(moved["z"], -120.0)

    def test_ping_does_not_move_player(self) -> None:
        with self.client.websocket_connect(
            "/api/onlyup/live?user_id=5005&name=Ali"
        ) as first:
            first.receive_json()
            with self.client.websocket_connect(
                "/api/onlyup/live?user_id=5006&name=Vali"
            ) as second:
                first.receive_json()
                second.receive_json()
                second.send_json({"type": "ping"})
                second.send_json({"type": "move", "x": 1, "y": 2, "z": 3, "ry": 0})
                moved = first.receive_json()
                self.assertEqual(moved["type"], "move")
                self.assertEqual(moved["x"], 1.0)

    def test_connection_without_identity_is_rejected(self) -> None:
        with patch.dict(os.environ, {"ALLOW_GUEST_AUTH": "false"}):
            with self.assertRaises(Exception):
                with self.client.websocket_connect("/api/onlyup/live") as socket:
                    socket.receive_json()

    def test_info_endpoint_reports_online(self) -> None:
        response = self.client.get("/api/onlyup/live/info")
        self.assertEqual(response.status_code, 200)
        self.assertIn("online", response.json())
        self.assertEqual(onlyup_live.online, 0)


if __name__ == "__main__":
    unittest.main()
