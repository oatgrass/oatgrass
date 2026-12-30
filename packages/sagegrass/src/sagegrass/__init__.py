"""Sagegrass: scripts on one computer share one count of the calls they make to a service.

Ask before every request and report every result, and together they stay inside the service's limits.
``sagegrass-library-v1-how-to-call.md``, with a recipe to paste and rules for people and AI coders, is the place to start.
The protocol is ``sagegrass-protocol-v1-definition.md``. Both are in the ``docs`` folder next to this file. Standard library only; never prints; logs under the name "sagegrass".
"""

from __future__ import annotations

__version__ = "1.0.0"

from . import profiles
from .codes import CODES, Answer, SagegrassError, Stop, TryLater
from .identity import client_id, session_id, set_client_id
from .limiter import LOGGER_NAME, Limiter, Ticket
from .profiles import Profile, Rule, get_profile
from .state import PATH_VARIABLE, PROTOCOL, State, state_path
from .status import Reset, ServiceStatus, Session, Status, pause, reset, resume, status

__all__ = [
    "CODES", "LOGGER_NAME", "PATH_VARIABLE", "PROTOCOL",
    "Answer", "Limiter", "Profile", "Reset", "Rule", "ServiceStatus", "Session", "SagegrassError", "State", "Status", "Stop",
    "Ticket", "TryLater",
    "client_id", "get_profile", "pause", "profiles", "reset", "resume", "session_id", "set_client_id", "state_path", "status",
]
