"""«Faqat Tepaga!» (Only Up) integratsiyasi: statik sahifa, Mini App va bot.

O'yin alohida sahifa sifatida ``webapp/onlyup/`` da turadi va FastAPI'ning
``/`` mount'i orqali ``/onlyup/`` manzilida xizmat qiladi. Resurslar (three.js,
GLB modellar, musiqa) lokal nusxada bo'lishi kerak — CDN'ga bog'liqlik yo'q.
"""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
os.environ.setdefault("MINI_APP_URL", "https://revilend.games")
os.environ.setdefault("BOT_USERNAME", "revilend_gamesbot")

from bot.handlers import games_catalog
from core.i18n import t

ROOT = Path(__file__).resolve().parent.parent
WEBAPP_DIR = ROOT / "webapp"
GAME_DIR = WEBAPP_DIR / "onlyup"
GAME_HTML = GAME_DIR / "index.html"
MINI_APP_HTML = WEBAPP_DIR / "index.html"

CONFIG = SimpleNamespace(bot_username="revilend_gamesbot", mini_app_url="https://revilend.games")

# Sahifada faqat rasmiy Telegram SDK tashqi manbadan yuklanadi.
ALLOWED_EXTERNAL = {"https://telegram.org/js/telegram-web-app.js"}


class OnlyUpAssetsTest(unittest.TestCase):
    def test_game_page_and_vendor_files_exist(self) -> None:
        for path in (
            GAME_HTML,
            GAME_DIR / "vendor" / "three.min.js",
            GAME_DIR / "vendor" / "GLTFLoader.js",
            WEBAPP_DIR / "onlyupgame.png",
        ):
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertTrue(path.is_file(), f"{path} topilmadi")

    def test_audio_tracks_are_local(self) -> None:
        for name in (
            "carefree.mp3",
            "heart-of-nowhere.mp3",
            "neon-laser-horizon.mp3",
            "ossuary-6-air.mp3",
        ):
            with self.subTest(track=name):
                self.assertTrue((GAME_DIR / "audio" / name).is_file())

    def test_all_referenced_models_exist_locally(self) -> None:
        html = GAME_HTML.read_text(encoding="utf-8")
        referenced = set(re.findall(r"models/[A-Za-z0-9_./-]+\.glb", html))
        self.assertTrue(referenced, "sahifada model havolalari yo'q")
        for rel in sorted(referenced):
            with self.subTest(model=rel):
                self.assertTrue((GAME_DIR / rel).is_file(), f"{rel} topilmadi")

    def test_page_has_no_external_cdn_dependencies(self) -> None:
        html = GAME_HTML.read_text(encoding="utf-8")
        urls = set(re.findall(r"https?://[^'\"\s()]+", html))
        external = urls - ALLOWED_EXTERNAL
        self.assertEqual(external, set(), f"tashqi havolalar qoldi: {sorted(external)}")
        self.assertIn("vendor/three.min.js", html)
        self.assertIn("vendor/GLTFLoader.js", html)
        self.assertNotIn("plane.glb", html)

    def test_page_integrates_telegram_webapp(self) -> None:
        html = GAME_HTML.read_text(encoding="utf-8")
        self.assertIn('<meta charset="UTF-8" />', html)
        self.assertIn('name="viewport" content=', html)
        self.assertIn("Telegram.WebApp", html)
        self.assertIn("BackButton", html)
        self.assertIn('id="rgBackBtn"', html)


class OnlyUpMiniAppTest(unittest.TestCase):
    def test_games_list_has_sixth_game(self) -> None:
        html = MINI_APP_HTML.read_text(encoding="utf-8")
        self.assertIn('slug: "onlyup"', html)
        self.assertIn('mode: "solo"', html)
        self.assertIn('image: "onlyupgame.png"', html)
        # Kartochka bosilganda alohida sahifaga o'tadi.
        self.assertIn('act === "open-onlyup"', html)
        self.assertIn('window.location.href = "onlyup/"', html)
        self.assertIn("Faol (6)", html)

    def test_solo_game_has_no_matchmaking_button(self) -> None:
        html = MINI_APP_HTML.read_text(encoding="utf-8")
        self.assertIn('var solo = game.mode === "solo";', html)
        self.assertIn("var matchControls = solo", html)

    def test_mini_app_i18n_has_onlyup_in_three_languages(self) -> None:
        js = (WEBAPP_DIR / "js" / "i18n.js").read_text(encoding="utf-8")
        for key in ("game_onlyup_name", "game_onlyup_desc", "games_count"):
            with self.subTest(key=key):
                self.assertEqual(js.count(f"{key}:"), 3, f"{key} uch tilda bo'lishi kerak")
        self.assertEqual(js.count("6 ta öyin mavjud"), 1)
        self.assertEqual(js.count("Доступно 6 игр"), 1)
        self.assertEqual(js.count("6 games available"), 1)


class OnlyUpBotTest(unittest.TestCase):
    def test_catalog_has_onlyup_button(self) -> None:
        with patch.object(games_catalog, "get_config", return_value=CONFIG):
            markup = games_catalog.catalog_keyboard()
        callbacks = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertIn(games_catalog.ONLYUP_CALLBACK, callbacks)

    def test_onlyup_url_points_to_static_page(self) -> None:
        with patch.object(games_catalog, "get_config", return_value=CONFIG):
            self.assertEqual(games_catalog.onlyup_url(), "https://revilend.games/onlyup/")

    def test_keyboard_uses_web_app_then_plain_link(self) -> None:
        with patch.object(games_catalog, "get_config", return_value=CONFIG):
            app_markup = games_catalog.onlyup_keyboard("uz")
            link_markup = games_catalog.onlyup_keyboard("uz", web_app=False)
        app_button = app_markup.inline_keyboard[0][0]
        link_button = link_markup.inline_keyboard[0][0]
        self.assertIsNotNone(app_button.web_app)
        self.assertEqual(app_button.web_app.url, "https://revilend.games/onlyup/")
        self.assertEqual(link_button.url, "https://revilend.games/onlyup/")

    def test_catalog_texts_in_three_languages(self) -> None:
        for key in ("catalog_onlyup", "catalog_btn_onlyup"):
            for language in ("uz", "ru", "en"):
                with self.subTest(key=key, language=language):
                    text = t(language, key)
                    self.assertTrue(text.strip())
        self.assertIn("2000", t("uz", "catalog_onlyup"))


if __name__ == "__main__":
    unittest.main()
