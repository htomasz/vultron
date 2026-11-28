"""Moduły edu_* z fetcherami (faza 4): zależności z vultron.py przez _edu_bind()."""
import ast
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "vultron" / "vultron.py"


def test_main_loop_binds_edu_right_after_gpe_branch():
    # Fikstura `v` woła _edu_bind() sama, więc bez tego testu brak wywołania
    # w main_loop wyszedłby dopiero na HA (publish_sensor = None w fetcherach).
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    loop = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "main_loop")
    gpe, bind = loop.body[0], loop.body[1]
    assert isinstance(gpe, ast.If) and "gdansk" in ast.unparse(gpe.test)
    assert ast.unparse(bind) == "_edu_bind()"


def test_edu_bind_sets_vultron_dependencies(v):
    ep = sys.modules["edu_preschool"]
    assert ep.publish_sensor is v.publish_sensor
    assert ep.db_connect is v.db_connect
    assert ep.db_lock is v.db_lock


def test_init_rejects_unknown_dependency(v):
    with pytest.raises(TypeError):
        sys.modules["edu_preschool"].init(publish_sensr=None)
