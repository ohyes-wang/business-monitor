import marshal

import pytest

from scripts.check_release import _verify_first_party_pyz, _verify_python_filename


@pytest.mark.parametrize("path", [r"Q:\\snapshots\\build-account\\demo.py", "/tmp/build-account/demo.py"])
def test_first_party_bytecode_rejects_absolute_nested_filename(path):
    code = compile("def collect(): return 1", "backend/demo.py", "exec")
    nested = next(item for item in code.co_consts if hasattr(item, "co_filename"))
    consts = tuple(item.replace(co_filename=path) if item is nested else item for item in code.co_consts)
    with pytest.raises(ValueError, match="Unexpected embedded Python filename"):
        _verify_python_filename(code.replace(co_consts=consts), "backend/demo.py", "backend.demo")


def test_sidecar_module_inventory_matches_source():
    code = marshal.dumps(compile("value = 1", r"backend\\plugins\\sample.py", "exec"))
    _verify_first_party_pyz("backend.plugins.sample", code, {"backend/plugins/sample.py": b"value = 1"})
    with pytest.raises(ValueError, match="Unexpected first-party module"):
        _verify_first_party_pyz("backend.plugins.sample", code, {})
