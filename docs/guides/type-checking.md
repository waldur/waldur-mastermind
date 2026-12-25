# Type checking

CI checks the whole of `src/` with [ty](https://docs.astral.sh/ty/) in the
`Run type checkings` job. Run the same check locally; it takes a few seconds:

```bash
uv run ty check
```

It reports only new errors. Those that were there when the whole source came
under the check are recorded in `docs/architecture/ty-baseline.json`.

## When the check fails

Fix the error. Where the code is right and ty cannot see it, prefer an
annotation or a narrow `cast`. As a last resort, suppress it with the rule named
and the reason on the line above:

```python
# The stubs type the argument as an instance; Django takes ids too.
offering.organization_groups.set(group_ids)  # ty: ignore[invalid-argument-type]
```

The record identifies an error by its file, its rule and its columns, not by its
line. Lines may move freely, but a recorded error comes back when its file is
renamed or its line is indented differently. Fix it then, or, when only moving
code, record it again as below.

## After fixing recorded errors

Drop them from the record, or it hides the next error of the same shape in that
file:

```bash
uv run ty check --update-baseline
```

The command also records whatever new errors there are, so run `uv run ty check`
first. In a merge request CI compares the record with the one the branch started
from and fails when it holds more errors than before:

```bash
uv run python scripts/check_ty_baseline.py --base origin/develop
```

A branch that changes `uv.lock` may add to the record, because a new release of
ty, the stubs or a typed package can report errors in untouched code.

## Resolving a conflict in the record

Do not merge it by hand. During the merge or rebase, take the version from
`develop`, resolve the other files, and update it:

```bash
git checkout origin/develop -- docs/architecture/ty-baseline.json
uv run ty check            # only errors of your own branch may be left; fix them
uv run ty check --update-baseline
```

## Django models

A foreign key with a subscript and `null=True` names `None`. Without it ty treats
the relation as required and reports nothing:

```python
project = models.ForeignKey["Project | None"](
    to="structure.Project", null=True, on_delete=models.SET_NULL
)
```

ty does not know reverse relations. The model declares those the code uses, for the
checker only. Leave out a relation from a context the module may not import, and
suppress the error where such a relation is read:

```python
class Proposal(models.Model):
    if TYPE_CHECKING:
        science_fields: RelatedManager["ProposalScienceField"]
```

A manager made with `as_manager()` is typed as its queryset, so that ty knows the
queryset's methods:

```python
objects = cast("RoundQuerySet", RoundQuerySet.as_manager())
```

ty does not report a value of the wrong type assigned to a model field.

## Migrations

Migrations are checked like the rest of the source, except for the `deprecated` rule,
which is off for them in `pyproject.toml`: ty reports it for every nullable foreign key
to `settings.AUTH_USER_MODEL` that `makemigrations` writes.

A migration imports its helper module by the full path. ty cannot resolve a relative
import from a file whose name starts with a digit:

```python
from waldur_core.core.migrations._remove_access_request_notification import (
    remove_access_request_notification,
)
```

## Mixins

A mixin that calls methods of the class it is added to names that class as its base,
for the checker only:

```python
if TYPE_CHECKING:
    _ViewSetHost = GenericViewSet
else:
    _ViewSetHost = object


class FacetsMixin(_ViewSetHost): ...
```

## The user of a request

In an `ActionsViewSet`, `self.request.user` is a `core.models.User`, because views
require sign-in by default. A view that lets anonymous callers in says so, and ty
then asks for a check before `is_staff` and the like:

```python
class ScienceDomainViewSet(ActionsViewSet):
    if TYPE_CHECKING:
        request: Request  # Anonymous callers may read.
```

Annotate with `User` from `waldur_core.core.models`, not with the result of
`get_user_model()`, which ty knows only as Django's `AbstractBaseUser`.

## Tests

`waldur_core.core.tests.helpers` has what the checker needs most often in tests:

- `ApiTestCaseHost` is the base of a test mixin that uses `self.client` or the
  assertions. At run time it is `object`.
- `present(value)` returns a value that may be `None` by its type but not in the test:
  `present(offering.customer).uuid`. After an assignment, use
  `assert event is not None`; ty does not narrow on `assertIsNotNone`.
- `streamed_content`, `redirect_url`, `html_body`, `error_detail` and `versions_of` read
  what the stubs do not show on a response, a message, an API error or a model.

Test classes that share a `setUp` or helper methods inherit them from a common base
class. ty does not follow `setUp = OtherTest.setUp`.

Attributes that a mixin gets from its subclasses, or that `setUp` sets with `setattr`,
are declared on the class: `create_image: mock.Mock`. `self.client`, `self.run` and
`self.id` belong to the test case, so a test keeps its own objects under other names:
`self.s3 = S3Client(...)`.
