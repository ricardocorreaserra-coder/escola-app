"""Confere que o JavaScript da tela não tem erro de sintaxe (precisa do Node.js; sem ele, o teste é pulado)."""
import os
import re
import shutil
import subprocess

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js não instalado")
def test_sintaxe_do_javascript(tmp_path):
    for arq in ("index.html", "login.html"):
        html = open(os.path.join(RAIZ, "templates", arq), encoding="utf-8").read()
        js = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))
        if not js.strip():
            continue
        destino = tmp_path / (arq + ".js")
        destino.write_text(js, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(destino)], capture_output=True, text=True)
        assert r.returncode == 0, f"{arq}: {r.stderr}"
