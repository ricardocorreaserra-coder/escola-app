from flask import Flask, request, jsonify, render_template, session, redirect, url_for, send_file, g, has_request_context
from werkzeug.exceptions import HTTPException
import os, html, psycopg2, sqlite3, json, uuid, time, datetime, base64, re, csv, io, hashlib, secrets, math
from io import BytesIO
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from openpyxl import load_workbook
from PIL import Image as PILImage
from diario_pdf import (
    gerar_diario_pdf, AULAS_POR_DIA,
    NOTA_MAXIMA, MEDIA_APROVACAO, AVAL_RECUPERACAO, FREQUENCIA_MINIMA,
    eh_recuperacao, avaliacoes_do_diario,
    calculo_da_materia,
)

app = Flask(__name__)
DATABASE_URL = os.environ.get("DATABASE_URL")
SENHA = os.environ.get("APP_SENHA", "escola1234")

def _chave_secreta():
    """Chave que assina as sessões. Em produção nunca usa um valor conhecido: sem SECRET_KEY,
    deriva uma chave estável da DATABASE_URL (que é secreta), para o sistema continuar no ar."""
    chave = os.environ.get("SECRET_KEY", "")
    if chave and chave != "troque-esta-chave":
        return chave
    if DATABASE_URL:
        print("AVISO: defina a variável SECRET_KEY no Render. Usando uma chave derivada da DATABASE_URL.")
        return hashlib.sha256(("escola-app|" + DATABASE_URL).encode()).hexdigest()
    return "chave-somente-para-testes-locais"

app.secret_key = _chave_secreta()
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024   # 25 MB: cobre backup e planilhas com folga

@app.errorhandler(413)
def _arquivo_grande(_e):
    return jsonify({"erro": "Arquivo muito grande (limite de 25 MB)."}), 413

# Configurações de cookies de sessão seguros
app.config.update(
    SESSION_COOKIE_SECURE=DATABASE_URL is not None,  # Apenas envia via HTTPS em produção
    SESSION_COOKIE_HTTPONLY=True,                    # Impede acesso JavaScript ao cookie
    SESSION_COOKIE_SAMESITE='Lax',                  # Protege contra CSRF
)

# Limitador de tentativas de login por IP (Anti-Brute Force)
LOGIN_LIMIT = 5
BLOCK_TIME = 300  # 5 minutos
failed_attempts = {}  # ip -> {"count": int, "blocked_until": float}

def check_rate_limit(ip):
    now = time.time()
    if ip in failed_attempts:
        record = failed_attempts[ip]
        if record["blocked_until"] > now:
            remaining = int(record["blocked_until"] - now)
            return False, f"Muitas tentativas falhas. Tente novamente em {remaining} segundos."
        elif record["count"] >= LOGIN_LIMIT:
            failed_attempts[ip] = {"count": 0, "blocked_until": 0.0}
    return True, ""

def register_login_failure(ip):
    now = time.time()
    if ip not in failed_attempts:
        failed_attempts[ip] = {"count": 0, "blocked_until": 0.0}
    failed_attempts[ip]["count"] += 1
    if failed_attempts[ip]["count"] >= LOGIN_LIMIT:
        failed_attempts[ip]["blocked_until"] = now + BLOCK_TIME

def reset_login_attempts(ip):
    if ip in failed_attempts:
        del failed_attempts[ip]

# Cabeçalhos de Segurança HTTP
@app.after_request
def add_security_headers(response):
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self' https://fonts.googleapis.com https://fonts.gstatic.com https://cdn.jsdelivr.net; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "  # CORRIGIDO: permite scripts inline
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
        "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net; "
        "img-src 'self' data:;"
    )
    return response

def get_conn():
    if DATABASE_URL:
        # Nunca esperar para sempre: a conexão e os bloqueios têm prazo. Sem isso, uma sessão presa no banco
        # deixava a partida do sistema travada (o Render desistia sem mostrar nenhum erro).
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=15)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SET lock_timeout = '10s'; SET statement_timeout = '120s'")
        conn.autocommit = False
        return conn
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "escola_local.db")
    return sqlite3.connect(db_path)

def bootstrap_admin():
    d = load()
    if "usuarios" not in d:
        d["usuarios"] = {}
    if not d["usuarios"]:
        admin_pass = os.environ.get("APP_SENHA")
        if not admin_pass:
            if DATABASE_URL:   # produção: nunca cria o admin com uma senha conhecida
                admin_pass = secrets.token_urlsafe(9)
                print(f"SENHA INICIAL DO ADMIN (troque ao entrar): {admin_pass}")
            else:
                admin_pass = "escola1234"
        d["usuarios"]["admin"] = {
            "usuario": "admin",
            "nome": "Administrador",
            "papel": "admin",
            "senha_hash": generate_password_hash(admin_pass)
        }
        save(d)
        print("Usuário inicial 'admin' criado com sucesso.")

MAX_COPIAS_RESTAURACAO = 3

def _guardar_copia(dados, usuario):
    """Guarda o estado ATUAL antes de uma restauração (as 3 últimas cópias ficam no banco)."""
    ph = "%s" if DATABASE_URL else "?"
    agora = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-3))).strftime("%d/%m/%Y %H:%M")
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute(f"INSERT INTO copias_restauracao (criado_em, usuario, conteudo) VALUES ({ph}, {ph}, {ph})",
                  [agora, usuario, json.dumps(dados)])
        c.execute("DELETE FROM copias_restauracao WHERE id NOT IN "
                  f"(SELECT id FROM copias_restauracao ORDER BY id DESC LIMIT {MAX_COPIAS_RESTAURACAO})")
        conn.commit()
    finally:
        c.close()
        conn.close()

def _ultima_copia(com_conteudo=False):
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute("SELECT id, criado_em, usuario" + (", conteudo" if com_conteudo else "") +
                  " FROM copias_restauracao ORDER BY id DESC LIMIT 1")
        row = c.fetchone()
        if not row:
            return None
        out = {"id": row[0], "criado_em": row[1], "usuario": row[2]}
        if com_conteudo:
            out["conteudo"] = json.loads(row[3]) if isinstance(row[3], str) else row[3]
        return out
    finally:
        c.close()
        conn.close()

def _apagar_copia(copia_id):
    ph = "%s" if DATABASE_URL else "?"
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute(f"DELETE FROM copias_restauracao WHERE id = {ph}", [copia_id])
        conn.commit()
    finally:
        c.close()
        conn.close()

MAX_HISTORICO = 20000   # linhas guardadas; as mais antigas saem sozinhas

def _agora_br():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-3)))

def _registrar_historico(usuario, eventos):
    """Grava quem mudou notas/chamadas. Nunca derruba a gravação principal: em caso de falha, só registra no log."""
    if not eventos:
        return
    ph = "%s" if DATABASE_URL else "?"
    quando = _agora_br().strftime("%d/%m/%Y %H:%M")
    try:
        conn = get_conn()
        c = conn.cursor()
        try:
            for tipo, materia, turma, aluno, detalhe in eventos:
                c.execute(f"INSERT INTO historico_alteracoes (quando, usuario, tipo, materia, turma, aluno, detalhe) "
                          f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                          [quando, usuario, tipo, materia, turma, aluno, detalhe])
            c.execute(f"DELETE FROM historico_alteracoes WHERE id <= (SELECT MAX(id) FROM historico_alteracoes) - {MAX_HISTORICO}")
            conn.commit()
        finally:
            c.close()
            conn.close()
    except Exception:
        app.logger.exception("Falha ao gravar o histórico de alterações")

def _fmt_n(v):
    return "—" if v is None else f"{v:g}"

def _eventos_notas(d, materia, mat_aluno, antes, depois):
    """Uma linha por avaliação que mudou (nota nova, alterada ou apagada)."""
    aluno = d["alunos"].get(mat_aluno) or {}
    turma = turma_na_materia(aluno, materia)
    out = []
    for av in list(antes) + [a for a in depois if a not in antes]:
        a, b = antes.get(av), depois.get(av)
        if a != b:
            out.append(("Nota", materia, turma, aluno.get("nome", mat_aluno), f"{av}: {_fmt_n(a)} → {_fmt_n(b)}"))
    return out

def _fmt_pres(v):
    return "—" if v is None else ("Presente" if v else "Falta")

class ConflitoDeVersao(Exception):
    """Alguém gravou entre a leitura e a gravação desta requisição."""

MAX_TENTATIVAS_CONFLITO = 5

def _garantir_coluna_versao(conn, c):
    """Controle otimista de concorrência: coluna `versao` na linha única de `dados`.
    Idempotente; linhas existentes começam na versão 1."""
    if DATABASE_URL:
        # Só altera a tabela se a coluna faltar: o ALTER pede bloqueio exclusivo mesmo quando a coluna já existe.
        c.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                  "AND table_name = 'dados' AND column_name = 'versao'")
        if not c.fetchone():
            c.execute("ALTER TABLE dados ADD COLUMN versao INTEGER NOT NULL DEFAULT 1")
    else:
        c.execute("PRAGMA table_info(dados)")
        if "versao" not in [r[1] for r in c.fetchall()]:
            c.execute("ALTER TABLE dados ADD COLUMN versao INTEGER NOT NULL DEFAULT 1")
    conn.commit()

def init_db():
    conn = get_conn()
    c = conn.cursor()
    try:
        if DATABASE_URL:
            c.execute("""
                CREATE TABLE IF NOT EXISTS dados (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    conteudo JSONB NOT NULL
                )
            """)
            c.execute("""
                INSERT INTO dados (id, conteudo)
                VALUES (1, '{"alunos": {}, "materias": {}, "usuarios": {}, "turmas": {}}')
                ON CONFLICT (id) DO NOTHING
            """)
        else:
            c.execute("""
                CREATE TABLE IF NOT EXISTS dados (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    conteudo TEXT NOT NULL
                )
            """)
            c.execute("""
                INSERT OR IGNORE INTO dados (id, conteudo)
                VALUES (1, '{"alunos": {}, "materias": {}, "usuarios": {}, "turmas": {}}')
            """)
        if DATABASE_URL:
            c.execute("""CREATE TABLE IF NOT EXISTS copias_restauracao (
                         id SERIAL PRIMARY KEY, criado_em TEXT NOT NULL, usuario TEXT NOT NULL, conteudo TEXT NOT NULL)""")
        else:
            c.execute("""CREATE TABLE IF NOT EXISTS copias_restauracao (
                         id INTEGER PRIMARY KEY AUTOINCREMENT, criado_em TEXT NOT NULL, usuario TEXT NOT NULL, conteudo TEXT NOT NULL)""")
        if DATABASE_URL:
            c.execute("""CREATE TABLE IF NOT EXISTS historico_alteracoes (
                         id SERIAL PRIMARY KEY, quando TEXT NOT NULL, usuario TEXT NOT NULL, tipo TEXT NOT NULL,
                         materia TEXT NOT NULL, turma TEXT NOT NULL, aluno TEXT NOT NULL, detalhe TEXT NOT NULL)""")
        else:
            c.execute("""CREATE TABLE IF NOT EXISTS historico_alteracoes (
                         id INTEGER PRIMARY KEY AUTOINCREMENT, quando TEXT NOT NULL, usuario TEXT NOT NULL, tipo TEXT NOT NULL,
                         materia TEXT NOT NULL, turma TEXT NOT NULL, aluno TEXT NOT NULL, detalhe TEXT NOT NULL)""")
        conn.commit()
        _garantir_coluna_versao(conn, c)
    finally:
        c.close()
        conn.close()
    bootstrap_admin()

def _turmas_da_materia(d, nome):
    """Turmas que têm a matéria: por atribuição ou por alunos associados a ela."""
    ts = {a.get("turma") for a in d.get("atribuicoes", []) if a.get("materia") == nome and a.get("turma")}
    ts |= {a.get("turma") for a in d.get("alunos", {}).values()
           if nome in a.get("materias", []) and a.get("turma")}
    for a in d.get("alunos", {}).values():
        ts |= {r.get("turma") for r in a.get("reposicoes") or [] if r.get("materia") == nome and r.get("turma")}
    return {t for t in ts if t in d.get("turmas", {})}

def _migrar_conteudos(d):
    """Conteúdo lecionado agora é por turma: {turma: {data: texto}}.
    O formato antigo era {data: texto} (compartilhado entre turmas). Cada turma que tem a matéria
    recebe uma cópia, então o Diário de cada uma continua igual; sem turma, fica em "" (sem exibir).
    É idempotente: só converte quando todos os valores são texto."""
    for nome, m in d.get("materias", {}).items():
        c = m.get("conteudos")
        if isinstance(c, dict) and c and all(isinstance(v, str) for v in c.values()):
            ts = _turmas_da_materia(d, nome)
            m["conteudos"] = {t: dict(c) for t in sorted(ts)} if ts else {"": dict(c)}

REGRAS_NOTAS = {"nota_maxima": NOTA_MAXIMA, "media_aprovacao": MEDIA_APROVACAO,
                "recuperacao": AVAL_RECUPERACAO,
                "frequencia_minima": FREQUENCIA_MINIMA}   # só alerta; não entra na situação do aluno

def _load_db():
    return _load_db_versao()[0]

def _load_db_versao():
    """Lê o JSON e a versão da linha. Retorna (dados, versao); versao None se não houver linha."""
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute("SELECT conteudo, versao FROM dados WHERE id = 1")
        row = c.fetchone()
        if not row:
            return {"alunos": {}, "materias": {}, "usuarios": {}}, None
        val = row[0]
        versao = row[1]
        if isinstance(val, str):
            d = json.loads(val)
        else:
            d = val
        if "usuarios" not in d:
            d["usuarios"] = {}
        if "turmas" not in d:
            d["turmas"] = {}
        if "config" not in d:
            d["config"] = {}
        if "professores" not in d:
            d["professores"] = {}
        if "cursos" not in d:
            d["cursos"] = {}
        if "atribuicoes" not in d:
            d["atribuicoes"] = []
        _migrar_conteudos(d)
        return d, versao
    finally:
        c.close()
        conn.close()

def _save_db(dados, versao=None):
    """Grava o JSON. Com `versao`, só grava se a linha ainda estiver nessa versão
    (senão levanta ConflitoDeVersao). Sem `versao`, grava sem checar. Retorna a nova versão."""
    placeholder = "%s" if DATABASE_URL else "?"
    conn = get_conn()
    c = conn.cursor()
    try:
        if versao is None:
            c.execute(f"UPDATE dados SET conteudo = {placeholder}, versao = versao + 1 WHERE id = 1 "
                      "RETURNING versao" if DATABASE_URL else
                      f"UPDATE dados SET conteudo = {placeholder}, versao = versao + 1 WHERE id = 1",
                      [json.dumps(dados)])
        else:
            c.execute(f"UPDATE dados SET conteudo = {placeholder}, versao = versao + 1 "
                      f"WHERE id = 1 AND versao = {placeholder}"
                      + (" RETURNING versao" if DATABASE_URL else ""),
                      [json.dumps(dados), versao])
        if DATABASE_URL:
            row = c.fetchone()
            nova = row[0] if row else None
        else:
            nova = (versao + 1) if (versao is not None and c.rowcount == 1) else None
            if versao is None and c.rowcount == 1:
                c.execute("SELECT versao FROM dados WHERE id = 1")
                nova = c.fetchone()[0]
        if nova is None:
            conn.rollback()
            raise ConflitoDeVersao()
        conn.commit()
        return nova
    except ConflitoDeVersao:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        c.close()
        conn.close()

def load():
    # Dentro de uma requisição, carrega o banco uma única vez (o decorador de permissão
    # e a rota compartilham o mesmo objeto).
    if has_request_context():
        if not hasattr(g, "_dados"):
            g._dados, g._versao = _load_db_versao()
        return g._dados
    return _load_db()

def save(dados):
    # Dentro de uma requisição, só grava se ninguém tiver gravado desde a leitura (ConflitoDeVersao
    # é tratado por _repetir_apos_conflito, que refaz a requisição sobre os dados atualizados).
    if has_request_context():
        nova = _save_db(dados, getattr(g, "_versao", None))
        g._dados = dados
        g._versao = nova
    else:
        _save_db(dados)

@app.errorhandler(ConflitoDeVersao)
def _repetir_apos_conflito(_e):
    """Outra gravação aconteceu entre a leitura e a gravação desta requisição. Nada foi perdido:
    relê os dados atuais e refaz a rota inteira (as rotas são pequenas mudanças e idempotentes)."""
    for _ in range(MAX_TENTATIVAS_CONFLITO):
        g.pop("_dados", None)
        g.pop("_versao", None)
        for f in request.files.values():
            try:
                f.stream.seek(0)
            except Exception:
                pass
        try:
            return app.make_response(app.view_functions[request.endpoint](**(request.view_args or {})))
        except ConflitoDeVersao:
            continue
        except HTTPException as he:
            return he
    return jsonify({"erro": "O sistema estava muito ocupado e não conseguiu salvar. Tente novamente."}), 409

def sanitize(text):
    # unescape antes de escapar: é idempotente (nomes com & ou ' não são escapados duas vezes
    # quando o frontend devolve o valor que recebeu do servidor)
    return html.escape(html.unescape(str(text).strip()))[:100]

def sanitize_long(text, max_len=2000):
    return html.escape(html.unescape(str(text).strip()))[:max_len]

PAPEIS = ("admin", "secretaria", "professor")
USUARIO_RE = re.compile(r"^[A-Za-z0-9._-]{3,30}$")

def _erro_login(d, usuario, senha):
    """Valida usuário/senha de um novo acesso. Retorna a mensagem de erro ou None."""
    if not USUARIO_RE.match(usuario):
        return ("Usuário inválido: use de 3 a 30 caracteres, só letras sem acento, números, "
                "ponto, hífen ou sublinhado. Não use espaços. Exemplo: ricardo.serra.")
    if any(u.lower() == usuario.lower() for u in d["usuarios"]):
        return "Esse usuário já existe. Escolha outro."
    if len(senha) < 6:
        return "A senha deve ter pelo menos 6 caracteres."
    return None

def papel_do_usuario(ud):
    # contas antigas (só existia o admin) não têm "papel": são administradores
    return (ud or {}).get("papel") or "admin"

def _usuario_atual(d):
    u = session.get("usuario")
    return d.get("usuarios", {}).get(u) if u else None

def papel_required(*papeis):
    """Exige login e que o papel do usuário (lido do banco a cada requisição) esteja em `papeis`."""
    def deco(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not session.get("logado"):
                return jsonify({"erro": "Não autorizado."}), 401
            ud = _usuario_atual(load())
            if ud is None:  # usuário foi excluído: derruba a sessão
                session.clear()
                return jsonify({"erro": "Não autorizado."}), 401
            if papeis and papel_do_usuario(ud) not in papeis:
                return jsonify({"erro": "Você não tem permissão para esta ação."}), 403
            return f(*args, **kwargs)
        return decorated
    return deco

login_required = papel_required()  # qualquer usuário logado

def turma_na_materia(aluno, materia):
    """Turma em que o aluno cursa a matéria: a da reposição, se ele repõe a matéria em outra turma;
    senão, a turma principal."""
    for r in aluno.get("reposicoes") or []:
        if r.get("materia") == materia and r.get("turma"):
            return r["turma"]
    return aluno.get("turma", "")

def _cursos_do_aluno(d, aluno):
    """Cursos do aluno, deduzidos das matérias com professor atribuído na turma principal dele.
    Vazio = não dá para saber (turma sem atribuições ou matérias sem curso): nesse caso não há restrição."""
    t = aluno.get("turma", "")
    curso_turma = (d["turmas"].get(t) or {}).get("curso", "")
    if curso_turma:   # curso definido na turma: vale esse
        return {curso_turma}
    cursos = set()
    for a in d.get("atribuicoes", []):
        if a.get("turma") == t:
            c = (d["materias"].get(a.get("materia")) or {}).get("curso", "")
            if c:
                cursos.add(c)
    return cursos

def _desfazer_reposicao(aluno, r):
    """Remove a reposição; se ela foi quem deu a matéria ao aluno, a matéria sai junto (se nenhuma outra a usa)."""
    aluno["reposicoes"] = [x for x in (aluno.get("reposicoes") or []) if x is not r]
    if not aluno["reposicoes"]:
        aluno.pop("reposicoes", None)
    if r.get("adicionada") and not any(x.get("materia") == r.get("materia") for x in aluno.get("reposicoes") or []):
        if r.get("materia") in aluno.get("materias", []):
            aluno["materias"].remove(r["materia"])

def _limpar_reposicoes_da_turma_principal(aluno):
    """Reposição só faz sentido em OUTRA turma: se a turma principal passou a ser a da reposição, ela some."""
    for r in list(aluno.get("reposicoes") or []):
        if r.get("turma") == aluno.get("turma"):
            _desfazer_reposicao(aluno, r)

def turmas_permitidas(d, ud, materia):
    """Turmas em que o professor logado leciona a matéria."""
    prof = (ud or {}).get("professor", "")
    return {a["turma"] for a in d.get("atribuicoes", [])
            if a.get("professor") == prof and a.get("materia") == materia}

def professor_da_turma(d, turma, materia):
    for a in d.get("atribuicoes", []):
        if a.get("turma") == turma and a.get("materia") == materia:
            return a.get("professor", "")
    return d["materias"].get(materia, {}).get("professor", "")

@app.route("/login", methods=["GET", "POST"])
def login():
    erro = ""
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        allowed, reason = check_rate_limit(ip)
        if not allowed:
            return render_template("login.html", erro=reason)

        usuario = sanitize(request.form.get("usuario", ""))
        senha = request.form.get("senha", "")

        if not usuario or not senha:
            erro = "Usuário e senha são obrigatórios."
            register_login_failure(ip)
        else:
            d = load()
            usuarios = d.get("usuarios", {})
            chave = usuario if usuario in usuarios else next(
                (k for k in usuarios if k.lower() == usuario.lower()), None)
            user_data = usuarios.get(chave) if chave else None
            if user_data and check_password_hash(user_data["senha_hash"], senha):
                session.clear()
                session["logado"] = True
                session["usuario"] = chave  # sempre a chave real, não o que foi digitado
                session["nome"] = user_data.get("nome", chave)
                reset_login_attempts(ip)
                return redirect(url_for("index"))
            else:
                erro = "Usuário ou senha incorretos."
                register_login_failure(ip)

    return render_template("login.html", erro=erro)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/")
def index():
    if not session.get("logado"):
        return redirect(url_for("login"))
    return render_template("index.html")

@app.route("/api/dados")
@login_required
def get_dados():
    d = load()
    ud = _usuario_atual(d)
    papel = papel_do_usuario(ud)
    eu = {"usuario": session.get("usuario"), "nome": ud.get("nome", ""), "papel": papel,
          "professor": ud.get("professor", "")}
    if papel == "professor":
        return jsonify(_dados_do_professor(d, ud, eu))
    out = {k: v for k, v in d.items() if k != "usuarios"}  # nunca expor hashes de senha
    out["eu"] = eu
    out["aulas_por_dia"] = AULAS_POR_DIA
    out["regras_notas"] = REGRAS_NOTAS
    out["logins_professores"] = {u["professor"]: login for login, u in d["usuarios"].items()
                                 if u.get("papel") == "professor" and u.get("professor")}
    if papel in ("admin", "secretaria"):
        out["ultimo_backup"] = (d.get("config") or {}).get("ultimo_backup")
    if papel != "admin":
        out.pop("config", None)  # logotipo só interessa ao admin
    else:
        out["conversao_notas"] = _situacao_conversao_notas(d)
        out["senha_padrao"] = _admin_com_senha_padrao(ud)
    copia = _ultima_copia()
    if copia:
        out["ultima_restauracao"] = {"criado_em": copia["criado_em"], "usuario": copia["usuario"]}
    return jsonify(out)

_cache_senha_padrao = {}

def _admin_com_senha_padrao(ud):
    """True se o admin logado ainda usa a senha de fábrica (escola1234). Resultado em cache por hash."""
    h = ud.get("senha_hash", "")
    if h not in _cache_senha_padrao:
        try:
            _cache_senha_padrao[h] = check_password_hash(h, "escola1234")
        except Exception:
            _cache_senha_padrao[h] = False
    return _cache_senha_padrao[h]

def _materias_da_turma(d, turma):
    """Matérias atribuídas a algum professor nesta turma."""
    return sorted({a.get("materia") for a in d.get("atribuicoes", [])
                   if a.get("turma") == turma and a.get("materia") in d["materias"]})

def _dar_materias_da_turma(d, aluno, turma):
    """Dá ao aluno as matérias atribuídas à turma. Retorna as que foram acrescentadas.
    Só acrescenta; nunca retira nada."""
    novas = []
    if not turma or aluno.get("temporario"):   # temporário só tem as matérias que foram escolhidas
        return novas
    lista = aluno.setdefault("materias", [])
    for m in _materias_da_turma(d, turma):
        if m not in lista:
            lista.append(m)
            novas.append(m)
    return novas

def _resumo_notas(d):
    vals = [v for m in d["materias"].values() for reg in (m.get("notas") or {}).values()
            for v in reg.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return {"total": len(vals), "maximo": max(vals) if vals else None}

def _situacao_conversao_notas(d):
    """A escala das notas passou de 0-10 para 0-100. Pendente = há notas, todas até 10 e nada resolvido ainda."""
    r = _resumo_notas(d)
    resolvida = bool(d.get("config", {}).get("escala_notas_resolvida"))
    return {"pendente": (not resolvida) and r["total"] > 0 and r["maximo"] <= 10,
            "total": r["total"], "maximo": r["maximo"]}

def _dados_do_professor(d, ud, eu):
    """Só as turmas/matérias/alunos que o professor leciona."""
    prof = ud.get("professor", "")
    atribs = [a for a in d.get("atribuicoes", []) if a.get("professor") == prof]
    pares = {(a["turma"], a["materia"]) for a in atribs}
    turmas = {t for t, _ in pares}
    materias_perm = {m for _, m in pares}
    alunos = {}
    for mat, a in d["alunos"].items():
        t = a.get("turma", "")
        perm = [m for m in a.get("materias", []) if (turma_na_materia(a, m), m) in pares]
        reps = [r for r in a.get("reposicoes") or [] if (r.get("turma"), r.get("materia")) in pares]
        if t in turmas or perm:
            item = {**a, "materias": perm, "reposicoes": reps}
            if t not in turmas and reps:
                item["turma"] = reps[0]["turma"]   # não revela a turma de origem ao outro professor
            alunos[mat] = item
    materias = {}
    for nome in materias_perm:
        m = d["materias"].get(nome)
        if m is None:
            continue
        materias[nome] = {
            **m,
            "chamadas": {k: v for k, v in m.get("chamadas", {}).items() if k in alunos},
            "notas": {k: v for k, v in m.get("notas", {}).items() if k in alunos},
            "conteudos": {t: v for t, v in (m.get("conteudos") or {}).items() if (t, nome) in pares},
        }
    return {"alunos": alunos, "turmas": {t: {} for t in turmas}, "materias": materias,
            "cursos": {}, "professores": {prof: {}} if prof else {}, "atribuicoes": atribs,
            "eu": eu, "logins_professores": {}, "aulas_por_dia": AULAS_POR_DIA,
            "regras_notas": REGRAS_NOTAS}

@app.route("/api/alunos", methods=["POST"])
@papel_required("admin", "secretaria")
def add_aluno():
    d = load()
    body = request.json
    nome = sanitize(body.get("nome", ""))
    turma = sanitize(body.get("turma", "")) if body.get("turma") else ""
    if not nome:
        return jsonify({"erro": "Nome é obrigatório."}), 400
    if any(a["nome"].lower() == nome.lower() for a in d["alunos"].values()):
        return jsonify({"erro": "Aluno já cadastrado."}), 400
    if turma and turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    temporario = bool(body.get("temporario"))
    escolhidas = []
    if temporario:
        if not turma:
            return jsonify({"erro": "Aluno temporário precisa de uma turma: aquela em que vai repor a matéria."}), 400
        for m in (body.get("materias") or []):
            m = sanitize(m)
            if m not in _materias_da_turma(d, turma):
                return jsonify({"erro": f"A matéria {html.unescape(m)} não é lecionada nesta turma (não há professor atribuído)."}), 400
            if m not in escolhidas:
                escolhidas.append(m)
        if not escolhidas:
            return jsonify({"erro": "Escolha ao menos uma matéria para o aluno temporário."}), 400
    mat = str(uuid.uuid4())[:8]
    while mat in d["alunos"]:
        mat = str(uuid.uuid4())[:8]
    d["alunos"][mat] = {"nome": nome, "materias": escolhidas, "turma": turma}
    if temporario:
        d["alunos"][mat]["temporario"] = True
        novas = []
    else:
        novas = _dar_materias_da_turma(d, d["alunos"][mat], turma)
    save(d)
    return jsonify({"ok": True, "materias_associadas": novas, "temporario": temporario})

@app.route("/api/alunos/importar", methods=["POST"])
@papel_required("admin", "secretaria")
def importar_alunos():
    d = load()
    arquivo = request.files.get("arquivo")
    if not arquivo or not arquivo.filename:
        return jsonify({"erro": "Envie um arquivo .xlsx ou .csv."}), 400

    nome_arquivo = arquivo.filename.lower()
    turma_padrao = sanitize(request.form.get("turma", ""))
    if turma_padrao and turma_padrao not in d["turmas"]:
        return jsonify({"erro": "Turma padrão não encontrada."}), 404

    try:
        if nome_arquivo.endswith(".csv"):
            texto = arquivo.read().decode("utf-8-sig", errors="ignore")
            linhas_brutas = list(csv.reader(io.StringIO(texto)))
        elif nome_arquivo.endswith((".xlsx", ".xlsm")):
            wb = load_workbook(BytesIO(arquivo.read()), data_only=True)
            ws = wb.active
            linhas_brutas = [[c.value for c in row] for row in ws.iter_rows()]
        else:
            return jsonify({"erro": "Formato não suportado. Envie um arquivo .xlsx ou .csv."}), 400
    except Exception:
        return jsonify({"erro": "Não foi possível ler esse arquivo."}), 400

    linhas_brutas = [linha for linha in linhas_brutas if any(c not in (None, "") for c in linha)]
    if not linhas_brutas:
        return jsonify({"erro": "Arquivo vazio."}), 400

    primeira = [str(c).strip().lower() if c is not None else "" for c in linhas_brutas[0]]
    col_nome, col_turma, inicio = 0, 1, 0
    if "nome" in primeira:
        col_nome = primeira.index("nome")
        col_turma = primeira.index("turma") if "turma" in primeira else None
        inicio = 1

    nomes_existentes = {a["nome"].lower() for a in d["alunos"].values()}
    criados, duplicados, erros = 0, 0, []

    for i, linha in enumerate(linhas_brutas[inicio:], start=inicio + 1):
        if col_nome >= len(linha):
            continue
        nome_bruto = linha[col_nome]
        if nome_bruto is None or not str(nome_bruto).strip():
            continue
        nome = sanitize(str(nome_bruto))

        turma_linha = ""
        if col_turma is not None and col_turma < len(linha) and linha[col_turma]:
            turma_linha = sanitize(str(linha[col_turma]))
        turma_final = turma_linha or turma_padrao

        if turma_final and turma_final not in d["turmas"]:
            erros.append(f"Linha {i}: turma \"{turma_final}\" não existe — \"{nome}\" foi cadastrado sem turma.")
            turma_final = ""

        if nome.lower() in nomes_existentes:
            duplicados += 1
            continue

        mat = str(uuid.uuid4())[:8]
        while mat in d["alunos"]:
            mat = str(uuid.uuid4())[:8]
        d["alunos"][mat] = {"nome": nome, "materias": [], "turma": turma_final}
        _dar_materias_da_turma(d, d["alunos"][mat], turma_final)
        nomes_existentes.add(nome.lower())
        criados += 1

    save(d)
    return jsonify({"ok": True, "criados": criados, "duplicados": duplicados, "erros": erros[:20]})

@app.route("/api/alunos/<matricula>", methods=["DELETE"])
@papel_required("admin", "secretaria")
def del_aluno(matricula):
    d = load()
    matricula = sanitize(matricula)
    if matricula not in d["alunos"]:
        return jsonify({"erro": "Aluno não encontrado."}), 404
    del d["alunos"][matricula]
    for mat in d["materias"].values():
        mat.get("chamadas", {}).pop(matricula, None)
        mat.get("notas", {}).pop(matricula, None)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/alunos/<matricula>", methods=["PUT"])
@papel_required("admin", "secretaria")
def edit_aluno(matricula):
    d = load()
    matricula = sanitize(matricula)
    if matricula not in d["alunos"]:
        return jsonify({"erro": "Aluno não encontrado."}), 404
    body = request.json
    nome = sanitize(body.get("nome", ""))
    if not nome:
        return jsonify({"erro": "Nome é obrigatório."}), 400
    if any(a["nome"].lower() == nome.lower() and k != matricula for k, a in d["alunos"].items()):
        return jsonify({"erro": "Já existe um aluno com esse nome."}), 400
    aluno = d["alunos"][matricula]
    aluno["nome"] = nome
    era_temp = bool(aluno.get("temporario"))
    if "temporario" in body:
        if body.get("temporario"):
            aluno["temporario"] = True
        else:
            aluno.pop("temporario", None)
    mudou = False
    if "turma" in body:
        turma = sanitize(body.get("turma", "")) if body.get("turma") else ""
        if turma and turma not in d["turmas"]:
            return jsonify({"erro": "Turma não encontrada."}), 404
        mudou = turma != aluno.get("turma", "")
        aluno["turma"] = turma
    if aluno.get("temporario") and not aluno.get("turma"):
        return jsonify({"erro": "Aluno temporário precisa de uma turma: aquela em que vai repor a matéria."}), 400
    _limpar_reposicoes_da_turma_principal(aluno)
    virou_regular = era_temp and not aluno.get("temporario")
    novas = _dar_materias_da_turma(d, aluno, aluno.get("turma", "")) if (mudou or virou_regular) else []
    save(d)
    return jsonify({"ok": True, "materias_associadas": novas, "temporario": bool(aluno.get("temporario"))})

@app.route("/api/alunos/<matricula>/materias", methods=["POST"])
@papel_required("admin", "secretaria")
def assoc_materia(matricula):
    d = load()
    matricula = sanitize(matricula)
    materia = sanitize(request.json.get("materia", ""))
    if matricula not in d["alunos"]:
        return jsonify({"erro": "Aluno não encontrado."}), 404
    if materia not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    aluno = d["alunos"][matricula]
    if materia not in aluno["materias"]:
        aluno["materias"].append(materia)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/alunos/<matricula>/reposicoes", methods=["POST"])
@papel_required("admin", "secretaria")
def add_reposicao(matricula):
    """Aluno que repõe uma matéria em OUTRA turma (mantém a turma principal)."""
    d = load()
    body = request.get_json(silent=True) or {}
    aluno = d["alunos"].get(sanitize(matricula))
    turma = sanitize(body.get("turma", ""))
    materia = sanitize(body.get("materia", ""))
    if aluno is None:
        return jsonify({"erro": "Aluno não encontrado."}), 404
    if not turma or turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    if not aluno.get("turma"):
        return jsonify({"erro": "Defina primeiro a turma principal do aluno."}), 400
    if turma == aluno["turma"]:
        return jsonify({"erro": "A reposição é em OUTRA turma. Para a turma principal, use as matérias do aluno."}), 400
    if materia not in d["materias"] or materia not in _materias_da_turma(d, turma):
        return jsonify({"erro": "Essa matéria não é lecionada nessa turma (não há professor atribuído)."}), 400
    cursos = _cursos_do_aluno(d, aluno)
    if cursos and (d["materias"][materia].get("curso") or "") not in cursos:
        nomes = ", ".join(sorted(html.unescape(c) for c in cursos))
        curso_m = html.unescape(d["materias"][materia].get("curso") or "") or "sem curso"
        return jsonify({"erro": f"Aluno de {nomes} só pode repor matérias do próprio curso. "
                                f"A matéria “{html.unescape(materia)}” é de: {curso_m}."}), 400
    reps = aluno.setdefault("reposicoes", [])
    atual = next((r for r in reps if r.get("materia") == materia), None)
    if atual:
        return jsonify({"erro": f"O aluno já repõe esta matéria na turma {html.unescape(atual['turma'])}. Remova essa reposição antes."}), 400
    adicionada = materia not in aluno.setdefault("materias", [])
    if adicionada:
        aluno["materias"].append(materia)
    reps.append({"turma": turma, "materia": materia, "adicionada": adicionada})
    save(d)
    return jsonify({"ok": True})

@app.route("/api/alunos/<matricula>/reposicoes", methods=["DELETE"])
@papel_required("admin", "secretaria")
def del_reposicao(matricula):
    d = load()
    aluno = d["alunos"].get(sanitize(matricula))
    if aluno is None:
        return jsonify({"erro": "Aluno não encontrado."}), 404
    turma = sanitize(request.args.get("turma", ""))
    materia = sanitize(request.args.get("materia", ""))
    r = next((x for x in aluno.get("reposicoes") or []
              if x.get("turma") == turma and x.get("materia") == materia), None)
    if r is None:
        return jsonify({"erro": "Reposição não encontrada."}), 404
    _desfazer_reposicao(aluno, r)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/alunos/<matricula>/materias/<materia>", methods=["DELETE"])
@papel_required("admin", "secretaria")
def desassoc_materia(matricula, materia):
    d = load()
    aluno = d["alunos"].get(sanitize(matricula))
    materia = sanitize(materia)
    if aluno and materia in aluno["materias"]:
        aluno["materias"].remove(materia)
    if aluno and aluno.get("reposicoes"):   # sem a matéria, a reposição dela não tem sentido
        aluno["reposicoes"] = [r for r in aluno["reposicoes"] if r.get("materia") != materia]
        if not aluno["reposicoes"]:
            aluno.pop("reposicoes", None)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/cursos", methods=["POST"])
@papel_required("admin", "secretaria")
def add_curso():
    d = load()
    nome = sanitize(request.json.get("nome", ""))
    if not nome:
        return jsonify({"erro": "Nome do curso é obrigatório."}), 400
    if nome in d["cursos"]:
        return jsonify({"erro": "Curso já existe."}), 400
    d["cursos"][nome] = {}
    save(d)
    return jsonify({"ok": True})

@app.route("/api/cursos/<nome>", methods=["DELETE"])
@papel_required("admin", "secretaria")
def del_curso(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["cursos"]:
        return jsonify({"erro": "Curso não encontrado."}), 404
    del d["cursos"][nome]
    for mat in d["materias"].values():
        if mat.get("curso") == nome:
            mat["curso"] = ""
    for t in d["turmas"].values():
        if isinstance(t, dict) and t.get("curso") == nome:
            t.pop("curso", None)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/professores", methods=["POST"])
@papel_required("admin", "secretaria")
def add_professor():
    d = load()
    body = request.json or {}
    nome = sanitize(body.get("nome", ""))
    usuario = str(body.get("usuario") or "").strip()
    senha = str(body.get("senha") or "")
    if not nome:
        return jsonify({"erro": "Nome do professor é obrigatório."}), 400
    if nome in d["professores"]:
        return jsonify({"erro": "Professor já cadastrado."}), 400
    criar_login = bool(usuario or senha)
    if criar_login:
        # Tudo é validado antes de gravar: se o acesso for inválido, o professor também não é criado.
        if not usuario or not senha:
            return jsonify({"erro": "Para criar o acesso, informe usuário e senha (ou deixe os dois em branco)."}), 400
        erro = _erro_login(d, usuario, senha)
        if erro:
            return jsonify({"erro": erro}), 400
    d["professores"][nome] = {}
    if criar_login:
        d["usuarios"][usuario] = {"usuario": usuario, "nome": nome, "papel": "professor",
                                  "professor": nome, "senha_hash": generate_password_hash(senha)}
    save(d)
    return jsonify({"ok": True, "acesso_criado": criar_login})

@app.route("/api/professores/<nome>", methods=["DELETE"])
@papel_required("admin", "secretaria")
def del_professor(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["professores"]:
        return jsonify({"erro": "Professor não encontrado."}), 404
    del d["professores"][nome]
    d["atribuicoes"] = [a for a in d.get("atribuicoes", []) if a.get("professor") != nome]
    d["usuarios"] = {u: ud for u, ud in d["usuarios"].items()
                     if not (ud.get("papel") == "professor" and ud.get("professor") == nome)}
    for mat in d["materias"].values():
        if mat.get("professor") == nome:
            mat["professor"] = ""
    save(d)
    return jsonify({"ok": True})

@app.route("/api/professores/<nome>/materias", methods=["POST"])
@papel_required("admin", "secretaria")
def atribuir_materias_professor(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["professores"]:
        return jsonify({"erro": "Professor não encontrado."}), 404
    materias_novas = {sanitize(m) for m in request.json.get("materias", [])}
    for mat_nome, mat in d["materias"].items():
        if mat_nome in materias_novas:
            mat["professor"] = nome
        elif mat.get("professor") == nome:
            mat["professor"] = ""
    save(d)
    return jsonify({"ok": True})

@app.route("/api/materias/<nome>/curso", methods=["POST"])
@papel_required("admin", "secretaria")
def definir_curso_materia(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    curso = sanitize(request.json.get("curso", "")) if request.json.get("curso") else ""
    if curso and curso not in d["cursos"]:
        return jsonify({"erro": "Curso não encontrado."}), 404
    d["materias"][nome]["curso"] = curso
    save(d)
    return jsonify({"ok": True})

@app.route("/api/materias/<nome>/professor", methods=["POST"])
@papel_required("admin", "secretaria")
def definir_professor_materia(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    professor = sanitize(request.json.get("professor", "")) if request.json.get("professor") else ""
    if professor and professor not in d["professores"]:
        return jsonify({"erro": "Professor não encontrado."}), 404
    d["materias"][nome]["professor"] = professor
    save(d)
    return jsonify({"ok": True})

@app.route("/api/turmas/<turma>/associar-materia", methods=["POST"])
@papel_required("admin", "secretaria")
def associar_turma_materia(turma):
    d = load()
    turma = sanitize(turma)
    materia = sanitize(request.json.get("materia", ""))
    if turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    if materia not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    afetados = 0
    for aluno in d["alunos"].values():
        if aluno.get("turma") == turma and not aluno.get("temporario") and materia not in aluno.get("materias", []):
            aluno.setdefault("materias", []).append(materia)
            afetados += 1
    save(d)
    return jsonify({"ok": True, "afetados": afetados})

@app.route("/api/turmas/<turma>/sincronizar-materias", methods=["POST"])
@papel_required("admin", "secretaria")
def sincronizar_materias_turma(turma):
    """Liga todos os alunos da turma às matérias atribuídas a ela. Só acrescenta."""
    d = load()
    turma = sanitize(turma)
    if turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    materias = _materias_da_turma(d, turma)
    if not materias:
        return jsonify({"erro": "Esta turma ainda não tem matérias atribuídas a professores."}), 400
    alunos_afetados, acrescimos = 0, 0
    for aluno in d["alunos"].values():
        if aluno.get("turma") == turma:
            novas = _dar_materias_da_turma(d, aluno, turma)
            if novas:
                alunos_afetados += 1
                acrescimos += len(novas)
    save(d)
    return jsonify({"ok": True, "materias": materias, "alunos_afetados": alunos_afetados, "acrescimos": acrescimos})

@app.route("/api/turmas/<turma>/desassociar-materia", methods=["POST"])
@papel_required("admin", "secretaria")
def desassociar_turma_materia(turma):
    d = load()
    turma = sanitize(turma)
    materia = sanitize(request.json.get("materia", ""))
    if turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    afetados = 0
    for aluno in d["alunos"].values():
        if aluno.get("turma") == turma and materia in aluno.get("materias", []):
            aluno["materias"].remove(materia)
            afetados += 1
    save(d)
    return jsonify({"ok": True, "afetados": afetados})

@app.route("/api/materias", methods=["POST"])
@papel_required("admin", "secretaria")
def add_materia():
    d = load()
    nome = sanitize(request.json.get("nome", ""))
    prof = sanitize(request.json.get("professor", "")) if request.json.get("professor") else ""
    curso = sanitize(request.json.get("curso", "")) if request.json.get("curso") else ""
    if not nome:
        return jsonify({"erro": "Nome da matéria é obrigatório."}), 400
    if prof and prof not in d["professores"]:
        return jsonify({"erro": "Professor não encontrado."}), 404
    if curso and curso not in d["cursos"]:
        return jsonify({"erro": "Curso não encontrado."}), 404
    # O nome é a chave da matéria e precisa ser único. Mesmo nome em outro curso é permitido:
    # a nova matéria recebe o curso entre parênteses, ex.: "Anatomia (Enfermagem)".
    chave = nome
    if chave in d["materias"]:
        existente = d["materias"][chave].get("curso", "")
        if not curso:
            return jsonify({"erro": "Já existe uma matéria com esse nome. Para cadastrar outra com o mesmo nome, escolha o curso dela."}), 400
        if existente == curso:
            return jsonify({"erro": "Já existe uma matéria com esse nome neste curso."}), 400
        chave = f"{nome} ({curso})"
        if chave in d["materias"]:
            return jsonify({"erro": "Já existe uma matéria com esse nome neste curso."}), 400
    if len(chave) > 100:
        return jsonify({"erro": "Nome da matéria muito longo."}), 400
    d["materias"][chave] = {"professor": prof, "curso": curso, "chamadas": {}, "notas": {}, "conteudos": {}}
    save(d)
    return jsonify({"ok": True, "nome": chave})

@app.route("/api/materias/<nome>", methods=["PUT"])
@papel_required("admin", "secretaria")
def renomear_materia(nome):
    """Troca o nome da matéria em TODOS os lugares onde ele é chave, numa única gravação:
    cadastro de matérias (com chamadas, notas e conteúdo, que vão junto), lista de matérias de cada
    aluno e atribuições."""
    d = load()
    nome = sanitize(nome)
    novo = sanitize((request.get_json(silent=True) or {}).get("novo", ""))
    if nome not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    if not novo:
        return jsonify({"erro": "Informe o novo nome da matéria."}), 400
    if novo == nome:
        return jsonify({"erro": "O novo nome é igual ao atual."}), 400
    if novo in d["materias"]:
        return jsonify({"erro": "Já existe uma matéria com esse nome."}), 400
    # mantém a posição da matéria no dicionário
    d["materias"] = {(novo if k == nome else k): v for k, v in d["materias"].items()}
    for a in d.get("atribuicoes", []):
        if a.get("materia") == nome:
            a["materia"] = novo
    qtd = 0
    for aluno in d["alunos"].values():
        lista = aluno.get("materias", [])
        if nome in lista:
            aluno["materias"] = [novo if m == nome else m for m in lista]
            if aluno["materias"].count(novo) > 1:   # já tinha uma entrada com o nome novo: não duplicar
                vistos = []
                aluno["materias"] = [m for m in aluno["materias"] if not (m in vistos or vistos.append(m))]
            qtd += 1
        for r in aluno.get("reposicoes") or []:
            if r.get("materia") == nome:
                r["materia"] = novo
    save(d)
    return jsonify({"ok": True, "materia": novo, "alunos": qtd})

@app.route("/api/materias/<nome>", methods=["DELETE"])
@papel_required("admin", "secretaria")
def del_materia(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    del d["materias"][nome]
    d["atribuicoes"] = [a for a in d.get("atribuicoes", []) if a.get("materia") != nome]
    for aluno in d["alunos"].values():
        if nome in aluno.get("materias", []):
            aluno["materias"].remove(nome)
        if aluno.get("reposicoes"):
            aluno["reposicoes"] = [r for r in aluno["reposicoes"] if r.get("materia") != nome]
            if not aluno["reposicoes"]:
                aluno.pop("reposicoes", None)
    save(d)
    return jsonify({"ok": True})

def _checar_professor_materia(d, nome):
    """Professor só mexe em matérias que leciona. Retorna uma resposta de erro ou None."""
    ud = _usuario_atual(d)
    if papel_do_usuario(ud) == "professor" and not turmas_permitidas(d, ud, nome):
        return jsonify({"erro": "Você não leciona esta matéria."}), 403
    return None

MAX_DATAS_CONTEUDO = 62

def _resolver_turma_conteudo(d, nome, turma_informada):
    """Turma do conteúdo lecionado. Sem turma informada, só aceita se houver uma única possível.
    Retorna (turma, None) ou (None, resposta_de_erro)."""
    ud = _usuario_atual(d)
    eh_prof = papel_do_usuario(ud) == "professor"
    permitidas = turmas_permitidas(d, ud, nome) if eh_prof else None
    turma = sanitize(turma_informada or "")
    if not turma:
        candidatas = permitidas if eh_prof else _turmas_da_materia(d, nome)
        if len(candidatas) != 1:
            return None, (jsonify({"erro": "Informe a turma."}), 400)
        turma = next(iter(candidatas))
    if turma not in d["turmas"]:
        return None, (jsonify({"erro": "Turma não encontrada."}), 404)
    if eh_prof and turma not in permitidas:
        return None, (jsonify({"erro": "Você não leciona esta matéria nesta turma."}), 403)
    return turma, None

@app.route("/api/materias/<nome>/conteudo", methods=["POST"])
@papel_required("admin", "professor")
def add_conteudo(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    negado = _checar_professor_materia(d, nome)
    if negado:
        return negado
    body = request.json or {}
    turma, erro = _resolver_turma_conteudo(d, nome, body.get("turma", ""))
    if erro:
        return erro
    # aceita "datas" (lista) ou "data" (uma só, formato antigo)
    entrada = body.get("datas")
    if entrada is None:
        entrada = [body.get("data", "")]
    if not isinstance(entrada, list) or not entrada:
        return jsonify({"erro": "Informe a data da aula."}), 400
    datas = []
    for x in entrada:
        x = sanitize(x)
        if not x:
            continue
        try:
            datetime.datetime.strptime(x, "%Y-%m-%d")
        except ValueError:
            return jsonify({"erro": f"Data inválida: {html.unescape(x)}."}), 400
        if x not in datas:
            datas.append(x)
    datas.sort()
    if not datas:
        return jsonify({"erro": "Informe a data da aula."}), 400
    if len(datas) > MAX_DATAS_CONTEUDO:
        return jsonify({"erro": f"Selecione no máximo {MAX_DATAS_CONTEUDO} datas por vez."}), 400
    conteudo = sanitize_long(body.get("conteudo", ""))
    if not conteudo:
        return jsonify({"erro": "Descreva o conteúdo lecionado."}), 400

    por_turma = d["materias"][nome].setdefault("conteudos", {}).setdefault(turma, {})
    for dt in datas:
        por_turma[dt] = conteudo
    save(d)
    return jsonify({"ok": True, "datas": len(datas), "turma": turma})

@app.route("/api/materias/<nome>/conteudo/<data>", methods=["DELETE"])
@papel_required("admin", "professor")
def del_conteudo(nome, data):
    d = load()
    nome = sanitize(nome)
    data = sanitize(data)
    if nome not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    negado = _checar_professor_materia(d, nome)
    if negado:
        return negado
    turma, erro = _resolver_turma_conteudo(d, nome, request.args.get("turma", ""))
    if erro:
        return erro
    ((d["materias"][nome].get("conteudos") or {}).get(turma) or {}).pop(data, None)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/atribuicoes", methods=["POST"])
@papel_required("admin", "secretaria")
def add_atribuicao():
    d = load()
    body = request.json or {}
    prof = sanitize(body.get("professor", ""))
    turma = sanitize(body.get("turma", ""))
    materia = sanitize(body.get("materia", ""))
    associar = body.get("associar_alunos", True) is not False
    if prof not in d["professores"]:
        return jsonify({"erro": "Professor não encontrado."}), 404
    if turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    if materia not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    atribs = d.setdefault("atribuicoes", [])
    for a in atribs:
        if a["turma"] == turma and a["materia"] == materia:
            if a["professor"] == prof:
                return jsonify({"erro": "Essa atribuição já existe."}), 400
            return jsonify({"erro": f"Esta turma já tem professor nesta matéria ({html.unescape(a['professor'])}). Remova a atribuição atual antes."}), 400
    atribs.append({"professor": prof, "turma": turma, "materia": materia})
    afetados = 0
    if associar:
        for aluno in d["alunos"].values():
            if aluno.get("turma") == turma and not aluno.get("temporario") and materia not in aluno.get("materias", []):
                aluno.setdefault("materias", []).append(materia)
                afetados += 1
    save(d)
    return jsonify({"ok": True, "afetados": afetados})

@app.route("/api/atribuicoes", methods=["DELETE"])
@papel_required("admin", "secretaria")
def del_atribuicao():
    d = load()
    body = request.json or {}
    prof = sanitize(body.get("professor", ""))
    turma = sanitize(body.get("turma", ""))
    materia = sanitize(body.get("materia", ""))
    atribs = d.get("atribuicoes", [])
    restantes = [a for a in atribs if not (a["professor"] == prof and a["turma"] == turma and a["materia"] == materia)]
    if len(restantes) == len(atribs):
        return jsonify({"erro": "Atribuição não encontrada."}), 404
    d["atribuicoes"] = restantes
    save(d)
    return jsonify({"ok": True})

@app.route("/api/usuarios", methods=["GET"])
@papel_required("admin")
def listar_usuarios():
    d = load()
    lista = [{"usuario": u, "nome": ud.get("nome", u), "papel": papel_do_usuario(ud),
              "professor": ud.get("professor", "")} for u, ud in d["usuarios"].items()]
    lista.sort(key=lambda x: (x["papel"], x["nome"].lower()))
    return jsonify({"usuarios": lista})

@app.route("/api/usuarios", methods=["POST"])
@papel_required("admin", "secretaria")
def criar_usuario():
    d = load()
    papel_atual = papel_do_usuario(_usuario_atual(d))
    body = request.json or {}
    usuario = str(body.get("usuario", "")).strip()
    nome = sanitize(body.get("nome", ""))
    senha = str(body.get("senha", ""))
    papel = body.get("papel", "")
    if papel not in PAPEIS:
        return jsonify({"erro": "Perfil inválido."}), 400
    if papel_atual == "secretaria" and papel != "professor":
        return jsonify({"erro": "Secretárias só podem criar acessos de professores."}), 403
    erro = _erro_login(d, usuario, senha)
    if erro:
        return jsonify({"erro": erro}), 400
    prof_nome = ""
    if papel == "professor":
        prof_nome = sanitize(body.get("professor", ""))
        if prof_nome not in d["professores"]:
            return jsonify({"erro": "Professor não encontrado."}), 404
        if any(u.get("papel") == "professor" and u.get("professor") == prof_nome for u in d["usuarios"].values()):
            return jsonify({"erro": "Este professor já possui acesso."}), 400
        nome = nome or prof_nome
    if not nome:
        return jsonify({"erro": "Nome é obrigatório."}), 400
    novo = {"usuario": usuario, "nome": nome, "papel": papel, "senha_hash": generate_password_hash(senha)}
    if prof_nome:
        novo["professor"] = prof_nome
    d["usuarios"][usuario] = novo
    save(d)
    return jsonify({"ok": True})

def _alvo_gerenciavel(d, usuario):
    """Retorna (alvo, erro). Secretária só gerencia professores."""
    alvo = d["usuarios"].get(usuario)
    if alvo is None:
        return None, (jsonify({"erro": "Usuário não encontrado."}), 404)
    papel_atual = papel_do_usuario(_usuario_atual(d))
    if papel_atual == "secretaria" and papel_do_usuario(alvo) != "professor":
        return None, (jsonify({"erro": "Você não tem permissão para gerenciar este usuário."}), 403)
    return alvo, None

@app.route("/api/usuarios/<usuario>", methods=["DELETE"])
@papel_required("admin", "secretaria")
def excluir_usuario(usuario):
    d = load()
    usuario = str(usuario).strip()
    alvo, erro = _alvo_gerenciavel(d, usuario)
    if erro:
        return erro
    if usuario == session.get("usuario"):
        return jsonify({"erro": "Você não pode excluir o próprio usuário."}), 400
    if usuario == "admin":
        return jsonify({"erro": "O usuário admin não pode ser excluído."}), 400
    del d["usuarios"][usuario]
    save(d)
    return jsonify({"ok": True})

@app.route("/api/usuarios/<usuario>/senha", methods=["POST"])
@papel_required("admin", "secretaria")
def redefinir_senha(usuario):
    d = load()
    usuario = str(usuario).strip()
    alvo, erro = _alvo_gerenciavel(d, usuario)
    if erro:
        return erro
    nova = str((request.json or {}).get("nova_senha", ""))
    if len(nova) < 6:
        return jsonify({"erro": "A nova senha deve ter pelo menos 6 caracteres."}), 400
    alvo["senha_hash"] = generate_password_hash(nova)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/trocar-senha", methods=["POST"])
@login_required
def trocar_senha():
    d = load()
    usuario = session.get("usuario")
    user_data = d.get("usuarios", {}).get(usuario)
    if not user_data:
        return jsonify({"erro": "Usuário não encontrado."}), 404

    body = request.json or {}
    senha_atual = body.get("senha_atual", "")
    nova_senha = body.get("nova_senha", "")

    if not check_password_hash(user_data["senha_hash"], senha_atual):
        return jsonify({"erro": "Senha atual incorreta."}), 400
    if len(nova_senha) < 6:
        return jsonify({"erro": "A nova senha deve ter pelo menos 6 caracteres."}), 400

    d["usuarios"][usuario]["senha_hash"] = generate_password_hash(nova_senha)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/logo", methods=["POST"])
@papel_required("admin")
def upload_logo():
    d = load()
    imagem = (request.json or {}).get("imagem", "")
    m = re.match(r"^data:(image/(?:png|jpeg|jpg));base64,([A-Za-z0-9+/=]+)$", imagem)
    if not m:
        return jsonify({"erro": "Envie uma imagem PNG ou JPG válida."}), 400
    mime, b64data = m.group(1), m.group(2)
    if len(b64data) > 3_000_000:
        return jsonify({"erro": "Imagem muito grande. Use um arquivo de até 2MB."}), 400
    try:
        PILImage.open(BytesIO(base64.b64decode(b64data))).verify()
    except Exception:
        return jsonify({"erro": "Não foi possível ler essa imagem."}), 400
    d.setdefault("config", {})
    d["config"]["logo_mime"] = mime
    d["config"]["logo_b64"] = b64data
    save(d)
    return jsonify({"ok": True})

@app.route("/api/logo", methods=["DELETE"])
@papel_required("admin")
def remover_logo():
    d = load()
    d.setdefault("config", {})
    d["config"].pop("logo_b64", None)
    d["config"].pop("logo_mime", None)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/turmas", methods=["POST"])
@papel_required("admin", "secretaria")
def add_turma():
    d = load()
    nome = sanitize(request.json.get("nome", ""))
    if not nome:
        return jsonify({"erro": "Nome da turma é obrigatório."}), 400
    if nome in d["turmas"]:
        return jsonify({"erro": "Turma já existe."}), 400
    curso = sanitize(request.json.get("curso", ""))
    if curso and curso not in d["cursos"]:
        return jsonify({"erro": "Curso não encontrado."}), 404
    d["turmas"][nome] = {"curso": curso} if curso else {}
    save(d)
    return jsonify({"ok": True})

@app.route("/api/turmas/<nome>/curso", methods=["POST"])
@papel_required("admin", "secretaria")
def turma_curso(nome):
    """Define (ou limpa) o curso da turma. Com curso na turma, a regra de reposição por curso deixa de depender de dedução."""
    d = load()
    nome = sanitize(nome)
    curso = sanitize((request.get_json(silent=True) or {}).get("curso", ""))
    if nome not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    if curso and curso not in d["cursos"]:
        return jsonify({"erro": "Curso não encontrado."}), 404
    if curso:
        d["turmas"][nome]["curso"] = curso
    else:
        d["turmas"][nome].pop("curso", None)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/turmas/<nome>", methods=["PUT"])
@papel_required("admin", "secretaria")
def renomear_turma(nome):
    """Troca o nome da turma em TODOS os lugares onde ele é chave, numa única gravação:
    lista de turmas, `turma` de cada aluno, atribuições e conteúdo lecionado (por matéria)."""
    d = load()
    nome = sanitize(nome)
    novo = sanitize((request.get_json(silent=True) or {}).get("novo", ""))
    if nome not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    if not novo:
        return jsonify({"erro": "Informe o novo nome da turma."}), 400
    if novo == nome:
        return jsonify({"erro": "O novo nome é igual ao atual."}), 400
    if novo in d["turmas"]:
        return jsonify({"erro": "Já existe uma turma com esse nome."}), 400
    # mantém a posição da turma no dicionário
    d["turmas"] = {(novo if k == nome else k): v for k, v in d["turmas"].items()}
    for a in d.get("atribuicoes", []):
        if a.get("turma") == nome:
            a["turma"] = novo
    for m in d["materias"].values():
        cont = m.get("conteudos")
        if cont and nome in cont:
            antigo = cont.pop(nome)
            cont[novo] = {**(cont.get(novo) or {}), **antigo}
    qtd = 0
    for aluno in d["alunos"].values():
        if aluno.get("turma") == nome:
            aluno["turma"] = novo
            qtd += 1
        for r in aluno.get("reposicoes") or []:
            if r.get("turma") == nome:
                r["turma"] = novo
    save(d)
    return jsonify({"ok": True, "turma": novo, "alunos": qtd})

@app.route("/api/turmas/<nome>", methods=["DELETE"])
@papel_required("admin", "secretaria")
def del_turma(nome):
    d = load()
    nome = sanitize(nome)
    if nome not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    del d["turmas"][nome]
    d["atribuicoes"] = [a for a in d.get("atribuicoes", []) if a.get("turma") != nome]
    for m in d["materias"].values():
        (m.get("conteudos") or {}).pop(nome, None)
    for aluno in d["alunos"].values():
        if aluno.get("turma") == nome:
            aluno["turma"] = ""
        for r in list(aluno.get("reposicoes") or []):
            if r.get("turma") == nome:
                _desfazer_reposicao(aluno, r)
    save(d)
    return jsonify({"ok": True})

@app.route("/api/alunos/<matricula>/turma", methods=["POST"])
@papel_required("admin", "secretaria")
def assoc_turma(matricula):
    d = load()
    matricula = sanitize(matricula)
    turma = sanitize(request.json.get("turma", ""))
    if matricula not in d["alunos"]:
        return jsonify({"erro": "Aluno não encontrado."}), 404
    if turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    mudou = turma != d["alunos"][matricula].get("turma", "")
    d["alunos"][matricula]["turma"] = turma
    _limpar_reposicoes_da_turma_principal(d["alunos"][matricula])
    novas = _dar_materias_da_turma(d, d["alunos"][matricula], turma) if mudou else []   # temporário: nada automático
    save(d)
    return jsonify({"ok": True, "materias_associadas": novas})

@app.route("/api/alunos/<matricula>/turma", methods=["DELETE"])
@papel_required("admin", "secretaria")
def desassoc_turma(matricula):
    d = load()
    matricula = sanitize(matricula)
    if matricula not in d["alunos"]:
        return jsonify({"erro": "Aluno não encontrado."}), 404
    d["alunos"][matricula]["turma"] = ""
    save(d)
    return jsonify({"ok": True})

@app.route("/api/chamada", methods=["POST"])
@papel_required("admin", "professor")
def salvar_chamada():
    d = load()
    ud = _usuario_atual(d)
    body = request.json or {}
    materia = sanitize(body.get("materia", ""))
    presencas = body.get("presencas", {})
    if materia not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    # aceita "datas" (lista) ou "data" (uma só, formato antigo)
    entrada = body.get("datas")
    if entrada is None:
        entrada = [body.get("data", "")]
    if not isinstance(entrada, list) or not isinstance(presencas, dict):
        return jsonify({"erro": "Dados inválidos."}), 400
    datas = []
    for x in entrada:
        x = sanitize(x)
        if not x:
            continue
        try:
            datetime.datetime.strptime(x, "%Y-%m-%d")
        except ValueError:
            return jsonify({"erro": f"Data inválida: {html.unescape(x)}."}), 400
        if x not in datas:
            datas.append(x)
    datas.sort()
    if not datas:
        return jsonify({"erro": "Informe a data da chamada."}), 400
    if len(datas) > MAX_DATAS_CONTEUDO:
        return jsonify({"erro": f"Selecione no máximo {MAX_DATAS_CONTEUDO} datas por vez."}), 400
    permitidas = None
    if papel_do_usuario(ud) == "professor":
        permitidas = turmas_permitidas(d, ud, materia)
        if not permitidas:
            return jsonify({"erro": "Você não leciona esta matéria."}), 403
    chamadas = d["materias"][materia].setdefault("chamadas", {})
    eventos = []
    for mat, presente in presencas.items():
        mat = sanitize(mat)
        aluno = d["alunos"].get(mat)
        if aluno is None:
            continue
        if permitidas is not None and (turma_na_materia(aluno, materia) not in permitidas
                                       or materia not in aluno.get("materias", [])):
            continue
        for data in datas:
            antes = chamadas.get(mat, {}).get(data)
            if antes is None or antes != bool(presente):
                dt = datetime.datetime.strptime(data, "%Y-%m-%d").strftime("%d/%m/%Y")
                eventos.append(("Chamada", materia, turma_na_materia(aluno, materia), aluno.get("nome", mat),
                                f"{dt}: {_fmt_pres(antes)} → {_fmt_pres(bool(presente))}"))
            chamadas.setdefault(mat, {})[data] = bool(presente)
    save(d)
    _registrar_historico(ud.get("usuario", ""), eventos)
    return jsonify({"ok": True, "datas": datas})

@app.route("/api/notas/converter-escala", methods=["POST"])
@papel_required("admin")
def converter_escala_notas():
    """Uso único: converte as notas antigas (0 a 10) para a escala atual (0 a 100), multiplicando por 10,
    ou dispensa a conversão. Recusa converter se alguma nota passar de 10."""
    d = load()
    cfg = d.setdefault("config", {})
    if cfg.get("escala_notas_resolvida"):
        return jsonify({"erro": "Esta conversão já foi feita (ou dispensada) e não pode ser repetida."}), 400
    acao = (request.json or {}).get("acao")
    if acao not in ("converter", "dispensar"):
        return jsonify({"erro": "Ação inválida."}), 400
    convertidas = 0
    if acao == "converter":
        r = _resumo_notas(d)
        if r["total"] == 0:
            return jsonify({"erro": "Não há notas lançadas para converter."}), 400
        if r["maximo"] > 10:
            return jsonify({"erro": "Há notas acima de 10, que não parecem estar na escala de 0 a 10. Nada foi alterado."}), 400
        for m in d["materias"].values():
            for reg in (m.get("notas") or {}).values():
                for av, v in list(reg.items()):
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        reg[av] = round(v * 10, 2)
                        convertidas += 1
    cfg["escala_notas_resolvida"] = acao
    save(d)
    return jsonify({"ok": True, "acao": acao, "convertidas": convertidas})

@app.route("/api/notas", methods=["POST"])
@papel_required("admin", "professor")
def salvar_notas():
    d = load()
    ud = _usuario_atual(d)
    body = request.json or {}
    materia = sanitize(body.get("materia", ""))
    if materia not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    input_notas = body.get("notas", {})
    if not isinstance(input_notas, dict):
        return jsonify({"erro": "Dados inválidos."}), 400
    permitidas = None
    if papel_do_usuario(ud) == "professor":
        permitidas = turmas_permitidas(d, ud, materia)
        if not permitidas:
            return jsonify({"erro": "Você não leciona esta matéria."}), 403
    mat_dados = d["materias"][materia]
    # Modo de cálculo (média aritmética ou soma de pontos) e valor máximo de cada avaliação
    calculo = body.get("calculo")
    if calculo is not None and calculo not in ("media", "soma"):
        return jsonify({"erro": "Modo de cálculo inválido."}), 400
    if calculo is None:
        calculo = calculo_da_materia(mat_dados)
    pesos = dict(mat_dados.get("pesos") or {})
    input_pesos = body.get("pesos") or {}
    if not isinstance(input_pesos, dict):
        return jsonify({"erro": "Dados inválidos."}), 400
    for av, v in input_pesos.items():
        av = sanitize(av)
        if not av or eh_recuperacao(av):
            continue
        try:
            n = float(str(v).replace(",", "."))
        except (ValueError, TypeError):
            continue
        if 0 < n <= NOTA_MAXIMA:
            pesos[av] = n
        elif calculo == "soma":
            return jsonify({"erro": f"O valor da avaliação “{av}” deve ser maior que 0 e no máximo {NOTA_MAXIMA}."}), 400
    # Mescla por aluno: alunos que não vieram na requisição (ex.: de outra turma) mantêm as notas.
    notas_materia = mat_dados.setdefault("notas", {})
    eventos = []
    for mat_aluno, evals in input_notas.items():
        mat_aluno = sanitize(mat_aluno)
        aluno = d["alunos"].get(mat_aluno)
        if aluno is None:
            continue
        if permitidas is not None and (turma_na_materia(aluno, materia) not in permitidas
                                       or materia not in aluno.get("materias", [])):
            continue
        if not isinstance(evals, dict):
            continue
        aluno_grades = {}
        for aval, val in evals.items():
            aval = sanitize(aval)
            if not aval:
                continue
            if eh_recuperacao(aval):
                aval = AVAL_RECUPERACAO   # a recuperação tem sempre o mesmo nome
            if val is None or val == "":
                continue
            try:
                n = float(str(val).replace(",", "."))
                if 0 <= n <= NOTA_MAXIMA:
                    aluno_grades[aval] = n
            except (ValueError, TypeError):
                pass
        antes = notas_materia.pop(mat_aluno, None) or {}
        eventos += _eventos_notas(d, materia, mat_aluno, antes, aluno_grades)
        if aluno_grades:
            notas_materia[mat_aluno] = aluno_grades
    if calculo == "soma":
        # Toda nota (menos a recuperação) precisa ter valor definido e não pode passar dele.
        for reg in notas_materia.values():
            for av, n in reg.items():
                if eh_recuperacao(av):
                    continue
                if av not in pesos:
                    return jsonify({"erro": f"Informe o valor da avaliação “{av}”."}), 400
                if n > pesos[av] + 1e-9:
                    return jsonify({"erro": f"Há nota maior que o valor da avaliação “{av}” ({pesos[av]:g})."}), 400
        mat_dados["calculo"] = "soma"
    else:
        mat_dados.pop("calculo", None)
    mat_dados["pesos"] = pesos
    save(d)
    _registrar_historico(ud.get("usuario", ""), eventos)   # depois do save: numa repetição por conflito, registra uma vez só
    return jsonify({"ok": True})

@app.route("/api/diario/pdf", methods=["GET"])
@papel_required("admin", "secretaria", "professor")
def gerar_diario_pdf_rota():
    d = load()
    turma = sanitize(request.args.get("turma", ""))
    materia = sanitize(request.args.get("materia", ""))
    instituicao = sanitize(request.args.get("instituicao", ""))
    curso = sanitize(request.args.get("curso", ""))

    if materia not in d["materias"]:
        return jsonify({"erro": "Matéria não encontrada."}), 404
    if not turma or turma not in d["turmas"]:
        return jsonify({"erro": "Turma não encontrada."}), 404
    ud = _usuario_atual(d)
    if papel_do_usuario(ud) == "professor" and turma not in turmas_permitidas(d, ud, materia):
        return jsonify({"erro": "Você não tem permissão para esta turma/matéria."}), 403

    alunos = [(mat, a) for mat, a in d["alunos"].items()
              if materia in a.get("materias", []) and turma_na_materia(a, materia) == turma]
    alunos.sort(key=lambda x: x[1]["nome"])

    mat_dados = d["materias"][materia]
    if not curso:
        curso = mat_dados.get("curso", "")
    chamadas = mat_dados.get("chamadas", {})
    notas = mat_dados.get("notas", {})
    conteudos = (mat_dados.get("conteudos") or {}).get(turma, {})
    ids_turma = {mat for mat, _ in alunos}
    datas_chamada = {data for k, reg in chamadas.items() if k in ids_turma for data in reg.keys()}
    datas = sorted(datas_chamada | set(conteudos.keys()))
    avals = avaliacoes_do_diario({k: v for k, v in notas.items() if k in ids_turma})  # só as notas desta turma
    ano = datetime.datetime.now().year

    logo_bytes = None
    logo_b64 = d.get("config", {}).get("logo_b64")
    if logo_b64:
        try:
            logo_bytes = base64.b64decode(logo_b64)
        except Exception:
            logo_bytes = None

    buf = gerar_diario_pdf(instituicao, curso, materia, professor_da_turma(d, turma, materia), turma, ano,
                           alunos, datas, chamadas, avals, notas, conteudos, logo_bytes,
                           calculo=calculo_da_materia(mat_dados), pesos=mat_dados.get("pesos") or {})
    nome_arquivo = f"Diario_{turma}_{materia}.pdf".replace(" ", "_")
    return send_file(buf, as_attachment=True, download_name=nome_arquivo, mimetype="application/pdf")

@app.route("/api/historico", methods=["GET"])
@papel_required("admin", "secretaria")
def ver_historico():
    """Últimas alterações de notas e chamadas (mais recentes primeiro). Filtros: materia, aluno (parte do nome)."""
    ph = "%s" if DATABASE_URL else "?"
    where, params = [], []
    materia = sanitize(request.args.get("materia", ""))
    aluno = sanitize(request.args.get("aluno", "")).lower()
    if materia:
        where.append(f"materia = {ph}")
        params.append(materia)
    if aluno:
        where.append(f"LOWER(aluno) LIKE {ph}")
        params.append("%" + aluno.replace("%", "").replace("_", "") + "%")
    try:
        limite = max(1, min(int(request.args.get("limite", 200)), 1000))
    except ValueError:
        limite = 200
    sql = "SELECT quando, usuario, tipo, materia, turma, aluno, detalhe FROM historico_alteracoes"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY id DESC LIMIT {limite}"
    conn = get_conn()
    c = conn.cursor()
    try:
        c.execute(sql, params)
        rows = c.fetchall()
    finally:
        c.close()
        conn.close()
    campos = ("quando", "usuario", "tipo", "materia", "turma", "aluno", "detalhe")
    return jsonify({"itens": [dict(zip(campos, r)) for r in rows]})

@app.route("/api/backup", methods=["GET"])
@papel_required("admin", "secretaria")
def exportar_backup():
    d = load()
    ud = _usuario_atual(d)
    d.setdefault("config", {})["ultimo_backup"] = {"em": _agora_br().isoformat(timespec="minutes"),
                                                    "usuario": ud.get("usuario", "")}
    save(d)   # lembra quando o último backup foi baixado (alimenta o aviso na tela)
    if papel_do_usuario(ud) != "admin":
        # a secretária recebe o backup sem os logins (hashes de senha): ela não precisa deles
        d = {k: v for k, v in d.items() if k != "usuarios"}
    conteudo = json.dumps(d, ensure_ascii=False, indent=2)
    buf = BytesIO(conteudo.encode("utf-8"))
    nome_arquivo = f"backup_escola_{datetime.datetime.now().strftime('%Y-%m-%d_%H%M')}.json"
    return send_file(buf, as_attachment=True, download_name=nome_arquivo, mimetype="application/json")

def _num_valido(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= NOTA_MAXIMA

def _san_arvore(x):
    """Reaplica a limpeza (escape de HTML) em tudo que vem do arquivo: um backup adulterado não pode
    injetar código nas telas. É idempotente: dados já limpos não mudam."""
    if isinstance(x, dict):
        return {sanitize(k): _san_arvore(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_san_arvore(v) for v in x]
    if isinstance(x, str):
        return sanitize_long(x)
    return x

def _normalizar_backup(bruto):
    """Confere a estrutura do arquivo, limpa os textos e completa campos que faltam.
    Retorna (dados, None) ou (None, mensagem_de_erro). Só considera os campos conhecidos do sistema."""
    nome_ok = lambda t: html.unescape(str(t))
    d = {}
    for k in ("alunos", "materias", "turmas", "cursos", "professores"):
        v = bruto.get(k, {})
        if not isinstance(v, dict):
            return None, f"O campo “{k}” do arquivo está em formato inválido."
        d[k] = _san_arvore(v)
    atrib = bruto.get("atribuicoes", [])
    if not isinstance(atrib, list):
        return None, "O campo “atribuicoes” do arquivo está em formato inválido."
    d["atribuicoes"] = []
    for a in _san_arvore(atrib):
        if not (isinstance(a, dict) and all(isinstance(a.get(c), str) and a.get(c) for c in ("professor", "turma", "materia"))):
            return None, "Há uma atribuição inválida no arquivo."
        d["atribuicoes"].append({"professor": a["professor"], "turma": a["turma"], "materia": a["materia"]})

    for t, tv in d["turmas"].items():
        if not isinstance(tv, dict) or not isinstance(tv.get("curso", ""), str):
            return None, f"Turma “{nome_ok(t)}” com dados inválidos."
    for mat, a in d["alunos"].items():
        if not isinstance(a, dict) or not isinstance(a.get("nome"), str) or not a["nome"]:
            return None, "Há um aluno com dados inválidos no arquivo."
        if not isinstance(a.setdefault("turma", ""), str):
            return None, f"Aluno “{nome_ok(a['nome'])}”: turma inválida."
        mats = a.setdefault("materias", [])
        if not isinstance(mats, list) or not all(isinstance(m, str) for m in mats):
            return None, f"Aluno “{nome_ok(a['nome'])}”: lista de matérias inválida."
        if a.get("temporario") is not True:
            a.pop("temporario", None)
        reps = a.get("reposicoes")
        if reps is not None:
            if not isinstance(reps, list) or not all(isinstance(r, dict) and isinstance(r.get("turma"), str)
                                                     and isinstance(r.get("materia"), str) for r in reps):
                return None, f"Aluno “{nome_ok(a['nome'])}”: reposições inválidas."
            if not reps:
                a.pop("reposicoes")

    for nome, m in d["materias"].items():
        if not isinstance(m, dict):
            return None, f"Matéria “{nome_ok(nome)}” com dados inválidos."
        for campo in ("chamadas", "notas", "conteudos", "pesos"):
            if not isinstance(m.setdefault(campo, {}), dict):
                return None, f"Matéria “{nome_ok(nome)}”: campo “{campo}” inválido."
        for campo in ("curso", "professor"):
            if not isinstance(m.setdefault(campo, ""), str):
                return None, f"Matéria “{nome_ok(nome)}”: campo “{campo}” inválido."
        for al, regs in m["chamadas"].items():
            if not isinstance(regs, dict) or not all(isinstance(v, bool) for v in regs.values()):
                return None, f"Matéria “{nome_ok(nome)}”: chamadas inválidas."
        for al, regs in m["notas"].items():
            if not isinstance(regs, dict) or not all(_num_valido(v) for v in regs.values()):
                return None, f"Matéria “{nome_ok(nome)}”: há nota inválida (fora de 0 a {NOTA_MAXIMA} ou não numérica)."
        for t, regs in m["conteudos"].items():
            if not isinstance(regs, (dict, str)):
                return None, f"Matéria “{nome_ok(nome)}”: conteúdos inválidos."
        m["pesos"] = {av: p for av, p in m["pesos"].items()
                      if isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p) and 0 < p <= NOTA_MAXIMA}
        if m.get("calculo") != "soma":
            m.pop("calculo", None)
        if not m["pesos"]:
            m.pop("pesos")
    return d, None

def _config_valida(cfg):
    """Só aceita no `config` o que o sistema usa, com o mesmo rigor do envio do logotipo."""
    out = {}
    if not isinstance(cfg, dict):
        return out
    mime, b64 = cfg.get("logo_mime"), cfg.get("logo_b64")
    if (isinstance(mime, str) and re.fullmatch(r"image/(?:png|jpeg|jpg)", mime)
            and isinstance(b64, str) and re.fullmatch(r"[A-Za-z0-9+/=]+", b64) and len(b64) <= 3_000_000):
        out["logo_mime"], out["logo_b64"] = mime, b64
    if cfg.get("escala_notas_resolvida") in ("converter", "dispensar"):
        out["escala_notas_resolvida"] = cfg["escala_notas_resolvida"]
    return out

def _usuarios_validos(u):
    """Logins de um arquivo de backup: estrutura correta e pelo menos um administrador."""
    if not isinstance(u, dict) or not u:
        return False
    for login, x in u.items():
        if not (isinstance(x, dict) and isinstance(login, str) and USUARIO_RE.match(login)
                and isinstance(x.get("senha_hash"), str) and x.get("papel") in PAPEIS):
            return False
    return any(x.get("papel") == "admin" for x in u.values())

def _aplicar_restauracao(atual, novo_dados, papel):
    """Grava `novo_dados` guardando antes o estado atual (para poder desfazer).
    Os logins atuais SEMPRE permanecem; a secretária também não altera o logotipo."""
    _guardar_copia(atual, session.get("usuario", ""))
    novo_dados.setdefault("usuarios", atual.get("usuarios", {}))
    if papel != "admin":
        novo_dados["config"] = atual.get("config", {})
    ub = (atual.get("config") or {}).get("ultimo_backup")
    if ub:   # o aviso de backup não deve voltar ao "nunca" por causa de uma restauração
        novo_dados.setdefault("config", {})["ultimo_backup"] = ub
    save(novo_dados)

@app.route("/api/backup/restaurar", methods=["POST"])
@papel_required("admin", "secretaria")
def restaurar_backup():
    body = request.get_json(silent=True) or {}
    novo = body.get("dados")
    if not isinstance(novo, dict):
        return jsonify({"erro": "Arquivo inválido."}), 400

    chaves_esperadas = ("alunos", "materias", "turmas")
    if not all(isinstance(novo.get(k), dict) for k in chaves_esperadas):
        return jsonify({"erro": "Esse arquivo não parece ser um backup válido deste sistema."}), 400

    limpo, erro = _normalizar_backup(novo)
    if erro:
        return jsonify({"erro": erro + " Nada foi alterado."}), 400
    limpo["config"] = _config_valida(novo.get("config"))

    atual = load()
    papel = papel_do_usuario(_usuario_atual(atual))
    if papel == "admin" and _usuarios_validos(novo.get("usuarios")):
        limpo["usuarios"] = novo["usuarios"]   # só o admin restaura logins, e só se o arquivo estiver íntegro
    try:
        _aplicar_restauracao(atual, limpo, papel)
    except ConflitoDeVersao:
        raise
    except Exception:
        app.logger.exception("Falha ao restaurar backup")
        return jsonify({"erro": "Não foi possível guardar a cópia de segurança; a restauração foi cancelada. Nada foi alterado."}), 500
    return jsonify({"ok": True})

@app.route("/api/backup/desfazer", methods=["POST"])
@papel_required("admin", "secretaria")
def desfazer_restauracao():
    """Volta ao estado que existia antes da última restauração (os logins atuais permanecem)."""
    copia = _ultima_copia(com_conteudo=True)
    if not copia:
        return jsonify({"erro": "Não há restauração para desfazer."}), 404
    limpo, erro = _normalizar_backup(copia["conteudo"])
    if erro:
        return jsonify({"erro": "A cópia guardada não pôde ser lida: " + erro}), 500
    limpo["config"] = _config_valida(copia["conteudo"].get("config"))
    atual = load()
    papel = papel_do_usuario(_usuario_atual(atual))
    _aplicar_restauracao(atual, limpo, papel)   # guarda o estado de agora: dá para "refazer"
    _apagar_copia(copia["id"])
    return jsonify({"ok": True})

def _iniciar_banco():
    """Prepara o banco na partida. Tenta algumas vezes e, se não der, o sistema sobe mesmo assim (registrando o erro)
    em vez de ficar travado sem abrir a porta; as telas voltam a funcionar quando o banco responder."""
    for tentativa in range(1, 4):
        try:
            init_db()
            return
        except Exception:
            app.logger.exception(f"Falha ao preparar o banco (tentativa {tentativa}/3)")
            time.sleep(3)
    print("AVISO: o banco não respondeu na partida; o sistema subiu sem confirmar as tabelas.")

_iniciar_banco()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=False, port=port)
