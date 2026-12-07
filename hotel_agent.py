#!/usr/bin/env python3
"""RoomTrace: a cautious, local autonomous agent for the Azzurro Hotels exercise.

The agent only uses the documented hotel API endpoints. It runs locally and keeps
its cursor/queues in hotel_agent_state.json so it can recover after a restart.

Required environment variable:
    HOTEL_API_KEY

Optional:
    HOTEL_API_BASE       defaults to the exercise API URL
    HOTEL_POLL_SECONDS   defaults to 2.5
    GEMINI_API_KEY       enables Gemini-assisted interpretation of surprise notices
    GEMINI_MODEL         defaults to gemini-2.5-flash
    GEMINI_BASE_URL      defaults to https://generativelanguage.googleapis.com/v1beta

Run after starting a practice/final day in the exercise UI:
    python hotel_agent.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import threading
import queue
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

DEFAULT_API = "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"
STATE_FILE = Path("hotel_agent_state.json")
LOG_FILE = Path("hotel_agent.log")
TYPE_RANK = {"single": 1, "double": 2, "family": 3}
ACTIVE_BOOKING_STATES = {"booked", "confirmed", "reserved", "pending", "new", "arrived", "waiting", "checked_in", "checked-in", "in_house", "staying"}
CLOSED_BOOKING_STATES = {"cancelled", "canceled", "checked_out", "checked-out", "completed", "departed"}


def log(message: str) -> None:
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    line = f"{stamp}  {message}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y", "on"}
    return False


def clean_text(value: Any) -> str:
    return str(value or "").strip()


def format_hotel_minutes(value: Any) -> str:
    try:
        n = int(value)
        return f"{(n // 60) % 24:02d}:{n % 60:02d}"
    except (TypeError, ValueError):
        return "unknown"


def parse_hotel_minutes(value: Any) -> Optional[int]:
    """Convert a hotel clock or ISO timestamp to minutes since midnight."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # The simulator normally returns HH:MM. Treat small numerics as minutes.
        n = int(value)
        return n if 0 <= n < 24 * 60 else None
    s = str(value).strip()
    m = re.search(r"(?:T|\s|^)(\d{1,2}):(\d{2})(?::\d{2})?", s)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if 0 <= hour < 24 and 0 <= minute < 60:
        return hour * 60 + minute
    return None


def unwrap_object(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        for key in ("data", "result"):
            if isinstance(payload.get(key), dict):
                merged = dict(payload)
                merged.update(payload[key])
                return merged
        return payload
    return {}


def find_list(payload: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
    for parent in ("data", "result"):
        nested = payload.get(parent)
        if isinstance(nested, dict):
            for key in keys:
                value = nested.get(key)
                if isinstance(value, list):
                    return [x for x in value if isinstance(x, dict)]
    return []


def room_number(value: Any) -> str:
    return clean_text(value)


def get_floor(room: dict[str, Any]) -> Optional[int]:
    floor = room.get("floor")
    try:
        if floor is not None:
            return int(floor)
    except (TypeError, ValueError):
        pass
    number = re.search(r"([1-4])\d\d", room_number(room.get("room")))
    return int(number.group(1)) if number else None


def room_type_rank(room: dict[str, Any]) -> int:
    value = clean_text(room.get("type", "")).lower()
    if value in TYPE_RANK:
        return TYPE_RANK[value]
    digits = re.search(r"(\d)$", room_number(room.get("room")))
    if digits:
        suffix = int(digits.group(1))
        return 1 if suffix in (1, 2) else 2 if suffix in (3, 4) else 3 if suffix == 5 else 0
    return 0


def booking_type_rank(booking: dict[str, Any]) -> int:
    value = clean_text(booking.get("room_type", "")).lower()
    for key, rank in TYPE_RANK.items():
        if key in value:
            return rank
    return 0


def is_vacant(room: dict[str, Any]) -> bool:
    occupant = room.get("occupied_by")
    return occupant is None or occupant is False or clean_text(occupant) == ""


def room_suitable(room: dict[str, Any], booking: dict[str, Any]) -> bool:
    if room_type_rank(room) < booking_type_rank(booking):
        return False
    if as_bool(booking.get("step_free")) and get_floor(room) != 1:
        return False
    return True


def classify_message(message: str) -> tuple[list[str], bool, bool]:
    """Return (topics, escalate, likely_needs_repair) using transparent rules."""
    t = message.lower()
    topics: list[str] = []

    patterns = {
        "room_problem": [
            r"smell|smells|smelly|odou?r|musty|mould|mold|damp|dirty|unclean|broken|not working|doesn.t work",
            r"air.?con|a/?c\b|heater|heating|cooling|hot water|shower|toilet|drain|leak|plumb|light|power|socket|wi.?fi|internet|tv|lock|door|window|bed|mattress|towel",
        ],
        "noise": [r"noise|noisy|loud|music|shouting|banging|construction|neighbours?",],
        "late_arrival": [r"late arrival|arriv(e|ing).*(late|after)|flight delay|delayed flight|check.?in.*late",],
        "early_checkin": [r"early check.?in|check.?in early|before check.?in|arrive early",],
        "refund": [r"refund|money back|give.*back|compensation|reimburse|waive.*charge|return.*payment",],
        "lost_property": [r"lost|missing|left behind|forgot|found item|belongings|wallet|phone|passport|luggage",],
        "safety": [r"unsafe|danger|hurt|injur|fire|smoke|gas leak|electric shock|spark|exposed wire|can't breathe|cannot breathe|breathing|medical emergency|emergency|slip|fell|fall|broken glass|locked in|flood",],
    }
    for topic, regexes in patterns.items():
        if any(re.search(p, t) for p in regexes):
            topics.append(topic)
    if "?" in message or re.search(r"\b(can you|could you|would you|please tell me|what|where|when|why|how|is there|do you have)\b", t):
        topics.append("question")
    if not topics:
        topics = ["question"]

    # A refund request or any plausible safety risk must be escalated.
    escalate = "refund" in topics or "safety" in topics

    # Odour/dampness is included as a maintenance inspection request, not a diagnosis.
    repair_patterns = [
        r"smell|smells|smelly|odou?r|musty|mould|mold|damp|leak|plumb|drain|broken|not working|doesn.t work",
        r"air.?con|a/?c\b|heater|heating|hot water|shower|toilet|light|power|socket|lock|door|window|tv",
    ]
    needs_repair = any(re.search(p, t) for p in repair_patterns)
    return topics, escalate, needs_repair


def build_reply(message: str, topics: list[str], repair_queued: bool) -> str:
    t = message.lower()
    if "safety" in topics:
        return (
            "Thank you for telling us. I have escalated this to the duty manager for urgent attention. "
            "Please keep clear of the affected area and contact reception now. If there is immediate danger, "
            "move to a safe place and contact local emergency services. We will arrange urgent assistance."
        )
    if "refund" in topics:
        return (
            "I am sorry this has been disappointing. I have referred your request to the manager for review. "
            "I cannot approve or promise a refund, but the manager will consider your request and follow up."
        )
    if "room_problem" in topics:
        if re.search(r"smell|smells|smelly|odou?r|musty|mould|mold|damp", t):
            return (
                "I am sorry about the unpleasant room condition. I have recorded the complaint and requested "
                "a maintenance inspection to investigate possible room, ventilation or plumbing sources. "
                "We will not assume the cause. Please contact reception promptly if the condition worsens."
            )
        if repair_queued:
            return (
                "I am sorry about the problem. I have logged it and requested a maintenance visit. "
                "Please contact reception if it gets worse or needs urgent attention."
            )
        return "I am sorry about the problem. I have recorded it and alerted the front desk so the team can follow up."
    if "noise" in topics:
        return "I am sorry about the disturbance. I have notified the front desk so the team can look into it. Please let reception know if it continues."
    if "early_checkin" in topics:
        return "Thank you for asking. Early check-in depends on room availability and readiness; reception will confirm what is possible."
    if "late_arrival" in topics:
        return "Thank you for letting us know. I have recorded your updated arrival information. Please contact reception if your expected arrival time changes again."
    if "lost_property" in topics:
        return "I am sorry something may be missing. I have recorded your message; please share a description with reception so the team can check lost property."
    return "Thank you for your message. I have recorded it and notified the front desk so the team can follow up."


@dataclass
class ApiError(Exception):
    status_code: int
    message: str
    body: str = ""

    def __str__(self) -> str:
        return f"HTTP {self.status_code}: {self.message} {self.body[:300]}".strip()


class HotelApi:
    def __init__(self, base_url: str, key: str):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "RoomTrace/1.0",
        })
        self.last_request = 0.0
        self.min_gap = 0.22  # Stay below the five-requests-per-second limit.

    def request(self, method: str, path: str, body: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        url = f"{self.base}/{path.lstrip('/')}"
        for attempt in range(3):
            delay = self.min_gap - (time.monotonic() - self.last_request)
            if delay > 0:
                time.sleep(delay)
            try:
                response = self.session.request(method, url, json=body, timeout=12)
                self.last_request = time.monotonic()
            except requests.RequestException as exc:
                # Do not automatically retry POSTs: the server may have applied them
                # even if the response was lost. GET is safe to retry.
                if method.upper() == "GET" and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise ApiError(0, f"Network error: {exc}") from exc

            if response.status_code == 429 and attempt < 2:
                retry_after = response.headers.get("Retry-After", "1")
                try:
                    wait = max(0.5, float(retry_after))
                except ValueError:
                    wait = 1.0
                time.sleep(wait)
                continue
            if response.status_code >= 400:
                raise ApiError(response.status_code, response.reason, response.text)
            if not response.text.strip():
                return {}
            try:
                data = response.json()
            except ValueError:
                return {"raw": response.text}
            return data if isinstance(data, dict) else {"items": data}
        raise ApiError(429, "Rate limit retries exhausted")

    def get_status(self) -> dict[str, Any]:
        return self.request("GET", "/status")

    def get_rooms(self) -> list[dict[str, Any]]:
        p = self.request("GET", "/rooms")
        return find_list(p, ("rooms", "items"))

    def get_bookings(self) -> list[dict[str, Any]]:
        p = self.request("GET", "/bookings")
        return find_list(p, ("bookings", "items"))

    def get_events(self, after: Any) -> tuple[list[dict[str, Any]], Any]:
        p = self.request("GET", f"/events?after={after}")
        events = find_list(p, ("events", "items"))
        next_cursor = None
        for key in ("next_after", "next_cursor", "next_event_id", "next", "cursor"):
            if p.get(key) is not None:
                next_cursor = p[key]
                break
        if next_cursor is None and isinstance(p.get("data"), dict):
            for key in ("next_after", "next_cursor", "next_event_id", "next", "cursor"):
                if p["data"].get(key) is not None:
                    next_cursor = p["data"][key]
                    break
        if next_cursor is None and events:
            next_cursor = events[-1].get("event_id", after)
        if next_cursor is None:
            next_cursor = after
        return events, next_cursor

    def post_action(self, endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", f"/{endpoint}", body)


class RoomTraceAgent:
    def __init__(self, api: HotelApi, poll_seconds: float = 2.5,
                 state_file: Path = STATE_FILE, use_ai: bool = True,
                 interactive_notices: bool = False):
        self.api = api
        self.poll_seconds = max(1.0, poll_seconds)
        self.state_file = state_file
        self.use_ai = use_ai
        self.interactive_notices = interactive_notices
        self.ai_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.ai_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        self.ai_url = os.getenv(
            "GEMINI_BASE_URL",
            "https://generativelanguage.googleapis.com/v1beta",
        ).rstrip("/")
        self.state = self._load_state()
        self.rooms: dict[str, dict[str, Any]] = {}
        self.bookings: dict[str, dict[str, Any]] = {}
        self.hotel_time: Any = None
        self.hotel_minutes: Optional[int] = None
        self.pending_messages: deque[dict[str, Any]] = deque(self.state.setdefault("pending_messages", []))
        self.pending_arrivals: dict[str, Any] = {}
        self.repair_queue: list[dict[str, Any]] = self.state.setdefault("repair_queue", [])
        self.clean_active: set[str] = set(self.state.setdefault("clean_active", []))
        self.repair_active: Optional[str] = self.state.get("repair_active")
        self.pending_repair_bookings: list[dict[str, Any]] = self.state.setdefault("pending_repair_bookings", [])
        self.inspection_windows: dict[str, dict[str, Any]] = self.state.setdefault("inspection_windows", {})
        self._stop = False
        self._stdin_queue: queue.Queue[str] | None = None
        if interactive_notices and sys.stdin.isatty():
            self._stdin_queue = queue.Queue()
            threading.Thread(target=self._stdin_reader, daemon=True).start()

    def _load_state(self) -> dict[str, Any]:
        if self.state_file.exists():
            try:
                state = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(state, dict):
                    return state
            except (OSError, json.JSONDecodeError):
                log("State file could not be read; starting with a fresh state.")
        return {
            "event_cursor": 0,
            "seen_event_ids": [],
            "replied_message_ids": [],
            "arrived_booking_ids": [],
            "cancelled_booking_ids": [],
            "checked_out_booking_ids": [],
            "assignments": {},
            "dirty_since": {},
            "clean_active": [],
            "repair_queue": [],
            "repair_active": None,
            "handled_notices": [],
            "inspection_windows": {},
            "pending_repair_bookings": [],
            "pending_messages": [],
            "last_hotel_minutes": None,
        }

    def save_state(self) -> None:
        self.state["clean_active"] = sorted(self.clean_active)
        self.state["repair_queue"] = self.repair_queue
        self.state["repair_active"] = self.repair_active
        self.state["pending_messages"] = list(self.pending_messages)
        self.state["last_hotel_minutes"] = self.hotel_minutes
        tmp = self.state_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.state, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.state_file)
        except OSError as exc:
            log(f"Could not save state: {exc}")

    def _stdin_reader(self) -> None:
        assert self._stdin_queue is not None
        while not self._stop:
            try:
                line = sys.stdin.readline()
                if not line:
                    break
                self._stdin_queue.put(line.strip())
            except Exception:
                break

    def _set_clock(self, payload: dict[str, Any]) -> None:
        obj = unwrap_object(payload)
        value = obj.get("hotel_time")
        if value is not None:
            self.hotel_time = value
            parsed = parse_hotel_minutes(value)
            if parsed is not None:
                self.hotel_minutes = parsed

    def _merge_booking(self, booking: dict[str, Any]) -> None:
        bid = clean_text(booking.get("booking_id"))
        if not bid:
            return
        current = self.bookings.get(bid, {})
        current.update(booking)
        self.bookings[bid] = current

    def refresh_rooms(self) -> None:
        try:
            rooms = self.api.get_rooms()
            self.rooms = {room_number(r.get("room")): r for r in rooms if room_number(r.get("room"))}
            # Reconcile clean jobs from the authoritative room state.
            for number, room in self.rooms.items():
                if as_bool(room.get("cleaner_inside")):
                    self.clean_active.add(number)
                elif as_bool(room.get("clean")) and number in self.clean_active:
                    self.clean_active.discard(number)
                    self.state.setdefault("dirty_since", {}).pop(number, None)
                elif not as_bool(room.get("clean")) and not is_vacant(room):
                    # A room occupied by a guest must never be cleaned.
                    self.clean_active.discard(number)
        except ApiError as exc:
            log(f"GET /rooms failed: {exc}")

    def refresh_bookings(self) -> None:
        try:
            rows = self.api.get_bookings()
            for booking in rows:
                self._merge_booking(booking)
        except ApiError as exc:
            log(f"GET /bookings failed: {exc}")

    def poll_events(self) -> None:
        cursor = self.state.get("event_cursor", 0)
        try:
            events, next_cursor = self.api.get_events(cursor)
        except ApiError as exc:
            log(f"GET /events failed: {exc}")
            return
        for event in events:
            event_id = clean_text(event.get("event_id"))
            seen = set(map(str, self.state.setdefault("seen_event_ids", [])))
            if event_id and event_id in seen:
                continue
            self.process_event(event)
            if event_id:
                ids = self.state.setdefault("seen_event_ids", [])
                ids.append(event_id)
                self.state["seen_event_ids"] = ids[-2000:]
        self.state["event_cursor"] = next_cursor

    def process_event(self, event: dict[str, Any]) -> None:
        etype = clean_text(event.get("type")).lower()
        data = event.get("data", {})
        if not isinstance(data, dict):
            data = {"text": str(data)}
        occurred = event.get("occurred_at", self.hotel_time)

        if etype in {"booking.created", "booking.changed"}:
            booking = data.get("booking") if isinstance(data.get("booking"), dict) else data
            self._merge_booking(booking)
            return
        if etype == "booking.cancelled":
            bid = clean_text(data.get("booking_id"))
            if bid:
                self.state.setdefault("cancelled_booking_ids", []).append(bid)
            return
        if etype == "guest.arrived":
            bid = clean_text(data.get("booking_id"))
            if bid:
                self.pending_arrivals[bid] = occurred
                ids = self.state.setdefault("arrived_booking_ids", [])
                if bid not in ids:
                    ids.append(bid)
            return
        if etype == "guest.checked_out":
            bid = clean_text(data.get("booking_id"))
            room = room_number(data.get("room"))
            if bid:
                ids = self.state.setdefault("checked_out_booking_ids", [])
                if bid not in ids:
                    ids.append(bid)
            if room:
                dirty = self.state.setdefault("dirty_since", {})
                dirty.setdefault(room, parse_hotel_minutes(occurred) or self.hotel_minutes or 0)
                log(f"Checkout recorded: room {room} is due for cleaning within four hotel hours.")
            return
        if etype == "message.received":
            msg = dict(data)
            if not msg.get("message_id") and isinstance(data.get("message"), dict):
                msg.update(data["message"])
            mid = clean_text(msg.get("message_id"))
            if mid and mid not in set(map(str, self.state.setdefault("replied_message_ids", []))):
                self.pending_messages.append(msg)
            return
        if etype == "cleaning.finished":
            room = room_number(data.get("room"))
            if room:
                self.clean_active.discard(room)
                self.state.setdefault("dirty_since", {}).pop(room, None)
                log(f"Cleaning finished: room {room}.")
            return
        if etype == "repair.finished":
            room = room_number(data.get("room"))
            if self.repair_active is None or not room or self.repair_active == room:
                log(f"Repair finished{f' in room {room}' if room else ''}.")
                self.repair_active = None
            else:
                log(f"Repair-finished event for room {room}; active job was {self.repair_active}.")
                self.repair_active = None
            return
        if etype == "notice":
            notice_text = clean_text(data.get("text") or data.get("notice") or data.get("message"))
            notice_id = clean_text(event.get("event_id") or f"notice-{occurred}-{notice_text[:30]}")
            self.handle_notice(notice_id, notice_text, occurred, data)
            return

    def _booking_room(self, booking_id: str, booking: Optional[dict[str, Any]] = None) -> str:
        assigned = self.state.setdefault("assignments", {}).get(booking_id)
        if assigned:
            return room_number(assigned)
        return room_number((booking or self.bookings.get(booking_id, {})).get("room"))

    def _booking_is_closed(self, bid: str, booking: dict[str, Any]) -> bool:
        status = clean_text(booking.get("status")).lower().replace(" ", "_")
        return bid in set(self.state.get("cancelled_booking_ids", [])) or bid in set(self.state.get("checked_out_booking_ids", [])) or status in CLOSED_BOOKING_STATES

    def _reserved_rooms(self, exclude_booking: str = "") -> dict[str, str]:
        reserved: dict[str, str] = {}
        arrived = set(self.state.get("arrived_booking_ids", []))
        for bid, booking in self.bookings.items():
            if bid == exclude_booking or self._booking_is_closed(bid, booking):
                continue
            room = self._booking_room(bid, booking)
            if room and bid not in arrived:
                status = clean_text(booking.get("status")).lower().replace(" ", "_")
                if status in ACTIVE_BOOKING_STATES or not status:
                    reserved[room] = bid
        return reserved

    def _room_matches_booking(self, room: dict[str, Any], booking: dict[str, Any], bid: str) -> bool:
        if not room_suitable(room, booking):
            return False
        occupant = clean_text(room.get("occupied_by"))
        if occupant and occupant not in {bid, clean_text(booking.get("guest"))}:
            return False
        return True

    def _choose_room(self, booking_id: str, booking: dict[str, Any], allow_dirty: bool = False) -> Optional[str]:
        reserved = self._reserved_rooms(exclude_booking=booking_id)
        held_rooms = self._inspection_held_rooms()
        candidates = []
        for number, room in self.rooms.items():
            if number in reserved or number in held_rooms or not self._room_matches_booking(room, booking, booking_id):
                continue
            if not is_vacant(room) or as_bool(room.get("cleaner_inside")) or number in self.clean_active:
                continue
            is_clean = as_bool(room.get("clean"))
            if not is_clean and not allow_dirty:
                continue
            # Exact room size first; then lowest floor/room number for a stable choice.
            excess = room_type_rank(room) - booking_type_rank(booking)
            candidates.append((0 if is_clean else 1, excess, get_floor(room) or 9, number))
        candidates.sort()
        return candidates[0][3] if candidates else None

    def _already_in_assigned_room(self, booking_id: str, booking: dict[str, Any]) -> bool:
        current = self._booking_room(booking_id, booking)
        if not current or current not in self.rooms:
            return False
        room = self.rooms[current]
        occupant = clean_text(room.get("occupied_by"))
        # An occupied pre-assigned room is treated as already in use when it is
        # suitable. This avoids moving a guest because the API uses an unfamiliar
        # occupant identifier. If the room is unsuitable, allocation can correct it.
        return bool(occupant) and self._room_matches_booking(room, booking, booking_id)

    def process_arrivals(self) -> None:
        arrived = set(self.state.get("arrived_booking_ids", []))
        for bid, booking in self.bookings.items():
            status = clean_text(booking.get("status")).lower().replace(" ", "_")
            if status in {"arrived", "waiting", "awaiting_room"}:
                arrived.add(bid)
            elif status in {"checked_in", "checked-in", "in_house", "staying"}:
                current = self._booking_room(bid, booking)
                current_info = self.rooms.get(current) if current else None
                if current_info and not room_suitable(current_info, booking):
                    # Correct an existing allocation only when it violates a hard room rule.
                    arrived.add(bid)
        # Preserve original arrival order where known; otherwise sort by arrival_time.
        pending: list[tuple[int, str]] = []
        for bid in arrived:
            booking = self.bookings.get(bid)
            if not booking or self._booking_is_closed(bid, booking):
                continue
            status = clean_text(booking.get("status")).lower().replace(" ", "_")
            if self._already_in_assigned_room(bid, booking):
                continue
            if status in {"checked_in", "checked-in", "in_house", "staying"}:
                current = self._booking_room(bid, booking)
                current_info = self.rooms.get(current) if current else None
                if not current_info or room_suitable(current_info, booking):
                    continue
                log(f"Booking {bid} is in an unsuitable room; correcting the hard room-rule violation.")
            when = parse_hotel_minutes(self.pending_arrivals.get(bid) or booking.get("arrival_time"))
            pending.append((when if when is not None else 9999, bid))
        for _, bid in sorted(pending):
            booking = self.bookings.get(bid, {})
            existing = self._booking_room(bid, booking)
            if existing and existing in self.rooms:
                room = self.rooms[existing]
                if self._room_matches_booking(room, booking, bid) and is_vacant(room) and as_bool(room.get("clean")) and not as_bool(room.get("cleaner_inside")):
                    # Keep a suitable pre-allocation; never call /assign unnecessarily.
                    self.state.setdefault("assignments", {})[bid] = existing
                    continue
            selected = self._choose_room(bid, booking, allow_dirty=False)
            if selected:
                try:
                    self.api.post_action("assign", {"booking_id": bid, "room": selected})
                    self.state.setdefault("assignments", {})[bid] = selected
                    log(f"Assigned arriving booking {bid} to clean, suitable room {selected}.")
                    continue
                except ApiError as exc:
                    log(f"Could not assign booking {bid} to room {selected}: {exc}")
            # If no clean room exists, start cleaning the best suitable vacant room.
            dirty_choice = self._choose_room(bid, booking, allow_dirty=True)
            if dirty_choice:
                self.state.setdefault("dirty_since", {}).setdefault(dirty_choice, self.hotel_minutes or 0)
                log(f"No clean room currently available for {bid}; prioritising cleaning of room {dirty_choice}.")
            else:
                log(f"ALERT: no suitable vacant room currently available for arriving booking {bid}; guest may be waiting.")

    def _clean_priority(self, number: str, room: dict[str, Any]) -> tuple[int, int, str]:
        # Rooms reserved for a guest who has already arrived are first.
        arrived = set(self.state.get("arrived_booking_ids", []))
        urgent_rooms = {self._booking_room(bid, self.bookings.get(bid, {})) for bid in arrived}
        urgent = 0 if number in urgent_rooms else 1
        window = self.inspection_windows.get(number, {})
        inspection_priority = 0 if window and not as_bool(room.get("clean")) else 1
        dirty_since = self.state.setdefault("dirty_since", {}).get(number)
        if dirty_since is None:
            dirty_since = self.hotel_minutes or 0
            self.state["dirty_since"][number] = dirty_since
        return inspection_priority, urgent, int(dirty_since), number

    def schedule_cleaning(self) -> None:
        # Reconcile active cleaner count using both local accepted jobs and room state.
        observed = {n for n, r in self.rooms.items() if as_bool(r.get("cleaner_inside"))}
        active = self.clean_active | observed
        self.clean_active |= observed
        for n, room in self.rooms.items():
            if not as_bool(room.get("clean")) and is_vacant(room) and not as_bool(room.get("cleaner_inside")):
                self.state.setdefault("dirty_since", {}).setdefault(n, self.hotel_minutes or 0)
        candidates = []
        for number, room in self.rooms.items():
            if as_bool(room.get("clean")) or not is_vacant(room):
                continue
            if as_bool(room.get("cleaner_inside")) or number in active:
                continue
            candidates.append((self._clean_priority(number, room), number))
        candidates.sort(key=lambda item: item[0])
        available = max(0, 2 - len(active))
        for _, number in candidates[:available]:
            try:
                self.api.post_action("clean", {"room": number})
                self.clean_active.add(number)
                log(f"Started cleaning room {number}.")
            except ApiError as exc:
                log(f"Could not start cleaning room {number}: {exc}")

    def queue_repair(self, room: str, reason: str, priority: int = 5) -> None:
        room = room_number(room)
        if not room or room not in self.rooms:
            return
        if room == self.repair_active or any(x.get("room") == room for x in self.repair_queue):
            return
        self.repair_queue.append({
            "room": room,
            "reason": reason[:300],
            "priority": priority,
            "queued_at": self.hotel_minutes or 0,
        })
        self.repair_queue.sort(key=lambda x: (int(x.get("priority", 5)), int(x.get("queued_at", 0))))
        log(f"Maintenance inspection queued for room {room}: {reason[:120]}")

    def resolve_pending_repairs(self) -> None:
        remaining = []
        for pending in self.pending_repair_bookings:
            bid = clean_text(pending.get("booking_id"))
            booking = self.bookings.get(bid, {})
            room = self._booking_room(bid, booking)
            if room and room in self.rooms:
                self.queue_repair(room, f"Guest message {pending.get('message_id')}: {pending.get('text', 'room issue')}",
                                  priority=int(pending.get("priority", 3)))
            else:
                remaining.append(pending)
        self.pending_repair_bookings[:] = remaining

    def schedule_repair(self) -> None:
        if self.repair_active or not self.repair_queue:
            return
        job = self.repair_queue[0]
        retry_after = job.get("retry_after")
        if retry_after is not None and (self.hotel_minutes or 0) < int(retry_after):
            return
        room = room_number(job.get("room"))
        try:
            self.api.post_action("repair", {"room": room})
            self.repair_queue.pop(0)
            self.repair_active = room
            log(f"Repair person dispatched to room {room}. Reason: {job.get('reason', 'inspection')}")
        except ApiError as exc:
            # Leave the task queued. A 4xx may indicate an invalid or unavailable action;
            # back off to avoid hammering the legacy system.
            job["last_error"] = str(exc)[:300]
            job["retry_after"] = (self.hotel_minutes or 0) + 5
            log(f"Could not dispatch repair to room {room}: {exc}")
            if exc.status_code in {400, 404, 422}:
                self.repair_queue.pop(0)

    def process_messages(self) -> None:
        while self.pending_messages:
            msg = self.pending_messages[0]
            mid = clean_text(msg.get("message_id"))
            if not mid:
                self.pending_messages.popleft()
                continue
            replied = set(map(str, self.state.setdefault("replied_message_ids", [])))
            if mid in replied:
                self.pending_messages.popleft()
                continue
            text_value = clean_text(msg.get("text"))
            bid = clean_text(msg.get("booking_id"))
            topics, escalate, needs_repair = classify_message(text_value)
            booking = self.bookings.get(bid, {})
            room = self._booking_room(bid, booking)
            if needs_repair and room:
                self.queue_repair(room, f"Guest message {mid}: {text_value}", priority=0 if escalate else 3)
            elif needs_repair and bid:
                pending = self.pending_repair_bookings
                if not any(x.get("message_id") == mid for x in pending):
                    pending.append({"message_id": mid, "booking_id": bid, "text": text_value, "priority": 0 if escalate else 3})
            reply = build_reply(text_value, topics, needs_repair and bool(room))
            try:
                self.api.post_action("reply", {
                    "message_id": mid,
                    "text": reply,
                    "topics": topics,
                    "escalate": bool(escalate),
                })
                ids = self.state.setdefault("replied_message_ids", [])
                ids.append(mid)
                self.state["replied_message_ids"] = ids[-2000:]
                log(f"Replied to message {mid}; topics={topics}; escalate={escalate}.")
                self.pending_messages.popleft()
            except ApiError as exc:
                # Treat the server's explicit 'already replied' response as success.
                lower = str(exc).lower()
                if exc.status_code in {400, 409} and ("already" in lower or "reply" in lower and "once" in lower):
                    ids = self.state.setdefault("replied_message_ids", [])
                    ids.append(mid)
                    self.pending_messages.popleft()
                    log(f"Message {mid} was already answered; marked complete.")
                else:
                    log(f"Reply failed for message {mid}; will retry: {exc}")
                    break

    def _ai_notice_plan(self, notice: str, deadline: Optional[int] = None) -> Optional[dict[str, Any]]:
        if not (self.use_ai and self.ai_key):
            return None
        room_summary = [
            {"room": n, "floor": get_floor(r), "type": r.get("type"), "occupied_by": r.get("occupied_by"),
             "clean": r.get("clean"), "cleaner_inside": r.get("cleaner_inside")}
            for n, r in sorted(self.rooms.items())
        ]
        booking_summary = [
            {"booking_id": bid, "guest": b.get("guest"), "room_type": b.get("room_type"),
             "step_free": b.get("step_free"), "status": b.get("status"), "room": self._booking_room(bid, b)}
            for bid, b in self.bookings.items()
            if not self._booking_is_closed(bid, b)
        ]
        system = (
            "You are the operations planner for a small hotel. Return ONLY a JSON object with keys "
            "summary and actions. actions must be a list of objects using ONLY these forms: "
            "{\"type\":\"clean\",\"room\":\"204\",\"reason\":\"...\"}, "
            "{\"type\":\"repair\",\"room\":\"204\",\"reason\":\"...\"}, or "
            "{\"type\":\"assign\",\"booking_id\":\"...\",\"room\":\"204\",\"reason\":\"...\"}. "
            "Only recommend an action supported by the notice and current hotel state. Never promise a refund. "
            "Never move an in-house guest unless the notice establishes immediate safety risk or the current assignment violates hard room suitability/step-free rules. "
            "An assigned room must be vacant, clean, not being cleaned, large enough, and on floor 1 for step_free guests. "
            "A room must never be cleaned while occupied. There are two cleaners and one repair worker. "
            "If the notice is ambiguous or no documented API action can address it, return an empty actions list and explain why."
        )
        user = {
            "hotel_time": self.hotel_time,
            "deadline_hotel_minutes": deadline,
            "notice": notice,
            "rooms": room_summary,
            "bookings": booking_summary,
            "documented_api_actions": ["POST /clean {room}", "POST /repair {room}", "POST /assign {booking_id, room}"],
        }
        try:
            endpoint = f"{self.ai_url}/models/{self.ai_model}:generateContent"
            response = requests.post(
                endpoint,
                headers={
                    "x-goog-api-key": self.ai_key,
                    "Content-Type": "application/json",
                },
                json={
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [
                        {
                            "role": "user",
                            "parts": [{"text": json.dumps(user, ensure_ascii=False)}],
                        }
                    ],
                    "generationConfig": {
                        "temperature": 0,
                        "responseMimeType": "application/json",
                    },
                },
                timeout=20,
            )
            response.raise_for_status()
            candidates = response.json().get("candidates") or []
            if not candidates:
                raise ValueError("Gemini returned no candidates")
            parts = candidates[0].get("content", {}).get("parts") or []
            content = "".join(part.get("text", "") for part in parts).strip()
            if not content:
                raise ValueError("Gemini returned no text")
            return json.loads(content)
        except Exception as exc:
            log(f"AI notice planner unavailable; using local rules: {exc}")
            return None

    def _notice_deadline(self, notice: str, data: dict[str, Any]) -> Optional[int]:
        explicit = data.get("deadline") or data.get("due_at")
        if explicit:
            parsed = parse_hotel_minutes(explicit)
            if parsed is not None:
                return parsed
        # "empty and clean at 17:03" is a deadline even without the word by/before.
        m = re.search(r"\b(?:empty|clean|ready|available)\b.{0,100}?\b(?:at|by|before|until)\s*(\d{1,2}:\d{2})\b", notice, re.I)
        if not m:
            m = re.search(r"\b(?:by|before|until|no later than|at)\s*(\d{1,2}:\d{2})\b", notice, re.I)
        if m:
            return parse_hotel_minutes(m.group(1))
        m = re.search(r"\b(?:within|in|due in)\s+(\d+)\s*(minute|min|hour|hr)s?\b", notice, re.I)
        if m and self.hotel_minutes is not None:
            amount = int(m.group(1)) * (60 if m.group(2).lower().startswith(("hour", "hr")) else 1)
            return self.hotel_minutes + amount
        return None

    def _inspection_held_rooms(self) -> set[str]:
        now = self.hotel_minutes
        held = set()
        for room, window in self.inspection_windows.items():
            end = window.get("end")
            if end is None or now is None or now <= int(end):
                held.add(room)
        return held

    def _find_booking_for_room(self, room: str) -> Optional[tuple[str, dict[str, Any]]]:
        """Resolve the in-house booking by assigned room first, then occupant identity."""
        info = self.rooms.get(room, {})
        occupant = clean_text(info.get("occupied_by"))
        matches = []
        for bid, booking in self.bookings.items():
            if self._booking_is_closed(bid, booking):
                continue
            current = self._booking_room(bid, booking)
            status = clean_text(booking.get("status")).lower().replace(" ", "_")
            in_house = bid in set(self.state.get("arrived_booking_ids", [])) or status in {"arrived", "waiting", "checked_in", "checked-in", "in_house", "staying"}
            if current == room and in_house:
                matches.append((bid, booking))
            elif occupant and occupant in {bid, clean_text(booking.get("guest"))}:
                matches.append((bid, booking))
        # Prefer exact assigned-room match; reject ambiguous occupant mappings.
        exact = [(bid, b) for bid, b in matches if self._booking_room(bid, b) == room]
        if len(exact) == 1:
            return exact[0]
        if len(matches) == 1:
            return matches[0]
        return None

    def _parse_inspection_notice(self, notice: str, occurred: Any) -> Optional[dict[str, Any]]:
        lower = notice.lower()
        if not (re.search(r"\b(?:inspector|inspection|audit)\b", lower) and
                re.search(r"\b(?:empty|vacant|unoccupied)\b", lower) and
                re.search(r"\bclean\b", lower)):
            return None
        rooms = list(dict.fromkeys(re.findall(r"\b[1-4]0[1-5]\b", notice)))
        if not rooms:
            return None
        start = self._notice_deadline(notice, {})
        if start is None:
            return None
        duration_match = re.search(r"\b(?:stay|remain|keep|hold)\w*\s+(?:that way\s+)?for\s+(one|two|three|four|five|\d+)\s*(minute|min|hour|hr)s?\b", lower)
        if duration_match:
            amount_token = duration_match.group(1)
            amount = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}.get(amount_token, int(amount_token) if amount_token.isdigit() else 1)
            duration = amount * (60 if duration_match.group(2).startswith(("hour", "hr")) else 1)
        else:
            duration = 60
        now = self.hotel_minutes
        if now is None:
            now = parse_hotel_minutes(occurred)
        if now is None:
            now = start
        return {"rooms": rooms, "start": start, "end": start + duration,
                "created_at": now, "notice": notice, "status": "active"}

    def _execute_inspection_relocations(self, window: dict[str, Any]) -> list[str]:
        unresolved = []
        target_rooms = set(window.get("rooms", []))
        for room in window.get("rooms", []):
            info = self.rooms.get(room)
            if not info:
                unresolved.append(f"room {room} missing from /rooms")
                continue
            if is_vacant(info):
                continue
            match = self._find_booking_for_room(room)
            if not match:
                unresolved.append(f"cannot safely identify the booking occupying room {room}")
                continue
            bid, booking = match
            destination = self._choose_room(bid, booking, allow_dirty=False)
            if not destination or destination in target_rooms:
                unresolved.append(f"no clean, vacant, suitable relocation room for booking {bid} from {room}")
                continue
            try:
                self.api.post_action("assign", {"booking_id": bid, "room": destination})
                self.state.setdefault("assignments", {})[bid] = destination
                # Update the local snapshot to avoid selecting the same destination twice
                # before the next authoritative GET /rooms refresh.
                info["occupied_by"] = None
                self.rooms[destination]["occupied_by"] = clean_text(booking.get("guest")) or bid
                log(f"INSPECTION relocation: booking {bid} moved from {room} to {destination}.")
            except ApiError as exc:
                unresolved.append(f"move booking {bid} out of {room} failed: {exc}")
        return unresolved

    def process_inspection_windows(self) -> None:
        now = self.hotel_minutes
        if now is None:
            return
        for room, window in list(self.inspection_windows.items()):
            info = self.rooms.get(room)
            if not info:
                continue
            if now <= int(window.get("end", now)):
                if not is_vacant(info):
                    match = self._find_booking_for_room(room)
                    if match:
                        bid, booking = match
                        destination = self._choose_room(bid, booking, allow_dirty=False)
                        if destination and destination not in self._inspection_held_rooms():
                            try:
                                self.api.post_action("assign", {"booking_id": bid, "room": destination})
                                self.state.setdefault("assignments", {})[bid] = destination
                                info["occupied_by"] = None
                                self.rooms[destination]["occupied_by"] = clean_text(booking.get("guest")) or bid
                                log(f"INSPECTION follow-up relocation: booking {bid} moved from {room} to {destination}.")
                            except ApiError as exc:
                                log(f"URGENT: could not move booking {bid} out of inspection room {room}: {exc}")
                        else:
                            log(f"URGENT: inspection room {room} is occupied; no safe relocation room currently available for {bid}.")
                    else:
                        log(f"URGENT: inspection room {room} is occupied but no matching booking could be identified.")
                if is_vacant(info) and not as_bool(info.get("clean")):
                    self.state.setdefault("dirty_since", {}).setdefault(room, now)
                if now >= int(window.get("start", now)) and (not is_vacant(info) or not as_bool(info.get("clean"))):
                    if not window.get("deadline_alerted"):
                        log(f"DEADLINE MISSED/AT RISK: inspection room {room} is not yet empty and clean at {format_hotel_minutes(window.get('start'))}.")
                        window["deadline_alerted"] = True
                elif now < int(window.get("start", now)) and (not is_vacant(info) or not as_bool(info.get("clean"))):
                    remaining = int(window["start"]) - now
                    if remaining <= 90 and not window.get("urgent_alerted"):
                        log(f"INSPECTION WARNING: room {room} must be empty and clean by {format_hotel_minutes(window.get('start'))} ({remaining} hotel minutes remaining).")
                        window["urgent_alerted"] = True
            if now > int(window.get("end", now)):
                log(f"Inspection hold released for room {room} after {format_hotel_minutes(window.get('end'))}.")
                self.inspection_windows.pop(room, None)

    def _local_notice_plan(self, notice: str) -> dict[str, Any]:
        """Conservative fallback for common room-specific operational notices."""
        actions: list[dict[str, Any]] = []
        rooms_found = list(dict.fromkeys(re.findall(r"\b[1-4]0[1-5]\b", notice)))
        lower = notice.lower()
        if not rooms_found:
            return {"summary": "No specific room number was found; no automated action is safe.", "actions": []}
        for room in rooms_found:
            info = self.rooms.get(room)
            if not info:
                continue
            unsafe = any(term in lower for term in (
                "unsafe", "dangerous", "uninhabitable", "evacuate", "fire", "smoke", "gas leak",
                "electric shock", "exposed wire", "immediate danger", "flooding", "safety", "could get hurt", "injury",
            ))
            if unsafe:
                match = self._find_booking_for_room(room)
                if match:
                    bid, booking = match
                    alternative = self._choose_room(bid, booking, allow_dirty=False)
                    if alternative:
                        actions.append({"type": "assign", "booking_id": bid, "room": alternative,
                                        "reason": "Notice identifies the guest's current room as unsafe."})
                actions.append({"type": "repair", "room": room, "reason": "Urgent inspection following safety notice."})
            elif any(term in lower for term in ("broken", "fault", "leak", "drain", "air conditioning", "a/c", "heating", "power", "smell", "odour", "odor", "mould", "mold", "plumbing")):
                actions.append({"type": "repair", "room": room, "reason": "Notice reports a room/building fault requiring inspection."})
            elif any(term in lower for term in ("dirty", "cleaning", "unclean", "needs cleaning")):
                actions.append({"type": "clean", "room": room, "reason": "Notice reports a cleaning requirement."})
        return {"summary": "Applied conservative room-specific notice rules.", "actions": actions}

    def handle_notice(self, notice_id: str, notice: str, occurred: Any, data: dict[str, Any]) -> None:
        handled = set(map(str, self.state.setdefault("handled_notices", [])))
        if notice_id in handled:
            return
        log("=" * 60)
        log(f"HOTEL NOTICE: {notice}")
        log(f"Notice time: {occurred}")
        # The event feed may arrive before the periodic snapshots. Refresh both now so
        # relocation decisions use current occupancy and booking identifiers.
        try:
            self.refresh_rooms()
            self.refresh_bookings()
        except Exception as exc:
            log(f"Notice snapshot refresh warning: {exc}")

        inspection = self._parse_inspection_notice(notice, occurred)
        if inspection:
            self.inspection_windows = self.state.setdefault("inspection_windows", {})
            for room in inspection["rooms"]:
                self.inspection_windows[room] = {
                    "start": inspection["start"], "end": inspection["end"],
                    "created_at": inspection["created_at"], "notice": notice,
                    "deadline_alerted": False, "urgent_alerted": False,
                }
            log(f"INSPECTION PLAN: rooms={inspection['rooms']}; must be vacant and clean by {format_hotel_minutes(inspection['start'])}; hold until {format_hotel_minutes(inspection['end'])}.")
            unresolved = self._execute_inspection_relocations(inspection)
            for room in inspection["rooms"]:
                info = self.rooms.get(room)
                if info and is_vacant(info) and not as_bool(info.get("clean")):
                    self.state.setdefault("dirty_since", {}).setdefault(room, self.hotel_minutes or inspection["created_at"])
            if unresolved:
                for item in unresolved:
                    log(f"MANUAL INTERVENTION REQUIRED: {item}")
                if self.interactive_notices:
                    self._manual_notice_prompt(notice, inspection["start"])
            self.save_state()
            log("Inspection constraint persisted; target rooms are reserved from new allocations.")
            log("=" * 60)
            return

        deadline = self._notice_deadline(notice, data)
        log(f"Notice deadline: {deadline if deadline is not None else 'not parsed'}")
        plan = self._ai_notice_plan(notice, deadline) or self._local_notice_plan(notice)
        summary = clean_text(plan.get("summary")) if isinstance(plan, dict) else ""
        actions = plan.get("actions", []) if isinstance(plan, dict) else []
        if summary:
            log(f"Notice plan: {summary}")
        accepted = 0
        unresolved = []
        for action in actions if isinstance(actions, list) else []:
            if not isinstance(action, dict):
                continue
            kind = clean_text(action.get("type")).lower()
            room = room_number(action.get("room"))
            reason = clean_text(action.get("reason") or notice)
            if kind == "repair" and room in self.rooms:
                self.queue_repair(room, f"NOTICE: {reason}", priority=-10)
                accepted += 1
            elif kind == "clean" and room in self.rooms:
                r = self.rooms[room]
                if is_vacant(r) and not as_bool(r.get("clean")):
                    self.state.setdefault("dirty_since", {}).setdefault(room, self.hotel_minutes or 0)
                    accepted += 1
                else:
                    unresolved.append(f"clean request for room {room} cannot start while occupied or already clean")
            elif kind == "assign":
                bid = clean_text(action.get("booking_id"))
                booking = self.bookings.get(bid)
                target = self.rooms.get(room)
                if not booking or not target:
                    unresolved.append(f"unknown booking or target room ({bid}, {room})")
                    continue
                current_room = self._booking_room(bid, booking)
                currently_staying = bool(current_room and current_room in self.rooms and not is_vacant(self.rooms[current_room]))
                safety_reason = any(w in (reason + " " + notice).lower() for w in ("unsafe", "danger", "uninhabitable", "evacuate", "fire", "smoke", "gas leak", "electric"))
                current_info = self.rooms.get(current_room) if current_room else None
                hard_rule_violation = bool(current_info and not room_suitable(current_info, booking))
                if currently_staying and not (safety_reason or hard_rule_violation):
                    unresolved.append(f"move of in-house booking {bid} rejected without a safety or hard-rule reason")
                    continue
                if not room_suitable(target, booking) or not is_vacant(target) or not as_bool(target.get("clean")) or as_bool(target.get("cleaner_inside")):
                    unresolved.append(f"target room {room} is not clean, vacant and suitable for {bid}")
                    continue
                try:
                    self.api.post_action("assign", {"booking_id": bid, "room": room})
                    self.state.setdefault("assignments", {})[bid] = room
                    accepted += 1
                except ApiError as exc:
                    unresolved.append(f"assignment {bid} -> {room} failed: {exc}")
            else:
                unresolved.append(f"unsupported/invalid notice action: {action}")
        for item in unresolved:
            log(f"NOTICE ACTION UNRESOLVED: {item}")
        if unresolved and self.interactive_notices:
            self._manual_notice_prompt(notice, deadline)
        elif not accepted:
            log("No safe API action was completed. Manual review is required before the notice deadline.")
        ids = self.state.setdefault("handled_notices", [])
        ids.append(notice_id)
        self.state["handled_notices"] = ids[-200:]
        self.save_state()
        log("=" * 60)

    def _manual_notice_prompt(self, notice: str, deadline: Optional[int]) -> None:
        log("MANUAL NOTICE INPUT AVAILABLE: repair ROOM | clean ROOM | assign BOOKING_ID ROOM | skip")
        log("For an in-house guest move, use the dedicated 'move BOOKING_ID ROOM' command only after confirming a safe destination.")
        if self._stdin_queue is None:
            log("Interactive input is unavailable; use the API manually if required.")
            return
        # Do not block the main control loop. The stdin thread feeds commands back
        # into the queue; the regular cycle executes validated commands.

    def process_manual_commands(self) -> None:
        if self._stdin_queue is None:
            return
        while not self._stdin_queue.empty():
            try:
                command = self._stdin_queue.get_nowait()
            except Exception:
                break
            parts = command.split()
            if not parts:
                continue
            if parts[0].lower() == "repair" and len(parts) == 2:
                self.queue_repair(parts[1], "Manual action following hotel notice", priority=-10)
            elif parts[0].lower() == "clean" and len(parts) == 2:
                room = self.rooms.get(parts[1])
                if room and is_vacant(room) and not as_bool(room.get("clean")):
                    self.state.setdefault("dirty_since", {}).setdefault(parts[1], self.hotel_minutes or 0)
                else:
                    log("Manual clean rejected: room must exist, be vacant and be dirty.")
            elif parts[0].lower() == "assign" and len(parts) == 3:
                self._manual_assign(parts[1], parts[2])
            elif parts[0].lower() == "move" and len(parts) == 3:
                self._manual_move(parts[1], parts[2])
            elif parts[0].lower() == "skip":
                log("Manual notice action skipped.")
            else:
                log("Unrecognised command. Use: repair ROOM | clean ROOM | assign BOOKING_ID ROOM | move BOOKING_ID ROOM | skip")

    def _manual_assign(self, bid: str, room: str) -> None:
        booking, target = self.bookings.get(bid), self.rooms.get(room)
        if not booking or not target or not room_suitable(target, booking) or not is_vacant(target) or not as_bool(target.get("clean")) or as_bool(target.get("cleaner_inside")):
            log("Manual assignment rejected: booking/room invalid or room is not clean, vacant and suitable.")
            return
        current = self._booking_room(bid, booking)
        if current and current in self.rooms and not is_vacant(self.rooms[current]):
            log("Manual move rejected by default: guest is already staying. Only a clear safety notice permits a move.")
            return
        try:
            self.api.post_action("assign", {"booking_id": bid, "room": room})
            self.state.setdefault("assignments", {})[bid] = room
            log(f"Manual assignment completed: booking {bid} -> room {room}.")
        except ApiError as exc:
            log(f"Manual assignment failed: {exc}")

    def _manual_move(self, bid: str, room: str) -> None:
        booking, target = self.bookings.get(bid), self.rooms.get(room)
        if not booking or not target or room in self._inspection_held_rooms() or not room_suitable(target, booking) or not is_vacant(target) or not as_bool(target.get("clean")) or as_bool(target.get("cleaner_inside")):
            log("Manual move rejected: destination must be clean, vacant, unheld and suitable.")
            return
        current = self._booking_room(bid, booking)
        if not current or current not in self.rooms or is_vacant(self.rooms[current]):
            log("Manual move rejected: booking is not currently occupying a known room.")
            return
        try:
            self.api.post_action("assign", {"booking_id": bid, "room": room})
            self.state.setdefault("assignments", {})[bid] = room
            self.rooms[current]["occupied_by"] = None
            self.rooms[room]["occupied_by"] = clean_text(booking.get("guest")) or bid
            log(f"Manual relocation completed: booking {bid} moved {current} -> {room}.")
        except ApiError as exc:
            log(f"Manual relocation failed: {exc}")

    def _is_finished(self, status: dict[str, Any]) -> bool:
        obj = unwrap_object(status)
        for key in ("finished", "day_finished", "complete", "completed"):
            if key in obj and as_bool(obj.get(key)):
                return True
        value = clean_text(obj.get("status") or obj.get("state")).lower()
        return value in {"finished", "complete", "completed", "ended"}

    def run(self) -> None:
        log("RoomTrace starting. Start the hotel day in the exercise page before running this program.")
        log(f"API base: {self.api.base}")
        if self.ai_key and self.use_ai:
            log(f"AI notice planner enabled ({self.ai_model}).")
        else:
            log("AI notice planner disabled; using conservative local notice rules.")
        last_status = 0.0
        last_rooms = 0.0
        last_bookings = 0.0
        last_events = 0.0
        status: dict[str, Any] = {}
        try:
            while not self._stop:
                now = time.monotonic()
                if now - last_status >= 8.0:
                    try:
                        status = self.api.get_status()
                        self._set_clock(status)
                    except ApiError as exc:
                        log(f"GET /status failed: {exc}")
                    last_status = now
                if now - last_events >= 2.0:
                    self.poll_events()
                    last_events = now
                if now - last_rooms >= 4.0:
                    self.refresh_rooms()
                    last_rooms = now
                if now - last_bookings >= 12.0:
                    self.refresh_bookings()
                    last_bookings = now
                self.process_manual_commands()
                self.process_inspection_windows()
                self.process_messages()
                self.resolve_pending_repairs()
                self.schedule_cleaning()
                self.process_arrivals()
                self.schedule_repair()
                self.save_state()
                if status and self._is_finished(status):
                    log("Hotel day is finished. Final status:")
                    log(json.dumps(unwrap_object(status), ensure_ascii=False, indent=2))
                    break
                time.sleep(self.poll_seconds)
        except KeyboardInterrupt:
            log("Stopped by user (Ctrl+C). State saved; restart with the same state file to resume.")
        finally:
            self._stop = True
            self.save_state()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run RoomTrace against the hotel exercise API.")
    parser.add_argument("--api-base", default=os.getenv("HOTEL_API_BASE", DEFAULT_API))
    parser.add_argument("--poll-seconds", type=float, default=float(os.getenv("HOTEL_POLL_SECONDS", "2.5")))
    parser.add_argument("--state-file", default=str(STATE_FILE))
    parser.add_argument("--no-ai", action="store_true", help="Disable the optional AI notice planner.")
    parser.add_argument("--interactive-notices", action="store_true", help="Accept manual commands in the terminal when a notice cannot be handled safely.")
    parser.add_argument("--reset-state", action="store_true", help="Discard saved cursor and task state; use for a newly started practice/final day.")
    args = parser.parse_args()

    key = os.getenv("HOTEL_API_KEY", "").strip()
    if not key:
        print("ERROR: Set HOTEL_API_KEY to the Bearer key shown by the exercise page.", file=sys.stderr)
        return 2
    state_path = Path(args.state_file)
    if args.reset_state and state_path.exists():
        state_path.unlink()
        log("Saved state removed.")

    api = HotelApi(args.api_base, key)
    agent = RoomTraceAgent(api, args.poll_seconds, state_path, use_ai=not args.no_ai,
                           interactive_notices=args.interactive_notices)
    agent.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
