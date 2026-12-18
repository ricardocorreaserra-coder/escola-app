"""Configuração dos testes: roda uma CÓPIA do sistema numa pasta temporária, com banco SQLite próprio.
Assim os testes nunca encostam em dados reais nem em escola_local.db."""
import os
import shutil
import sys
import uuid

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="session")
def modulo_app(tmp_path_factory):
    pasta = tmp_path_factory.mktemp("sistema")
    for nome in ("app.py", "diario_pdf.py"):
        shutil.copy(os.path.join(RAIZ, nome), pasta / nome)
    shutil.copytree(os.path.join(RAIZ, "templates"), pasta / "templates")
    os.environ.pop("DATABASE_URL", None)
    os.environ["APP_SENHA"] = "senha-de-teste-1"
    sys.path.insert(0, str(pasta))
    import app as modulo
    return modulo


@pytest.fixture()
def A(modulo_app):
    """Sistema com banco limpo a cada teste."""
    db = os.path.join(os.path.dirname(os.path.abspath(modulo_app.__file__)), "escola_local.db")
    if os.path.exists(db):
        os.remove(db)
    modulo_app.init_db()
    return modulo_app


def _login(A, usuario, senha):
    c = A.app.test_client()
    r = c.post("/login", data={"usuario": usuario, "senha": senha})
    assert r.status_code in (200, 302)
    return c


@pytest.fixture()
def admin(A):
    return _login(A, "admin", "senha-de-teste-1")


@pytest.fixture()
def criar_login(A, admin):
    def _criar(papel, nome="Fulano"):
        usuario = "u" + uuid.uuid4().hex[:8]
        r = admin.post("/api/usuarios", json={"usuario": usuario, "nome": nome, "senha": "senha12345", "papel": papel})
        assert r.status_code == 200, r.get_json()
        return _login(A, usuario, "senha12345")
    return _criar
