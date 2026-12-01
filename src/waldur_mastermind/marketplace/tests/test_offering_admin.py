from django.contrib import admin
from django.test import RequestFactory, TestCase

from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.admin import OfferingUserInline

from . import factories


class OfferingUserInlineTest(TestCase):
    def test_user_field_does_not_list_every_user(self):
        offering_user = factories.OfferingUserFactory()
        bystander = UserFactory(username="bystander-not-on-this-offering")
        UserFactory.create_batch(10)

        request = RequestFactory().get("/admin/")
        request.user = UserFactory(is_staff=True, is_superuser=True)
        inline = OfferingUserInline(models.Offering, admin.site)
        formset_class = inline.get_formset(request, offering_user.offering)
        formset = formset_class(instance=offering_user.offering)

        rendered = "".join(str(form["user"]) for form in formset.forms)

        self.assertNotIn("<select", rendered)
        self.assertNotIn(bystander.username, rendered)
        self.assertIn("vForeignKeyRawIdAdminField", rendered)
        self.assertIn(offering_user.user.username, rendered)
