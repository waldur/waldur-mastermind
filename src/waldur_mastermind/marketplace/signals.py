from django.dispatch import Signal

# providing_args=['resource', 'cost']
# Sent before a new resource is created to allow validation by other modules
# Receivers can raise PolicyException to prevent creation
resource_creation_validation = Signal()


# providing_args=['offering']
# Sent inside the transaction that moves an offering to another service
# provider, once its customer is the target's.
offering_moved = Signal()


# providing_args=['offering']
# Sent after an offering's order or resource options are saved, so that its
# resources can take values of resource options they lack.
offering_resource_options_changed = Signal()


# providing_args=['request', 'endpoint', 'action', 'offering']
# Sent when a client lists or fetches what an integration polls for: endpoint
# "orders" or "resources" with action "list" or "retrieve", or endpoint
# "glauth" for the GLAuth directory. offering is the offering of the object
# returned, or None for a list, whose offering is in its query. The site agent
# module records the request against the offering's integration status when the
# client is an agent; the sender need not know.
integration_polled = Signal()
