"""The rules that turn a plan's prices into an amount, shared by the quote
(orders, resources) and the invoice, so the two cannot drift apart.

Pure functions over values: nothing here reads or writes the database, and the
module imports no other marketplace context. Price data stays in ``catalog``.
"""
