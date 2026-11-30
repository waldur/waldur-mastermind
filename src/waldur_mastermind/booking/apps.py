from django.apps import AppConfig

from ..marketplace.enums import BOOKING_OFFERING


class BookingConfig(AppConfig):
    name = "waldur_mastermind.booking"
    verbose_name = "Booking system"

    def ready(self):
        from waldur_mastermind.marketplace.plugins import PluginSpec, manager

        from . import processors, utils

        manager.register(
            PluginSpec(
                offering_type=BOOKING_OFFERING,
                create_resource_processor=processors.BookingCreateProcessor,
                delete_resource_processor=processors.BookingDeleteProcessor,
                change_attributes_for_view=utils.change_attributes_for_view,
                enable_usage_notifications=True,
            )
        )
