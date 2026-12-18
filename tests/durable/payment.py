"""In-memory payment with a configurable target and an optional blocking getter."""

from enum import Enum

from django_fsm import State, StateData


class Status(str, Enum):
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class Declined(Exception):
    pass


def payment_type(target=Status.PAID, nested_fail=False):
    class Payment:
        state = State(Status, default=Status.PENDING, persistent=True)

        def __init__(self):
            self.record = StateData(Status.PENDING)
            self.block_next_read = None

        @state.getter()
        def read(self):
            if self.block_next_read:  # a getter that loads the row takes time
                entered, leave = self.block_next_read
                self.block_next_read = None
                entered.set()
                leave.wait(5)
            return self.record

        @state.setter()
        def save(self, previous, current, transition):
            self.record = current

        @state.transition(source=Status.PENDING, target=target)
        def charge(self, provider):
            if provider(self.charge.key) == "declined":
                if target == Status.PAID:
                    raise Declined
                return Status.FAILED
            return Status.PAID

        @state.transition(source=Status.PENDING, target=Status.FAILED)
        def fail(self):
            if nested_fail:
                self.close()  # local bookkeeping, no external work

        @state.transition(source=Status.FAILED, target=Status.CLOSED)
        def close(self):
            pass

    return Payment


def succeeded(key):
    return "ok"


def declined(key):
    return "declined"


def lost(key):
    raise TimeoutError
