import django.dispatch

# TODO: Make all the serializers emit this signal
# providing_args=['fields']
pre_serializer_fields = django.dispatch.Signal()
