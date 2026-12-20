from django.dispatch import Signal

# providing_args=['permission', 'structure']
permissions_request_approved = Signal()
