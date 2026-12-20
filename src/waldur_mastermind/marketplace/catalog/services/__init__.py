"""Catalog commands.

Request-free functions that own changes to an offering. A view checks
permissions and parses the request, then calls one of these; the command
locks the offering, runs the ``dependents`` guards against the copy it
locked, and writes. Programmatic callers get the same refusals as the API.
Each command lives in the module of its section and is imported from here,
so callers write ``catalog_services.<command>``:

``offerings`` -- lifecycle
    ``create_offering`` creates an offering with its components, their
    limits and its plans, refusing a blocked or archived organization.
    ``change_offering_state`` moves an offering through its state machine
    (``OFFERING_STATE_ACTIONS``); the actions that stop it from taking
    orders (``WITHDRAWING_ACTIONS``) pass ``dependents.Changes.OFFERING_WITHDRAWN``
    first. ``restore_offering_state`` writes back a state an undo recorded
    (an offering merge's), as recorded. ``save_offering_from_admin``,
    ``delete_offering_from_admin`` and ``delete_offerings_from_admin`` make the
    Django admin's writes as it makes them. ``delete_offering`` passes ``OFFERING_DELETED`` and, for anyone but
    staff, refuses an offering that has live resources or has left draft.
    ``move_offering`` hands the offering to another organization and
    publishes ``catalog.events.OfferingMoved``.
``configuration`` -- overview, integration, option forms and the rest of
the offering's settings
    ``update_offering_overview`` writes the fields the provider describes
    the offering with. ``update_offering_integration`` merges plugin and
    secret options, replaces the agent configuration (authorized against the
    caller's request, so it takes an ``OfferingActor``), keeps the backing
    service settings in step, and backs the offering's accounts with the
    provider's when it joins them. ``update_offering_options`` and
    ``update_offering_resource_options`` write the order and resource report
    forms, pairing the resource options with the order options they follow,
    and publish ``catalog.events.OfferingResourceOptionsChanged``. Dropping a
    paired resource option passes ``dependents.Changes.OPTION_UNPAIRED``.
    ``normalize_offering_options`` and ``without_unpublished_release`` are
    helpers for apps that write offerings themselves. One command per
    remaining setting writes only its columns under the lock:
    ``update_offering_location``, ``update_offering_category``,
    ``change_offering_type`` (basic and site-agent only,
    ``catalog.offering_checks.check_offering_type_swap``),
    ``set_offering_compliance_checklist``, ``update_offering_backend_id_rules``,
    ``set_offering_backend_metadata``, ``update_offering_attributes`` (with a
    revision), ``set_offering_image`` and ``remove_offering_image``,
    ``set_offering_organization_groups``, ``set_offering_profile``,
    ``set_offering_group``, ``set_offering_tags`` and
    ``save_offering_user_attribute_config``.
``components`` -- custom components, billing mode, article codes
    ``create_offering_component``, ``update_offering_component`` and
    ``remove_offering_component`` change the offering's custom components;
    a change passes ``COMPONENT_CHANGED`` or ``COMPONENT_REMOVED`` and carries
    a rename or removal into what names the type in the same transaction.
    ``switch_offering_billing_mode`` (``BILLING_MODE_SWITCHED``) rebills the
    components a plan governs and sets their plans' mode with them.
    ``apply_article_codes`` rewrites article codes across offerings, all or
    none.
``plans``
    ``create_plan`` adds a plan with a price row for each component.
    ``update_plan`` (``PLAN_UNIT_CHANGED``), ``archive_plan``
    (``PLAN_ARCHIVED``) and ``delete_plan`` (``PLAN_DELETED``) change a
    plan; ``update_plan_prices``, ``update_plan_quotas`` and
    ``update_plan_discounts`` write its price rows, and
    ``set_plan_organization_groups`` who may order it.
``categories`` -- the category form
    ``create_section``, ``create_attribute`` and ``update_attribute`` write
    the sections and attributes a category's offerings fill in, generating a
    free key when none is given (retrying on a collision at insert) and
    keeping an attribute's options in step with its type.
``importing`` -- offering import
    ``import_offering_document`` writes an exported offering document, or a
    filled-in offering template, as a draft offering with the sections the
    import parameters name, in one transaction; ``catalog.offering_checks.check_import_size`` bounds
    the document first.
``catalogue`` -- a deployment's offering catalog
    ``load_offering_catalogue`` writes the offerings a catalog file lists,
    each through ``import_offering_document`` as a system actor in its own
    transaction, records them (``LoadedOffering``) and reports, archives or
    deletes the ones the file removed (``PRUNE_MODES``), creating a provider
    and a category pinned by uuid and giving an offering the SLURM periodic
    usage policy its document holds (``hooks.put_template_policy``);
    ``read_offering_catalogue`` reads a file's entries (``CatalogueFileError``
    when it cannot) and ``catalogue_source`` names what they are recorded
    under, as ``initdb`` loads them; ``export_offering_catalogue`` writes such
    a file.
``mirrors`` -- offerings that mirror another source (a remote Waldur, an
OpenStack tenant and its volume types, ArrowSphere)
    The writes of a mirror, exactly as the app keeping it made them itself:
    without the guards, cascades or signal handlers of the provider's
    commands. What the source has: ``create_mirrored_offering``,
    ``upsert_mirrored_offering`` and ``update_mirrored_offering``,
    ``set_mirrored_organization_groups``, ``create_mirrored_component``,
    ``upsert_mirrored_component`` and ``upsert_mirrored_scope_component``,
    ``create_mirrored_plan`` and ``upsert_mirrored_plan``,
    ``get_or_create_mirrored_plan_component`` and
    ``create_mirrored_plan_component``, ``write_mirrored_fields`` (the fields
    that differ from the source, on a ``MirroredRow``), and the offering's
    files (``store_mirrored_image``, ``store_mirrored_thumbnail``,
    ``clear_mirrored_file``). What the source dropped:
    ``remove_mirrored_components``, ``remove_mirrored_scope_components``,
    ``archive_mirrored_plans`` and ``archive_mirrored_offerings``.
``_common``
    ``OfferingActor`` and the offering row lock the others share.
``check_endpoint_url``
    Re-exported from ``catalog.offering_checks`` for apps that store endpoint
    URLs themselves (a remote sync, a script's output): it refuses an invalid
    URL or one outside the provider's allowed domains.

Locks
    Each command locks the ``Offering`` row first (a plan command its
    ``Plan``), the lock resource commands take before a ``Resource`` when
    they change option values
    (``orders.unique_options.lock_offering_for_unique_options``).
"""

from waldur_mastermind.marketplace.catalog.offering_checks import (  # noqa: F401
    check_endpoint_url,
)
from waldur_mastermind.marketplace.catalog.services._common import (  # noqa: F401
    OfferingActor,
)
from waldur_mastermind.marketplace.catalog.services.catalogue import (  # noqa: F401
    PRUNE_MODES,
    PRUNE_NONE,
    CatalogueFileError,
    CatalogueReport,
    catalogue_source,
    export_offering_catalogue,
    load_offering_catalogue,
    read_offering_catalogue,
)
from waldur_mastermind.marketplace.catalog.services.categories import (  # noqa: F401
    create_attribute,
    create_section,
    make_unique_key,
    update_attribute,
)
from waldur_mastermind.marketplace.catalog.services.components import (  # noqa: F401
    ARTICLE_CODE_MAX_LENGTH,
    apply_article_codes,
    create_offering_component,
    remove_offering_component,
    switch_offering_billing_mode,
    update_offering_component,
)
from waldur_mastermind.marketplace.catalog.services.configuration import (  # noqa: F401
    OFFERING_IMAGE_FIELDS,
    change_offering_type,
    normalize_offering_options,
    remove_offering_image,
    save_offering_user_attribute_config,
    set_offering_backend_metadata,
    set_offering_compliance_checklist,
    set_offering_group,
    set_offering_image,
    set_offering_organization_groups,
    set_offering_profile,
    set_offering_tags,
    update_offering_attributes,
    update_offering_backend_id_rules,
    update_offering_category,
    update_offering_integration,
    update_offering_location,
    update_offering_options,
    update_offering_overview,
    update_offering_resource_options,
    update_or_create_service_settings_for_offering,
    without_unpublished_release,
)
from waldur_mastermind.marketplace.catalog.services.importing import (  # noqa: F401
    OfferingImport,
    import_offering_document,
)
from waldur_mastermind.marketplace.catalog.services.mirrors import (  # noqa: F401
    MirroredRow,
    archive_mirrored_offerings,
    archive_mirrored_plans,
    clear_mirrored_file,
    create_mirrored_component,
    create_mirrored_offering,
    create_mirrored_plan,
    create_mirrored_plan_component,
    get_or_create_mirrored_plan_component,
    remove_mirrored_components,
    remove_mirrored_scope_components,
    set_mirrored_organization_groups,
    store_mirrored_image,
    store_mirrored_thumbnail,
    update_mirrored_offering,
    upsert_mirrored_component,
    upsert_mirrored_offering,
    upsert_mirrored_plan,
    upsert_mirrored_scope_component,
    write_mirrored_fields,
)
from waldur_mastermind.marketplace.catalog.services.offerings import (  # noqa: F401
    OFFERING_STATE_ACTIONS,
    WITHDRAWING_ACTIONS,
    OfferingStateAction,
    change_offering_state,
    create_offering,
    delete_offering,
    delete_offering_from_admin,
    delete_offerings_from_admin,
    move_offering,
    restore_offering_state,
    save_offering_from_admin,
)
from waldur_mastermind.marketplace.catalog.services.plans import (  # noqa: F401
    PLAN_FIELDS,
    archive_plan,
    create_plan,
    delete_plan,
    set_plan_organization_groups,
    update_plan,
    update_plan_discounts,
    update_plan_prices,
    update_plan_quotas,
)
