import pytest

from waldur_mastermind.marketplace import plugins


@pytest.fixture(autouse=True)
def restore_offering_types():
    """Forget the offering types a test registers.

    The registry belongs to the process: a type left in it reaches whichever
    test the shard runs next.
    """
    registered = dict(plugins.manager.backends)
    yield
    plugins.manager.backends = registered
