import logging
from datetime import timedelta

import httpx
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from waldur_core.checklist import models as checklist_models
from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.models import UserRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import get_connected_projects
from waldur_core.structure.models import Project
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import (
    service_accounts as accounts_service_accounts,
)
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.accounts.options import OfferingUserPluginOptions
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    LIVE_OFFERING_USER_STATES,
    OFFERING_USER_ALLOWED_OFFERING_TYPES,
    CourseAccountState,
    OfferingUserStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
    RobotAccountStates,
    ServiceAccountState,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.task_names import task_name

logger = logging.getLogger(__name__)


@shared_task(name=task_name("tasks.create_course_account_task"))
def create_course_account_task(course_account_uuid_hex: str, owner_username: str):
    """Create a single course account via the external API.

    Called per-item during bulk creation so each account is processed
    independently — a failure on one does not block the others.
    """
    try:
        course_account = accounts_models.CourseAccount.objects.get(
            uuid=course_account_uuid_hex
        )
    except accounts_models.CourseAccount.DoesNotExist:
        logger.error(
            "CourseAccount %s not found, skipping task", course_account_uuid_hex
        )
        return

    try:
        response_data = accounts_service_accounts.create_course_account(
            {"email": course_account.email, "project": course_account.project},
            owner_username,
        )
        if response_data is None:
            # API disabled in settings — leave record in PENDING state
            return
        temp_account = response_data.get("tempAccount", {})
        username = temp_account.get("username")
        try:
            accounts_service_accounts.validate_course_account_username(username)
        except accounts_service_accounts.InvalidAccountUsername as exc:
            # The backend account exists already: close it if it can be named.
            accounts_service_accounts.discard_unusable_account(
                username,
                exc,
                accounts_service_accounts.close_course_account_by_username,
            )
            raise
        user, _ = core_models.User.objects.get_or_create(
            username=username,
            defaults={
                "email": temp_account.get("email", course_account.email),
                "description": "Course Account",
            },
        )
        course_account.user = user
        course_account.set_state_ok()
        course_account.save(update_fields=["user", "state"])
    except Exception as exc:
        logger.error(
            "Failed to create course account %s: %s", course_account_uuid_hex, exc
        )
        if isinstance(exc, httpx.HTTPStatusError):
            error_message = str(
                accounts_service_accounts.extract_error_details_from_httpx_error(exc)
            )
        else:
            error_message = str(exc)
        course_account.error_message = error_message
        course_account.set_state_erred()
        course_account.save(update_fields=["error_message", "state"])


@shared_task(name=task_name("tasks.close_course_account_task"))
def close_course_account_task(course_account_uuid_hex: str):
    """Close a single course account via the external API.

    Used by the destroy action, where the row is known to exist (the
    ViewSet already resolved it) and closing one account at a time is
    right - a direct API caller shouldn't wait on, or be blocked by,
    anyone else's account.
    """
    try:
        course_account = accounts_models.CourseAccount.objects.get(
            uuid=course_account_uuid_hex
        )
    except accounts_models.CourseAccount.DoesNotExist:
        logger.error(
            "CourseAccount %s not found, skipping task", course_account_uuid_hex
        )
        return

    _close_course_account_and_mark_erred_on_any_failure(course_account)


@shared_task(name=task_name("tasks.close_course_accounts_task"))
def close_course_accounts_task(accounts: list[dict]):
    """Close every course account of one deleted project via the external API.

    Batched into one task per project rather than one task per account so
    the API token is fetched once here instead of once per account - and
    only ever inside this task, never in the pre_delete signal that
    scheduled it, so a slow token endpoint can't block whichever request
    or admin action triggered the project deletion.

    Each account's uuid/username/user_id is passed in rather than
    re-queried, because CourseAccount.project is CASCADE: a hard project
    delete (Customer.delete() once no active projects remain, or the
    admin's "hard-delete soft-deleted projects" action) removes the row
    before this task runs, and re-reading by uuid would silently skip
    closing that account at the backend.
    """
    if not accounts:
        return

    # Only an account the API is called for needs a token: one that never got
    # a backend account, or whose username no call may carry, is closed
    # locally, and the mock needs none.
    needs_backend = [
        account
        for account in accounts
        if accounts_service_accounts.account_needs_backend(account["username"])
    ]
    api_access_token = None
    if needs_backend and accounts_service_accounts.account_api_enabled("course"):
        try:
            api_access_token = accounts_service_accounts.get_course_account_api_token()
        except (httpx.HTTPError, ValueError) as exc:
            logger.error(
                "Unable to get course account API token, skipping %s accounts: %s",
                len(needs_backend),
                exc,
            )
            _mark_batch_erred_on_token_failure(
                accounts_models.CourseAccount.objects.exclude(
                    state=CourseAccountState.CLOSED
                ),
                CourseAccountState.ERRED,
                needs_backend,
            )
            skipped = {account["uuid"] for account in needs_backend}
            accounts = [
                account for account in accounts if account["uuid"] not in skipped
            ]

    for account in accounts:
        uuid_hex = account["uuid"]
        username = account["username"]
        user_id = account["user_id"]
        try:
            course_account = accounts_models.CourseAccount.objects.get(uuid=uuid_hex)
        except accounts_models.CourseAccount.DoesNotExist:
            if not username:
                # No backend account was ever created for this one either.
                continue
            if accounts_service_accounts.course_user_in_use(user_id):
                logger.warning(
                    "Leaving course account %s open at backend: another open "
                    "course account uses its user",
                    username,
                )
                continue
            if accounts_service_accounts.account_needs_backend(username):
                try:
                    accounts_service_accounts.close_course_account_by_username(
                        username, api_access_token
                    )
                except SoftTimeLimitExceeded:
                    # Let Celery end the task: the next reconcile picks it up.
                    raise
                except Exception as exc:
                    logger.error(
                        "Failed to close course account %s at backend "
                        "(local row already deleted): %s",
                        username,
                        exc,
                    )
                    continue
            else:
                # As for a row: no call may carry this username, but the
                # user is deactivated all the same.
                logger.warning(
                    "Course account %r can't be closed at backend, invalid "
                    "username; deactivating its user only",
                    username,
                )
            # Active users only: one already deactivated keeps its reason.
            user = core_models.User.objects.filter(pk=user_id).first()
            if user:
                # A save rather than an update, so whatever reacts to a
                # deactivation (token and chat session revocation) runs too.
                user.is_active = False
                user.deactivation_reason = f"Course account for {username} closed"
                user.save(update_fields=["is_active", "deactivation_reason"])
            continue

        if _project_in_use(course_account):
            continue
        _close_course_account_and_mark_erred_on_any_failure(
            course_account, api_access_token
        )


def _project_in_use(account) -> bool:
    """Whether the account's project is in use again, so it must stay open.

    The batch closes run for a removed project: after its deletion commits,
    or from the nightly reconcile. A project recovered since then keeps its
    accounts, also when the recovery lands while the batch is under way.
    A customer service account has no project and is never kept.
    """
    project = getattr(account, "project", None)
    if project is None or project.is_removed:
        return False
    logger.info(
        "Leaving %s open: its project %s is no longer removed", account, project
    )
    return True


TOKEN_FAILURE_MESSAGE = "Unable to get an API token to close the account."


def _mark_batch_erred_on_token_failure(
    queryset, erred_state: int, accounts: list[dict]
):
    """Mark a deleted scope's accounts ERRED when no API token could be had.

    The batch runs once, after its project/customer is gone, and nothing
    schedules it again. Left as they were, the accounts would read OK while
    never having been closed at the backend; ERRED says it didn't happen.
    reconcile_removed_project_accounts tries it again the next night. Rows a
    hard delete already removed have nothing to mark; the log is all there is.

    The stored message is generic on purpose: account managers can read it,
    and the exception names the token endpoint. The detail is in the log.
    """
    queryset.filter(uuid__in=[account["uuid"] for account in accounts]).update(
        state=erred_state, error_message=TOKEN_FAILURE_MESSAGE
    )


SERVICE_ACCOUNT_MODELS = {
    "ProjectServiceAccount": accounts_models.ProjectServiceAccount,
    "CustomerServiceAccount": accounts_models.CustomerServiceAccount,
}


@shared_task(name=task_name("tasks.close_service_accounts_task"))
def close_service_accounts_task(model_name: str, accounts: list[dict]):
    """Close every service account of one deleted project or customer.

    Scheduled on commit by the project/customer pre_delete handlers rather
    than run inside the delete: there, a rollback after the backend had
    closed an account restored it locally as OK, and nothing retried it once
    the delete went through. Batched like close_course_accounts_task, so the
    API token is fetched once per scope.

    Each account's uuid/username/state is passed in because both scope FKs
    are CASCADE: after a hard delete the row is gone and the account is
    closed at the backend by username alone.

    A closed account's row is then deleted, as the handlers always did; one
    that failed is kept as ERRED, with the error, and
    reconcile_removed_project_accounts tries it again the next night.
    """
    if not accounts:
        return
    model = SERVICE_ACCOUNT_MODELS[model_name]

    # Only an open account the API is called for needs a token: closed ones
    # are done, and one without a username, or with one no call may carry,
    # is closed locally.
    needs_backend = [
        account
        for account in accounts
        if account["state"] != ServiceAccountState.CLOSED
        and accounts_service_accounts.account_needs_backend(account["username"])
    ]
    api_access_token = None
    if needs_backend and accounts_service_accounts.account_api_enabled("service"):
        try:
            api_access_token = accounts_service_accounts.get_service_account_api_token()
        except (httpx.HTTPError, ValueError) as exc:
            logger.error(
                "Unable to get service account API token, skipping %s accounts: %s",
                len(needs_backend),
                exc,
            )
            _mark_batch_erred_on_token_failure(
                model.objects.exclude(state=ServiceAccountState.CLOSED),
                ServiceAccountState.ERRED,
                needs_backend,
            )
            # The rest need no token and are finished as usual below.
            skipped = {account["uuid"] for account in needs_backend}
            accounts = [
                account for account in accounts if account["uuid"] not in skipped
            ]

    for account in accounts:
        try:
            service_account = model.objects.get(uuid=account["uuid"])
        except model.DoesNotExist:
            # Closed already, or never created at the backend: nothing to close.
            if (
                account["state"] == ServiceAccountState.CLOSED
                or not account["username"]
            ):
                continue
            try:
                accounts_service_accounts.close_service_account_by_username(
                    account["username"], api_access_token
                )
            except SoftTimeLimitExceeded:
                # Let Celery end the task: the next reconcile picks it up.
                raise
            except Exception as exc:
                logger.error(
                    "Failed to close service account %s at backend "
                    "(local row already deleted): %s",
                    account["username"],
                    exc,
                )
            continue

        if _project_in_use(service_account):
            continue
        try:
            accounts_service_accounts.close_service_account(
                service_account, api_access_token
            )
        except SoftTimeLimitExceeded:
            # Let Celery end the task: the next reconcile picks it up.
            raise
        except Exception as exc:
            logger.error(
                "Failed to close service account %s: %s", service_account.username, exc
            )
            # close_service_account saves ERRED for backend failures itself;
            # anything else (say, an unconfigured URL) must not leave it OK.
            try:
                service_account.refresh_from_db()
            except model.DoesNotExist:
                # Hard-deleted meanwhile; nothing left to mark.
                continue
            if service_account.state != ServiceAccountState.ERRED:
                service_account.set_state_erred()
                service_account.error_message = str(exc)
                service_account.save(update_fields=["state", "error_message"])
            continue
        if service_account.error_message.startswith(
            accounts_service_accounts.CLOSED_IN_WALDUR_ONLY
        ):
            # Its backend account may still be open: the row, with the
            # reason, is what staff have to follow it up.
            continue
        service_account.delete()


#: A project removed less recently than this is left to the close its own
#: deletion schedules on commit, which may still be queued or running.
RECONCILE_REMOVAL_GRACE = timedelta(hours=1)

#: A PENDING course account is a create or a close in flight. One untouched
#: this long under a removed project has none: the task was never queued
#: (broker down after a destroy, say), and nothing else would close it.
RECONCILE_PENDING_AGE = timedelta(days=1)


def _reconcilable_course_accounts(now):
    return accounts_models.CourseAccount.objects.filter(
        Q(state__in=(CourseAccountState.OK, CourseAccountState.ERRED))
        | Q(state=CourseAccountState.PENDING, modified__lt=now - RECONCILE_PENDING_AGE),
        project__is_removed=True,
        project__modified__lt=now - RECONCILE_REMOVAL_GRACE,
    )


def _reconcilable_service_accounts(now):
    return accounts_models.ProjectServiceAccount.objects.filter(
        state__in=(ServiceAccountState.OK, ServiceAccountState.ERRED),
        project__is_removed=True,
        project__modified__lt=now - RECONCILE_REMOVAL_GRACE,
    )


@shared_task(name=task_name("reconcile_removed_project_accounts"))
def reconcile_removed_project_accounts():
    """Close course and project service accounts left open under removed projects.

    The project's pre_delete handlers close these accounts once, after the
    deletion commits. When that attempt fails - no API token, a backend
    error, or the broker down so the task was never queued - the account
    stays OK or ERRED under a project that no longer appears anywhere, and
    nothing would try again. This finds the projects with such accounts and
    queues one reconcile_removed_project_accounts_for_project per project,
    which runs the same batch close over them.

    One task per project rather than one sweep: a first run over a large
    backlog would otherwise share one token across every account, long
    enough for it to expire, and run into the task time limit.

    A project removed within RECONCILE_REMOVAL_GRACE is left to its own
    deletion close, so the two don't race. CustomerServiceAccount is not
    covered: a customer is not soft-deleted, so its accounts are
    CASCADE-deleted with it and leave no row.
    """
    now = timezone.now()
    project_ids = set()
    if accounts_service_accounts.account_closing_enabled("course"):
        project_ids.update(
            _reconcilable_course_accounts(now).values_list("project_id", flat=True)
        )
    if accounts_service_accounts.account_closing_enabled("service"):
        project_ids.update(
            _reconcilable_service_accounts(now).values_list("project_id", flat=True)
        )
    for project_id in sorted(project_ids):
        reconcile_removed_project_accounts_for_project.delay(project_id)
    if project_ids:
        logger.info(
            "Queued reconciliation of accounts in %s removed projects", len(project_ids)
        )


@shared_task(name=task_name("reconcile_removed_project_accounts_for_project"))
def reconcile_removed_project_accounts_for_project(project_id: int):
    """Close one removed project's course and service accounts left open.

    Re-reads the project first: one recovered since the sweep queued it
    keeps its accounts. The batch tasks check each row's project again, so
    a recovery during the close still stops it for the accounts not yet
    reached. The close asks the backend first, so an account it reports
    closed or doesn't have is closed locally without a close request.
    """
    now = timezone.now()
    if not structure_models.Project.objects.filter(
        pk=project_id,
        is_removed=True,
        modified__lt=now - RECONCILE_REMOVAL_GRACE,
    ).exists():
        return

    if accounts_service_accounts.account_closing_enabled("course"):
        course_accounts = _reconcilable_course_accounts(now).filter(
            project_id=project_id
        )
        payload = accounts_service_accounts.course_account_close_payload(
            course_accounts
        )
        if payload:
            close_course_accounts_task(payload)
            _log_reconciliation("course", project_id, payload, course_accounts)

    if accounts_service_accounts.account_closing_enabled("service"):
        service_accounts = _reconcilable_service_accounts(now).filter(
            project_id=project_id
        )
        payload = accounts_service_accounts.service_account_close_payload(
            service_accounts
        )
        if payload:
            close_service_accounts_task("ProjectServiceAccount", payload)
            _log_reconciliation("service", project_id, payload, service_accounts)


def _log_reconciliation(kind: str, project_id: int, payload: list[dict], open_accounts):
    uuids = [account["uuid"] for account in payload]
    still_open = open_accounts.filter(uuid__in=uuids).count()
    # Counted among the closed, but their backend accounts may still be open.
    waldur_only = open_accounts.model.objects.filter(
        uuid__in=uuids,
        error_message__startswith=accounts_service_accounts.CLOSED_IN_WALDUR_ONLY,
    ).count()
    logger.info(
        "Reconciled %s accounts of removed project %s: %s closed, %s still open, "
        "%s closed in Waldur only",
        kind,
        project_id,
        len(payload) - still_open,
        still_open,
        waldur_only,
    )


def _close_course_account_and_mark_erred_on_any_failure(
    course_account: accounts_models.CourseAccount, api_access_token: str | None = None
):
    """Run close_course_account and guarantee the account never gets stuck.

    close_course_account itself only marks ERRED for httpx.HTTPError/ValueError
    (the expected "backend call failed" cases). Anything else it lets
    propagate - e.g. ValidationError when COURSE_ACCOUNT_URL isn't
    configured - which would otherwise leave the account stuck in PENDING
    forever: both destroy and retry require OK/ERRED as their source state,
    so a PENDING account can't be re-attempted through the API at all.
    """
    try:
        accounts_service_accounts.close_course_account(course_account, api_access_token)
    except SoftTimeLimitExceeded:
        # Let Celery end the task: the next reconcile picks it up.
        raise
    except Exception as exc:
        logger.error(
            "Failed to close course account %s: %s", course_account.uuid.hex, exc
        )
        course_account.refresh_from_db()
        if course_account.state not in (
            CourseAccountState.CLOSED,
            CourseAccountState.ERRED,
        ):
            course_account.set_state_erred()
            course_account.error_message = str(exc)
            course_account.save(update_fields=["state", "error_message"])


@shared_task(name=task_name("remove_deleted_robot_accounts"))
def remove_deleted_robot_accounts():
    """
    Remove robot accounts that are in DELETED state.
    This task runs daily to clean up robot accounts that have been marked for deletion.
    """
    logger.info("Daily task: Removing deleted robot accounts")
    deleted_accounts = accounts_models.RobotAccount.objects.filter(
        state=RobotAccountStates.DELETED
    )
    count = deleted_accounts.count()
    deleted_accounts.delete()

    if count > 0:
        logger.info(f"Removed {count} robot accounts that were in DELETED state")


@shared_task(name=task_name("create_checklist_completions_for_offering_users"))
def create_checklist_completions_for_offering_users(offering_id, checklist_id):
    """Background task to create checklist completions for existing offering users."""
    try:
        offering = catalog_models.Offering.objects.get(id=offering_id)
        checklist = checklist_models.Checklist.objects.get(id=checklist_id)
    except (
        catalog_models.Offering.DoesNotExist,
        checklist_models.Checklist.DoesNotExist,
    ) as e:
        logger.error(
            f"Failed to find offering {offering_id} or checklist {checklist_id}: {e}"
        )
        return

    logger.info(
        f"Starting checklist completion creation for offering '{offering.name}' "
        f"with checklist '{checklist.name}'"
    )

    # Get content type for OfferingUser
    offering_user_content_type = ContentType.objects.get_for_model(
        accounts_models.OfferingUser
    )

    # Get all existing offering users for this offering
    offering_user_ids = list(
        accounts_models.OfferingUser.objects.filter(offering=offering).values_list(
            "id", flat=True
        )
    )

    total_users = len(offering_user_ids)
    logger.info(f"Found {total_users} offering users to process")

    if total_users == 0:
        logger.info("No offering users found, nothing to do")
        return

    # Process in batches to avoid memory issues
    batch_size = 100
    created_count = 0
    skipped_count = 0

    for i in range(0, len(offering_user_ids), batch_size):
        batch_ids = offering_user_ids[i : i + batch_size]
        offering_users = accounts_models.OfferingUser.objects.filter(id__in=batch_ids)

        completions_to_create = []
        for offering_user in offering_users:
            # Check if completion already exists to avoid duplicates
            existing_completion = checklist_models.ChecklistCompletion.objects.filter(
                scope_content_type=offering_user_content_type,
                scope_object_id=offering_user.id,
                checklist=checklist,
            ).exists()

            if not existing_completion:
                completions_to_create.append(
                    checklist_models.ChecklistCompletion(
                        scope_content_type=offering_user_content_type,
                        scope_object_id=offering_user.id,
                        checklist=checklist,
                    )
                )
            else:
                skipped_count += 1

        # Bulk create for efficiency
        if completions_to_create:
            checklist_models.ChecklistCompletion.objects.bulk_create(
                completions_to_create, ignore_conflicts=True
            )
            created_count += len(completions_to_create)

        # Log progress for large batches
        batch_num = i // batch_size + 1
        total_batches = (len(offering_user_ids) - 1) // batch_size + 1
        logger.info(
            f"Processed batch {batch_num}/{total_batches}: "
            f"created {len(completions_to_create)} completions"
        )

    logger.info(
        f"Checklist completion creation completed for offering '{offering.name}': "
        f"created {created_count}, skipped {skipped_count} (already existed), "
        f"total {total_users} users processed"
    )


@shared_task(name=task_name("remove_checklist_completions_for_offering_users"))
def remove_checklist_completions_for_offering_users(offering_id, checklist_id):
    """Background task to remove checklist completions when compliance is removed."""
    try:
        offering = catalog_models.Offering.objects.get(id=offering_id)
        checklist = checklist_models.Checklist.objects.get(id=checklist_id)
    except (
        catalog_models.Offering.DoesNotExist,
        checklist_models.Checklist.DoesNotExist,
    ) as e:
        logger.error(
            f"Failed to find offering {offering_id} or checklist {checklist_id}: {e}"
        )
        return

    logger.info(
        f"Starting checklist completion removal for offering '{offering.name}' "
        f"with checklist '{checklist.name}'"
    )

    # Get content type for OfferingUser
    offering_user_content_type = ContentType.objects.get_for_model(
        accounts_models.OfferingUser
    )

    # Get all offering users for this offering
    offering_user_ids = list(
        accounts_models.OfferingUser.objects.filter(offering=offering).values_list(
            "id", flat=True
        )
    )

    total_users = len(offering_user_ids)
    logger.info(f"Found {total_users} offering users to process for removal")

    if total_users == 0:
        logger.info("No offering users found, nothing to remove")
        return

    # Remove completions in batches to avoid memory issues
    batch_size = 100
    deleted_count = 0

    for i in range(0, len(offering_user_ids), batch_size):
        batch_ids = offering_user_ids[i : i + batch_size]

        # Delete completions for this batch
        deleted_in_batch = checklist_models.ChecklistCompletion.objects.filter(
            scope_content_type=offering_user_content_type,
            scope_object_id__in=batch_ids,
            checklist=checklist,
        ).delete()[0]

        deleted_count += deleted_in_batch

        # Log progress for large batches
        batch_num = i // batch_size + 1
        total_batches = (len(offering_user_ids) - 1) // batch_size + 1
        logger.info(
            f"Processed batch {batch_num}/{total_batches}: "
            f"deleted {deleted_in_batch} completions"
        )

    logger.info(
        f"Checklist completion removal completed for offering '{offering.name}': "
        f"deleted {deleted_count} completions for {total_users} users"
    )


@shared_task(name=task_name("replace_checklist_completions_for_offering_users"))
def replace_checklist_completions_for_offering_users(
    offering_id, old_checklist_id, new_checklist_id
):
    """Background task to replace checklist completions when checklist is changed."""
    try:
        offering = catalog_models.Offering.objects.get(id=offering_id)
        old_checklist = checklist_models.Checklist.objects.get(id=old_checklist_id)
        new_checklist = checklist_models.Checklist.objects.get(id=new_checklist_id)
    except (
        catalog_models.Offering.DoesNotExist,
        checklist_models.Checklist.DoesNotExist,
    ) as e:
        logger.error(
            f"Failed to find offering {offering_id} or checklists {old_checklist_id}/{new_checklist_id}: {e}"
        )
        return

    logger.info(
        f"Starting checklist completion replacement for offering '{offering.name}': "
        f"'{old_checklist.name}' → '{new_checklist.name}'"
    )

    # Get content type for OfferingUser
    offering_user_content_type = ContentType.objects.get_for_model(
        accounts_models.OfferingUser
    )

    # Get all offering users for this offering
    offering_user_ids = list(
        accounts_models.OfferingUser.objects.filter(offering=offering).values_list(
            "id", flat=True
        )
    )

    total_users = len(offering_user_ids)
    logger.info(f"Found {total_users} offering users to process for replacement")

    if total_users == 0:
        logger.info("No offering users found, nothing to replace")
        return

    # Process in batches
    batch_size = 100
    deleted_count = 0
    created_count = 0

    for i in range(0, len(offering_user_ids), batch_size):
        batch_ids = offering_user_ids[i : i + batch_size]

        # First, remove old completions
        deleted_in_batch = checklist_models.ChecklistCompletion.objects.filter(
            scope_content_type=offering_user_content_type,
            scope_object_id__in=batch_ids,
            checklist=old_checklist,
        ).delete()[0]

        deleted_count += deleted_in_batch

        # Then create new completions for users in this batch
        offering_users = accounts_models.OfferingUser.objects.filter(id__in=batch_ids)
        completions_to_create = []

        for offering_user in offering_users:
            completions_to_create.append(
                checklist_models.ChecklistCompletion(
                    scope_content_type=offering_user_content_type,
                    scope_object_id=offering_user.id,
                    checklist=new_checklist,
                )
            )

        # Bulk create new completions
        if completions_to_create:
            checklist_models.ChecklistCompletion.objects.bulk_create(
                completions_to_create, ignore_conflicts=True
            )
            created_count += len(completions_to_create)

        # Log progress
        batch_num = i // batch_size + 1
        total_batches = (len(offering_user_ids) - 1) // batch_size + 1
        logger.info(
            f"Processed batch {batch_num}/{total_batches}: "
            f"deleted {deleted_in_batch}, created {len(completions_to_create)} completions"
        )

    logger.info(
        f"Checklist completion replacement completed for offering '{offering.name}': "
        f"deleted {deleted_count} old completions, created {created_count} new completions "
        f"for {total_users} users"
    )


@shared_task(name=task_name("request_offering_user_deletion_for_user"))
def request_offering_user_deletion_for_user(user_uuid: str):
    """
    Request offering user deletion when user loses project access.
    Handles both provisioned (OK state) and unprovisioned (creation states) offering users.
    """
    user = User.objects.get(uuid=user_uuid)
    connected_projects = get_connected_projects(user)
    offering_users_to_request_deletion = (
        accounts_models.OfferingUser.objects.filter(
            user=user,
            offering__plugin_options__offering_user_auto_deletion=True,
            state__in=[
                OfferingUserStates.OK,
                OfferingUserStates.CREATING,
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
                OfferingUserStates.ERROR_CREATING,
            ],
        )
        .annotate(
            has_resources=Exists(
                resources_models.Resource.objects.filter(
                    offering=OuterRef("offering"),
                    project__in=connected_projects,
                ).exclude(state=ResourceStates.TERMINATED)
            )
        )
        .filter(has_resources=False)
    )

    for offering_user in offering_users_to_request_deletion:
        logger.info(
            "User %s has no access to resources in offering %s, requesting deletion.",
            user,
            offering_user.offering,
        )
        offering_user.request_deletion()
        offering_user.save(update_fields=["state"])

    offering_users_not_provisioned = (
        accounts_models.OfferingUser.objects.filter(
            user=user,
            offering__plugin_options__offering_user_auto_deletion=True,
            state__in=[
                OfferingUserStates.CREATION_REQUESTED,
            ],
        )
        .annotate(
            has_resources=Exists(
                resources_models.Resource.objects.filter(
                    offering=OuterRef("offering"),
                    project__in=connected_projects,
                ).exclude(state=ResourceStates.TERMINATED)
            )
        )
        .filter(has_resources=False)
    )

    for offering_user in offering_users_not_provisioned:
        logger.info(
            "User %s has no access to resources in offering %s (state: %s), marking as DELETED.",
            user,
            offering_user.offering,
            offering_user.get_state_display(),
        )
        offering_user.set_deleted()
        offering_user.save(update_fields=["state"])

    request_provider_account_deletion_for_user(user)


def request_provider_account_deletion_for_user(
    user, account_id: int | None = None
) -> None:
    """Release a provider account once the user's last offering account is gone.

    The account is the provider's whole directory entry, so it must outlive the
    individual offering associations: losing access to one of a provider's
    offerings while still holding another must not delete the entry that the
    other one depends on. Only when nothing live still reads through it does the
    account itself move to DELETION_REQUESTED.
    """
    live_states = list(LIVE_OFFERING_USER_STATES)
    pending_states = [
        OfferingUserStates.DELETION_REQUESTED,
        OfferingUserStates.DELETING,
        OfferingUserStates.ERROR_DELETING,
    ]
    if account_id is not None:
        candidate_pks = [account_id]
    else:
        # Narrow down without taking row locks so provider accounts that still
        # have live offering users are neither locked nor re-checked one by one.
        candidate_pks = list(
            accounts_models.ServiceProviderAccount.objects.filter(
                user=user,
                state__in=live_states + pending_states,
            )
            .annotate(
                has_live_offering_users=Exists(
                    accounts_models.OfferingUser.objects.filter(
                        service_provider_account=OuterRef("pk"),
                        state__in=live_states,
                    )
                )
            )
            .filter(has_live_offering_users=False)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    if not candidate_pks:
        return

    with transaction.atomic():
        accounts = (
            accounts_models.ServiceProviderAccount.objects.select_for_update(
                of=("self",)
            )
            .filter(
                pk__in=candidate_pks,
                user=user,
                state__in=live_states + pending_states,
            )
            .order_by("pk")
        )

        for account in accounts:
            # Separate queries after acquiring the row lock guarantee a fresh
            # READ COMMITTED snapshot (unlike correlated EXISTS in SELECT ... FOR UPDATE).
            has_live_offering_users = accounts_models.OfferingUser.objects.filter(
                service_provider_account=account,
                state__in=live_states,
            ).exists()
            if has_live_offering_users:
                continue
            has_pending_offering_users = accounts_models.OfferingUser.objects.filter(
                service_provider_account=account,
                state__in=pending_states,
            ).exists()
            old_state = account.state
            if account.state == OfferingUserStates.CREATION_REQUESTED:
                # An account still waiting for a username was never provisioned
                # anywhere, so there is nothing for a provider to tear down: it goes
                # straight to DELETED. CREATION_REQUESTED is not a legal source for
                # request_deletion, so calling it here would raise rather than clean
                # up. Mirrors request_offering_user_deletion_for_user.
                logger.info(
                    "Provider account %s of user %s was never provisioned and no "
                    "offering account reads through it any more, marking it deleted.",
                    account,
                    user,
                )
                account.set_deleted()
            elif not has_pending_offering_users:
                # Every reader is gone for good. The provider tore the directory
                # entry down (or parked it) when it acknowledged the last offering
                # account, and nothing exposes provider-account state actions to it,
                # so the account is a projection to complete here rather than a
                # request to leave open indefinitely.
                logger.info(
                    "Every offering account of user %s reading through provider account "
                    "%s is deleted, completing its deletion.",
                    user,
                    account,
                )
                if account.state in live_states:
                    account.request_deletion()
                if account.state != OfferingUserStates.DELETING:
                    account.set_deleting()
                account.set_deleted()
            elif account.state in live_states:
                # Some offering account is still being torn down: request, and let
                # the last acknowledgement complete it.
                logger.info(
                    "No offering account of user %s reads through provider account %s any "
                    "more, requesting its deletion.",
                    user,
                    account,
                )
                account.request_deletion()
            if account.state != old_state:
                account.save(update_fields=["state"])


def _with_offering_users(resources):
    """The resources whose project members hold offering users: live ones, or
    ones whose create order the customer has approved."""
    return resources.filter(
        Q(state=ResourceStates.OK)
        | Q(
            state=ResourceStates.CREATING,
            order__type=OrderTypes.CREATE,
            order__state__in=[
                OrderStates.PENDING_PROVIDER,
                OrderStates.EXECUTING,
            ],
        )
    ).distinct()


def _get_eligible_offerings_for_project(project):
    """Offerings with a live resource in the project whose type has offering users.

    Whether an account may be *minted* for them is decided per offering by
    ``service_provider_can_create_offering_user`` in
    :func:`_create_or_restore_offering_user`; an account that already exists is
    restored regardless of that flag, because the flag gates creation, not the
    return of a member whose account was parked on departure.
    """
    resources = _with_offering_users(
        project.resource_set.filter(
            offering__type__in=OFFERING_USER_ALLOWED_OFFERING_TYPES,
        )
    )
    offering_ids = set(resources.values_list("offering_id", flat=True))
    return list(catalog_models.Offering.objects.filter(id__in=offering_ids))


def _create_or_restore_offering_user(user, offering):
    """Create or restore a single offering user for a given user and offering."""
    offering_user = accounts_models.OfferingUser.objects.filter(
        offering=offering,
        user=user,
    ).first()

    if offering_user:
        if not accounts_utils.restore_offering_user(offering_user):
            logger.info("An offering user for %s in %s already exists", user, offering)
        return

    if not OfferingUserPluginOptions.of(
        offering
    ).service_provider_can_create_offering_user:
        return
    accounts_utils.create_offering_user(user, offering)


# Retries of a transient failure (database or connection) in the event tasks
# below: the first waits up to 30 s, each next one up to twice as long, capped
# at Celery's retry_backoff_max (600 s) and randomised by its jitter. Five
# retries span up to about 15 minutes, long enough to ride out a database
# failover or restart; a longer outage is left to the periodic sync.
ACCOUNT_SYNC_RETRY_BACKOFF = 30
ACCOUNT_SYNC_MAX_RETRIES = 5


@shared_task(
    name=task_name("create_or_restore_offering_users_for_user"),
    autoretry_for=(accounts_utils.TransientOfferingUserSyncError,),
    retry_backoff=ACCOUNT_SYNC_RETRY_BACKOFF,
    retry_kwargs={"max_retries": ACCOUNT_SYNC_MAX_RETRIES},
)
def create_or_restore_offering_users_for_user(user_uuid: str, project_uuid: str):
    """
    Create or restore offering users when user gains project access.
    Handles both new creation and restoration of offering users in deletion states.

    Each offering is tried on its own: one that fails does not stop the others,
    and the task fails (retried when the failure is transient) only afterwards.
    """
    user = User.objects.get(uuid=user_uuid)
    project = structure_models.Project.objects.get(uuid=project_uuid)

    offerings = _get_eligible_offerings_for_project(project)
    failures = []
    for offering in offerings:
        accounts_utils.apply_account_step(
            _create_or_restore_offering_user, user, offering, failures
        )
    accounts_utils.raise_for_account_failures(failures, len(offerings))


@shared_task(name=task_name("create_offering_users_for_offering"))
def create_offering_users_for_offering(offering_uuid: str):
    """
    Create the offering users an offering has just been allowed to create: those
    of the members of every project with a resource of it. Until then a role or
    a resource added was refused one, and nothing else asks again.

    One task per project, so a large offering is not one long task and a
    project that fails does not hold back the others.
    """
    offering = catalog_models.Offering.objects.filter(uuid=offering_uuid).first()
    if offering is None:
        return
    project_uuids = set(
        _with_offering_users(
            resources_models.Resource.objects.filter(offering=offering)
        ).values_list("project__uuid", flat=True)
    )
    for project_uuid in project_uuids:
        create_offering_users_for_offering_in_project.delay(
            offering_uuid, project_uuid.hex
        )


@shared_task(
    name=task_name("create_offering_users_for_offering_in_project"),
    autoretry_for=(accounts_utils.TransientOfferingUserSyncError,),
    retry_backoff=ACCOUNT_SYNC_RETRY_BACKOFF,
    retry_kwargs={"max_retries": ACCOUNT_SYNC_MAX_RETRIES},
)
def create_offering_users_for_offering_in_project(
    offering_uuid: str, project_uuid: str
):
    """
    Create the missing offering users of the project's members.

    Only missing ones: an account that exists is left in whatever state it is
    in. The option gates creating accounts, not bringing back one the provider
    is deleting. A user whose account cannot be created is logged, reported and
    skipped; the task fails once every member has been tried.
    """
    offering = catalog_models.Offering.objects.filter(uuid=offering_uuid).first()
    project = structure_models.Project.objects.filter(uuid=project_uuid).first()
    if offering is None or project is None:
        return
    # Switched off again before this ran.
    if not OfferingUserPluginOptions.of(
        offering
    ).service_provider_can_create_offering_user:
        return
    has_account = set(
        accounts_models.OfferingUser.objects.filter(offering=offering).values_list(
            "user_id", flat=True
        )
    )
    failures = []
    attempted = 0
    for user in project.get_users():
        if user.id in has_account:
            continue
        attempted += 1
        accounts_utils.apply_account_step(
            accounts_utils.create_offering_user, user, offering, failures
        )
    accounts_utils.raise_for_account_failures(failures, attempted)


@shared_task(
    name=task_name("create_or_restore_offering_users_for_project"),
    autoretry_for=(accounts_utils.TransientOfferingUserSyncError,),
    retry_backoff=ACCOUNT_SYNC_RETRY_BACKOFF,
    retry_kwargs={"max_retries": ACCOUNT_SYNC_MAX_RETRIES},
)
def create_or_restore_offering_users_for_project(project_uuid: str):
    """
    Create or restore offering users for ALL users in a project.
    More efficient than dispatching one task per user — queries
    resources and offerings once instead of N times.

    Each (user, offering) pair is tried on its own; the task fails (retried when
    the failure is transient) only after every pair has been tried.
    """
    project = structure_models.Project.objects.get(uuid=project_uuid)
    eligible_offerings = _get_eligible_offerings_for_project(project)

    if not eligible_offerings:
        return

    users = list(project.get_users())
    failures = []
    for user in users:
        for offering in eligible_offerings:
            accounts_utils.apply_account_step(
                _create_or_restore_offering_user, user, offering, failures
            )
    accounts_utils.raise_for_account_failures(
        failures, len(users) * len(eligible_offerings)
    )


@shared_task(name=task_name("cleanup_stale_offering_users"))
def cleanup_stale_offering_users():
    """
    Periodic task to clean up offering users who no longer have project access.
    """
    logger.info("Starting cleanup of stale offering users")

    user_ids = (
        accounts_models.OfferingUser.objects.exclude(
            state__in=[
                OfferingUserStates.DELETION_REQUESTED,
                OfferingUserStates.DELETING,
                OfferingUserStates.DELETED,
            ]
        )
        .values_list("user_id", flat=True)
        .distinct()
    )
    users = User.objects.filter(id__in=user_ids)
    for user in users:
        request_offering_user_deletion_for_user.delay(user.uuid.hex)

    logger.info(f"Scheduled cleanup tasks for {len(users)} users with offering users")


@shared_task(name=task_name("remove_users_from_robot_accounts"))
def remove_users_from_robot_accounts_on_permission_loss(user_role_id):
    """
    Remove users from robot accounts when they lose active membership in a project.

    This task is triggered when a user's role is revoked and checks if they should
    be removed from robot accounts they no longer have access to.

    Args:
        user_role_id: ID of the UserRole that was revoked
    """
    logger.info(
        f"Processing robot account cleanup for revoked user role {user_role_id}"
    )

    try:
        # Get the revoked user role
        try:
            user_role = UserRole.objects.get(id=user_role_id)
        except UserRole.DoesNotExist:
            logger.warning(
                f"UserRole {user_role_id} not found, skipping robot account cleanup"
            )
            return

        user = user_role.user
        scope = user_role.scope

        # Only process project-related role revocations
        if not isinstance(scope, Project):
            logger.debug(f"Role revocation for {user} is not project-related, skipping")
            return

        project = scope
        logger.info(
            f"Processing robot account cleanup for user {user} in project {project}"
        )

        # Check if user still has any active roles in this project
        remaining_roles = UserRole.objects.filter(
            user=user, scope=project, is_active=True
        ).exists()

        if remaining_roles:
            logger.debug(
                f"User {user} still has active roles in project {project}, keeping robot account access"
            )
            return

        # Find all robot accounts in this project that the user has access to
        robot_accounts = accounts_models.RobotAccount.objects.filter(
            resource__project=project, users=user
        )

        removed_count = 0
        for robot_account in robot_accounts:
            # Remove user from robot account
            robot_account.users.remove(user)
            removed_count += 1
            logger.info(f"Removed user {user} from robot account {robot_account}")

            # Log the user removal event
            event_logger.emit(
                "User {user_username} has been removed from robot account {robot_account_username} due to loss of project access.",
                event_type=EventType.RESOURCE_ROBOT_ACCOUNT_UPDATED,
                event_context={
                    "robot_account": robot_account,
                    "user": user,
                    "project": project,
                    "reason": "project_access_revoked",
                },
                scopes=[robot_account, robot_account.resource, project, user],
            )

            # Also check if user was the responsible_user and remove if they no longer have access
            if robot_account.responsible_user == user:
                robot_account.responsible_user = None
                robot_account.save(update_fields=["responsible_user"])
                logger.info(
                    f"Cleared responsible_user {user} from robot account {robot_account}"
                )

                # Log the responsible user removal event
                event_logger.emit(
                    "Responsible user {user_username} has been removed from robot account {robot_account_username} due to loss of project access.",
                    event_type=EventType.RESOURCE_ROBOT_ACCOUNT_UPDATED,
                    event_context={
                        "robot_account": robot_account,
                        "user": user,
                        "project": project,
                        "reason": "project_access_revoked",
                        "action": "responsible_user_cleared",
                    },
                    scopes=[robot_account, robot_account.resource, project, user],
                )

        if removed_count > 0:
            logger.info(
                f"Successfully removed user {user} from {removed_count} robot accounts in project {project}"
            )
        else:
            logger.debug(
                f"No robot accounts found for user {user} in project {project}"
            )

    except Exception as e:
        logger.error(
            f"Error removing users from robot accounts for role {user_role_id}: {e}",
            exc_info=True,
        )
        raise


@shared_task(name=task_name("reconcile_robot_account_access"))
def reconcile_robot_account_access():
    """
    Reconciliation task to ensure robot account access is properly maintained.

    This task periodically checks all robot accounts and removes users who
    no longer have active project access, serving as a backup to the
    signal-driven cleanup.
    """
    logger.info("Starting robot account access reconciliation")

    try:
        total_accounts_processed = 0
        total_users_removed = 0

        # Get all robot accounts with users
        robot_accounts = (
            accounts_models.RobotAccount.objects.filter(users__isnull=False)
            .prefetch_related("users", "resource__project")
            .distinct()
        )

        for robot_account in robot_accounts:
            total_accounts_processed += 1
            project = robot_account.resource.project
            users_to_remove = []

            # Check each user's access to the project
            for user in robot_account.users.all():
                # Check if user has any active roles in this project
                has_active_access = UserRole.objects.filter(
                    user=user, scope=project, is_active=True
                ).exists()

                if not has_active_access:
                    users_to_remove.append(user)

            # Remove users who no longer have access
            for user in users_to_remove:
                robot_account.users.remove(user)
                total_users_removed += 1
                logger.info(
                    f"Reconciliation: Removed user {user} from robot account {robot_account}"
                )

                # Log the reconciliation event
                event_logger.emit(
                    "User {user_username} has been removed from robot account {robot_account_username} during access reconciliation.",
                    event_type=EventType.RESOURCE_ROBOT_ACCOUNT_UPDATED,
                    event_context={
                        "robot_account": robot_account,
                        "user": user,
                        "project": project,
                        "reason": "access_reconciliation",
                    },
                    scopes=[robot_account, robot_account.resource, project, user],
                )

                # Also check responsible_user during reconciliation
                if robot_account.responsible_user == user:
                    robot_account.responsible_user = None
                    robot_account.save(update_fields=["responsible_user"])
                    logger.info(
                        f"Reconciliation: Cleared responsible_user {user} from robot account {robot_account}"
                    )

                    # Log the responsible user reconciliation event
                    event_logger.emit(
                        "Responsible user {user_username} has been removed from robot account {robot_account_username} during access reconciliation.",
                        event_type=EventType.RESOURCE_ROBOT_ACCOUNT_UPDATED,
                        event_context={
                            "robot_account": robot_account,
                            "user": user,
                            "project": project,
                            "reason": "access_reconciliation",
                            "action": "responsible_user_cleared",
                        },
                        scopes=[robot_account, robot_account.resource, project, user],
                    )

        logger.info(
            f"Robot account access reconciliation completed. "
            f"Processed {total_accounts_processed} accounts, "
            f"removed {total_users_removed} users."
        )

        return {
            "accounts_processed": total_accounts_processed,
            "users_removed": total_users_removed,
        }

    except Exception as e:
        logger.error(
            f"Error during robot account access reconciliation: {e}", exc_info=True
        )
        raise
