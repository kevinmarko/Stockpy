"""The root conftest's ``tmp_path``: what a test may rely on."""
from pathlib import Path

import pytest

_SEEN: list = []


def test_tmp_path_is_a_new_empty_folder_inside_the_run_base(tmp_path, tmp_path_factory):
    assert isinstance(tmp_path, Path) and tmp_path.is_dir() and not any(tmp_path.iterdir())
    assert tmp_path.parent == tmp_path_factory.getbasetemp()
    assert tmp_path == tmp_path.resolve()
    assert tmp_path.name.startswith("test_tmp_path_is_a_new_empty_f")
    _SEEN.append(tmp_path)
    (tmp_path / "left_behind").write_text("x")


def test_the_random_suffix_is_used_in_place_of_a_number(tmp_path, tmp_path_factory):
    """The built-in would give ``<name>0``. A number means the slow built-in is back."""
    suffix = tmp_path.name[len("test_the_random_suffix_is_used"):]
    assert suffix.startswith("_") and len(suffix) == 9, tmp_path.name
    assert not any(tmp_path.iterdir()) and tmp_path not in _SEEN


@pytest.mark.parametrize("value", ["a/b c", "../../x"])
def test_odd_parameter_ids_stay_inside_the_base_folder(value, tmp_path, tmp_path_factory):
    assert tmp_path.parent == tmp_path_factory.getbasetemp()
