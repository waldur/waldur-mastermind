from datetime import timedelta

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.invoices import settings_groups


class InvoicesExtension(WaldurExtension):
    class Settings:
        WALDUR_INVOICES = {
            "ISSUER_DETAILS": {
                "company": "Example Company",
                "address": "Example street 1",
                "country": "Estonia",
                "email": "billing@example.com",
                "postal": "10111",
                "phone": {
                    "country_code": "372",
                    "national_number": "5555555",
                },
                "bank": "Example Bank",
                "account": "123456789",
                "vat_code": "EE123456789",
                # Where the issuer is established, for EU VAT, as an ISO 3166-1
                # alpha-2 code. Empty takes WALDUR_CORE["SELLER_COUNTRY_CODE"],
                # then the prefix of vat_code.
                "country_code": "",
            },
            # How many days are given to pay for created invoice
            "PAYMENT_INTERVAL": 30,
            "INVOICE_REPORTING": {
                "ENABLE": False,
                "EMAIL": "accounting@waldur.example.com",
                "CSV_PARAMS": {
                    "delimiter": ";",
                },
                "USE_SAF": False,
                "SERIALIZER_EXTRA_KWARGS": {
                    "start": {
                        "format": "%d.%m.%Y",
                    },
                    "end": {
                        "format": "%d.%m.%Y",
                    },
                },
                "SAF_PARAMS": {
                    # The VAT code of every row. Empty takes the VAT rate of the
                    # invoice, such as 24%.
                    "RMAKSULIPP": "",
                    "ARTPROJEKT": "PROJEKT",
                },
                "USE_SAP": False,
                "SAP_PARAMS": {
                    "KM_KOOD": "2",
                    "ORG_CODE": "NS20",
                    "MAKSET": "Z025",
                    "FUNKA": "04600",
                    "EELUKS": "ENA0",
                    "FUND": "44",
                    "KULUUKSUS": "",
                },
            },
            "SEND_CUSTOMER_INVOICES": False,
            # Grace period in hours before finalizing previous month invoices.
            # Invoices transition PENDING -> PENDING_FINALIZATION on the 1st,
            # then PENDING_FINALIZATION -> CREATED after this many hours, so
            # service providers can still report the last hours of the month.
            # 0 finalizes them at midnight on the 1st.
            "INVOICE_FINALIZATION_GRACE_PERIOD_HOURS": 2,
        }

    @staticmethod
    def django_app():
        return "waldur_mastermind.invoices"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def get_public_settings():
        return ["SEND_CUSTOMER_INVOICES"]

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def is_assembly():
        return True

    @staticmethod
    def celery_tasks():
        from celery.schedules import crontab

        tasks = {
            "waldur-create-invoices": {
                "task": "invoices.create_monthly_invoices",
                "schedule": crontab(minute=0, hour=0, day_of_month="1"),
                "args": (),
            },
            # Runs hourly on the 1st-3rd of each month to finalize invoices
            # after the grace period. No-op when no PENDING_FINALIZATION invoices exist.
            "waldur-finalize-invoices": {
                "task": "invoices.finalize_previous_invoices",
                "schedule": crontab(minute=0, day_of_month="1-3"),
                "args": (),
            },
            # Retries emailing invoices finalized in the last days, when staff
            # enabled automatic sending. No-op otherwise.
            "waldur-send-finalized-invoices": {
                "task": "invoices.send_new_invoices_notification",
                "schedule": crontab(minute=30, day_of_month="1-8"),
                "args": (),
            },
            # NOTE: send_monthly_invoicing_reports_about_customers is triggered
            # programmatically by create_monthly_invoices (grace_hours=0)
            # or finalize_previous_invoices (grace_hours>0) after all invoices
            # are finalized, so it does not need a cron schedule.
            "update-invoices-total-cost": {
                "task": "invoices.update_invoices_total_cost",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "send-notifications-about-upcoming-ends": {
                "task": "invoices.send_notifications_about_upcoming_ends",
                "schedule": timedelta(hours=24),
                "args": (),
            },
        }

        return tasks
