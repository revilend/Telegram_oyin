"""«Faqat Tepaga!» (Only Up) natijalarini server tomonda qabul qilish.

O'yin fizikasi brauzerda bo'lgani uchun klient raqamlari ishonchsiz. Shu
sababli tanga har bir pickup uchun emas, **tugagan yugurish (run)** uchun
beriladi va server quyidagi qatlamlar bilan himoyalanadi:

* `POST /api/onlyup/run/start` — imzolangan `initData` bilan run ochadi va
  HMAC token qaytaradi; token `finish`da qaytarilmasa run qabul qilinmaydi;
* chegara tekshiruvlari — balandlik 0–2000 m, davomiylik 5–7200 s,
  `height <= 9.4 × duration` (eng tez vertikal ko'tarilish) va run vaqtiga
  moslik (`duration` devor soatidan oshib ketmaydi);
* tanga shifti — `2.2 × height + 80 × min(1, duration / 120)` va kuniga
  `ONLYUP_DAILY_COIN_CAP` (standart 3000); shiftdan oshgan qism kesiladi;
* ledger — har bir to'lov `coin_transactions` ga `(source='onlyup', ref=run_id)`
  unikal yozuvi bilan tushadi, ya'ni takroriy to'lov texnik jihatdan yo'q;
* shadow rejim — `ONLYUP_AWARD_ENABLED` o'chirilgan (standart) holda runlar
  qabul qilinadi va rekord yangilanadi, lekin tanga qo'shilmaydi.

Muhim cheklov: to'liq anti-cheat mumkin emas (fizika klientda), shiftlar
iqtisodiy zararni cheklaydi, «hamma rekord haqiqiy» kafolatini bermaydi.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from core.db import safe_insert, safe_update
from core.economy import EconomyStore, get_economy, is_test_bot_id

logger = logging.getLogger(__name__)

RUNS_TABLE = "onlyup_runs"
COIN_TX_TABLE = "coin_transactions"
USERS_TABLE = "users"
USERS_ID_COLUMN = "telegram_id"

MODES: tuple[str, ...] = ("classic", "checkpoint", "speedrun200")
DEFAULT_MODE = "classic"

MAX_HEIGHT = 2000.0
SPRINT_SPEED = 9.4
MIN_DURATION = 5.0
MAX_DURATION = 7200.0
MAX_COINS_CLIENT = 1_000_000

COINS_PER_METER = 2.2
COINS_TIME_BONUS = 80.0
DAILY_COIN_CAP = 3000
DAILY_RUN_LIMIT = 200
RUN_TTL_SECONDS = 7200

#: `finish`dagi davomiylik devor soatidan shuncha sekundga oshib ketishi mumkin.
DURATION_GRACE_SECONDS = 60.0

DB_RUN_COLUMNS: tuple[str, ...] = (
    "run_id",
    "telegram_id",
    "mode",
    "status",
    "started_at",
    "finished_at",
    "height",
    "coins_client",
    "coins_awarded",
    "coins_capped",
    "duration",
    "falls",
    "suspect",
    "reason",
    "result",
)


class OnlyUpError(Exception):
    """Only Up amali bajarilmaydigan holat (router uni HTTP kodga aylantiradi)."""

    status_code = 400


class OnlyUpNotFound(OnlyUpError):
    status_code = 404


class OnlyUpForbidden(OnlyUpError):
    status_code = 403


class OnlyUpRejected(OnlyUpError):
    """Run anti-cheat tekshiruvidan o'tmadi."""

    status_code = 422


class OnlyUpLimit(OnlyUpError):
    """Kunlik run limiti yoki so'rov chastotasi oshdi."""

    status_code = 429


def _now_moment() -> datetime:
    return datetime.now(timezone.utc)


def _env_flag(name: str, default: bool = False) -> bool:
    value = (os.getenv(name) or "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def award_enabled() -> bool:
    """Tanga berish yoqilganmi (`ONLYUP_AWARD_ENABLED`, standart — o'chirilgan)."""
    return _env_flag("ONLYUP_AWARD_ENABLED", False)


def daily_coin_cap() -> int:
    return _env_int("ONLYUP_DAILY_COIN_CAP", DAILY_COIN_CAP)


def daily_run_limit() -> int:
    return max(1, _env_int("ONLYUP_DAILY_RUN_LIMIT", DAILY_RUN_LIMIT))


def run_ttl_seconds() -> int:
    return max(60, _env_int("ONLYUP_RUN_TTL", RUN_TTL_SECONDS))


def normalize_mode(raw: Any) -> str:
    """Run rejimini tekshiradi va standart qiymatga keltiradi."""
    mode = str(raw or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        raise OnlyUpRejected(
            f"Rejim noto'g'ri: {raw!r}. Ruxsat etilgan: {', '.join(MODES)}"
        )
    return mode


def max_coins(height: float, duration: float) -> int:
    """Bir run uchun fizik jihatdan mumkin bo'lgan tanga shifti."""
    height = max(0.0, float(height))
    duration = max(0.0, float(duration))
    bonus = COINS_TIME_BONUS * min(1.0, duration / 120.0)
    return int(math.floor(COINS_PER_METER * height + bonus))


def _secret() -> str:
    return (
        (os.getenv("ONLYUP_RUN_SECRET") or "").strip()
        or (os.getenv("BOT_TOKEN") or "").strip()
        or "onlyup-dev-secret"
    )


def make_token(user_id: int, run_id: str, mode: str, issued_at: int) -> str:
    """`finish` uchun HMAC token: foydalanuvchi, run, rejim va vaqtga bog'langan."""
    payload = f"{int(user_id)}:{run_id}:{mode}:{int(issued_at)}"
    return hmac.new(
        _secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def verify_token(
    token: str, user_id: int, run_id: str, mode: str, issued_at: int
) -> bool:
    expected = make_token(user_id, run_id, mode, issued_at)
    return bool(token) and hmac.compare_digest(expected, str(token))


def _as_moment(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _day_start(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _number(value: Any, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise OnlyUpRejected(f"{field} son bo'lishi kerak") from exc
    if not math.isfinite(result):
        raise OnlyUpRejected(f"{field} chekli son bo'lishi kerak")
    return result


class OnlyUpStore:
    """Run hayotiy sikli, anti-cheat, tanga shifti va reyting."""

    def __init__(self, economy: EconomyStore | None = None) -> None:
        self.economy = economy if economy is not None else get_economy()
        self._lock = threading.RLock()
        # Supabase o'chirilgan (lokal/test) rejim uchun jarayon xotirasi.
        self._runs: dict[str, dict[str, Any]] = {}
        self._stats: dict[int, dict[str, Any]] = {}
        self._ledger: set[str] = set()

    # ------------------------------------------------------------------
    # Umumiy yordamchilar
    # ------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(getattr(self.economy, "enabled", False))

    @property
    def client(self) -> Any:
        return self.economy.client

    def _select_one(self, table: str, **filters: Any) -> dict[str, Any] | None:
        query = self.client.table(table).select("*")
        for column, value in filters.items():
            query = query.eq(column, value)
        rows = query.limit(1).execute().data or []
        return dict(rows[0]) if rows else None

    def _stats_for(self, user_id: int) -> dict[str, Any]:
        """Foydalanuvchi Only Up statistikasi (baza yoki xotira)."""
        uid = int(user_id)
        with self._lock:
            cached = self._stats.get(uid)
        if self.enabled:
            try:
                row = self._select_one(USERS_TABLE, **{USERS_ID_COLUMN: uid}) or {}
            except Exception:
                logger.exception("onlyup: foydalanuvchi statistikasini o'qib bo'lmadi: %s", uid)
                row = {}
            if row:
                return {
                    "best": float(row.get("onlyup_best") or 0.0),
                    "speedrun": float(row.get("onlyup_speedrun") or 0.0),
                    "runs": int(row.get("onlyup_runs") or 0),
                    "lifetime": int(row.get("onlyup_coins_lifetime") or 0),
                }
        if cached is not None:
            return dict(cached)
        return {"best": 0.0, "speedrun": 0.0, "runs": 0, "lifetime": 0}

    def _save_stats(
        self,
        user_id: int,
        *,
        best: float,
        speedrun: float,
        runs: int,
        lifetime: int,
    ) -> None:
        uid = int(user_id)
        with self._lock:
            self._stats[uid] = {
                "best": float(best),
                "speedrun": float(speedrun),
                "runs": int(runs),
                "lifetime": int(lifetime),
            }
        if not self.enabled:
            return
        try:
            safe_update(
                self.client,
                USERS_TABLE,
                {
                    "onlyup_best": float(best),
                    "onlyup_speedrun": float(speedrun),
                    "onlyup_runs": int(runs),
                    "onlyup_coins_lifetime": int(lifetime),
                },
                {USERS_ID_COLUMN: uid},
            )
        except Exception:
            logger.exception("onlyup: statistikani saqlab bo'lmadi: %s", uid)

    # ------------------------------------------------------------------
    # Run yozuvlari
    # ------------------------------------------------------------------
    def _store_run_memory(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._runs[str(row["run_id"])] = dict(row)

    def _persist_new_run(self, row: dict[str, Any]) -> None:
        if not self.enabled:
            return
        payload = {
            key: (
                value.isoformat()
                if isinstance(value, datetime)
                else value
            )
            for key, value in row.items()
            if key in DB_RUN_COLUMNS
        }
        safe_insert(self.client, RUNS_TABLE, payload)

    def _persist_run_update(self, row: dict[str, Any]) -> None:
        if not self.enabled:
            return
        payload = {
            key: (
                value.isoformat()
                if isinstance(value, datetime)
                else value
            )
            for key, value in row.items()
            if key in DB_RUN_COLUMNS and key not in {"run_id", "telegram_id"}
        }
        safe_update(
            self.client,
            RUNS_TABLE,
            payload,
            {"run_id": str(row["run_id"])},
        )

    def _load_run(self, run_id: str) -> dict[str, Any] | None:
        key = str(run_id)
        with self._lock:
            row = self._runs.get(key)
        if row is not None:
            return dict(row)
        if not self.enabled:
            return None
        try:
            row = self._select_one(RUNS_TABLE, run_id=key)
        except Exception:
            logger.exception("onlyup: runni o'qib bo'lmadi: %s", key)
            return None
        if row is None:
            return None
        row["started_at"] = _as_moment(row.get("started_at"))
        row["finished_at"] = _as_moment(row.get("finished_at"))
        with self._lock:
            self._runs[key] = dict(row)
        return row

    def run_record(self, run_id: str) -> dict[str, Any] | None:
        """Run yozuvi (testlar va admin ko'rinishi uchun)."""
        row = self._load_run(run_id)
        return dict(row) if row is not None else None

    def _expire_open_runs(self, user_id: int, moment: datetime) -> None:
        cutoff = moment - timedelta(seconds=run_ttl_seconds())
        uid = int(user_id)
        with self._lock:
            for row in self._runs.values():
                if (
                    int(row.get("telegram_id") or 0) == uid
                    and row.get("status") == "open"
                    and _as_moment(row.get("started_at")) is not None
                    and _as_moment(row.get("started_at")) < cutoff
                ):
                    row["status"] = "expired"
                    row["reason"] = "run_expired"
        if not self.enabled:
            return
        try:
            (
                self.client.table(RUNS_TABLE)
                .update({"status": "expired", "reason": "run_expired"})
                .eq("telegram_id", uid)
                .eq("status", "open")
                .lt("started_at", cutoff.isoformat())
                .execute()
            )
        except Exception:
            logger.info("onlyup: eski ochiq runlarni tozalab bo'lmadi: %s", uid)

    def _runs_started_today(self, user_id: int, moment: datetime) -> int:
        uid = int(user_id)
        start = _day_start(moment)
        if not self.enabled:
            with self._lock:
                return sum(
                    1
                    for row in self._runs.values()
                    if int(row.get("telegram_id") or 0) == uid
                    and (_as_moment(row.get("started_at")) or start) >= start
                )
        try:
            rows = (
                self.client.table(RUNS_TABLE)
                .select("run_id")
                .eq("telegram_id", uid)
                .gte("started_at", start.isoformat())
                .execute()
                .data
                or []
            )
            return len(rows)
        except Exception:
            logger.exception("onlyup: kunlik runlarni sanab bo'lmadi: %s", uid)
            return 0

    # ------------------------------------------------------------------
    # Start
    # ------------------------------------------------------------------
    def start_run(
        self,
        user_id: int,
        mode: str = DEFAULT_MODE,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Yangi run ochadi va `finish` uchun token qaytaradi."""
        uid = int(user_id)
        if uid <= 0:
            raise OnlyUpForbidden("Foydalanuvchi aniqlanmadi")
        normalized = normalize_mode(mode)
        moment = now or _now_moment()
        self._expire_open_runs(uid, moment)
        used = self._runs_started_today(uid, moment)
        if used >= daily_run_limit():
            raise OnlyUpLimit(
                f"Kunlik run limiti tugadi ({daily_run_limit()} ta). Ertaga qayta urinib ko'ring."
            )

        run_id = str(uuid.uuid4())
        issued_at = int(moment.timestamp())
        token = make_token(uid, run_id, normalized, issued_at)
        row: dict[str, Any] = {
            "run_id": run_id,
            "telegram_id": uid,
            "mode": normalized,
            "status": "open",
            "started_at": moment,
            "finished_at": None,
            "height": None,
            "coins_client": None,
            "coins_awarded": 0,
            "coins_capped": False,
            "duration": None,
            "falls": None,
            "suspect": False,
            "reason": "",
            "result": {},
        }
        self._store_run_memory(row)
        try:
            self._persist_new_run(row)
        except Exception:
            with self._lock:
                self._runs.pop(run_id, None)
            logger.exception("onlyup: runni saqlab bo'lmadi: %s", run_id)
            raise OnlyUpError("Run yozuvini saqlab bo'lmadi") from None
        return {
            "run_id": run_id,
            "token": token,
            "mode": normalized,
            "server_time": issued_at,
            "expires_in": run_ttl_seconds(),
            "award_enabled": award_enabled(),
        }

    # ------------------------------------------------------------------
    # Finish
    # ------------------------------------------------------------------
    def _reject_run(self, row: dict[str, Any], reason: str, moment: datetime) -> None:
        row["status"] = "rejected"
        row["reason"] = reason
        row["finished_at"] = moment
        with self._lock:
            self._runs[str(row["run_id"])] = dict(row)
        try:
            self._persist_run_update(row)
        except Exception:
            logger.exception("onlyup: rad etilgan runni saqlab bo'lmadi: %s", row["run_id"])
        raise OnlyUpRejected(reason)

    def finish_run(
        self,
        user_id: int,
        run_id: str,
        token: str,
        *,
        mode: str | None = None,
        height: Any = 0,
        coins: Any = 0,
        duration: Any = 0,
        falls: Any = 0,
        speedrun_200: Any = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Runni tekshiradi, kerak bo'lsa tanga qo'shadi va natijani qaytaradi."""
        uid = int(user_id)
        moment = now or _now_moment()
        row = self._load_run(run_id)
        if row is None:
            raise OnlyUpNotFound("Run topilmadi")
        if int(row.get("telegram_id") or 0) != uid:
            raise OnlyUpForbidden("Bu run boshqa foydalanuvchiga tegishli")

        run_mode = str(row.get("mode") or DEFAULT_MODE)
        started_at = _as_moment(row.get("started_at")) or moment
        issued_at = int(started_at.timestamp())
        if not verify_token(token, uid, str(row["run_id"]), run_mode, issued_at):
            raise OnlyUpForbidden("Run tokeni noto'g'ri")

        status = str(row.get("status") or "open")
        if status == "finished":
            stored = dict(row.get("result") or {})
            stored.setdefault("accepted", True)
            stored.setdefault("run_id", str(row["run_id"]))
            stored.setdefault("coins_added", int(row.get("coins_awarded") or 0))
            stored.setdefault("coins_capped", bool(row.get("coins_capped")))
            return stored
        if status == "rejected":
            raise OnlyUpRejected(str(row.get("reason") or "Run rad etilgan"))
        if status == "expired":
            raise OnlyUpRejected("Run muddati o'tgan")

        if mode is not None and normalize_mode(mode) != run_mode:
            self._reject_run(row, "mode_mismatch", moment)

        elapsed = (moment - started_at).total_seconds()
        if elapsed > run_ttl_seconds():
            self._reject_run(row, "run_expired", moment)

        height_value = _number(height, "height")
        duration_value = _number(duration, "duration")
        coins_value = _number(coins, "coins")
        falls_value = max(0, int(_number(falls, "falls")))

        if not (0.0 <= height_value <= MAX_HEIGHT):
            self._reject_run(row, "height_out_of_range", moment)
        if not (MIN_DURATION <= duration_value <= MAX_DURATION):
            self._reject_run(row, "duration_out_of_range", moment)
        if height_value > SPRINT_SPEED * duration_value + 30.0:
            self._reject_run(row, "impossible_speed", moment)
        if duration_value > elapsed + DURATION_GRACE_SECONDS:
            self._reject_run(row, "duration_mismatch", moment)
        if coins_value < 0 or coins_value > MAX_COINS_CLIENT or coins_value != int(coins_value):
            self._reject_run(row, "coins_invalid", moment)

        client_coins = int(coins_value)
        cap = max_coins(height_value, duration_value)
        earned = self.earned_today(uid, moment)
        daily_left = max(0, daily_coin_cap() - earned)
        awarded = min(client_coins, cap, daily_left)
        awarding = award_enabled()
        if not awarding:
            awarded = 0
        awarded = max(0, int(awarded))
        capped = awarding and client_coins > awarded

        reasons: list[str] = []
        if client_coins > cap:
            reasons.append("coins_over_cap")
        if duration_value < height_value / SPRINT_SPEED + 1.0:
            reasons.append("near_max_speed")
        if height_value >= MAX_HEIGHT and duration_value < height_value / SPRINT_SPEED + 30.0:
            reasons.append("max_height_fast")
        suspect = bool(reasons)
        reason = ",".join(reasons)

        stats = self._stats_for(uid)
        best_before = float(stats["best"])
        new_best = max(best_before, height_value)
        new_record = height_value > best_before
        prev_speedrun = float(stats["speedrun"])
        speedrun_value = _number(speedrun_200, "speedrun_200") if speedrun_200 not in (None, "") else 0.0
        if speedrun_value > 0:
            new_speedrun = (
                min(prev_speedrun, speedrun_value) if prev_speedrun > 0 else speedrun_value
            )
        else:
            new_speedrun = prev_speedrun

        result: dict[str, Any] = {
            "accepted": True,
            "run_id": str(row["run_id"]),
            "mode": run_mode,
            "height": round(height_value, 1),
            "best": round(new_best, 1),
            "new_record": new_record,
            "coins_client": client_coins,
            "coins_added": awarded,
            "coins_capped": capped,
            "daily_left": max(0, daily_left - awarded),
            "award_enabled": awarding,
            "suspect": suspect,
            "reason": reason,
        }

        if awarded > 0:
            self._pay_coins(uid, awarded, str(row["run_id"]))
        self._save_stats(
            uid,
            best=new_best,
            speedrun=new_speedrun,
            runs=int(stats["runs"]) + 1,
            lifetime=int(stats["lifetime"]) + awarded,
        )

        row.update(
            {
                "status": "finished",
                "finished_at": moment,
                "height": height_value,
                "coins_client": client_coins,
                "coins_awarded": awarded,
                "coins_capped": capped,
                "duration": duration_value,
                "falls": falls_value,
                "suspect": suspect,
                "reason": reason,
                "result": result,
            }
        )
        with self._lock:
            self._runs[str(row["run_id"])] = dict(row)
        try:
            self._persist_run_update(row)
        except Exception:
            logger.exception("onlyup: natijani saqlab bo'lmadi: %s", row["run_id"])
        return dict(result)

    # ------------------------------------------------------------------
    # Tanga ledgeri
    # ------------------------------------------------------------------
    def _ledger_exists(self, run_id: str) -> bool:
        if not self.enabled:
            with self._lock:
                return str(run_id) in self._ledger
        try:
            row = self._select_one(
                COIN_TX_TABLE, source="onlyup", ref=str(run_id)
            )
        except Exception:
            return False
        return row is not None

    def _pay_coins(self, user_id: int, amount: int, run_id: str) -> bool:
        """Tanga qo'shadi; ledger `ref` unikal bo'lgani uchun faqat bir marta."""
        if int(amount) <= 0:
            return False
        uid = int(user_id)
        ref = str(run_id)
        if not self.enabled:
            with self._lock:
                if ref in self._ledger:
                    return False
                self._ledger.add(ref)
            self.economy.add_coins(uid, int(amount))
            return True
        if self._ledger_exists(ref):
            return False
        try:
            safe_insert(
                self.client,
                COIN_TX_TABLE,
                {
                    "telegram_id": uid,
                    "amount": int(amount),
                    "source": "onlyup",
                    "ref": ref,
                },
            )
        except Exception:
            # Unikal cheklov: parallel urinish allaqachon to'lagan bo'lishi mumkin.
            if self._ledger_exists(ref):
                logger.info("onlyup: ledger yozuvi allaqachon bor: %s", ref)
                return False
            logger.exception("onlyup: ledger yozuvini saqlab bo'lmadi: %s", ref)
            return False
        self.economy.add_coins(uid, int(amount))
        return True

    def ledger_size(self, user_id: int | None = None) -> int:
        """Xotiradagi ledger yozuvlari soni (testlar uchun)."""
        with self._lock:
            if user_id is None:
                return len(self._ledger)
            return sum(
                1
                for ref in self._ledger
                if int(self._runs.get(ref, {}).get("telegram_id") or 0) == int(user_id)
            )

    # ------------------------------------------------------------------
    # Statistika va reyting
    # ------------------------------------------------------------------
    def earned_today(
        self, user_id: int, now: datetime | None = None
    ) -> int:
        """Bugun Only Up'dan olingan tangalar (ledger emas, qabul qilingan runlar)."""
        uid = int(user_id)
        start = _day_start(now or _now_moment())
        if not self.enabled:
            with self._lock:
                return sum(
                    int(row.get("coins_awarded") or 0)
                    for row in self._runs.values()
                    if int(row.get("telegram_id") or 0) == uid
                    and row.get("status") == "finished"
                    and (_as_moment(row.get("finished_at")) or start) >= start
                )
        try:
            rows = (
                self.client.table(RUNS_TABLE)
                .select("coins_awarded")
                .eq("telegram_id", uid)
                .eq("status", "finished")
                .gte("finished_at", start.isoformat())
                .execute()
                .data
                or []
            )
        except Exception:
            logger.exception("onlyup: kunlik tangalarni o'qib bo'lmadi: %s", uid)
            return 0
        return sum(int(row.get("coins_awarded") or 0) for row in rows)

    def state(self, user_id: int, now: datetime | None = None) -> dict[str, Any]:
        """Shaxsiy holat: rekord, speedrun, bugungi tanga va balans."""
        uid = int(user_id)
        moment = now or _now_moment()
        stats = self._stats_for(uid)
        earned = self.earned_today(uid, moment)
        cap = daily_coin_cap()
        account = self.economy.find_user(uid)
        return {
            "user_id": uid,
            "best": round(float(stats["best"]), 1),
            "speedrun": round(float(stats["speedrun"]), 2),
            "runs": int(stats["runs"]),
            "lifetime_coins": int(stats["lifetime"]),
            "earned_today": int(earned),
            "daily_cap": int(cap),
            "daily_left": max(0, int(cap) - int(earned)),
            "award_enabled": award_enabled(),
            "coins": int(account.coins) if account is not None else 0,
        }

    @staticmethod
    def _name_from_row(row: dict[str, Any], user_id: int) -> str:
        full_name = str(row.get("full_name") or "").strip()
        username = str(row.get("username") or "").strip()
        return full_name or (f"@{username}" if username else "") or f"ID {user_id}"

    @staticmethod
    def _is_hidden(user_id: Any, row: dict[str, Any]) -> bool:
        if is_test_bot_id(user_id):
            return True
        text = f"{row.get('username') or ''} {row.get('full_name') or ''}".lower()
        return "bot" in text

    def leaderboard(
        self, period: str = "all", limit: int = 10, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Eng baland rekordlar (`all`) yoki haftaning eng baland runlari (`week`)."""
        period = str(period or "all").strip().lower()
        if period not in {"all", "week"}:
            raise OnlyUpRejected("period faqat all yoki week bo'lishi mumkin")
        limit = max(1, min(int(limit), 50))
        moment = now or _now_moment()
        entries: list[dict[str, Any]] = []

        if period == "all":
            if self.enabled:
                try:
                    rows = (
                        self.client.table(USERS_TABLE)
                        .select("*")
                        .order("onlyup_best", desc=True)
                        .limit(50)
                        .execute()
                        .data
                        or []
                    )
                except Exception:
                    logger.exception("onlyup: reytingni o'qib bo'lmadi")
                    rows = []
            else:
                with self._lock:
                    rows = [
                        {
                            USERS_ID_COLUMN: uid,
                            "onlyup_best": item["best"],
                            "onlyup_speedrun": item["speedrun"],
                            "onlyup_runs": item["runs"],
                        }
                        for uid, item in self._stats.items()
                    ]
            for row in rows:
                uid = int(row.get(USERS_ID_COLUMN) or row.get("user_id") or 0)
                best = float(row.get("onlyup_best") or 0.0)
                if uid <= 0 or best <= 0 or self._is_hidden(uid, row):
                    continue
                name = self._name_from_row(row, uid)
                if not row.get("full_name") and not row.get("username") and not self.enabled:
                    account = self.economy.find_user(uid)
                    if account is not None:
                        name = account.full_name or account.username or name
                entries.append(
                    {
                        "user_id": uid,
                        "name": name,
                        "best": round(best, 1),
                        "speedrun": round(float(row.get("onlyup_speedrun") or 0.0), 2),
                        "runs": int(row.get("onlyup_runs") or 0),
                    }
                )
            entries.sort(
                key=lambda item: (
                    item["best"],
                    -item["speedrun"] if item["speedrun"] else -math.inf,
                ),
                reverse=True,
            )
        else:
            week_start = _day_start(moment) - timedelta(days=moment.weekday())
            grouped: dict[int, dict[str, Any]] = {}
            if self.enabled:
                try:
                    rows = (
                        self.client.table(RUNS_TABLE)
                        .select("telegram_id,height,started_at,coins_awarded")
                        .eq("status", "finished")
                        .gte("finished_at", week_start.isoformat())
                        .execute()
                        .data
                        or []
                    )
                except Exception:
                    logger.exception("onlyup: haftalik reytingni o'qib bo'lmadi")
                    rows = []
            else:
                with self._lock:
                    rows = [
                        dict(row)
                        for row in self._runs.values()
                        if row.get("status") == "finished"
                        and (_as_moment(row.get("finished_at")) or week_start) >= week_start
                    ]
            for row in rows:
                uid = int(row.get("telegram_id") or 0)
                height = float(row.get("height") or 0.0)
                if uid <= 0 or height <= 0 or is_test_bot_id(uid):
                    continue
                item = grouped.setdefault(
                    uid, {"user_id": uid, "best": 0.0, "runs": 0, "coins": 0}
                )
                item["best"] = max(float(item["best"]), height)
                item["runs"] += 1
                item["coins"] += int(row.get("coins_awarded") or 0)
            for uid, item in grouped.items():
                account = self.economy.find_user(uid)
                name = (
                    (account.full_name or account.username)
                    if account is not None
                    else ""
                ) or f"ID {uid}"
                if is_test_bot_id(uid) or "bot" in name.lower():
                    continue
                entries.append(
                    {
                        "user_id": uid,
                        "name": name,
                        "best": round(float(item["best"]), 1),
                        "speedrun": 0.0,
                        "runs": int(item["runs"]),
                    }
                )
            entries.sort(key=lambda item: (item["best"], item["runs"]), reverse=True)

        total = len(entries)
        return {"period": period, "top": entries[:limit], "total": total}


_store: OnlyUpStore | None = None
_store_lock = threading.Lock()


def get_onlyup_store() -> OnlyUpStore:
    """Jarayon bo'yicha yagona OnlyUpStore."""
    global _store
    with _store_lock:
        if _store is None:
            _store = OnlyUpStore()
        return _store


def set_onlyup_store(store: OnlyUpStore | None) -> None:
    """Testlar uchun store'ni almashtiradi yoki tozalaydi."""
    global _store
    with _store_lock:
        _store = store


__all__ = [
    "DAILY_COIN_CAP",
    "MAX_HEIGHT",
    "MODES",
    "SPRINT_SPEED",
    "OnlyUpError",
    "OnlyUpForbidden",
    "OnlyUpLimit",
    "OnlyUpNotFound",
    "OnlyUpRejected",
    "OnlyUpStore",
    "award_enabled",
    "daily_coin_cap",
    "get_onlyup_store",
    "make_token",
    "max_coins",
    "normalize_mode",
    "set_onlyup_store",
    "verify_token",
]
