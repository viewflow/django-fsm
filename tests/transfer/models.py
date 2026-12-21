from django.db import models

from django_fsm import FSMField

from .services import credit_account, debit_account, refund_debit


class Transfer(models.Model):
    state = FSMField(default="new", durable=True)
    amount = models.PositiveIntegerField()
    debit_id = models.CharField(max_length=100, default="")

    @state.transition(
        source="new", target="debited", inputs=["amount"], results=["debit_id"]
    )
    def debit(self):
        self.debit_id = debit_account(self.debit.key, amount=self.amount)

    @state.transition(
        source="debited", target="credited", inputs=["amount", "debit_id"]
    )
    def credit(self):
        credit_account(self.credit.key, amount=self.amount, debit=self.debit_id)

    @state.transition(source="debited", target="rejected")
    def reject(self):
        pass

    @state.transition(source="rejected", target="refunded", inputs=["debit_id"])
    def refund(self):
        refund_debit(self.refund.key, debit=self.debit_id)
