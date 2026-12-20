from django.db import models

from django_fsm import FSMField


class Transfer(models.Model):
    state = FSMField(default="new", persistent=True)
    amount = models.PositiveIntegerField()
    debit_id = models.CharField(max_length=100, default="")

    @state.transition(source="new", target="debited")
    def debit(self, source):
        self.debit_id = source(self.debit.key, amount=self.amount)

    @state.transition(source="debited", target="credited")
    def credit(self, destination):
        destination(self.credit.key, amount=self.amount, debit=self.debit_id)

    @state.transition(source="debited", target="rejected")
    def reject(self):
        pass

    @state.transition(source="rejected", target="refunded")
    def refund(self, source):
        source(self.refund.key, debit=self.debit_id)
