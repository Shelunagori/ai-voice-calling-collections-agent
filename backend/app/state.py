"""Process-wide application state (created in the FastAPI lifespan)."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .config import Settings
from .domain.clock import Clock, SystemClock
from .persistence.repository import Repository
from .runtime import Providers
from .shared import MemoryStore, SharedStore

if TYPE_CHECKING:
    from .voice.session import VoiceSession


@dataclass
class AppState:
    settings: Settings
    repo: Repository
    providers: Providers
    db_mode: str = "unknown"
    db_revision: str | None = None
    started_at: float = field(default_factory=time.monotonic)
    sessions: dict[uuid.UUID, VoiceSession] = field(default_factory=dict)
    # Pending call contexts, rate-limit windows, call checkpoints and session owners (shared.py).
    shared: SharedStore = field(default_factory=MemoryStore)
    instance_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    draining: bool = False
    policy_clock: Clock = field(default_factory=SystemClock)
    closing: set[Any] = field(default_factory=set)  # in-flight close_session tasks
    background: set[Any] = field(default_factory=set)  # fire-and-forget tasks (TTS prepare / prewarm)
    opening: int = 0  # sessions being set up (reserved capacity)
