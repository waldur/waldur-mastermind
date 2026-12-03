import hashlib
import logging
from collections import defaultdict
from string import Template

import tomli_w
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import (
    Q,
)

from waldur_core.permissions.models import UserRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
    get_project_users,
)
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    ResourceStates,
    RobotAccountStates,
)
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.posix import (
    project_groups as provider_project_groups,
)
from waldur_mastermind.marketplace.resource_projects import (
    models as resource_projects_models,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.site_agent import models as site_agent_models

logger = logging.getLogger(__name__)


def generate_offering_password_hash(offering: catalog_models.Offering):
    password = offering.secret_options.get("shared_user_password")
    if password:
        password_hash = hashlib.sha256()
        password_hash.update(password.encode("utf-8"))
        return password_hash.hexdigest()
    else:
        return ""


def generate_glauth_records_for_offering_users(
    offering, offering_users, extra_user_gids=None
):
    """
    Generate GLauth config records for offering users.

    ``extra_user_gids`` (optional): mapping of ``user_id -> set[int gids]``
    of role-aware group gids to merge into each user's ``otherGroups``
    on top of the project-mapped ones derived here. See
    ``build_glauth_tree`` for the source.

    This function is optimized to minimize database queries by:
    - Expecting offering_users to have user and sshpublickey_set prefetched
    - Batch querying user-to-project mappings
    - Batch querying project-to-group-gid mappings
    - Batch querying users with active resources
    """
    extra_user_gids = extra_user_gids or {}
    # Convert to list to allow multiple iterations
    offering_users_list = list(offering_users)
    if not offering_users_list:
        return {"users": [], "groups": []}

    # Collect all user IDs for batch queries
    user_ids = [ou.user_id for ou in offering_users_list]

    # Batch query: user_id -> list of project_ids
    project_content_type = ContentType.objects.get_for_model(structure_models.Project)
    user_project_mappings = defaultdict(set)
    for user_role in UserRole.objects.filter(
        is_active=True,
        user_id__in=user_ids,
        content_type=project_content_type,
    ).values("user_id", "object_id"):
        user_project_mappings[user_role["user_id"]].add(user_role["object_id"])

    # Collect all project IDs that any user has access to
    all_project_ids = set()
    for project_ids in user_project_mappings.values():
        all_project_ids.update(project_ids)

    # Batch query: project_id -> list of gids from OfferingUserGroup
    project_gid_mappings = defaultdict(set)
    if all_project_ids:
        for group in accounts_models.OfferingUserGroup.objects.filter(
            projects__id__in=all_project_ids
        ).prefetch_related("projects"):
            gid = group.backend_metadata.get("gid")
            if gid is not None:
                for project in group.projects.all():
                    if project.id in all_project_ids:
                        project_gid_mappings[project.id].add(str(gid))

    # Batch query: users with active (non-terminated) resources in this offering
    users_with_active_resources = set(
        resources_models.Resource.objects.filter(
            offering=offering,
            project_id__in=all_project_ids,
        )
        .exclude(state=ResourceStates.TERMINATED)
        .values_list("project_id", flat=True)
    )
    # Map user_id -> has_active_resource
    users_with_access = set()
    for user_id, project_ids in user_project_mappings.items():
        if project_ids & users_with_active_resources:
            users_with_access.add(user_id)

    password_sha256 = generate_offering_password_hash(offering)
    users = []
    groups = []

    for offering_user in offering_users_list:
        user = offering_user.user
        username = offering_user.username
        # Never emit an LDAP record for an account without a username
        # (covers both "" and NULL). The queryset already excludes these,
        # but guard here too so a blank can never render an empty-name entry.
        if not username:
            logger.warning(
                "OfferingUser %s has no username, skipping generation of glauth record",
                offering_user,
            )
            continue
        metadata = offering_user.backend_metadata or {}
        # A complete POSIX account needs all four attributes. A partial set (e.g.
        # a UID assigned by an override while a primary GID is still missing)
        # must be skipped rather than crash the whole sync with a KeyError.
        required = ("uidnumber", "primarygroup", "loginShell", "homeDir")
        if not all(key in metadata for key in required):
            logger.warning(
                "OfferingUser %s is missing POSIX attributes %s, skipping "
                "generation of glauth record",
                offering_user,
                [key for key in required if key not in metadata],
            )
            continue

        uidnumber = metadata["uidnumber"]
        primarygroup = metadata["primarygroup"]
        login_shell = metadata["loginShell"]
        home_dir = metadata["homeDir"]

        # Use pre-computed user-to-project-to-gid mapping
        user_project_ids = user_project_mappings.get(user.id, set())
        group_ids = set()
        for project_id in user_project_ids:
            group_ids.update(project_gid_mappings.get(project_id, set()))
        # Merge in role-aware gids supplied by build_glauth_tree.
        for gid in extra_user_gids.get(user.id, ()):
            group_ids.add(str(gid))
        other_groups = sorted([int(gid) for gid in group_ids])

        # Use pre-computed access check
        user_disabled_status = user.id not in users_with_access

        custom_attributes = {
            "preferredUsername": [username],
        }
        if offering.plugin_options.get("emit_display_name"):
            custom_attributes["displayName"] = [user.get_full_name()]
        if offering.plugin_options.get("emit_waldur_username"):
            custom_attributes["waldurUsername"] = [user.username]

        user_dict = {
            # Use the offering-scoped username as the GLAuth account name (LDAP
            # cn), matching robot accounts, the personal-group name, homeDir and
            # the JSON tree view. It is the unique, POSIX-facing login identity;
            # the Waldur username is not unique across offering users and cannot
            # be used as a login name (GLAuth cannot filter on custom
            # attributes, so preferredUsername is unusable as an NSS key). The
            # human identity stays available via givenname/sn/mail and the
            # optional waldurUsername attribute.
            "name": username,
            "givenname": user.first_name,
            "sn": user.last_name,
            "mail": user.email,
            "uidnumber": int(uidnumber),
            "primarygroup": int(primarygroup),
            "otherGroups": other_groups,
            "sshkeys": [ssh_key.public_key for ssh_key in user.sshpublickey_set.all()],
            "loginShell": login_shell,
            "homeDir": home_dir,
            "passsha256": password_sha256,
            "disabled": user_disabled_status,
            "customattributes": custom_attributes,
        }

        group_dict = {
            "name": username,
            "gidnumber": int(primarygroup),
        }
        users.append(user_dict)
        groups.append(group_dict)

    return {"users": users, "groups": groups}


def generate_glauth_records_for_robot_accounts(offering, robot_accounts):
    # make sure that only accounts in OK and requested_deletion are exposed e.g. in glauth
    valid_states = [
        RobotAccountStates.OK,
        RobotAccountStates.REQUESTED_DELETION,
    ]
    robot_accounts = robot_accounts.filter(state__in=valid_states)

    users = []
    groups = []
    for robot_account in robot_accounts:
        username = robot_account.username
        # Skip accounts without a username — an empty name yields a broken
        # LDAP record.
        if not username:
            logger.warning(
                "RobotAccount %s has no username, skipping generation of glauth record",
                robot_account,
            )
            continue

        metadata = robot_account.backend_metadata or {}
        # Skip robot accounts without a full POSIX attribute set (e.g. created
        # before any range was configured) rather than crash the whole sync.
        required = ("uidnumber", "primarygroup", "loginShell", "homeDir")
        if not all(key in metadata for key in required):
            logger.warning(
                "RobotAccount %s is missing POSIX attributes %s, skipping "
                "generation of glauth record",
                robot_account,
                [key for key in required if key not in metadata],
            )
            continue

        uidnumber = metadata["uidnumber"]
        primarygroup = metadata["primarygroup"]
        login_shell = metadata["loginShell"]
        home_dir = metadata["homeDir"]
        password_sha256 = generate_offering_password_hash(offering)

        user_dict = {
            "name": username,
            "uidnumber": int(uidnumber),
            "primarygroup": int(primarygroup),
            "sshkeys": list(robot_account.keys),
            "loginShell": login_shell,
            "homeDir": home_dir,
            "passsha256": password_sha256,
            "customattributes": {
                "preferredUsername": [username],
            },
        }

        group_dict = {
            "name": username,
            "gidnumber": int(primarygroup),
        }

        users.append(user_dict)
        groups.append(group_dict)

    return {"users": users, "groups": groups}


# --------------------------------------------------------------------------
# Role-aware glauth groups + structured tree builder
# --------------------------------------------------------------------------


def _render_role_group_name(template_str, **variables):
    """Render an LDAP/glauth group name from a string.Template.

    Missing variables substitute to the empty string (``safe_substitute``)
    so an operator's template that mentions ``${project_name}`` still
    renders when the scope is a Resource and not a ResourceProject.
    """
    return Template(template_str).safe_substitute(**variables)


def _ensure_role_group(offering, scope, role):
    """Get-or-create an OfferingRoleGroup row, allocating a gid if new.

    Returns the row. Safe under concurrent role assignments — the
    offering row is locked while we allocate. When no role-group-gid range
    is configured the row is created without a gid (and stays out of
    GLAuth) until a provider defines one.
    """
    with transaction.atomic():
        catalog_models.Offering.objects.select_for_update().get(pk=offering.pk)
        ct = ContentType.objects.get_for_model(scope.__class__)
        rg, created = accounts_models.OfferingRoleGroup.objects.get_or_create(
            offering=offering,
            content_type=ct,
            object_id=scope.pk,
            role=role,
        )
        if created or "gid" not in (rg.backend_metadata or {}):
            gid = posix_ids.allocate(offering, posix_ids.GID, rg)
            if gid is not None:
                rg.backend_metadata = {**(rg.backend_metadata or {}), "gid": gid}
                rg.save(update_fields=["backend_metadata"])
            else:
                logger.warning(
                    "No POSIX ID pool configured for offering %s; role group "
                    "%s left without a gid.",
                    offering,
                    rg.pk,
                )
        return rg


def _glauth_scope_dict(scope):
    """Serialise a Resource / ResourceProject scope for the JSON tree."""
    if isinstance(scope, resources_models.Resource):
        return {
            "type": "resource",
            "uuid": scope.uuid.hex,
            "name": scope.name,
            "slug": scope.slug or "",
            "resource_uuid": None,
        }
    if isinstance(scope, resource_projects_models.ResourceProject):
        return {
            "type": "resource_project",
            "uuid": scope.uuid.hex,
            "name": scope.name,
            "slug": None,
            "resource_uuid": scope.resource.uuid.hex,
        }
    raise TypeError(f"Unsupported glauth scope: {type(scope)!r}")


def _compute_role_groups(offering, *, resource_filter=None):
    """Walk Resources + ResourceProjects + UserRoles and emit role groups.

    ``resource_filter``: ``None`` for offering-wide, or a ``Resource``
    instance to restrict the walk to one resource + its RPs.

    Returns a list of dicts: ``{gid, name, kind, scope, role,
    member_user_ids}`` where ``scope`` is the dict from
    ``_glauth_scope_dict``. The set of emitted groups depends on
    ``plugin_options['resource_role_map']`` and
    ``plugin_options['resource_project_role_map']`` — roles outside
    the maps are skipped (mirrors MR 433's translator).
    """
    plugin_options = offering.plugin_options or {}
    resource_role_map = plugin_options.get("resource_role_map") or {}
    rp_role_map = plugin_options.get("resource_project_role_map") or {}
    if not resource_role_map and not rp_role_map:
        return []

    resource_template = plugin_options.get(
        "resource_role_group_template", "${resource_slug}_${role_name}"
    )
    rp_template = plugin_options.get(
        "resource_project_role_group_template",
        "${resource_slug}_${rp_uuid_short}_${role_name}",
    )

    if resource_filter is not None:
        resources_qs = resources_models.Resource.objects.filter(pk=resource_filter.pk)
    else:
        resources_qs = resources_models.Resource.objects.filter(
            offering=offering
        ).exclude(state=ResourceStates.TERMINATED)
    resources_qs = resources_qs.select_related("project", "project__customer")
    resources = list(resources_qs)
    if not resources:
        return []

    resource_ct = ContentType.objects.get_for_model(resources_models.Resource)
    rp_ct = ContentType.objects.get_for_model(resource_projects_models.ResourceProject)

    rps_by_resource = defaultdict(list)
    if rp_role_map:
        rp_qs = resource_projects_models.ResourceProject.available_objects.filter(
            resource__in=resources
        ).select_related("resource")
        for rp in rp_qs:
            rps_by_resource[rp.resource_id].append(rp)

    # Batch-fetch UserRoles for all scopes in two queries (one per ct).
    resource_user_roles = defaultdict(list)
    if resource_role_map:
        resource_ids = [r.pk for r in resources]
        for ur in UserRole.objects.filter(
            is_active=True,
            content_type=resource_ct,
            object_id__in=resource_ids,
            role__is_system_role=False,
        ).select_related("user", "role"):
            resource_user_roles[ur.object_id].append(ur)

    rp_user_roles = defaultdict(list)
    if rp_role_map:
        all_rp_ids = [rp.pk for rps in rps_by_resource.values() for rp in rps]
        if all_rp_ids:
            for ur in UserRole.objects.filter(
                is_active=True,
                content_type=rp_ct,
                object_id__in=all_rp_ids,
                role__is_system_role=False,
            ).select_related("user", "role"):
                rp_user_roles[ur.object_id].append(ur)

    out = []
    for resource in resources:
        resource_slug = resource.slug or ""
        customer = resource.project.customer if resource.project else None
        customer_slug = customer.slug if customer else ""
        project_slug = resource.project.slug if resource.project else ""

        if resource_role_map:
            out.extend(
                _emit_groups_for_scope(
                    offering=offering,
                    scope=resource,
                    user_roles=resource_user_roles.get(resource.pk, []),
                    role_map=resource_role_map,
                    template_str=resource_template,
                    template_vars=dict(
                        resource_slug=resource_slug,
                        customer_slug=customer_slug,
                        project_slug=project_slug,
                    ),
                    kind="resource_role",
                )
            )

        if rp_role_map:
            for rp in rps_by_resource.get(resource.pk, []):
                rp_uuid = rp.uuid.hex
                out.extend(
                    _emit_groups_for_scope(
                        offering=offering,
                        scope=rp,
                        user_roles=rp_user_roles.get(rp.pk, []),
                        role_map=rp_role_map,
                        template_str=rp_template,
                        template_vars=dict(
                            resource_slug=resource_slug,
                            customer_slug=customer_slug,
                            project_slug=project_slug,
                            rp_uuid=rp_uuid,
                            rp_uuid_short=rp_uuid[:8],
                            project_name=rp.name or "",
                        ),
                        kind="resource_project_role",
                    )
                )

    return out


def _emit_groups_for_scope(
    *, offering, scope, user_roles, role_map, template_str, template_vars, kind
):
    """Group UserRoles by role, render group name, ensure persistence."""
    by_role = defaultdict(list)
    for ur in user_roles:
        if ur.role.name not in role_map:
            continue
        by_role[ur.role].append(ur)

    emitted = []
    for role, urs in by_role.items():
        member_user_ids = {ur.user_id for ur in urs}
        member_usernames = sorted({ur.user.username for ur in urs if ur.user.username})
        if not member_user_ids:
            continue
        rg = _ensure_role_group(offering, scope, role)
        gid = int(rg.backend_metadata["gid"])
        name = _render_role_group_name(
            template_str, role_name=role_map[role.name], **template_vars
        )
        emitted.append(
            {
                "gid": gid,
                "name": name,
                "kind": kind,
                "scope": _glauth_scope_dict(scope),
                "role": role.name,
                "member_user_ids": member_user_ids,
                "members": member_usernames,
            }
        )
    return emitted


def get_project_posix_groups(project):
    """Return every POSIX group GID assigned to a project, across all offerings.

    A project accumulates GIDs through two independent mechanisms:

    - **project_group** (``project_group_gid``): one per offering whose
      ``OfferingUserGroup`` covers the project;
    - **role_group** (``role_group_gid``): one per resource / resource-project
      role group whose scope belongs to the project.

    Returns a flat list of dicts (one per assigned GID) for a read-only
    project-side rollup.
    """
    rows = []

    project_groups = (
        accounts_models.OfferingUserGroup.objects.filter(projects=project)
        .select_related("offering", "offering__customer")
        .prefetch_related("projects")
    )
    for group in project_groups:
        gid = (group.backend_metadata or {}).get("gid")
        if gid is None:
            continue
        rows.append(
            {
                "kind": "project_group",
                "gid": int(gid),
                "offering_uuid": group.offering.uuid.hex,
                "offering_name": group.offering.name,
                "provider_name": group.offering.customer.name,
                "role": None,
                "scope_type": None,
                "scope_name": None,
                "scope_uuid": None,
            }
        )

    resource_ct = ContentType.objects.get_for_model(resources_models.Resource)
    rp_ct = ContentType.objects.get_for_model(resource_projects_models.ResourceProject)
    resource_ids = list(
        resources_models.Resource.objects.filter(project=project).values_list(
            "id", flat=True
        )
    )
    rp_ids = list(
        resource_projects_models.ResourceProject.objects.filter(
            resource__project=project
        ).values_list("id", flat=True)
    )
    role_groups = (
        accounts_models.OfferingRoleGroup.objects.filter(
            Q(content_type=resource_ct, object_id__in=resource_ids)
            | Q(content_type=rp_ct, object_id__in=rp_ids)
        )
        .select_related("offering", "offering__customer", "role")
        .prefetch_related("scope")
    )
    for role_group in role_groups:
        gid = (role_group.backend_metadata or {}).get("gid")
        if gid is None:
            continue
        scope = role_group.scope
        rows.append(
            {
                "kind": "role_group",
                "gid": int(gid),
                "offering_uuid": role_group.offering.uuid.hex,
                "offering_name": role_group.offering.name,
                "provider_name": role_group.offering.customer.name,
                "role": role_group.role.name,
                "scope_type": (
                    "resource"
                    if role_group.content_type_id == resource_ct.id
                    else "resource_project"
                ),
                "scope_name": getattr(scope, "name", "") or "",
                "scope_uuid": scope.uuid.hex if scope is not None else None,
            }
        )

    rows.extend(_provider_project_group_rows(project))
    rows.sort(key=lambda r: (r["offering_name"] or "", r["kind"], r["gid"] or 0))
    return rows


def _provider_project_group_rows(project):
    """The project's groups at every service provider, one row each."""
    groups = list(
        provider_project_groups.annotate_in_use(
            posix_models.ServiceProviderProjectGroup.objects.filter(project=project)
        ).select_related("service_provider__customer")
    )
    details = provider_project_groups.describe(groups)
    rows = []
    for group in groups:
        members = details[group.pk]["members"]
        rows.append(
            {
                "kind": "provider_project_group",
                "gid": group.gid,
                "offering_uuid": None,
                "offering_name": None,
                "provider_name": group.service_provider.customer.name,
                "role": None,
                "scope_type": None,
                "scope_name": None,
                "scope_uuid": None,
                "group_uuid": group.uuid.hex,
                "group_name": group.name,
                "service_provider_uuid": group.service_provider.uuid.hex,
                "in_use": group.in_use,
                "offerings": details[group.pk]["offerings"],
                "members": members,
                "member_count": len(members),
            }
        )
    return rows


def get_offering_user_posix_groups(offering_user, viewer=None):
    """Return the project group GIDs an offering user belongs to.

    A user is a member of a project group when they have a role on one of the
    group's projects. Returns one row per matching project group GID — the
    shared GIDs that appear in the user's GLAuth ``otherGroups``.

    Each row carries the owning organization and a ``project_accessible`` flag
    saying whether ``viewer`` (the requesting user) may open the project — used
    to decide whether to render the project as a link. With no ``viewer`` the
    flag stays ``False``.
    """
    offering = offering_user.offering
    project_ids = list(get_connected_projects(offering_user.user))
    if not project_ids:
        return []

    viewer_sees_all = bool(viewer and (viewer.is_staff or viewer.is_support))
    if viewer and not viewer_sees_all:
        viewer_project_ids = set(get_connected_projects(viewer))
        viewer_customer_ids = set(get_connected_customers(viewer))
    else:
        viewer_project_ids = viewer_customer_ids = set()

    groups = list(
        accounts_models.OfferingUserGroup.objects.filter(
            offering=offering, projects__id__in=project_ids
        )
        .prefetch_related("projects__customer")
        .distinct()
    )

    # Map each group to the pool its GID was allocated from (if any), so the row
    # can show pool provenance like the per-user UID/GID table does. Scoped to
    # the offering's currently resolved pool: a group may legally hold an active
    # identity in more than one pool (the active-consumer constraint is per
    # pool), and an unscoped lookup would keep whichever row came last.
    group_ct = ContentType.objects.get_for_model(accounts_models.OfferingUserGroup)
    resolved_pool = posix_models.PosixIdPool.resolve(offering)
    group_identities = posix_models.PosixIdentity.objects.filter(
        content_type=group_ct,
        object_id__in=[group.id for group in groups],
        released_at__isnull=True,
    ).select_related("pool")
    if resolved_pool is not None:
        group_identities = group_identities.filter(pool=resolved_pool)
    group_pools = {identity.object_id: identity.pool for identity in group_identities}

    rows = []
    for group in groups:
        gid = (group.backend_metadata or {}).get("gid")
        if gid is None:
            continue
        project = next((p for p in group.projects.all() if p.id in project_ids), None)
        customer = project.customer if project else None
        if project is None:
            accessible = False
        elif viewer_sees_all:
            accessible = True
        else:
            accessible = (
                project.id in viewer_project_ids
                or project.customer_id in viewer_customer_ids
            )
        pool = group_pools.get(group.id)
        rows.append(
            {
                "kind": "project_group",
                "group_name": None,
                "service_provider_name": None,
                "gid": int(gid),
                "offering_name": offering.name,
                "project_name": project.name if project else "",
                "project_uuid": project.uuid.hex if project else None,
                "customer_name": customer.name if customer else None,
                "customer_uuid": customer.uuid.hex if customer else None,
                "project_accessible": accessible,
                "pool_uuid": pool.uuid.hex if pool else None,
                "pool_scope": pool.scope if pool else None,
            }
        )
    rows.extend(
        _offering_user_provider_group_rows(
            offering_user,
            project_ids,
            viewer_sees_all,
            viewer_project_ids,
            viewer_customer_ids,
        )
    )
    rows.sort(key=lambda r: r["gid"])
    return rows


def _offering_user_provider_group_rows(
    offering_user, project_ids, viewer_sees_all, viewer_project_ids, viewer_customer_ids
):
    """Provider project groups at the offering's provider listing this account."""
    provider = offering_user.offering.service_provider
    if provider is None or not offering_user.username:
        return []
    groups = list(
        posix_models.ServiceProviderProjectGroup.objects.filter(
            service_provider=provider, project_id__in=project_ids, gid__isnull=False
        ).select_related("project__customer", "service_provider__customer")
    )
    details = provider_project_groups.describe(groups)
    pool = posix_ids.provider_pool(provider)
    rows = []
    for group in groups:
        if offering_user.username not in details[group.pk]["members"]:
            continue
        project = group.project
        rows.append(
            {
                "kind": "provider_project_group",
                "group_name": group.name,
                "service_provider_name": provider.customer.name,
                "gid": group.gid,
                "offering_name": offering_user.offering.name,
                "project_name": project.name,
                "project_uuid": project.uuid.hex,
                "customer_name": project.customer.name,
                "customer_uuid": project.customer.uuid.hex,
                "project_accessible": viewer_sees_all
                or project.id in viewer_project_ids
                or project.customer_id in viewer_customer_ids,
                "pool_uuid": pool.uuid.hex if pool else None,
                "pool_scope": pool.scope if pool else None,
            }
        )
    return rows


# Distinguishes "the caller did not resolve a pool" from "the caller resolved
# this offering to no pool at all".
_UNSET = object()


def _posix_pool_scope_name(pool) -> str | None:
    if pool is None:
        return None
    if pool.offering_id:
        return pool.offering.name
    if pool.service_provider_id:
        return pool.service_provider.customer.name
    return None


def get_offerings_sharing_pool(user, pool, exclude_offering_id=None, accounts=None):
    """Offerings of ``user`` whose accounts resolve to ``pool``.

    A user identity is shared, so this is the set of accounts that carry the same
    UID and primary GID. Ordered by name for a stable report.

    ``accounts`` narrows the search to those offering accounts, so that a
    report for a requester names only the offerings whose accounts it may see;
    by default every account of ``user`` counts.

    Accounts soft-deleted into ``OfferingUserStates.DELETED`` are included on
    purpose: release is tied to actual row deletion, so such an account is
    exactly why the value is still reserved, and hiding it would leave the
    reservation unexplained.
    """
    if user is None or pool is None:
        return []
    offerings = []
    if accounts is None:
        accounts = accounts_models.OfferingUser.objects.all()
    for offering_user in accounts.filter(user=user).select_related("offering"):
        offering = offering_user.offering
        if offering.id == exclude_offering_id:
            continue
        if not posix_ids.pool_sourced_namespaces(offering):
            continue
        resolved = posix_models.PosixIdPool.resolve(offering)
        if resolved is not None and resolved.pk == pool.pk:
            offerings.append({"uuid": offering.uuid.hex, "name": offering.name})
    offerings.sort(key=lambda item: item["name"])
    return offerings


def get_offering_user_posix_allocations(
    offering_user, resolved_pool=_UNSET, shared_offerings=None, visible_accounts=None
):
    """Return the offering user's POSIX identifiers and their originating pool.

    One row per identifier (UID, primary GID) present in ``backend_metadata``.
    The row carries the pool that tracks the value and its scope, plus the other
    offerings of the same user that share it — the value belongs to the user
    within the pool, not to this single account. ``pool_uuid`` is ``None`` when
    the value is not tracked by a pool (e.g. seeded manually).

    ``resolved_pool`` and ``shared_offerings`` let a caller that already walked
    the user's accounts pass what it knows, instead of making this function walk
    them again per account. ``resolved_pool=None`` is a real answer — "this
    offering resolves to no pool" — and is honoured; omitting it resolves here.

    ``visible_accounts`` are the offering accounts the requester may see: the
    sharing offerings are looked up among them only.
    """
    metadata = offering_user.backend_metadata or {}
    identifiers = [
        (posix_ids.UID, metadata.get("uidnumber")),
        (posix_ids.GID, metadata.get("primarygroup")),
    ]

    pool = (
        posix_models.PosixIdPool.resolve(offering_user.offering)
        if resolved_pool is _UNSET
        else resolved_pool
    )
    identity = None
    if pool is not None:
        identity = (
            posix_models.PosixIdentity.objects.filter(
                pool=pool,
                released_at__isnull=True,
                **posix_ids.principal_filter(offering_user),
            )
            .select_related("pool__offering", "pool__service_provider__customer")
            .first()
        )
    pool = identity.pool if identity else None
    if shared_offerings is not None:
        shared_with = [
            offering
            for offering in shared_offerings
            if offering["uuid"] != offering_user.offering.uuid.hex
        ]
    else:
        shared_with = get_offerings_sharing_pool(
            offering_user.user,
            pool,
            exclude_offering_id=offering_user.offering_id,
            accounts=visible_accounts,
        )

    rows = []
    for namespace, value in identifiers:
        if value is None:
            continue
        tracked = identity is not None and getattr(identity, namespace) == int(value)
        rows.append(
            {
                "namespace": namespace,
                "value": int(value),
                "pool_uuid": pool.uuid.hex if (tracked and pool) else None,
                "scope": pool.scope if (tracked and pool) else None,
                "scope_name": _posix_pool_scope_name(pool) if tracked else None,
                "shared_with_offerings": shared_with if tracked else [],
            }
        )
    return rows


def get_user_posix_identities(offering_users, viewer=None):
    """Consolidate a user's POSIX identities across all their offering accounts.

    One row per ``(pool, namespace, value)`` — personal UID / primary GID and
    each project group GID — carrying the offerings that use it. A user's UID is
    allocated once per pool, so the accounts on every offering of a provider that
    has no override pool collapse into a single row. An offering with its own
    pool resolves elsewhere and therefore appears as a separate row.

    Values not tracked by any pool cannot be proven to be the same allocation, so
    they are never merged across offerings.
    """
    offering_users = list(offering_users)
    # Resolve each offering's pool once, then derive the sharing sets from that
    # single pass: resolving per identifier per account would make the endpoint
    # quadratic in the number of the user's accounts.
    pool_by_offering = {}
    for offering_user in offering_users:
        offering = offering_user.offering
        if offering.id in pool_by_offering:
            continue
        pool_by_offering[offering.id] = (
            posix_models.PosixIdPool.resolve(offering)
            if posix_ids.pool_sourced_namespaces(offering)
            else None
        )
    sharing = defaultdict(list)
    for offering_user in offering_users:
        offering = offering_user.offering
        pool = pool_by_offering[offering.id]
        if pool is None:
            continue
        entry = {"uuid": offering.uuid.hex, "name": offering.name}
        if entry not in sharing[pool.pk]:
            sharing[pool.pk].append(entry)
    for entries in sharing.values():
        entries.sort(key=lambda item: item["name"])

    rows = {}
    order = []

    def add(key, namespace, value, context, pool_uuid, scope, offering):
        row = rows.get(key)
        if row is None:
            row = {
                "namespace": namespace,
                "value": value,
                "context": context,
                "pool_uuid": pool_uuid,
                "pool_scope": scope,
                "offerings": [],
            }
            rows[key] = row
            order.append(key)
        if all(item["uuid"] != offering.uuid.hex for item in row["offerings"]):
            row["offerings"].append({"uuid": offering.uuid.hex, "name": offering.name})

    for offering_user in offering_users:
        offering = offering_user.offering
        pool = pool_by_offering[offering.id]
        allocations = get_offering_user_posix_allocations(
            offering_user,
            resolved_pool=pool,
            shared_offerings=sharing[pool.pk] if pool is not None else [],
        )
        for allocation in allocations:
            pool_uuid = allocation["pool_uuid"]
            key = (
                pool_uuid or f"untracked:{offering.uuid.hex}",
                allocation["namespace"],
                allocation["value"],
                None,
            )
            add(
                key,
                allocation["namespace"],
                allocation["value"],
                None,
                pool_uuid,
                allocation["scope"],
                offering,
            )
        for group in get_offering_user_posix_groups(offering_user, viewer=viewer):
            pool_uuid = group["pool_uuid"]
            key = (
                pool_uuid or f"untracked:{offering.uuid.hex}",
                posix_ids.GID,
                group["gid"],
                group["project_uuid"],
            )
            add(
                key,
                posix_ids.GID,
                group["gid"],
                group["project_name"],
                pool_uuid,
                group["pool_scope"],
                offering,
            )

    for row in rows.values():
        row["offerings"].sort(key=lambda item: item["name"])
        # Deprecated compatibility projection: the endpoint used to return one
        # row per offering. Keeping the singular fields populated from the first
        # sharing offering makes the SDK bump additive, so a client that has not
        # migrated to `offerings` yet keeps rendering a name instead of a blank.
        first = row["offerings"][0] if row["offerings"] else None
        row["offering_name"] = first["name"] if first else None
        row["offering_uuid"] = first["uuid"] if first else None
    return [rows[key] for key in order]


def build_glauth_tree(offering, *, resource_filter=None):
    """Build the structured glauth view for an offering (or one resource).

    Single source of truth shared by the TOML emitters and the JSON
    ``glauth_tree`` endpoints.

    ``resource_filter``: ``None`` for offering-wide; or a ``Resource``
    instance to scope users to ``resource.project`` and groups to one
    resource and its ResourceProjects.
    """
    # Offering users: queryset same as the existing endpoints. Exclude
    # accounts without a username — both "" and NULL, since the field is
    # nullable and ``.exclude(username="")`` alone does not drop NULL.
    # When ToS enforcement is on, also drop users without active consent so
    # LDAP export does not disclose PII after revoke / without consent.
    offering_users_qs = (
        accounts_models.OfferingUser.objects.filter(offering=offering)
        .exclude(username="")
        .exclude(username__isnull=True)
        .select_related("user")
        .prefetch_related("user__sshpublickey_set")
    )
    offering_users_qs = accounts_utils.filter_offering_users_queryset_by_consent(
        offering_users_qs, offering=offering
    )
    if resource_filter is not None:
        # Mirror Resource.glauth_users_config which scopes to project users.
        user_ids = get_project_users(resource_filter.project_id)
        offering_users_qs = offering_users_qs.filter(user__id__in=user_ids)

    offering_users = list(offering_users_qs)

    # Project-mapped (existing) groups.
    project_groups = []
    project_user_membership = defaultdict(set)
    user_project_mappings = _user_project_mappings(
        [ou.user_id for ou in offering_users]
    )
    project_groups_qs = accounts_models.OfferingUserGroup.objects.filter(
        offering=offering
    ).prefetch_related("projects")
    for oug in project_groups_qs:
        gid = (oug.backend_metadata or {}).get("gid")
        if gid is None:
            continue
        projects = list(oug.projects.all())
        if resource_filter is not None and not any(
            p.id == resource_filter.project_id for p in projects
        ):
            continue
        scope_project = projects[0] if projects else None
        member_user_ids = set()
        for uid, pids in user_project_mappings.items():
            if any(p.id in pids for p in projects):
                member_user_ids.add(uid)
                project_user_membership[uid].add(int(gid))
        member_usernames = sorted(
            {ou.user.username for ou in offering_users if ou.user_id in member_user_ids}
        )
        project_groups.append(
            {
                "gid": int(gid),
                "name": str(gid),
                "kind": "project",
                "scope": {
                    "type": "project",
                    "uuid": scope_project.uuid.hex if scope_project else "",
                    "name": scope_project.name if scope_project else "",
                    "slug": getattr(scope_project, "slug", "") or "",
                    "resource_uuid": None,
                },
                "role": None,
                "members": member_usernames,
            }
        )

    # The provider's project groups, for projects with a live resource here.
    provider_groups, provider_user_membership = _provider_project_groups_for_offering(
        offering, offering_users, user_project_mappings, resource_filter
    )

    # Role-aware groups.
    role_groups_raw = _compute_role_groups(offering, resource_filter=resource_filter)

    # Stitch user -> gids and order groups deterministically.
    role_user_membership = defaultdict(set)
    role_groups = []
    for g in sorted(
        role_groups_raw,
        key=lambda g: (g["scope"]["type"], g["scope"]["uuid"], g["role"] or ""),
    ):
        for uid in g["member_user_ids"]:
            role_user_membership[uid].add(g["gid"])
        # The internal _emit_groups_for_scope dict carries member_user_ids;
        # strip it before exposing.
        role_groups.append({k: v for k, v in g.items() if k != "member_user_ids"})

    # Users with membership rollup.
    users_with_active_resources = _users_with_active_resources(offering, offering_users)
    users = []
    # Per-user personal groups: the TOML emitter writes one ``[[groups]]`` block
    # per user (name = username, gid = primarygroup), and glauth serves these as
    # posixGroup entries. Surface them in the tree too so the JSON view matches
    # what an ``ldapsearch`` actually returns rather than silently dropping the
    # per-user groups. They are folded into each user's ``gidNumber`` in the UI,
    # so they carry no ``memberships`` rollup.
    personal_groups = []
    for ou in offering_users:
        if not ou.username:
            continue
        meta = ou.backend_metadata or {}
        memberships = []
        for g in project_groups:
            if g["gid"] in project_user_membership.get(ou.user_id, ()):
                memberships.append(
                    {
                        "gid": g["gid"],
                        "group_name": g["name"],
                        "kind": g["kind"],
                        "role": g["role"],
                    }
                )
        for g in provider_groups:
            if g["gid"] in provider_user_membership.get(ou.user_id, ()):
                memberships.append(
                    {
                        "gid": g["gid"],
                        "group_name": g["name"],
                        "kind": g["kind"],
                        "role": g["role"],
                    }
                )
        for g in role_groups:
            if g["gid"] in role_user_membership.get(ou.user_id, ()):
                memberships.append(
                    {
                        "gid": g["gid"],
                        "group_name": g["name"],
                        "kind": g["kind"],
                        "role": g["role"],
                    }
                )
        users.append(
            {
                "username": ou.username,
                "uidnumber": meta.get("uidnumber"),
                "disabled": ou.user_id not in users_with_active_resources,
                "personal_group": meta.get("primarygroup"),
                "mail": ou.user.email or "",
                "givenname": ou.user.first_name or "",
                "sn": ou.user.last_name or "",
                "login_shell": meta.get("loginShell") or "",
                "home_dir": meta.get("homeDir") or "",
                "ssh_keys": [k.public_key for k in ou.user.sshpublickey_set.all()],
                "memberships": memberships,
            }
        )

        primarygroup = meta.get("primarygroup")
        if primarygroup is not None:
            personal_groups.append(
                {
                    "gid": int(primarygroup),
                    "name": ou.username,
                    "kind": "personal",
                    "scope": {
                        "type": "user",
                        "uuid": ou.user.uuid.hex,
                        "name": ou.username,
                        "slug": "",
                        "resource_uuid": None,
                    },
                    "role": None,
                    "members": [ou.username],
                }
            )

    # Robot accounts (no group memberships in current model — surfaced flat).
    robot_qs = accounts_models.RobotAccount.objects.filter(
        resource__offering=offering
    ).filter(state__in=[RobotAccountStates.OK, RobotAccountStates.REQUESTED_DELETION])
    if resource_filter is not None:
        robot_qs = robot_qs.filter(resource=resource_filter)
    robot_accounts = [
        {
            "username": ra.username,
            "uidnumber": (ra.backend_metadata or {}).get("uidnumber"),
            "personal_group": (ra.backend_metadata or {}).get("primarygroup"),
            "login_shell": (ra.backend_metadata or {}).get("loginShell") or "",
            "home_dir": (ra.backend_metadata or {}).get("homeDir") or "",
            "ssh_keys": list(ra.keys) if ra.keys else [],
        }
        for ra in robot_qs
    ]

    extra_gids = defaultdict(set)
    for membership in (role_user_membership, provider_user_membership):
        for uid, gids in membership.items():
            extra_gids[uid] |= gids

    return {
        "offering": {
            "uuid": offering.uuid.hex,
            "name": offering.name,
            "slug": offering.slug or "",
        },
        "groups": project_groups + provider_groups + role_groups + personal_groups,
        "users": users,
        "robot_accounts": robot_accounts,
        # Internal: pre-computed user_id -> set[gid] for the TOML emitter's
        # otherGroups, provider project groups included. Stripped before
        # serialisation by the view layer.
        "_user_role_gids": {uid: gids for uid, gids in extra_gids.items() if gids},
        # Materialised list (not queryset) — keeps prefetch cache hot and
        # avoids a second SQL round-trip when the TOML emitter iterates.
        "_offering_users": offering_users,
    }


def _provider_project_groups_for_offering(
    offering, offering_users, user_project_mappings, resource_filter=None
):
    """The provider's project groups rendered into an offering's directory.

    A group appears while its project uses the offering. Its members are the
    offering's accounts of the group's members as the provider listing defines
    them (active users, unexpired roles, live unrestricted accounts). A group
    whose name is also an account's personal group name is left out and
    logged: one NSS name cannot stand for two groups. Returns the groups and
    ``user_id -> set[gid]``.
    """
    groups = []
    membership = defaultdict(set)
    provider = offering.service_provider
    if provider is None or not provider_project_groups.offering_qualifies(offering):
        return groups, membership
    resources = provider_project_groups.active_resources().filter(offering=offering)
    if resource_filter is not None:
        resources = resources.filter(project_id=resource_filter.project_id)
    queryset = (
        posix_models.ServiceProviderProjectGroup.objects.filter(
            service_provider=provider,
            gid__isnull=False,
            project_id__in=resources.values("project_id"),
        )
        .select_related("project", "service_provider")
        .order_by("name", "id")
    )
    group_list = list(queryset)
    if not group_list:
        return groups, membership
    details = provider_project_groups.describe(group_list)

    # project_id -> offering accounts, built once rather than per group.
    accounts_by_project = defaultdict(list)
    for offering_user in offering_users:
        for project_id in user_project_mappings.get(offering_user.user_id, ()):
            accounts_by_project[project_id].append(offering_user)
    personal_names = {ou.username for ou in offering_users if ou.username}
    personal_names |= set(
        accounts_models.RobotAccount.objects.filter(
            resource__offering=offering
        ).values_list("username", flat=True)
    )

    for group in group_list:
        if group.name in personal_names:
            logger.warning(
                "Provider project group %s (GID %s) is not rendered for offering "
                "%s: an account of the same name has a personal group.",
                group.name,
                group.gid,
                offering.uuid.hex,
            )
            continue
        allowed = set(details[group.pk]["members"])
        members = [
            ou
            for ou in accounts_by_project.get(group.project_id, ())
            if ou.username in allowed
        ]
        for ou in members:
            membership[ou.user_id].add(int(group.gid))
        groups.append(
            {
                "gid": int(group.gid),
                "name": group.name,
                "kind": "provider_project",
                "scope": {
                    "type": "project",
                    "uuid": group.project.uuid.hex,
                    "name": group.project.name,
                    "slug": group.project.slug or "",
                    "resource_uuid": None,
                },
                "role": None,
                "members": sorted({ou.username for ou in members}),
            }
        )
    return groups, membership


def _user_project_mappings(user_ids):
    """user_id -> set(project_id) for active project-scope user roles."""
    project_ct = ContentType.objects.get_for_model(structure_models.Project)
    mapping = defaultdict(set)
    if not user_ids:
        return mapping
    for ur in UserRole.objects.filter(
        is_active=True, user_id__in=user_ids, content_type=project_ct
    ).values("user_id", "object_id"):
        mapping[ur["user_id"]].add(ur["object_id"])
    return mapping


def _users_with_active_resources(offering, offering_users):
    """Return the set of user_ids that have access to a non-terminated resource."""
    user_ids = [ou.user_id for ou in offering_users]
    user_project_mappings = _user_project_mappings(user_ids)
    all_project_ids = {pid for pids in user_project_mappings.values() for pid in pids}
    if not all_project_ids:
        return set()
    active_project_ids = set(
        resources_models.Resource.objects.filter(
            offering=offering, project_id__in=all_project_ids
        )
        .exclude(state=ResourceStates.TERMINATED)
        .values_list("project_id", flat=True)
    )
    return {
        uid for uid, pids in user_project_mappings.items() if pids & active_project_ids
    }


def stamp_glauth_integration_status(offering, request):
    """Mark this offering's GLAUTH_SYNC integration as active and timestamped."""
    integration_status, _ = site_agent_models.IntegrationStatus.objects.get_or_create(
        offering=offering,
        agent_type=site_agent_models.IntegrationStatus.AgentTypes.GLAUTH_SYNC,
    )
    integration_status.set_last_request_timestamp()
    integration_status.service_name = request.headers.get("User-Agent", "")
    integration_status.set_backend_active()
    integration_status.save()


def strip_internal(tree: dict) -> dict:
    """Drop the private keys that `build_glauth_tree` carries for the TOML emitter."""
    return {k: v for k, v in tree.items() if not k.startswith("_")}


def _glauth_users_for_toml(user_records):
    prepared = []
    for user in user_records:
        record = dict(user)
        custom_attributes = record.get("customattributes")
        if custom_attributes is not None:
            record["customattributes"] = [custom_attributes]
        prepared.append(record)
    return prepared


def glauth_toml(groups, users) -> str:
    """GLAuth TOML for ``groups`` and ``users`` records.

    Groups are rendered as ``[[groups]]`` array-of-tables blocks rather than
    letting tomli_w emit a top-level ``groups = [ {..}, .. ]`` inline array.
    GLAuth's config backend (and the glauth image, which *concatenates* this
    output onto a base config that already declares its service-account
    ``[[groups]]``) requires array-of-tables so the groups accumulate into one
    list. A bare ``groups = [...]`` key collides with the pre-existing
    ``[[groups]]`` and is dropped, so none of the Waldur project/role groups
    reach LDAP. Emitting ``[[groups]]`` parses to the identical structure while
    merging cleanly.
    """
    group_blocks = "".join(
        "[[groups]]\n"
        + tomli_w.dumps({"name": group["name"], "gidnumber": int(group["gidnumber"])})
        for group in groups
    )
    users_toml = tomli_w.dumps({"users": _glauth_users_for_toml(users)})
    return group_blocks + users_toml


def render_glauth_toml(offering, *, resource_filter=None) -> str:
    """Render the glauth TOML config for an offering or single resource.

    Builds the structured tree, then derives the TOML output from it so
    the role-aware ``[[groups]]`` blocks and per-user ``otherGroups``
    additions stay aligned with what `glauth_tree` returns.
    """
    tree = build_glauth_tree(offering, resource_filter=resource_filter)

    user_data = generate_glauth_records_for_offering_users(
        offering,
        tree["_offering_users"],
        extra_user_gids=tree["_user_role_gids"],
    )

    robot_qs = accounts_models.RobotAccount.objects.filter(resource__offering=offering)
    if resource_filter is not None:
        robot_qs = robot_qs.filter(resource=resource_filter)
    robot_data = generate_glauth_records_for_robot_accounts(offering, robot_qs)

    groups = user_data["groups"] + robot_data["groups"]
    for group in tree["groups"]:
        # Per-user personal groups are already emitted by
        # generate_glauth_records_for_offering_users above; the tree carries them
        # only so the JSON view can show them. Skip here to avoid double-emitting.
        if group.get("kind") == "personal":
            continue
        groups.append(
            {
                "name": group["name"],
                "gidnumber": int(group["gid"]),
            }
        )

    return glauth_toml(groups, user_data["users"] + robot_data["users"])
