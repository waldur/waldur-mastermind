import pytest
import yaml

from waldur_core.core.yaml_utils import load_yaml


def test_base60_integer_is_read():
    assert load_yaml("x: 1:30") == {"x": 90}


def test_overlong_base60_integer_is_refused():
    """Parsing one took time quadratic in its length (CVE-2026-142207).

    Offering import parses the document before its size is checked, so a request
    of under a megabyte held a worker for many seconds.
    """
    with pytest.raises(yaml.YAMLError):
        load_yaml("x: 1" + ":11" * 5000)


def test_nested_merge_keys_are_not_expanded_repeatedly():
    """Plain safe_load, which some callers use, accepts aliases."""
    levels = 40
    document = "a0: &a0 {k: v}\n" + "".join(
        f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}\n" for i in range(1, levels)
    )
    assert yaml.safe_load(document)[f"a{levels - 1}"] == {"k": "v"}
