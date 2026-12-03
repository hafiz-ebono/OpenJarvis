"""Work brief: one tool-less summary of the sources in use, one run at a time.

The last brief and the daily time live in ``<config dir>/work-brief.json``
(0600). Brief text is work content: it is stored only there and never logged;
exception text is never stored, only its type (a ``WorkModeError`` message is
ours and is kept).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Literal, Optional

from openjarvis.core.paths import get_config_dir
from openjarvis.recipes import work_status
from openjarvis.security.file_utils import secure_write_text
from openjarvis.work.activity import log
from openjarvis.work.files import _refuse_symlink
from openjarvis.work.policy import WorkModeError, work_mode

logger = logging.getLogger(__name__)

_DAILY_AT = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
NO_SOURCES = "No sources are on. Turn one on under Sources."
_DEFAULTS = {"daily_at": None, "last_scheduled_day": None, "last": None}
# ponytail: one-process lock; a second server process on the same config dir
# could interleave writes. Add a file lock (fcntl) if that ever happens.
_state_lock = threading.Lock()  # every write: reload, merge, write
_run_lock = threading.Lock()  # one brief at a time
CLOCK_SECONDS = 30.0
_stop = threading.Event()
_clock: Optional[threading.Thread] = None
_clock_lock = threading.Lock()


@dataclass(frozen=True)
class Brief:
    text: str
    answered: list[str]
    failed: list[str]
    off: list[str]
    trigger: Literal["click", "schedule"]
    started_at: str
    finished_at: str
    error: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Brief":
        """Build from stored data; ``ValueError`` on anything malformed."""
        if not isinstance(data, dict):
            raise ValueError("brief must be an object")
        values = {f.name: data.get(f.name) for f in fields(cls)}
        for name, value in values.items():
            if name in ("answered", "failed", "off"):
                ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
            else:
                ok = isinstance(value, str)
            if not ok:
                raise ValueError(f"bad brief field {name}")
        if values["trigger"] not in ("click", "schedule"):
            raise ValueError("bad brief trigger")
        return cls(**values)


class BriefBusy(Exception):
    """A brief is already running."""


def brief_path() -> Path:
    return get_config_dir() / "work-brief.json"


def parse_daily_at(value: Optional[str]) -> Optional[str]:
    """``"HH:MM"`` (24 h) or None; anything else raises ``ValueError``."""
    if value is None:
        return None
    if not isinstance(value, str) or not _DAILY_AT.fullmatch(value):
        raise ValueError("daily time must be HH:MM (00:00 to 23:59)")
    return value


def load_state() -> dict:
    """The stored state; anything unreadable or invalid reads as its default."""
    state = dict(_DEFAULTS)
    _refuse_symlink(brief_path())  # WorkModeError: never read a link's target
    try:
        data = json.loads(brief_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if not isinstance(data, dict):
        return state
    try:
        state["daily_at"] = parse_daily_at(data.get("daily_at"))
    except ValueError:
        pass
    day = data.get("last_scheduled_day")
    try:
        state["last_scheduled_day"] = date.fromisoformat(day).isoformat()
    except (TypeError, ValueError):
        pass
    if data.get("last") is not None:
        try:
            state["last"] = Brief.from_dict(data["last"]).to_dict()
        except ValueError:
            pass
    return state


def update_state(**changes: Any) -> dict:
    """Merge *changes* into the stored state under one lock; returns the result."""
    unknown = set(changes) - set(_DEFAULTS)
    if unknown:
        raise TypeError(f"unknown brief state keys: {sorted(unknown)}")
    if "daily_at" in changes:
        changes["daily_at"] = parse_daily_at(changes["daily_at"])
    with _state_lock:
        _refuse_symlink(brief_path())
        state = load_state()
        state.update(changes)
        secure_write_text(brief_path(), json.dumps(state, indent=2), mode=0o600)
    return state


def brief_due(now: datetime, daily_at: Optional[str], last_day: Optional[str]) -> bool:
    """Due once a day at or after *daily_at*; never again that day or earlier."""
    if daily_at is None:
        return False
    hour, minute = map(int, daily_at.split(":"))
    today = now.date().isoformat()
    return now.time() >= time(hour, minute) and (last_day is None or last_day < today)


def brief_view() -> dict:
    """What the Work page shows: ``{"daily_at", "running", "last"}``, plus
    ``error`` when the brief file is refused (the page still loads)."""
    try:
        state = load_state()
    except WorkModeError as exc:
        return {
            "daily_at": None,
            "running": _run_lock.locked(),
            "last": None,
            "error": exc.message,
        }
    return {
        "daily_at": state["daily_at"],
        "running": _run_lock.locked(),
        "last": state["last"],
    }


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def run_brief(
    config: Any,
    *,
    trigger: Literal["click", "schedule"],
    collectors: Optional[dict] = None,
    summarize: Optional[Any] = None,
) -> Brief:
    """Collect the sources in use, summarize with no tools, store, log.

    Raises ``BriefBusy`` if one is running; a ``WorkModeError`` while
    collecting propagates. A model failure is stored as a plain ``error``.
    """
    if not _run_lock.acquire(blocking=False):
        raise BriefBusy("A brief is already running")
    try:
        started = _now()
        material, failed, off, failed_names = work_status.collect_material(
            config, collectors=collectors
        )
        names = [n for n in work_status.SOURCES if n in material]
        answered = [n for n in names if n not in failed_names]
        prompt = work_status.build_status_prompt(material=material, names=names)
        text, error = "", ""
        try:
            if material:
                text = (summarize or work_status._ask)(prompt)
            else:  # every source off: nothing to summarize, no model call
                error = NO_SOURCES
        except WorkModeError as exc:
            error = exc.message
        except Exception as exc:  # never store or log its text
            error = f"The model did not answer ({type(exc).__name__}). Try again later."
        result = Brief(
            text=text,
            answered=answered,
            failed=failed,
            off=off,
            trigger=trigger,
            started_at=started,
            finished_at=_now(),
            error=error,
        )
        update_state(last=result.to_dict())
    finally:
        _run_lock.release()
    log(
        "user" if trigger == "click" else "system",
        "brief",
        f"Brief ran: {len(answered)} sources answered, {len(failed)} failed",
    )
    return result


def _error_brief(error: str) -> dict:
    now = _now()
    return Brief("", [], [], [], "schedule", now, now, error).to_dict()


_last_clock_error: Optional[str] = None  # store and log each refusal once
# In-process guard: a scheduled brief is attempted at most once a day even if
# its file cannot be written (else a paid model call every tick).
_attempted_day: Optional[str] = None
_store_failed = False  # log a write failure once


def _store(**changes: Any) -> None:
    """Store from the clock; a refused or unwritable file is logged, not raised."""
    global _store_failed
    try:
        update_state(**changes)
    except (WorkModeError, OSError) as exc:
        if not _store_failed:
            _store_failed = True
            name = type(exc).__name__
            logger.warning("Brief clock could not store its state (%s)", name)


def clock_tick(now: Optional[datetime] = None) -> bool:
    """Run the scheduled brief if due; True only when it ran. Never raises.

    Any failure other than ``BriefBusy`` is stored and marks the day, so a
    failing brief never retries every tick. Never waits for a person.
    """
    global _last_clock_error, _attempted_day
    now = now or datetime.now()
    today = now.date().isoformat()
    try:
        if not work_mode():
            return False
        state = load_state()
    except WorkModeError as exc:  # stored, tick skipped, day not marked
        if exc.message != _last_clock_error:
            _last_clock_error = exc.message
            logger.warning("Brief clock skipped: %s", exc.message)  # our text
            _store(last=_error_brief(exc.message))
        return False
    _last_clock_error = None
    if _attempted_day == today or not brief_due(
        now, state["daily_at"], state["last_scheduled_day"]
    ):
        return False
    before, _attempted_day = _attempted_day, today
    try:
        from openjarvis.core.config import load_config

        run_brief(load_config(), trigger="schedule")
    except BriefBusy:
        _attempted_day = before  # not attempted: retried on the next tick
        return False
    except WorkModeError as exc:
        error = exc.message
    except Exception as exc:  # never store or log its text
        error = f"The daily brief did not run ({type(exc).__name__})."
    else:
        _store(last_scheduled_day=today)
        return True
    try:
        stored = load_state()["last"]
    except WorkModeError:
        stored = state["last"]
    if stored != state["last"]:  # the brief was stored; only a later step failed
        _store(last_scheduled_day=today)
    else:
        _store(last=_error_brief(error), last_scheduled_day=today)
    return False


def on_tool_end(event: Any) -> None:
    """Bus listener: list a successful note save in activity. Never raises.

    Only the fact is logged, never the note text.
    """
    try:
        data = event.data or {}
        if data.get("tool") == "memory_store" and data.get("success") is True:
            log("assistant", "note", "Saved a note")
    except WorkModeError as exc:  # unreadable setting: nothing logged, not "off"
        logger.warning("Note save not listed in activity: %s", exc.message)
    except Exception as exc:  # an observer must not break the tool call
        logger.warning("Note save not listed in activity (%s)", type(exc).__name__)


def _clock_loop() -> None:
    while not _stop.wait(CLOCK_SECONDS):
        try:
            clock_tick()
        except Exception as exc:  # the clock lives on; text never logged
            logger.warning("Brief clock tick failed (%s)", type(exc).__name__)


def start_clock() -> None:
    """Start the daily brief clock once per process (a daemon thread)."""
    global _clock
    with _clock_lock:
        if _clock is None or not _clock.is_alive():
            _clock = threading.Thread(
                target=_clock_loop, name="work-brief-clock", daemon=True
            )
            _clock.start()
