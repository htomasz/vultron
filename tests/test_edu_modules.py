"""Moduły edu_* z fetcherami (faza 4): zależności z vultron.py przez _edu_bind()."""
import ast
import sys
from pathlib import Path

import pytest

from conftest import EDU_FETCH_MODULES

SRC = Path(__file__).resolve().parents[1] / "vultron" / "vultron.py"


def test_main_loop_binds_edu_right_after_gpe_branch():
    # Fikstura `v` woła _edu_bind() sama, więc bez tego testu brak wywołania
    # w main_loop wyszedłby dopiero na HA (publish_sensor = None w fetcherach).
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    loop = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "main_loop")
    gpe, bind = loop.body[0], loop.body[1]
    assert isinstance(gpe, ast.If) and "gdansk" in ast.unparse(gpe.test)
    assert ast.unparse(bind) == "_edu_bind()"


@pytest.mark.parametrize("name", EDU_FETCH_MODULES)
def test_edu_bind_sets_every_dependency_from_vultron(v, name):
    mod = sys.modules[name]
    assert mod._DEPS
    for dep in mod._DEPS:
        assert getattr(mod, dep) is getattr(v, dep), f"{name}.{dep}"


@pytest.mark.parametrize("name", EDU_FETCH_MODULES)
def test_init_rejects_unknown_dependency(v, name):
    with pytest.raises(TypeError):
        sys.modules[name].init(publish_sensr=None)
