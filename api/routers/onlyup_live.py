"""«Faqat Tepaga!» onlayn rejimi: bitta umumiy maydon va WebSocket.

O'yinchi `/onlyup/` sahifasini ochganda brauzer shu kanalga ulanadi va
o'z pozitsiyasini yuboradi. Server barcha ulangan o'yinchilarni bir-biriga
tarqatadi, ya'ni har bir kishi boshqa o'yinchilarni tepasida Telegram
nomi bilan ko'radi.

Xavfsizlik:

* ism **imzolangan** `initData`dan olinadi (`user_id`/`name` faqat
  ``ALLOW_GUEST_AUTH`` yoqilganda, ya'ni lokal sinovda ishlatiladi);
* koordinatalar chegaralanadi (maydon 2000 metr, x/z ±120);
* har bir ulanish uchun sekundiga 25 xabardan ko'p bo'lsa tashlab yuboriladi;
* 45 sekund jim turgin ulanish yopiladi (brauzer yopilib qolsa tozalanadi).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api.auth import DEFAULT_MAX_AGE_SECONDS, InitDataError, guest_auth_allowed, validate_init_data

logger = logging.getLogger(__name__)

router = APIRouter()

ROOM = "onlyup"
MAX_NAME_LENGTH = 24
MAX_XZ = 120.0
MIN_Y = -50.0
MAX_Y = 2100.0
MESSAGES_PER_SECOND = 25
DEFAULT_IDLE_TIMEOUT = 45.0
def idle_timeout() -> float:
    """Jim ulanish qancha sekunddan keyin yopiladi (testda qisqartiriladi)."""
    try:
        return float(os.getenv("ONLYUP_IDLE_TIMEOUT", str(DEFAULT_IDLE_TIMEOUT)))
    except (TypeError, ValueError):
        return DEFAULT_IDLE_TIMEOUT


def sanitize_name(raw: Any, fallback: str) -> str:
    """Ismni tozalaydi: boshqaruv belgilarisiz, 24 belgidan oshmaydi."""
    text = " ".join(str(raw or "").split())
    text = "".join(ch for ch in text if ch.isprintable())
    text = text[:MAX_NAME_LENGTH].strip()
    return text or fallback


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def clamp_position(x: Any, y: Any, z: Any) -> tuple[float, float, float]:
    """Koordinatalarni maydon chegarasiga qisqartiradi."""
    return (
        max(-MAX_XZ, min(MAX_XZ, _number(x))),
        max(MIN_Y, min(MAX_Y, _number(y))),
        max(-MAX_XZ, min(MAX_XZ, _number(z))),
    )


def display_name(user: Any) -> tuple[int, str]:
    """`TelegramUser`dan (id, ko'rinadigan ism) juftligini oladi."""
    user_id = int(getattr(user, "id", 0) or 0)
    full_name = str(getattr(user, "full_name", "") or "").strip()
    username = str(getattr(user, "username", "") or "").strip()
    name = full_name or (f"@{username}" if username else "")
    return user_id, sanitize_name(name, f"O'yinchi {user_id}")


def resolve_player(
    init_data: str, user_id: int | None, name: str
) -> tuple[int, str] | None:
    """Ulanish egasini aniqlaydi: imzo ustuvor, aks holda mehmon rejimi."""
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if init_data and token:
        try:
            max_age = int(os.getenv("INIT_DATA_MAX_AGE", str(DEFAULT_MAX_AGE_SECONDS)))
            return display_name(
                validate_init_data(init_data, token, max_age_seconds=max_age)
            )
        except (InitDataError, ValueError) as exc:
            logger.info("onlyup live: initData rad etildi — %s", exc)
            return None
    if guest_auth_allowed() and user_id is not None and int(user_id) > 0:
        uid = int(user_id)
        return uid, sanitize_name(name, f"O'yinchi {uid}")
    return None


@dataclass
class LivePlayer:
    """Bitta onlayn o'yinchining serverdagi holati."""

    user_id: int
    name: str
    x: float = 0.0
    y: float = 0.2
    z: float = 0.0
    ry: float = 0.0
    last_seen: float = field(default_factory=time.monotonic)

    def payload(self) -> dict[str, Any]:
        return {
            "id": self.user_id,
            "name": self.name,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "z": round(self.z, 2),
            "ry": round(self.ry, 2),
        }


class OnlyUpLive:
    """Bitta umumiy maydon: ulanishlar, pozitsiyalar va broadcast."""

    def __init__(self) -> None:
        self._sockets: dict[WebSocket, LivePlayer] = {}
        self._lock = asyncio.Lock()

    @property
    def online(self) -> int:
        return len(self._sockets)

    async def join(self, websocket: WebSocket, user_id: int, name: str) -> LivePlayer:
        """Ulanishni qabul qiladi va mavjud o'yinchilar ro'yxatini yuboradi."""
        await websocket.accept()
        async with self._lock:
            # Bir foydalanuvchi qayta ulansa, eski ulanishini almashtiramiz.
            for socket, player in list(self._sockets.items()):
                if player.user_id == user_id:
                    self._sockets.pop(socket, None)
            player = LivePlayer(user_id=user_id, name=name)
            others = [item.payload() for item in self._sockets.values()]
            self._sockets[websocket] = player
        await websocket.send_json(
            {
                "type": "welcome",
                "me": player.payload(),
                "players": others,
                "online": self.online,
            }
        )
        await self.broadcast(
            {"type": "join", "player": player.payload(), "online": self.online},
            skip=websocket,
        )
        return player

    async def leave(self, websocket: WebSocket) -> LivePlayer | None:
        """Ulanishni olib tashlaydi va qolganlarga xabar beradi."""
        async with self._lock:
            player = self._sockets.pop(websocket, None)
        if player is None:
            return None
        await self.broadcast(
            {"type": "leave", "id": player.user_id, "online": self.online}
        )
        return player

    async def broadcast(self, payload: dict[str, Any], skip: WebSocket | None = None) -> None:
        """Xabarni barcha ulanishlarga yuboradi; uzilganlarni tozalaydi."""
        async with self._lock:
            targets = [socket for socket in self._sockets if socket is not skip]
        stale: list[WebSocket] = []
        for socket in targets:
            try:
                await socket.send_json(payload)
            except Exception:  # uzilgan ulanish
                stale.append(socket)
        for socket in stale:
            await self.leave(socket)

    def move(self, websocket: WebSocket, x: Any, y: Any, z: Any, ry: Any) -> dict[str, Any] | None:
        """Pozitsiyani yangilaydi va tarqatiladigan xabarni qaytaradi."""
        player = self._sockets.get(websocket)
        if player is None:
            return None
        px, py, pz = clamp_position(x, y, z)
        if (px, py, pz) != (player.x, player.y, player.z):
            player.x, player.y, player.z = px, py, pz
        player.ry = _number(ry)
        player.last_seen = time.monotonic()
        return {
            "type": "move",
            "id": player.user_id,
            "x": round(player.x, 2),
            "y": round(player.y, 2),
            "z": round(player.z, 2),
            "ry": round(player.ry, 2),
        }

    def touch(self, websocket: WebSocket) -> None:
        """Pozitsiyani o'zgartirmasdan ulanishni tirik deb belgilaydi."""
        player = self._sockets.get(websocket)
        if player is not None:
            player.last_seen = time.monotonic()

    def players(self) -> list[dict[str, Any]]:
        return [player.payload() for player in self._sockets.values()]


onlyup_live = OnlyUpLive()


@router.get("/api/onlyup/live/info")
async def onlyup_live_info() -> dict[str, Any]:
    """Onlayn o'yinchilar soni va ro'yxati (HUD va katalog uchun)."""
    return {"room": ROOM, "online": onlyup_live.online, "players": onlyup_live.players()}


@router.websocket("/api/onlyup/live")
async def onlyup_live_socket(
    websocket: WebSocket,
    init_data: str = "",
    user_id: int | None = None,
    name: str = "",
) -> None:
    """Umumiy maydon kanali: har bir o'yinchi pozitsiyasini yuboradi.

    Birinchi javob ``welcome`` — o'z identifikatori, ismi va mavjud
    o'yinchilar ro'yxati.
    """
    identity = resolve_player(init_data, user_id, name)
    if identity is None:
        await websocket.close(code=4401)
        return

    player_user_id, player_name = identity
    await onlyup_live.join(websocket, player_user_id, player_name)
    budget = float(MESSAGES_PER_SECOND)
    last_refill = time.monotonic()
    try:
        while True:
            try:
                raw = await asyncio.wait_for(
                    websocket.receive_json(), timeout=idle_timeout()
                )
            except asyncio.TimeoutError:
                logger.info("onlyup live: jim ulanish yopildi (%s)", player_user_id)
                break

            now = time.monotonic()
            budget = min(
                float(MESSAGES_PER_SECOND),
                budget + (now - last_refill) * MESSAGES_PER_SECOND,
            )
            last_refill = now
            if budget < 1.0:
                continue  # sekundiga 25 xabardan ko'p: tashlab yuboramiz
            budget -= 1.0

            if not isinstance(raw, dict):
                continue
            kind = str(raw.get("type") or "move")
            if kind == "ping":
                onlyup_live.touch(websocket)
                continue
            if kind != "move":
                continue
            payload = onlyup_live.move(
                websocket,
                raw.get("x"),
                raw.get("y"),
                raw.get("z"),
                raw.get("ry"),
            )
            if payload is not None:
                await onlyup_live.broadcast(payload, skip=websocket)
    except WebSocketDisconnect:
        pass
    except Exception:  # pragma: no cover - kutilmagan tok uzilishi
        logger.exception("onlyup live: ulanish xatosi (%s)", player_user_id)
    finally:
        await onlyup_live.leave(websocket)
