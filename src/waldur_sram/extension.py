from django.urls import include, re_path

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_sram import settings_groups


class SramExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_sram"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def django_urls():
        return [re_path(r"^scim/v2/sram/", include("waldur_sram.urls"))]

    @staticmethod
    def rest_urls():
        from .rest_urls import register_in

        return register_in
