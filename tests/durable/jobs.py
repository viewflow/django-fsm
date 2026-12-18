"""Job states for in-memory test flows."""

from enum import Enum, IntEnum


class JobStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    INSIDE = "inside"
    OTHER = "other"
    DONE = "done"
    ABORTED = "aborted"


class Stage(IntEnum):
    IDLE = 0
    RUNNING = 1
    DONE = 2
