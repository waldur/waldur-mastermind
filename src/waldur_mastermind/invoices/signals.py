import django.dispatch

# providing_args=['invoice', 'issuer_details']
invoice_created = django.dispatch.Signal()

# providing_args=['usage', 'created']
# Sent by the billing task of every component usage save, after the usage is
# billed (or found unchanged), outside any request. created is whether the save
# created the usage. policy evaluates its usage-triggered policies; billing need
# not know which.
component_usage_billed = django.dispatch.Signal()
