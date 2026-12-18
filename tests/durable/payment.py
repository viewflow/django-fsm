"""In-memory payment with a configurable target and an optional blocking getter."""

from django_fsm import State, StateData


class Declined(Exception):
    pass


def payment_type(target="paid", nested_fail=False):
    class Payment:
        state = State(None, default="pending", persistent=True)

        def __init__(self):
            self.record = StateData("pending")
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

        @state.transition(source="pending", target=target)
        def charge(self, provider):
            if provider(self.charge.key) == "declined":
                if target == "paid":
                    raise Declined
                return "failed"
            return "paid"

        @state.transition(source="pending", target="failed")
        def fail(self):
            if nested_fail:
                self.close()  # local bookkeeping, no external work

        @state.transition(source="failed", target="closed")
        def close(self):
            pass

    return Payment


def succeeded(key):
    return "ok"


def declined(key):
    return "declined"


def lost(key):
    raise TimeoutError
