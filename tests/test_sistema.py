"""Testes dos fluxos principais. Rodam no GitHub a cada publicação (veja .github/workflows/testes.yml)."""
import copy
import json


def dados(c):
    return c.get("/api/dados").get_json()


def preparar_turmas(admin):
    """Turmas A e B; matéria Anatomia ensinada nas duas (um professor em cada); aluno Joao em A, Maria em B."""
    for t in ("A", "B"):
        assert admin.post("/api/turmas", json={"nome": t}).status_code == 200
    admin.post("/api/materias", json={"nome": "Anatomia"})
    for nome, usuario in (("Prof Um", "prof.um"), ("Prof Dois", "prof.dois")):
        r = admin.post("/api/professores", json={"nome": nome, "usuario": usuario, "senha": "senha12345"})
        assert r.status_code == 200, r.get_json()
    admin.post("/api/atribuicoes", json={"professor": "Prof Um", "turma": "A", "materia": "Anatomia"})
    admin.post("/api/atribuicoes", json={"professor": "Prof Dois", "turma": "B", "materia": "Anatomia"})
    admin.post("/api/alunos", json={"nome": "Joao", "turma": "A"})
    admin.post("/api/alunos", json={"nome": "Maria", "turma": "B"})
    ids = {a["nome"]: k for k, a in dados(admin)["alunos"].items()}
    return ids


# ---------- Notas: média x soma de pontos ----------

def test_soma_de_pontos_20_mais_75_da_95(A):
    from diario_pdf import calcular_situacao
    r = calcular_situacao({"Trabalho": 20, "Prova": 75}, "soma")
    assert r["media"] == 95 and r["situacao"] == "aprovado"
    r = calcular_situacao({"Trabalho": 20, "Prova": 75}, "media")
    assert r["media"] == 47.5 and r["situacao"] == "recuperacao"


def test_recuperacao_substitui_o_resultado_nos_dois_modos(A):
    from diario_pdf import calcular_situacao
    for modo in ("media", "soma"):
        r = calcular_situacao({"P1": 10, "P2": 30, "Recuperação": 65}, modo)
        assert r["media"] == 65 and r["situacao"] == "aprovado"


def test_rota_de_notas_valida_valor_da_avaliacao(admin):
    ids = preparar_turmas(admin)
    j = ids["Joao"]
    corpo = {"materia": "Anatomia", "calculo": "soma", "notas": {j: {"Trabalho": 20, "Prova": 75}}}
    assert admin.post("/api/notas", json=corpo).status_code == 400          # sem valor das avaliações
    corpo["pesos"] = {"Trabalho": 20, "Prova": 80}
    assert admin.post("/api/notas", json=corpo).status_code == 200
    corpo["notas"][j]["Prova"] = 85
    assert admin.post("/api/notas", json=corpo).status_code == 400          # nota maior que o valor
    m = dados(admin)["materias"]["Anatomia"]
    assert m["calculo"] == "soma" and m["notas"][j]["Prova"] == 75
    ok = {"materia": "Anatomia", "calculo": "media", "notas": {j: {"Trabalho": 20, "Prova": 75}}}
    assert admin.post("/api/notas", json=ok).status_code == 200
    assert "calculo" not in dados(admin)["materias"]["Anatomia"]


# ---------- Reposição em outra turma ----------

def test_reposicao_muda_quem_lanca_chamada_e_notas(A, admin):
    ids = preparar_turmas(admin)
    j = ids["Joao"]
    assert admin.post(f"/api/alunos/{j}/reposicoes", json={"turma": "A", "materia": "Anatomia"}).status_code == 400
    assert admin.post(f"/api/alunos/{j}/reposicoes", json={"turma": "B", "materia": "Anatomia"}).status_code == 200
    assert admin.post(f"/api/alunos/{j}/reposicoes", json={"turma": "B", "materia": "Anatomia"}).status_code == 400  # duplicada
    from conftest import _login
    p1 = _login(A, "prof.um", "senha12345")
    p2 = _login(A, "prof.dois", "senha12345")
    assert "Anatomia" not in dados(p1)["alunos"][j]["materias"]            # origem: não vê mais a matéria dele
    assert "Anatomia" in dados(p2)["alunos"][j]["materias"]                # reposição: vê
    p1.post("/api/chamada", json={"materia": "Anatomia", "data": "2026-11-03", "presencas": {j: True}})
    p2.post("/api/chamada", json={"materia": "Anatomia", "data": "2026-11-04", "presencas": {j: True}})
    ch = dados(admin)["materias"]["Anatomia"]["chamadas"][j]
    assert ch == {"2026-11-04": True}
    p1.post("/api/notas", json={"materia": "Anatomia", "notas": {j: {"P1": 50}}})
    p2.post("/api/notas", json={"materia": "Anatomia", "notas": {j: {"P1": 80}}})
    assert dados(admin)["materias"]["Anatomia"]["notas"][j] == {"P1": 80.0}


def test_reposicao_respeita_o_curso_do_aluno(admin):
    for t in ("Enf A", "Enf B", "Rad R"):
        admin.post("/api/turmas", json={"nome": t})
    for c in ("Enfermagem", "Radiologia"):
        admin.post("/api/cursos", json={"nome": c})
    for m, c in (("Etica", "Enfermagem"), ("Biosseguranca", "Enfermagem"), ("Anatomia Rad", "Radiologia"), ("Geral", "")):
        admin.post("/api/materias", json={"nome": m, "curso": c})
    admin.post("/api/professores", json={"nome": "Prof"})
    for t, m in (("Enf A", "Etica"), ("Enf B", "Biosseguranca"), ("Rad R", "Anatomia Rad"), ("Enf B", "Geral")):
        admin.post("/api/atribuicoes", json={"professor": "Prof", "turma": t, "materia": m})
    admin.post("/api/alunos", json={"nome": "Joao", "turma": "Enf A"})
    j = list(dados(admin)["alunos"])[0]
    assert admin.post(f"/api/alunos/{j}/reposicoes", json={"turma": "Rad R", "materia": "Anatomia Rad"}).status_code == 400
    assert admin.post(f"/api/alunos/{j}/reposicoes", json={"turma": "Enf B", "materia": "Geral"}).status_code == 400
    assert admin.post(f"/api/alunos/{j}/reposicoes", json={"turma": "Enf B", "materia": "Biosseguranca"}).status_code == 200


def test_curso_definido_na_turma_vale_mais_que_a_deducao(admin):
    for t in ("T1", "T2"):
        admin.post("/api/turmas", json={"nome": t})
    admin.post("/api/cursos", json={"nome": "Enfermagem"})
    admin.post("/api/cursos", json={"nome": "Radiologia"})
    admin.post("/api/materias", json={"nome": "Anat", "curso": "Radiologia"})
    admin.post("/api/professores", json={"nome": "Prof"})
    admin.post("/api/atribuicoes", json={"professor": "Prof", "turma": "T2", "materia": "Anat"})
    admin.post("/api/alunos", json={"nome": "Ana", "turma": "T1"})      # T1 sem atribuições: curso não dedutível
    a = list(dados(admin)["alunos"])[0]
    assert admin.post(f"/api/alunos/{a}/reposicoes", json={"turma": "T2", "materia": "Anat"}).status_code == 200
    admin.delete(f"/api/alunos/{a}/reposicoes?turma=T2&materia=Anat")
    assert admin.post("/api/turmas/T1/curso", json={"curso": "Enfermagem"}).status_code == 200
    assert admin.post(f"/api/alunos/{a}/reposicoes", json={"turma": "T2", "materia": "Anat"}).status_code == 400
    assert admin.post("/api/turmas/T1/curso", json={"curso": "Inexistente"}).status_code == 404


def test_reposicao_com_nomes_especiais(admin):
    for t in ("A", "Turma D'Ávila & Cia"):
        admin.post("/api/turmas", json={"nome": t})
    admin.post("/api/materias", json={"nome": "Ética & Moral"})
    admin.post("/api/professores", json={"nome": "Prof"})
    admin.post("/api/atribuicoes", json={"professor": "Prof", "turma": "Turma D'Ávila & Cia", "materia": "Ética & Moral"})
    admin.post("/api/alunos", json={"nome": "Joao", "turma": "A"})
    j = list(dados(admin)["alunos"])[0]
    assert admin.post(f"/api/alunos/{j}/reposicoes", json={"turma": "Turma D'Ávila & Cia", "materia": "Ética & Moral"}).status_code == 200
    r = admin.delete(f"/api/alunos/{j}/reposicoes?turma=Turma%20D%27%C3%81vila%20%26%20Cia&materia=%C3%89tica%20%26%20Moral")
    assert r.status_code == 200 and "reposicoes" not in dados(admin)["alunos"][j]


# ---------- Backup ----------

def test_restaurar_guarda_copia_e_desfazer_volta(admin):
    admin.post("/api/turmas", json={"nome": "A"})
    admin.post("/api/alunos", json={"nome": "Ana", "turma": "A"})
    bk = json.loads(admin.get("/api/backup").data)
    admin.post("/api/alunos", json={"nome": "Bia", "turma": "A"})
    assert admin.post("/api/backup/restaurar", json={"dados": bk}).status_code == 200
    d = dados(admin)
    assert sorted(a["nome"] for a in d["alunos"].values()) == ["Ana"] and d["ultima_restauracao"]
    assert admin.post("/api/backup/desfazer", json={}).status_code == 200
    assert sorted(a["nome"] for a in dados(admin)["alunos"].values()) == ["Ana", "Bia"]


def test_backup_invalido_e_recusado_sem_alterar_nada(admin):
    admin.post("/api/turmas", json={"nome": "A"})
    admin.post("/api/alunos", json={"nome": "Ana", "turma": "A"})
    bk = json.loads(admin.get("/api/backup").data)
    ruim = copy.deepcopy(bk)
    ruim["materias"]["X"] = {"notas": {"m": {"P1": "abc"}}}
    assert admin.post("/api/backup/restaurar", json={"dados": ruim}).status_code == 400
    ruim = copy.deepcopy(bk)
    ruim["alunos"] = {"z": {"nome": 5}}
    assert admin.post("/api/backup/restaurar", json={"dados": ruim}).status_code == 400
    assert [a["nome"] for a in dados(admin)["alunos"].values()] == ["Ana"]


def test_backup_adulterado_nao_injeta_html(admin):
    admin.post("/api/turmas", json={"nome": "A"})
    bk = json.loads(admin.get("/api/backup").data)
    bk["alunos"]["z"] = {"nome": "<img src=x onerror=alert(1)>", "turma": "A"}
    assert admin.post("/api/backup/restaurar", json={"dados": bk}).status_code == 200
    nomes = [a["nome"] for a in dados(admin)["alunos"].values()]
    assert all("<" not in n for n in nomes)


def test_secretaria_nao_troca_logins_nem_ve_hashes(admin, criar_login):
    sec = criar_login("secretaria")
    bk = json.loads(sec.get("/api/backup").data)
    assert "usuarios" not in bk
    bk["usuarios"] = {"hack": {"usuario": "hack", "senha_hash": "x", "papel": "admin"}}
    assert sec.post("/api/backup/restaurar", json={"dados": bk}).status_code == 200
    assert "hack" not in [u["usuario"] for u in admin.get("/api/usuarios").get_json()["usuarios"]]


def test_arquivo_gigante_e_recusado(admin):
    r = admin.post("/api/backup/restaurar", data=b"x" * (26 * 1024 * 1024), content_type="application/json")
    assert r.status_code == 413


def test_aviso_de_backup_some_depois_do_download(admin):
    assert dados(admin)["ultimo_backup"] is None
    admin.get("/api/backup")
    assert dados(admin)["ultimo_backup"]["usuario"] == "admin"


# ---------- Histórico ----------

def test_historico_registra_notas_e_chamadas_e_so_quem_mudou(admin):
    ids = preparar_turmas(admin)
    j = ids["Joao"]
    admin.post("/api/chamada", json={"materia": "Anatomia", "data": "2026-11-03", "presencas": {j: True}})
    admin.post("/api/chamada", json={"materia": "Anatomia", "data": "2026-11-03", "presencas": {j: True}})   # igual: não registra
    admin.post("/api/chamada", json={"materia": "Anatomia", "data": "2026-11-03", "presencas": {j: False}})
    admin.post("/api/notas", json={"materia": "Anatomia", "notas": {j: {"P1": 50}}})
    admin.post("/api/notas", json={"materia": "Anatomia", "notas": {j: {"P1": 80}}})
    itens = admin.get("/api/historico").get_json()["itens"]
    detalhes = [i["detalhe"] for i in itens]
    assert "03/11/2026: Presente → Falta" in detalhes
    assert "P1: 50 → 80" in detalhes and "P1: — → 50" in detalhes
    assert sum(1 for i in itens if i["tipo"] == "Chamada") == 2          # criação + mudança (a repetição não conta)
    assert all(i["usuario"] == "admin" for i in itens)
    so_joao = admin.get("/api/historico?aluno=joa").get_json()["itens"]
    assert len(so_joao) == len(itens)


def test_historico_e_so_para_admin_e_secretaria(A, admin):
    from conftest import _login
    admin.post("/api/professores", json={"nome": "Prof X", "usuario": "prof.x", "senha": "senha12345"})
    prof = _login(A, "prof.x", "senha12345")
    assert prof.get("/api/historico").status_code in (401, 403)
    assert admin.get("/api/historico").status_code == 200


# ---------- Segurança e regras ----------

def test_chave_secreta_nunca_e_o_valor_antigo(A):
    assert A.app.secret_key != "troque-esta-chave"


def test_frequencia_minima_e_so_referencia(A, admin):
    regras = dados(admin)["regras_notas"]
    assert regras["frequencia_minima"] == 75
    from diario_pdf import calcular_situacao
    # a frequência não entra no cálculo da situação
    assert "frequencia" not in json.dumps(calcular_situacao({"P1": 90}, "media"))


def test_aviso_de_senha_padrao(A):
    # o admin dos testes tem senha própria (APP_SENHA); o aviso só aparece com a senha de fábrica
    c = A.app.test_client()
    assert A._admin_com_senha_padrao({"senha_hash": A.generate_password_hash("escola1234")}) is True
    assert A._admin_com_senha_padrao({"senha_hash": A.generate_password_hash("outra-senha")}) is False
