"""Diário de Classe em PDF (A4 paisagem), no layout do modelo da escola.

Frente: 25 alunos por folha, 33 colunas de datas, 6 de avaliações, Média e Faltas.
Verso: lançamento da matéria lecionada, observações e resumo.
Também guarda a REGRA DE NOTAS (fonte única, usada pelo servidor e espelhada na tela).
"""
import html
import unicodedata
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

# Cada dia de aula vale 4 horas-aula: vale para "Aulas dadas" e para as faltas.
AULAS_POR_DIA = 4

# --- Regra de notas da escola ------------------------------------------------
# Notas de 0 a 100; a média mínima para aprovação é 60.
# Média abaixo de 60 leva à recuperação; na recuperação a média passa a ser apenas a nota dela.
NOTA_MAXIMA = 100
MEDIA_APROVACAO = 60
FREQUENCIA_MINIMA = 75   # % de presença de referência: só ALERTA, não reprova
AVAL_RECUPERACAO = "Recuperação"   # nome reservado da avaliação de recuperação


def _sem_acento(txt):
    t = unicodedata.normalize("NFKD", html.unescape(str(txt)))
    return "".join(c for c in t if not unicodedata.combining(c)).strip().lower()


def eh_recuperacao(nome):
    """True para a avaliação de recuperação (aceita 'recuperacao' e 'rec', com ou sem acento)."""
    return _sem_acento(nome) in ("recuperacao", "rec")


def _arred2(x):
    """Arredonda para 2 casas (meio para cima). A tela faz igual, para mostrarem a mesma média."""
    return float(Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _soma(valores):
    """Soma simples, na ordem; igual à da tela (o sum() do Python usa outra técnica e pode divergir)."""
    total = 0.0
    for v in valores:
        total += v
    return total


def _numeros(valores):
    return [v for v in valores if isinstance(v, (int, float)) and not isinstance(v, bool)]


def valor_da_avaliacao(notas_aluno, av):
    """Nota do aluno na avaliação; a recuperação é achada por qualquer grafia aceita."""
    if av == AVAL_RECUPERACAO:
        v = _numeros([x for k, x in notas_aluno.items() if eh_recuperacao(k)])
        return v[0] if v else None
    v = notas_aluno.get(av)
    return v if _numeros([v]) else None


def avaliacoes_do_diario(notas, maximo=6):
    """Colunas de avaliação do Diário: as regulares em ordem alfabética e, se houver,
    a recuperação por último; no máximo `maximo` colunas no total."""
    chaves = {av for reg in notas.values() for av in reg}
    regulares = sorted(av for av in chaves if not eh_recuperacao(av))
    tem_rec = any(eh_recuperacao(av) for av in chaves)
    if tem_rec:
        return regulares[:maximo - 1] + [AVAL_RECUPERACAO]
    return regulares[:maximo]


def rotulo_avaliacao(av, pesos=None):
    if av == AVAL_RECUPERACAO:
        return "REC"
    p = (pesos or {}).get(av)
    if isinstance(p, (int, float)) and not isinstance(p, bool):
        return f"{html.unescape(str(av))} ({_fmt_nota(p)})"
    return av


CALCULO_MEDIA = "media"   # média aritmética (padrão)
CALCULO_SOMA = "soma"     # soma de pontos: cada avaliação tem valor máximo e o resultado é a soma


def calculo_da_materia(materia):
    """'soma' ou 'media' (padrão) para o dict de uma matéria."""
    return CALCULO_SOMA if (materia or {}).get("calculo") == CALCULO_SOMA else CALCULO_MEDIA


def calcular_situacao(notas_aluno, calculo=CALCULO_MEDIA):
    """Aplica a regra da escola às notas de um aluno numa matéria.

    calculo='media': resultado = média aritmética das avaliações.
    calculo='soma' : resultado = soma das notas (cada avaliação vale até o seu máximo em pontos).

    Retorna dict: media (a que vale: a das avaliações, ou a da recuperação quando houve),
    media_avaliacoes, recuperacao (nota ou None), por_recuperacao (bool) e situacao:
    'sem_notas' | 'aprovado' | 'recuperacao' (média < 60, ainda sem nota de recuperação) | 'reprovado'.
    """
    regulares = _numeros([v for k, v in notas_aluno.items() if not eh_recuperacao(k)])
    rec = valor_da_avaliacao(notas_aluno, AVAL_RECUPERACAO)
    if not regulares:
        return {"media": None, "media_avaliacoes": None, "recuperacao": rec,
                "por_recuperacao": False, "situacao": "sem_notas"}
    if calculo == CALCULO_SOMA:
        media_av = _arred2(_soma(regulares))
    else:
        media_av = _arred2(_soma(regulares) / len(regulares))
    if media_av >= MEDIA_APROVACAO:
        return {"media": media_av, "media_avaliacoes": media_av, "recuperacao": rec,
                "por_recuperacao": False, "situacao": "aprovado"}
    if rec is None:
        return {"media": media_av, "media_avaliacoes": media_av, "recuperacao": None,
                "por_recuperacao": False, "situacao": "recuperacao"}
    rec = _arred2(rec)
    return {"media": rec, "media_avaliacoes": media_av, "recuperacao": rec,
            "por_recuperacao": True,
            "situacao": "aprovado" if rec >= MEDIA_APROVACAO else "reprovado"}


# --- Desenho do Diário (layout do modelo da escola) --------------------------
PW, PH = landscape(A4)
VERMELHO = colors.HexColor("#D40000")
PRETO = colors.black
FN, FB = "Helvetica", "Helvetica-Bold"

# ---- medidas do modelo (larguras em pontos, proporcionais às colunas da planilha) ----
LINHAS_POR_FOLHA = 28   # alunos por folha (2 folhas = 56 alunos; acima disso, mais folhas)
N_DATAS = 40            # colunas de datas por folha (acima disso, nova folha de datas)
N_AVAL = 6            # colunas AM..AR
W_NUM, W_NOME, W_DATA, W_NUM2, W_AVAL, W_MEDIA, W_FALTAS = 20, 178, 9.5, 12, 20, 23.5, 24.5
LARG = W_NUM + W_NOME + N_DATAS * W_DATA + W_NUM2 + N_AVAL * W_AVAL + W_MEDIA + W_FALTAS   # ~758
U = N_DATAS * W_DATA / 33   # 'coluna do modelo': as caixas do cabeçalho mantêm a proporção do original
X0 = (PW - LARG) / 2
# Faixa do topo: com logotipo ela cresce (o logotipo pode ter até LOGO_MAX_H x LOGO_MAX_W pt).
LOGO_MAX_H, LOGO_MAX_W = 64.0, 270.0
TOPO_SEM_LOGO, TOPO_COM_LOGO = 56, 92
H_TIT, H7, H8, H9, H10, H11, H_LIN = 24, 15, 17.2, 18.8, 18, 16.5, 13

MESES = ["JAN", "FEV", "MAR", "ABR", "MAI", "JUN", "JUL", "AGO", "SET", "OUT", "NOV", "DEZ"]


def _t(v):
    return html.unescape(str(v)) if v is not None else ""


def _fit(c, txt, fonte, tam, larg, minimo=5.0):
    """Reduz a fonte até caber; se ainda não couber, corta com reticências."""
    while tam > minimo and stringWidth(txt, fonte, tam) > larg:
        tam -= 0.25
    while txt and stringWidth(txt, fonte, tam) > larg:
        txt = txt[:-2].rstrip() + "…" if len(txt) > 2 else ""
    return txt, tam


def _txt(c, x, y, txt, fonte=FN, tam=7, cor=PRETO, alinh="l", larg=None):
    c.setFillColor(cor)
    if larg:
        txt, tam = _fit(c, txt, fonte, tam, larg)
    c.setFont(fonte, tam)
    if alinh == "c":
        c.drawCentredString(x, y, txt)
    elif alinh == "r":
        c.drawRightString(x, y, txt)
    else:
        c.drawString(x, y, txt)


def _rot(c, cx, cy, txt, fonte=FB, tam=6.5, larg=None):
    """Texto girado 90° (de baixo para cima), centralizado em (cx, cy)."""
    c.saveState()
    c.translate(cx, cy)
    c.rotate(90)
    if larg:
        txt, tam = _fit(c, txt, fonte, tam, larg)
    c.setFont(fonte, tam)
    c.setFillColor(PRETO)
    c.drawCentredString(0, -tam * 0.35, txt)
    c.restoreState()


def _ret(c, x, y_topo, w, h, esp=0.4):
    c.setLineWidth(esp)
    c.setStrokeColor(PRETO)
    c.rect(x, y_topo - h, w, h, stroke=1, fill=0)


def _fmt_nota(v):
    if v is None:
        return ""
    return f"{v:.0f}" if abs(v - round(v)) < 1e-9 else f"{v:.1f}".replace(".", ",")


def _blocos_de_datas(datas):
    return [datas[i:i + N_DATAS] for i in range(0, len(datas), N_DATAS)] or [[]]


def _frente(c, cab, grupo_ini, bloco, ultimo_bloco, alunos, chamadas, avals, notas, datas_total, continuacao,
            calculo=CALCULO_MEDIA, pesos=None):
    instituicao, curso, materia, professor, turma, ano, logo = cab
    xs_nome = X0 + W_NUM
    xs_data = xs_nome + W_NOME
    xs_num2 = xs_data + N_DATAS * W_DATA
    xs_aval = xs_num2 + W_NUM2
    xs_media = xs_aval + N_AVAL * W_AVAL
    xs_falt = xs_media + W_MEDIA
    x_fim = X0 + LARG
    y_tit = PH - (TOPO_COM_LOGO if logo else TOPO_SEM_LOGO)
    y7 = y_tit - H_TIT
    y8 = y7 - H7
    y9 = y8 - H8
    y10 = y9 - H9
    y11 = y10 - H10
    y_lin0 = y11 - H11
    y_fim = y_lin0 - LINHAS_POR_FOLHA * H_LIN

    # faixa de timbre (logotipo), como a faixa em branco acima do cabeçalho do modelo
    if logo:
        try:
            ir = ImageReader(BytesIO(logo))
            iw, ih = ir.getSize()
            esc = min(LOGO_MAX_H / ih, LOGO_MAX_W / iw)
            lw, lh = iw * esc, ih * esc
            c.drawImage(ir, PW / 2 - lw / 2, y_tit + 8 + (LOGO_MAX_H - lh) / 2, width=lw, height=lh, mask="auto")
        except Exception:
            pass                                       # logotipo ilegível: imprime sem ele

    # --- quadro externo e divisões do cabeçalho ---
    _ret(c, X0, y_tit, LARG, y_tit - y_fim, 0.9)
    c.setLineWidth(0.5)
    c.line(X0, y7, xs_num2, y7)                       # sob o título (lado esquerdo)
    c.line(X0, y8, xs_num2, y8)                       # sob DISCIPLINA/PROF
    c.line(xs_data, y9, xs_num2, y9)                  # sob curso/turma/ano
    c.line(xs_data, y10, xs_num2, y10)                # sob "anotações"
    c.line(X0, y11, x_fim, y11)                       # sob os meses
    c.line(X0, y_lin0, x_fim, y_lin0)                 # sob os dias
    c.line(xs_nome, y8, xs_nome, y_fim)               # Nº | aluno
    c.line(xs_data, y8, xs_data, y_fim)               # aluno | datas
    c.line(xs_num2, y_tit, xs_num2, y_fim)            # fim das datas
    c.line(xs_aval, y_tit, xs_aval, y_fim)            # Nº2 | avaliações
    c.line(xs_media, y_tit, xs_media, y_fim)          # avaliações | média
    c.line(xs_falt, y7, xs_falt, y_fim)               # média | faltas
    c.line(xs_num2, y7, xs_media, y7)                 # base de "AVALIAÇÕES"
    c.line(xs_media, y8, x_fim, y8)                   # base de "RESULTADO FINAL"

    # --- título ---
    _txt(c, X0 + 3, y_tit - 16, "NOME DA U.E.", FB, 9.5, VERMELHO)
    xi = X0 + 3 + stringWidth("NOME DA U.E.", FB, 9.5) + 12
    _txt(c, xi, y_tit - 16, _t(instituicao), FB, 8.5, larg=130)
    c.saveState()
    c.setFont(FB, 9)
    t = c.beginText(X0 + 215, y_tit - 16)
    t.setCharSpace(3.2)
    t.setFont(FB, 9)
    t.textOut("DIÁRIO DE CLASSE" + (" (CONT.)" if continuacao else ""))
    c.drawText(t)
    c.restoreState()
    _txt(c, (xs_aval + xs_media) / 2 + 0, y_tit - 15, "AVALIAÇÕES", FB, 8.5, alinh="c")
    c.line(xs_num2, y_tit - 0, xs_num2, y_tit)
    # resultado final
    for i, linha in enumerate(["RESULTADO", "FINAL"]):
        _txt(c, (xs_media + x_fim) / 2, y_tit - 14 - i * 8.6, linha, FB, 6, alinh="c")

    # --- linha 7: disciplina e professor ---
    _txt(c, X0 + 3, y7 - 10.5, "DISCIPLINA:", FN, 6.2)
    xd = X0 + 3 + stringWidth("DISCIPLINA:", FN, 6.2) + 4
    _txt(c, xd, y7 - 10.5, _t(materia), FB, 7.5, larg=xs_data + 7 * U - xd - 4)
    xp = xs_data + 7 * U
    c.line(xp, y7, xp, y8)
    c.line(xp + 5 * U, y7, xp + 5 * U, y8)
    _txt(c, xp + 2.5 * U, y7 - 10.5, "PROF (A):", FN, 6.2, alinh="c")
    _txt(c, xp + 5 * U + 4, y7 - 10.5, _t(professor), FB, 7.5, larg=xs_num2 - xp - 5 * U - 8)

    # --- linhas 8 a 10 ---
    _txt(c, X0 + W_NUM / 2, (y8 + y11) / 2 - 2, "Nº", FN, 5.5, alinh="c")
    _txt(c, xs_data + 3, y8 - 11, _t(curso).upper(), FB, 6, VERMELHO, larg=12 * U - 4)
    _txt(c, xs_data + 12 * U + 17 * U / 2, y8 - 11, "TURMA: " + _t(turma), FN, 6.5, alinh="c", larg=17 * U - 6)
    _txt(c, xs_num2 - 3, y8 - 11, f"ANO:{ano}", FB, 6.5, alinh="r")
    _txt(c, (xs_data + xs_num2) / 2, y9 - 12, "ANOTAÇÕES DA FREQUÊNCIA ÀS AULAS DADAS", FB, 6, alinh="c")

    # --- meses e dias ---
    _txt(c, xs_data - 3, y10 - 12, "MESES:", FN, 6, alinh="r")
    i = 0
    while i < len(bloco):
        mes = bloco[i][5:7]
        j = i
        while j < len(bloco) and bloco[j][5:7] == mes:
            j += 1
        seg = (j - i) * W_DATA
        nome = MESES[int(mes) - 1]
        if i > 0:
            c.line(xs_data + i * W_DATA, y10, xs_data + i * W_DATA, y11)
        _txt(c, xs_data + i * W_DATA + seg / 2, y10 - 11.5, nome, FB, 6, alinh="c", larg=seg - 2)
        i = j
    for k in range(N_DATAS):
        x = xs_data + k * W_DATA
        c.setLineWidth(0.3)
        c.line(x, y11, x, y_fim)
        if k < len(bloco):
            _txt(c, x + W_DATA / 2, y11 - 10.5, bloco[k][8:10], FN, 5.4, alinh="c")
    _txt(c, xs_nome + W_NOME / 2, y11 - 10.5, "TURMA:", FB, 7.5, VERMELHO, alinh="c")

    # --- cabeçalho vertical: Nº2, avaliações, média, faltas ---
    _txt(c, xs_num2 + W_NUM2 / 2, y10 + 4, "Nº", FN, 5.5, alinh="c")
    for k in range(N_AVAL):
        x = xs_aval + k * W_AVAL
        if k > 0:
            c.line(x, y7, x, y11)
        if ultimo_bloco and k < len(avals):
            _rot(c, x + W_AVAL / 2, (y7 + y11) / 2, rotulo_avaliacao(avals[k], pesos if calculo == CALCULO_SOMA else None), FB, 6.5, larg=y7 - y11 - 6)
    _rot(c, xs_media + W_MEDIA / 2, (y8 + y11) / 2, ("TOTAL" if calculo == CALCULO_SOMA else "MÉDIA"), FB, 6.5, larg=y8 - y11 - 4)
    _rot(c, xs_falt + W_FALTAS / 2, (y8 + y11) / 2, "FALTAS", FB, 6.5, larg=y8 - y11 - 4)

    # --- linhas dos alunos ---
    for r in range(LINHAS_POR_FOLHA):
        y_topo = y_lin0 - r * H_LIN
        y_txt = y_topo - H_LIN + 4
        n = grupo_ini + r + 1
        c.setLineWidth(0.4)
        c.line(X0, y_topo - H_LIN, x_fim, y_topo - H_LIN)
        _txt(c, X0 + W_NUM / 2, y_txt, f"{n:02d}", FB, 6.5, alinh="c")
        _txt(c, xs_num2 + W_NUM2 / 2, y_txt, f"{n:02d}", FB, 6.5, alinh="c")
        idx = grupo_ini + r
        if idx >= len(alunos):
            continue
        mat, a = alunos[idx]
        _txt(c, xs_nome + 3, y_txt, _t(a["nome"]), FN, 7.2, larg=W_NOME - 6)
        ch = chamadas.get(mat, {})
        for k, dt in enumerate(bloco):
            p = ch.get(dt)
            if p is not None:
                _txt(c, xs_data + k * W_DATA + W_DATA / 2, y_txt, "P" if p else "F", FB if not p else FN, 6.3, alinh="c")
        if ultimo_bloco:
            na = notas.get(mat, {})
            for k, av in enumerate(avals[:N_AVAL]):
                _txt(c, xs_aval + k * W_AVAL + W_AVAL / 2, y_txt, _fmt_nota(valor_da_avaliacao(na, av)), FN, 6.8, alinh="c", larg=W_AVAL - 2)
            m = calcular_situacao(na, calculo)["media"]
            if m is not None:
                _txt(c, xs_media + W_MEDIA / 2, y_txt, f"{m:.2f}".replace(".", ","), FB, 7, alinh="c")
            faltas = AULAS_POR_DIA * sum(1 for d in datas_total if ch.get(d) is False)
            _txt(c, xs_falt + W_FALTAS / 2, y_txt, str(faltas), FN, 7, alinh="c")
    # verticais das avaliações nas linhas
    for k in range(1, N_AVAL):
        c.setLineWidth(0.3)
        c.line(xs_aval + k * W_AVAL, y11, xs_aval + k * W_AVAL, y_fim)
    c.showPage()


def _quebrar(txt, larg, fonte=FN, tam=6.4):
    """Quebra o texto em linhas que cabem em `larg`; palavra maior que a linha é cortada (nada se perde)."""
    linhas, atual = [], ""
    for p in txt.split():
        while stringWidth(p, fonte, tam) > larg:
            n = len(p)
            while n > 1 and stringWidth(p[:n], fonte, tam) > larg:
                n -= 1
            if atual:
                linhas.append(atual)
                atual = ""
            linhas.append(p[:n])
            p = p[n:]
        tent = (atual + " " + p).strip()
        if stringWidth(tent, fonte, tam) <= larg:
            atual = tent
        else:
            linhas.append(atual)
            atual = p
    if atual:
        linhas.append(atual)
    return linhas


N_LINHAS_VERSO = 36   # linhas por coluna; o verso tem 2 colunas


def _verso_pagina(c, professor, trecho, n_dias, continuacao, calculo=CALCULO_MEDIA):
    """Uma folha do verso. `trecho` = [(data, texto_da_linha, primeira_linha_da_entrada)]."""
    k = 72 / 70.0      # medidas tiradas do modelo (px a 70 dpi -> pt)
    X = lambda px: px * k
    Y = lambda px: PH - px * k
    # bloco esquerdo: lançamento da matéria
    xL0, xL1 = X(16), X(546)
    yT, yB = Y(33), Y(525)
    _ret(c, xL0, yT, xL1 - xL0, yT - yB, 0.9)
    y_h = Y(57)
    y_rows0 = Y(80)
    c.setLineWidth(0.5)
    c.line(xL0, y_h, xL1, y_h)
    c.line(xL0, y_rows0, xL1, y_rows0)
    xs = [X(16), X(30), X(45), X(281), X(295), X(310), X(546)]
    for xx in xs[1:-1]:
        c.line(xx, y_h, xx, yB)
    titulo = "LANÇAMENTO DA MATÉRIA LECIONADA" + (" (CONT.)" if continuacao else "")
    espaco = 2.6
    larg_titulo = stringWidth(titulo, FB, 9) + espaco * (len(titulo) - 1)
    c.saveState()
    t = c.beginText((xL0 + xL1) / 2 - larg_titulo / 2, yT - 17)
    t.setFont(FB, 9)
    t.setCharSpace(espaco)
    t.textOut(titulo)
    c.drawText(t)
    c.restoreState()
    for xa, nome in ((xs[0], "Dia"), (xs[1], "Mês"), (xs[3], "Dia"), (xs[4], "Mês")):
        _rot(c, xa + X(7.5), (y_h + y_rows0) / 2, nome, FB, 5.8)
    h_lin = (y_rows0 - yB) / N_LINHAS_VERSO
    for r in range(1, N_LINHAS_VERSO):
        c.setLineWidth(0.3)
        c.line(xL0, y_rows0 - r * h_lin, xL1, y_rows0 - r * h_lin)
    for pos, (dt, ln, primeira) in enumerate(trecho):
        col, r = divmod(pos, N_LINHAS_VERSO)
        base = (0, 1, 2) if col == 0 else (3, 4, 5)
        yb = y_rows0 - (r + 1) * h_lin + 3.2
        if primeira or pos == 0:      # no topo de uma folha de continuação, repete a data
            _txt(c, xs[base[0]] + (xs[base[0] + 1] - xs[base[0]]) / 2, yb, dt[8:10], FN, 6.4, alinh="c")
            _txt(c, xs[base[1]] + (xs[base[1] + 1] - xs[base[1]]) / 2, yb, dt[5:7], FN, 6.4, alinh="c")
        _txt(c, xs[base[2]] + 3, yb, ln, FN, 6.4)
    # bloco direito
    xR0, xR1 = X(557), X(773)
    _ret(c, xR0, yT, xR1 - xR0, yT - yB, 0.9)
    _txt(c, xR0 + 3, yT - 9, "OBSERVAÇÕES:", FB, 7)
    # legenda de regras (no campo de observações)
    if calculo == CALCULO_SOMA:
        leg = ["Nota por soma de pontos (valor de cada avaliação entre parênteses).",
               f"Total mínimo para aprovação: {MEDIA_APROVACAO}.",
               "REC = recuperação: o total passa a ser a nota da recuperação."]
    else:
        leg = [f"Média mínima para aprovação: {MEDIA_APROVACAO}.",
               "REC = recuperação: a média passa a ser a nota da recuperação."]
    leg += [
            f"Cada dia de aula = {AULAS_POR_DIA} horas-aula; as faltas (F)",
            "são contadas em horas-aula."]
    for i, ln in enumerate(leg):
        _txt(c, xR0 + 5, yT - 22 - i * 8, ln, "Helvetica-Oblique", 5.8, colors.HexColor("#444444"))
    y_res = Y(315)
    c.setLineWidth(0.6)
    c.line(xR0, y_res, xR1, y_res)
    _txt(c, (xR0 + xR1) / 2, Y(335), "RESUMO", FB, 7.2, alinh="c")
    _txt(c, X(582), Y(379), "AULAS PREVISTAS", FN, 5.8)
    _txt(c, X(582), Y(404), "AULAS DADAS", FN, 5.8)
    for yy in (364, 389):
        c.rect(X(673), Y(yy + 25), X(767) - X(673), X(25), stroke=1, fill=0)
    _txt(c, (X(673) + X(767)) / 2, Y(402), str(n_dias * AULAS_POR_DIA), FB, 8, alinh="c")
    _txt(c, X(582), Y(448), "ENCERRADO EM", FN, 4.6)
    for (xa, xb) in ((636, 657), (674, 737), (760, 767)):
        c.setLineWidth(0.5)
        c.line(X(xa), Y(451), X(xb), Y(451))
    _txt(c, X(662), Y(448), "DE", FN, 4.6)
    _txt(c, X(740), Y(448), "DE 20", FN, 4.6)
    c.line(X(580), Y(501), X(767), Y(501))
    _txt(c, X(673), Y(497), _t(professor), FN, 7, alinh="c", larg=X(180))
    _txt(c, X(673), Y(512), "PROFESSOR(A)", FN, 5.8, alinh="c")
    c.showPage()


def _verso(c, professor, datas, conteudos, n_dias, calculo=CALCULO_MEDIA):
    """Verso: quantas folhas forem necessárias para todo o conteúdo lecionado."""
    k = 72 / 70.0
    larg_txt = (281 - 45) * k - 6      # largura do campo de texto de cada coluna
    entradas = []
    for dt in datas:
        txt = _t(conteudos.get(dt, ""))
        if not txt:
            continue
        for i, ln in enumerate(_quebrar(txt, larg_txt)):
            entradas.append((dt, ln, i == 0))
    capacidade = 2 * N_LINHAS_VERSO
    folhas = [entradas[i:i + capacidade] for i in range(0, len(entradas), capacidade)] or [[]]
    for n, trecho in enumerate(folhas):
        _verso_pagina(c, professor, trecho, n_dias, continuacao=n > 0, calculo=calculo)


def gerar_diario_pdf(instituicao, curso, materia, professor, turma, ano,
                     alunos, datas, chamadas, avals, notas, conteudos, logo_bytes=None,
                     calculo=CALCULO_MEDIA, pesos=None):
    """Retorna um BytesIO com o PDF: folhas da frente (LINHAS_POR_FOLHA alunos por folha)
    e, no fim, o verso."""
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=landscape(A4))
    c.setTitle(f"Diário de Classe - {_t(materia)} - {_t(turma)}")
    cab = (instituicao, curso, materia, professor, turma, ano, logo_bytes)
    blocos = _blocos_de_datas(datas)
    n_grupos = max(1, -(-len(alunos) // LINHAS_POR_FOLHA))
    for g in range(n_grupos):
        for b, bloco in enumerate(blocos):
            _frente(c, cab, g * LINHAS_POR_FOLHA, bloco, b == len(blocos) - 1, alunos, chamadas, avals,
                    notas, datas, continuacao=(g > 0 or b > 0), calculo=calculo, pesos=pesos)
    _verso(c, professor, datas, conteudos, len(datas), calculo)
    c.save()
    buf.seek(0)
    return buf
