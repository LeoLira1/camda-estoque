#!/usr/bin/env python3
"""
extracao_totvs.py — extração automática do TOTVS Analytics (GoodData) +
upload no CAMDA Estoque + aviso no Telegram.

Roda no GitHub Actions (.github/workflows/extracao.yml), a cada 2 h, de segunda
a sábado, das 7h30 às 19h30 de Brasília. Script AVULSO: não é importado pelo app.

O QUE FAZ
---------
1. Abre o Chromium headless (Playwright) e faz login no TOTVS Analytics com
   ANALYTICS_USER / ANALYTICS_PASS (primeiro pela API de login do GoodData,
   que não depende da tela; se ela recusar, pelo formulário).
2. Abre o dashboard e exporta o relatório em XLSX pelo menu do relatório,
   confirmando o modal.
3. FILTRO DE DATA: o widget de data do GoodData ignora page.fill()/type(), então
   o filtro do dia é aplicado interceptando a requisição de export (page.route):
   toda restrição de data do corpo (`constraint` floating/interval do dashboard
   clássico, ou relative/absoluteDateFilter do AFM) vira o intervalo
   [hoje, hoje]. Se a requisição de export não trouxer filtro de data nenhum, o
   script PARA com erro — subir planilha de outro período estragaria o histórico
   de vendas.
4. Sobe a planilha com as funções do próprio app_turso.py
   (read_excel_to_records → upload_parcial → save_vendas_historico → mapa →
   sync → alertas), passando a data dos dados explicitamente.
5. Lê o que este upload gravou em variacao_estoque e manda no Telegram:
   - entradas: saldo novo − anterior + vendas do período entre os uploads;
   - saídas sem venda: a mesma regra da aba 📥📤 Movimentações
     (checar_saidas_sem_venda), só as quedas deste upload que as vendas do
     período não explicam.
   Sem mudança, não manda nada. Falha (login, timeout, planilha vazia) manda
   um aviso curto e sai com código 1.

MODO --estoque (ESTOQUE VERTICAL, 1x por dia às 22h — extracao_estoque.yml)
--------------------------------------------------------------------------
Dashboard "06.2.CAMDA BI - Estoque", aba "Estoque - Vertical", relatório
"CAMDA - ESTOQUE COM CUSTO VERTICAL" (LOCAL | Código | Produto | QUANTIDADE |
CUSTO UNITÁRIO). Mesmo login e mesmo export, mas SEM filtro: a aba sempre mostra
a última carga do TOTVS e é exportada como está (nada de page.route nem troca
de data). A aba é achada pelo TÍTULO na API de metadados do GoodData.
Sobe pelo MESMO caminho do upload manual "Parcial (estoque)" com a caixinha
"Dar baixa nos ausentes" marcada: pd.read_excel → parse_parcial_estoque →
upload_parcial_estoque(zerar_ausentes=True) → mapa → sync → alertas. Não grava
vendas. Trava de segurança: se a planilha deixaria muitos produtos ausentes
(export cortado), não sobe nada e avisa. Telegram só com chegadas, saídas sem
venda e falha. Hash próprio em app_meta.totvs_estoque_hash.

COMO O APP É CARREGADO
----------------------
app_turso.py é um script Streamlit: importá-lo rodaria a tela de login e o
dashboard. `carregar_app()` lê o arquivo com `ast` e executa só o que vem antes
do dashboard (imports, funções, constantes), pulando as chamadas de UI de nível
de módulo. As funções são exatamente as do app — nada é copiado.

USO
---
    python extracao_totvs.py                      # extração completa
    python extracao_totvs.py --xlsx arquivo.xlsx  # pula o navegador (teste do upload)
    python extracao_totvs.py --dry-run --xlsx a.xlsx   # só lê a planilha, não grava
    python extracao_totvs.py --debug              # salva prints/HTML em extracao_debug/
    python extracao_totvs.py --estoque            # estoque vertical (sem filtro de data)
    python extracao_totvs.py --estoque --xlsx a.xlsx --sem-telegram   # teste do upload

Variáveis: ANALYTICS_USER, ANALYTICS_PASS, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
TURSO_DATABASE_URL, TURSO_AUTH_TOKEN (sem as duas do Turso o app cai no
camda_local.db). Opcional: CHROMIUM_PATH (executável do Chromium).

ATENÇÃO: o repositório é público, e os logs do Actions também. O script só
escreve CONTAGENS no log — nunca nomes de produto, quantidades ou segredos.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

AQUI = Path(__file__).resolve().parent
BRT = timezone(timedelta(hours=-3))

# TOTVS_BASE_URL só para teste local (servidor falso); em produção fica o padrão.
BASE_URL = os.environ.get("TOTVS_BASE_URL", "https://analytics.totvs.com.br").rstrip("/")
WORKSPACE = "y2p605otpuwbzum8wjbkb14f9a3qlimy"
DASHBOARD_OBJ = "1994697"
DASHBOARD_TAB = "870a43a2754c"
DASHBOARD_URL = (
    f"{BASE_URL}/#s=/gdc/workspaces/{WORKSPACE}|workspaceDashboardPage|"
    f"/gdc/md/{WORKSPACE}/obj/{DASHBOARD_OBJ}|{DASHBOARD_TAB}"
)

DEBUG_DIR = AQUI / "extracao_debug"
TIMEOUT_PAGINA_MS = 90_000
TIMEOUT_EXPORT_S = 240

# ── Seletores da tela (o dashboard clássico do GoodData) ─────────────────────
# Listas em ordem de preferência; vale o primeiro VISÍVEL. Se a TOTVS mudar a
# tela, é aqui que se mexe (rode com --debug e veja os prints em extracao_debug/).
SEL_LOGIN_USUARIO = [
    "input[type=email]", "input[name=email]", "input[name=username]",
    "input[name=login]", "input#email", "input#username", "input[type=text]",
]
SEL_LOGIN_SENHA = ["input[type=password]"]
SEL_LOGIN_ENVIAR = [
    "button[type=submit]", "input[type=submit]",
    "button:has-text('Entrar')", "button:has-text('Acessar')",
    "button:has-text('Sign in')", "button:has-text('Log in')",
    "button:has-text('Continuar')", "button:has-text('Próximo')", "button:has-text('Next')",
]
# Relatórios do dashboard clássico (YUI). Vale o MAIOR visível: há relatórios
# pequenos na tela (ex.: "#d Data de última atualização do GoodData", 120×50).
SEL_RELATORIO = ".yui3-c-reportdashboardwidget"
# Botão "Exportar" (engrenagem) do dashboard, no topo à direita.
SEL_EXPORTAR_DASHBOARD = ["button.s-actionsButton", "button[title='Exportar']", "button[title='Export']"]
# Texto/classe/título de um botão que abre o menu do relatório (aparece no hover).
RE_BOTAO_MENU = re.compile(
    r"op[cç][aã]o|option|export|download|baixar|menu|more|mais|config|gear|dropdown|ellipsis", re.I)
RE_ITEM_XLSX = re.compile(r"xlsx", re.I)
RE_ITEM_DOWNLOAD = re.compile(r"^\s*(download|baixar|exportar|export)\b", re.I)
RE_BOTAO_CONFIRMAR = re.compile(r"^\s*(exportar|export|baixar|download|confirmar|ok)\s*$", re.I)

# Requisições de export do GoodData (relatório, dashboard clássico e AFM).
RE_URL_EXPORT = re.compile(r"/gdc/.*(export|execute/raw)", re.I)
# O que é interceptado para trocar a data: o export e o executionContext que o
# dashboard clássico cria antes do export (é ele que leva os filtros).
RE_URL_FILTROS = re.compile(r"/gdc/.*(export|execute/raw|executionContexts)", re.I)

# Estoque vertical: dashboard e aba achados pelo título (comparação sem acento,
# maiúsculas, espaços colapsados); o relatório da aba, pelo título também.
ESTOQUE_DASHBOARD = "06.2.CAMDA BI - Estoque"
ESTOQUE_ABA = "Estoque - Vertical"
RE_ESTOQUE_RELATORIO = re.compile(r"ESTOQUE\s+COM\s+CUSTO\s+VERTICAL", re.I)

# Filtro PERÍODO na tela: o botão mostra a data ("4 Dez 2026").
MESES_PT = ["Jan", "Fev", "Mar", "Abr", "Mai", "Jun", "Jul", "Ago", "Set", "Out", "Nov", "Dez"]

log = logging.getLogger("extracao")


class ExtracaoErro(Exception):
    """Falha esperada, com a etapa para a mensagem do Telegram."""

    def __init__(self, etapa: str, msg: str):
        super().__init__(msg)
        self.etapa = etapa
        self.msg = msg


# ══════════════════════════════════════════════════════════════════════════════
# Telegram
# ══════════════════════════════════════════════════════════════════════════════

_LIMITE_TELEGRAM = 3800  # a API aceita 4096; folga para as tags HTML


def _partes(texto: str) -> list:
    partes, atual = [], ""
    for linha in texto.split("\n"):
        if len(atual) + len(linha) + 1 > _LIMITE_TELEGRAM and atual:
            partes.append(atual)
            atual = ""
        atual += linha + "\n"
    if atual.strip():
        partes.append(atual)
    return partes


def enviar_telegram(texto: str) -> bool:
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        log.warning("TELEGRAM_TOKEN/TELEGRAM_CHAT_ID não configurados — mensagem não enviada")
        return False
    ok = True
    for parte in _partes(texto):
        dados = json.dumps({
            "chat_id": chat, "text": parte, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=dados,
            headers={"Content-Type": "application/json"},
        )
        for tentativa in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    r.read()
                break
            except urllib.error.HTTPError as e:
                # 4xx = token/chat errado: não adianta repetir. Nunca loga a URL (tem o token).
                log.error("Telegram respondeu HTTP %s", e.code)
                if e.code < 500:
                    ok = False
                    break
            except Exception as e:  # rede
                log.error("Telegram falhou: %s", type(e).__name__)
            time.sleep(3 * (tentativa + 1))
        else:
            ok = False
    return ok


# ══════════════════════════════════════════════════════════════════════════════
# Funções do app (app_turso.py sem a UI)
# ══════════════════════════════════════════════════════════════════════════════

NECESSARIAS = (
    "get_db", "sync_db", "read_excel_to_records", "upload_parcial",
    "save_vendas_historico", "sync_quantidades_from_estoque", "_GRUPO_MAP",
    "_registrar_alertas_1x_dia", "checar_saidas_sem_venda", "_bp_fmt_qtd",
    "_SQL_ENTRADA", "_TOL_SAIDA_VENDA", "_codigo_key", "_meta_get", "_meta_set",
    "parse_parcial_estoque", "upload_parcial_estoque", "detectar_ausentes_na_planilha",
)
META_ATUALIZADO = "totvs_atualizado_em"  # app_meta: "Última atualização" do último upload (só log)
# app_meta: impressão digital da planilha do último upload. O campo "Última
# atualização" do TOTVS NÃO acompanha a coluna de estoque (em 05/12 o estoque
# baixou com o campo parado em 10:55), então quem decide se há novidade é o
# CONTEÚDO da planilha: dia + código, vendido e estoque de cada produto.
META_HASH = "totvs_planilha_hash"
# app_meta: impressão digital da última planilha do ESTOQUE VERTICAL que subiu
# (separada da das vendas: são relatórios diferentes).
META_HASH_ESTOQUE = "totvs_estoque_hash"
# Trava do zerar ausentes: mais que isso some de uma vez = export cortado, não
# baixa de estoque. Vale o maior dos dois (mínimo absoluto e fração do estoque).
AUSENTES_MAX_ABS = 40
AUSENTES_MAX_FRAC = 0.15


def _inicio_dashboard(node) -> bool:
    """Primeira instrução do dashboard: `_wd_dash = get_weather_...()`."""
    return isinstance(node, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == "_wd_dash" for t in node.targets
    )


def carregar_app() -> dict:
    caminho = AQUI / "app_turso.py"
    src = caminho.read_text(encoding="utf-8")
    arvore = ast.parse(src, filename=str(caminho))
    if str(AQUI) not in sys.path:
        sys.path.insert(0, str(AQUI))
    logging.getLogger("streamlit").setLevel(logging.ERROR)

    ns: dict = {"__name__": "app_turso_core", "__file__": str(caminho)}
    achou_fim = False
    for node in arvore.body:
        if _inicio_dashboard(node):
            achou_fim = True
            break
        # UI de nível de módulo: st.markdown(...), login (if), session_state…
        if isinstance(node, (ast.Expr, ast.If, ast.With, ast.For, ast.While)):
            continue
        codigo = compile(ast.Module(body=[node], type_ignores=[]), str(caminho), "exec")
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            try:
                exec(codigo, ns)
            except Exception as e:  # ex.: _CAL_TOKEN = st.session_state.… (só da UI)
                log.debug("ignorado (linha %s): %s", node.lineno, e)
        else:
            exec(codigo, ns)
    if not achou_fim:
        raise ExtracaoErro("app", "não achei o início do dashboard (_wd_dash) em app_turso.py")
    faltando = [n for n in NECESSARIAS if n not in ns]
    if faltando:
        raise ExtracaoErro("app", f"funções ausentes em app_turso.py: {', '.join(faltando)}")
    return ns


_RE_URL_TURSO = re.compile(r"(?:libsql|https?|wss?)://[^\s\"'`]+", re.I)


def _limpar_valor(nome: str, valor: str) -> str:
    """Tira espaço, quebra de linha, aspas e um `NOME = ` colado do TOML."""
    v = (valor or "").strip().strip("\ufeff").strip()
    m = re.match(rf"^{nome}\s*[=:]\s*", v, re.I)
    if m:
        v = v[m.end():].strip()
    while len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'`":
        v = v[1:-1].strip()
    return v


def sanear_credenciais_turso() -> None:
    """Corrige os secrets do Turso em os.environ antes de o app ler.

    Secret colado do secrets.toml costuma vir com aspas, espaço ou quebra de
    linha no fim, e o libsql entra em pânico (`InvalidUri(InvalidUriChar)`).
    O log só diz o que foi corrigido — nunca o valor (repositório público).
    """
    bruto = os.environ.get("TURSO_DATABASE_URL", "")
    if bruto:
        url = _limpar_valor("TURSO_DATABASE_URL", bruto)
        m = _RE_URL_TURSO.search(url)
        if m:
            url = m.group(0)
        url = url.rstrip("/")
        if "://" not in url and re.fullmatch(r"[\w.-]+\.[a-z]{2,}", url, re.I):
            url = "libsql://" + url  # só o host, sem esquema
        esquema = url.split("://", 1)[0].lower() if "://" in url else "(sem esquema)"
        log.info("TURSO_DATABASE_URL: esquema %s, %d caracteres%s", esquema, len(url),
                 " (corrigido: espaços/aspas/quebra de linha removidos)" if url != bruto else "")
        if "://" not in url or any(c.isspace() for c in url):
            raise ExtracaoErro("banco", "TURSO_DATABASE_URL inválido — deve ser libsql://….turso.io, sem aspas")
        os.environ["TURSO_DATABASE_URL"] = url
    tok = os.environ.get("TURSO_AUTH_TOKEN", "")
    if tok:
        limpo = re.sub(r"\s+", "", _limpar_valor("TURSO_AUTH_TOKEN", tok))
        if limpo.lower().startswith("bearer"):
            limpo = limpo[6:]
        if limpo != tok:
            log.info("TURSO_AUTH_TOKEN corrigido (espaços/aspas removidos)")
        os.environ["TURSO_AUTH_TOKEN"] = limpo


def _conectar(app: dict):
    """get_db() com 1 retry: réplica local corrompida/sem metadata é apagada."""
    try:
        return app["get_db"]()
    except BaseException as e:
        if type(e).__name__ == "PanicException" or "InvalidUri" in str(e):
            raise ExtracaoErro("banco", "endereço do Turso inválido (confira o secret TURSO_DATABASE_URL)") from None
        if not isinstance(e, Exception):
            raise
        if "invalid local state" not in str(e) and "metadata" not in str(e):
            raise
        log.warning("réplica local inválida — apagando e baixando de novo")
        for f in AQUI.glob("camda_local.db*"):
            f.unlink(missing_ok=True)
        app["_get_connection"].clear()
        return app["get_db"]()


# ══════════════════════════════════════════════════════════════════════════════
# Navegador
# ══════════════════════════════════════════════════════════════════════════════

def aplicar_dia(obj, dia: str) -> int:
    """Troca toda restrição de DATA do corpo do export por [dia, dia].

    Dashboard clássico: `{"constraint": {"type": "floating"|"interval", ...}}`
    (filtro de atributo usa type "list", que não é tocado). AFM:
    relativeDateFilter/absoluteDateFilter → absoluteDateFilter do dia.
    Devolve quantas restrições trocou.
    """
    n = 0
    if isinstance(obj, dict):
        c = obj.get("constraint")
        if isinstance(c, dict) and c.get("type") in ("floating", "interval"):
            c["type"] = "interval"
            c["from"] = dia
            c["to"] = dia
            n += 1
        for chave in ("relativeDateFilter", "absoluteDateFilter"):
            f = obj.get(chave)
            if isinstance(f, dict) and "dataSet" in f:
                obj.pop(chave)
                obj["absoluteDateFilter"] = {"dataSet": f["dataSet"], "from": dia, "to": dia}
                n += 1
        for chave, v in list(obj.items()):
            if chave not in ("constraint", "absoluteDateFilter"):
                n += aplicar_dia(v, dia)
    elif isinstance(obj, list):
        for v in obj:
            n += aplicar_dia(v, dia)
    return n


class Navegador:
    def __init__(self, page, debug: bool):
        self.page = page
        self.debug = debug
        self.passo = 0

    def foto(self, nome: str) -> None:
        """Print + HTML da tela, só com --debug (o repo é público: nada vai pro log)."""
        if not self.debug:
            return
        self.passo += 1
        DEBUG_DIR.mkdir(exist_ok=True)
        base = DEBUG_DIR / f"{self.passo:02d}_{nome}"
        try:
            self.page.screenshot(path=f"{base}.png", full_page=True)
            Path(f"{base}.html").write_text(self.page.content(), encoding="utf-8")
        except Exception as e:
            log.debug("foto %s falhou: %s", nome, e)

    def visivel(self, seletores: list, dentro=None, timeout_ms: int = 0):
        """Primeiro elemento visível de qualquer seletor (em todos os frames)."""
        fim = time.monotonic() + timeout_ms / 1000
        while True:
            raizes = [dentro] if dentro is not None else [self.page] + [
                f for f in self.page.frames if f != self.page.main_frame
            ]
            for raiz in raizes:
                for sel in seletores:
                    try:
                        loc = raiz.locator(sel)
                        for i in range(min(loc.count(), 10)):
                            el = loc.nth(i)
                            if el.is_visible():
                                return el
                    except Exception:
                        continue
            if time.monotonic() >= fim:
                return None
            time.sleep(0.5)

    def por_texto(self, regex: re.Pattern, timeout_ms: int = 0, papeis=None):
        """Elemento visível cujo texto casa com a regex (menus e botões)."""
        fim = time.monotonic() + timeout_ms / 1000
        papeis = papeis or ["menuitem", "button", "link", "option"]
        while True:
            for raiz in [self.page] + [f for f in self.page.frames if f != self.page.main_frame]:
                candidatos = [raiz.get_by_role(p, name=regex) for p in papeis]
                candidatos.append(raiz.get_by_text(regex))
                for loc in candidatos:
                    try:
                        for i in range(min(loc.count(), 10)):
                            el = loc.nth(i)
                            if el.is_visible():
                                return el
                    except Exception:
                        continue
            if time.monotonic() >= fim:
                return None
            time.sleep(0.5)


def _logado(page) -> bool:
    try:
        r = page.request.get(f"{BASE_URL}/gdc/account/profile/current",
                             headers={"Accept": "application/json"}, timeout=30_000)
        return r.status == 200
    except Exception:
        return False


def login(nav: Navegador, usuario: str, senha: str) -> None:
    page = nav.page
    status_api = None
    # 1) API de login do GoodData: devolve o cookie de sessão (SST) no contexto
    #    do navegador; /gdc/account/token troca pelo token temporário (TT).
    try:
        r = page.request.post(
            f"{BASE_URL}/gdc/account/login",
            data=json.dumps({"postUserLogin": {
                "login": usuario, "password": senha, "remember": 1, "verify_level": 0,
            }}),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=60_000,
        )
        status_api = r.status
        log.info("login pela API: HTTP %s", r.status)
        if r.ok:
            page.request.get(f"{BASE_URL}/gdc/account/token",
                             headers={"Accept": "application/json"}, timeout=60_000)
            if _logado(page):
                return
    except Exception as e:
        log.info("login pela API indisponível (%s) — tentando pela tela", type(e).__name__)

    # 2) Formulário (pode ser em duas etapas: e-mail → próximo → senha).
    page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=TIMEOUT_PAGINA_MS)
    nav.foto("login_tela")
    campo_user = nav.visivel(SEL_LOGIN_USUARIO, timeout_ms=45_000)
    if campo_user is None:
        if _logado(page):
            return
        if status_api in (400, 401, 403):
            raise ExtracaoErro("login", f"usuário ou senha recusados (HTTP {status_api})")
        raise ExtracaoErro("login", "tela de login não apareceu")
    campo_user.fill(usuario)
    campo_senha = nav.visivel(SEL_LOGIN_SENHA, timeout_ms=2_000)
    if campo_senha is None:
        botao = nav.visivel(SEL_LOGIN_ENVIAR)
        if botao is not None:
            botao.click()
        campo_senha = nav.visivel(SEL_LOGIN_SENHA, timeout_ms=30_000)
    if campo_senha is None:
        raise ExtracaoErro("login", "campo de senha não apareceu")
    campo_senha.fill(senha)
    botao = nav.visivel(SEL_LOGIN_ENVIAR)
    if botao is not None:
        botao.click()
    else:
        campo_senha.press("Enter")
    fim = time.monotonic() + 60
    while time.monotonic() < fim:
        if _logado(page):
            return
        time.sleep(2)
    nav.foto("login_falhou")
    raise ExtracaoErro("login", "usuário/senha recusados ou login não concluiu em 60 s")


def _norm_titulo(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", t).strip().upper()


def _get_json(page, caminho: str) -> dict:
    r = page.request.get(BASE_URL + caminho, headers={"Accept": "application/json"}, timeout=60_000)
    if not r.ok:
        raise ExtracaoErro("dashboard", f"metadados do TOTVS responderam HTTP {r.status}")
    return r.json()


def url_aba_estoque(page) -> str:
    """URL da aba "Estoque - Vertical" do dashboard de estoque, pelos títulos
    (API de metadados do GoodData clássico). Nada de ID fixo: se a TOTVS
    recriar o dashboard com o mesmo nome, continua funcionando."""
    alvo_dash, alvo_aba = _norm_titulo(ESTOQUE_DASHBOARD), _norm_titulo(ESTOQUE_ABA)
    entradas = (_get_json(page, f"/gdc/md/{WORKSPACE}/query/projectdashboards")
                .get("query", {}).get("entries", []))
    dash = [e for e in entradas if _norm_titulo(e.get("title")) == alvo_dash]
    if not dash:
        dash = [e for e in entradas if alvo_dash in _norm_titulo(e.get("title"))]
    if not dash:
        raise ExtracaoErro("dashboard", f"dashboard '{ESTOQUE_DASHBOARD}' não encontrado "
                           f"({len(entradas)} dashboards no workspace)")
    link = dash[0]["link"]
    abas = (_get_json(page, link).get("projectDashboard", {})
            .get("content", {}).get("tabs", []))
    aba = [t for t in abas if _norm_titulo(t.get("title")) == alvo_aba]
    if not aba:
        aba = [t for t in abas if "VERTICAL" in _norm_titulo(t.get("title"))]
    if not aba:
        raise ExtracaoErro("dashboard", f"aba '{ESTOQUE_ABA}' não encontrada ({len(abas)} abas)")
    obj = link.rstrip("/").rsplit("/", 1)[-1]
    log.info("estoque vertical: dashboard obj %s, aba %s", obj, aba[0]["identifier"])
    return (f"{BASE_URL}/#s=/gdc/workspaces/{WORKSPACE}|workspaceDashboardPage|"
            f"/gdc/md/{WORKSPACE}/obj/{obj}|{aba[0]['identifier']}")


def _baixar_resultado(page, uri: str) -> bytes | None:
    """Polling do resultado do export (202 = ainda gerando)."""
    url = uri if uri.startswith("http") else BASE_URL + uri
    fim = time.monotonic() + TIMEOUT_EXPORT_S
    while time.monotonic() < fim:
        r = page.request.get(url, timeout=60_000)
        if r.status == 200:
            corpo = r.body()
            if corpo[:2] == b"PK":  # xlsx = zip
                return corpo
            return None
        if r.status not in (201, 202):
            return None
        time.sleep(2)
    return None


SEL_FILTRO_DATA = ".yui3-c-filterdashboardwidget.s-filter-time button.description"
RE_HOJE = re.compile(r"^\s*(hoje|today|este dia|this day|dia atual|current day)\s*$", re.I)
RE_ABA_VARIAVEL = re.compile(r"^\s*(vari[aá]vel|flutuante|floating|relativ\w*)\s*$", re.I)
RE_APLICAR = re.compile(r"^\s*(aplicar|apply|ok)\s*$", re.I)


def periodo_na_tela(page, dia: date) -> str:
    """Texto do filtro de data (PERÍODO) do dashboard, ou '' se não achou."""
    try:
        loc = page.locator(SEL_FILTRO_DATA)
        for i in range(loc.count()):
            if loc.nth(i).is_visible():
                return (loc.nth(i).get_attribute("title") or loc.nth(i).inner_text() or "").strip()
    except Exception:
        pass
    return ""


def periodo_e_hoje(texto: str, dia: date) -> bool:
    """'4 Dez 2026' (o dia), ou um período relativo 'Hoje'/'This day'."""
    return texto == f"{dia.day} {MESES_PT[dia.month - 1]} {dia.year}" or bool(RE_HOJE.match(texto))


def _digitar_datas(nav: "Navegador", dia: date, diag: dict) -> bool:
    """Filtro do TOTVS (calendário com "De:"/"Até:"): digita a data tecla a
    tecla (fill() não dispara os eventos do YUI) e sai do campo com Tab."""
    page = nav.page
    texto = dia.strftime("%d/%m/%Y")
    ok = 0
    for sel in (".fromInput input", ".toInput input"):
        campo = page.locator(sel)
        n = campo.count()
        alvo = None
        for i in range(n):
            if campo.nth(i).is_visible():
                alvo = campo.nth(i)
        if alvo is None:
            continue
        alvo.click(click_count=3)
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        page.keyboard.type(texto, delay=60)
        page.keyboard.press("Tab")
        page.wait_for_timeout(400)
        if (alvo.input_value() or "").strip() == texto:
            ok += 1
    diag["periodo_modo"] = f"De/Até digitados: {ok}/2"
    # Digitar no "Até" abre um calendário por cima do botão Aplicar: fecha
    # clicando num texto neutro do próprio filtro (o exemplo "sáb, 05 dez").
    for sel in (".dateExamples", ".fromInput label.label", ".toInput label.label"):
        alvo = page.locator(sel).first
        try:
            if alvo.count() and alvo.is_visible():
                alvo.click(timeout=3_000)
                break
        except Exception:
            continue
    page.wait_for_timeout(400)
    return ok == 2


def selecionar_hoje(nav: "Navegador", dia: date, diag: dict) -> bool:
    """Troca o filtro PERÍODO para o dia de hoje SÓ COM CLIQUES (o widget de data
    do GoodData ignora fill/type): abre o filtro, vai na aba de período variável
    e escolhe "Hoje" — relativo, então serve para qualquer dia — e aplica.
    Devolve True se a tela passou a mostrar hoje."""
    page = nav.page
    antes = periodo_na_tela(page, dia)
    diag["periodo_antes"] = antes
    botao = nav.visivel([SEL_FILTRO_DATA], timeout_ms=5_000)
    if botao is None:
        diag["periodo_erro"] = "filtro de data não encontrado na tela"
        return False
    botao.click()
    page.wait_for_timeout(1500)
    nav.foto("filtro_data_aberto")
    aba = nav.por_texto(RE_ABA_VARIAVEL, timeout_ms=3_000, papeis=["tab", "button", "link"])
    if aba is not None:
        aba.click()
        page.wait_for_timeout(800)
    opcao = nav.por_texto(RE_HOJE, timeout_ms=5_000 if aba is not None else 1_500,
                          papeis=["option", "menuitem", "listitem", "button", "link", "radio"])
    if opcao is not None:
        opcao.click()
        diag["periodo_modo"] = "Hoje"
    elif not _digitar_datas(nav, dia, diag):
        nav.foto("filtro_data_opcoes")
        diag.setdefault("periodo_erro", "nem 'Hoje' nem os campos De/Até no filtro de data")
        page.keyboard.press("Escape")
        return False
    page.wait_for_timeout(500)
    nav.foto("filtro_data_preenchido")
    aplicar = nav.por_texto(RE_APLICAR, timeout_ms=3_000, papeis=["button"])
    if aplicar is not None:
        try:
            aplicar.click(timeout=5_000)
        except Exception:  # algo por cima (calendário): clique direto no botão
            diag["aplicar"] = "clique via JS"
            aplicar.evaluate("el => el.click()")
    try:  # o relatório recarrega com o filtro novo
        page.wait_for_load_state("networkidle", timeout=60_000)
    except Exception:
        pass
    page.wait_for_timeout(3000)
    depois = periodo_na_tela(page, dia)
    diag["periodo_depois"] = depois
    nav.foto("filtro_data_aplicado")
    return periodo_e_hoje(depois, dia)


_JS_MAIOR_RELATORIO = """(sel) => {
  let melhor = -1, area = 0;
  document.querySelectorAll(sel).forEach((el, i) => {
    const r = el.getBoundingClientRect();
    if (r.width * r.height > area && el.offsetParent !== null) { area = r.width * r.height; melhor = i; }
  });
  return melhor;
}"""

# Elementos clicáveis visíveis dentro do retângulo do relatório (os ícones do
# hover). Marca cada um com data-cx para o Playwright clicar depois.
_JS_CLICAVEIS = """([sel, idx]) => {
  const w = document.querySelectorAll(sel)[idx];
  if (!w) return [];
  const R = w.getBoundingClientRect();
  const out = [];
  document.querySelectorAll('[data-cx]').forEach(e => e.removeAttribute('data-cx'));
  document.querySelectorAll('button, a, [role=button], [title], [class*=btn], [class*=icon], [class*=menu]').forEach(e => {
    const r = e.getBoundingClientRect();
    if (!r.width || !r.height) return;
    if (r.left < R.left - 5 || r.right > R.right + 5 || r.top < R.top - 40 || r.top > R.top + 80) return;
    const st = getComputedStyle(e);
    if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return;
    const cls = (e.className && e.className.baseVal !== undefined) ? e.className.baseVal : (e.className || '');
    if (/reportLink|reportLabel|cell|grid|sort|resize|captionWrapper/.test(cls)) return;
    if (e.tagName === 'A' && e.getAttribute('href') && !e.getAttribute('href').startsWith('#')) return;
    e.setAttribute('data-cx', String(out.length));
    out.push({tag: e.tagName, cls: String(cls).slice(0, 120), title: e.getAttribute('title') || '',
              text: (e.innerText || '').trim().slice(0, 40), x: Math.round(r.left), y: Math.round(r.top)});
  });
  return out;
}"""


def _achar_xlsx(nav: Navegador):
    """Depois de abrir um menu: a opção XLSX (direto ou dentro de Download/Exportar)."""
    item = nav.por_texto(RE_ITEM_XLSX, timeout_ms=5_000)
    if item is None:
        sub = nav.por_texto(RE_ITEM_DOWNLOAD, timeout_ms=3_000)
        if sub is not None:
            sub.hover()
            try:
                sub.click()
            except Exception:
                pass
            item = nav.por_texto(RE_ITEM_XLSX, timeout_ms=8_000)
    return item


def menu_do_relatorio(nav: Navegador, idx: int, diag: dict):
    """Hover no maior relatório e tenta os ícones que aparecem nele."""
    page = nav.page
    rel = page.locator(SEL_RELATORIO).nth(idx)
    rel.scroll_into_view_if_needed()
    box = rel.bounding_box()
    if box:  # hover no topo (barra do título) e no meio
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 15)
        page.wait_for_timeout(800)
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.wait_for_timeout(800)
    cands = page.evaluate(_JS_CLICAVEIS, [SEL_RELATORIO, idx])
    diag["clicaveis_no_relatorio"] = cands
    nav.foto("hover_relatorio")
    provaveis = [c for c in cands if RE_BOTAO_MENU.search(f"{c['cls']} {c['title']} {c['text']}")]
    for i, c in enumerate(cands):
        if c not in provaveis:
            continue
        try:
            page.locator(f"[data-cx='{i}']").first.click(timeout=5_000)
        except Exception:
            continue
        item = _achar_xlsx(nav)
        if item is not None:
            diag["menu_usado"] = f"relatório: {c}"
            return item
        page.keyboard.press("Escape")
    return None


def menu_do_dashboard(nav: Navegador, diag: dict):
    """Botão "Exportar" (engrenagem) do dashboard → XLSX."""
    botao = nav.visivel(SEL_EXPORTAR_DASHBOARD, timeout_ms=5_000)
    if botao is None:
        return None
    botao.click()
    nav.page.wait_for_timeout(1000)
    nav.foto("menu_dashboard")
    item = _achar_xlsx(nav)
    if item is not None:
        diag["menu_usado"] = "dashboard: Exportar"
    return item


# Widget "#d Data de última atualização do GoodData": data e hora em que o
# TOTVS atualizou os dados do dashboard (ex.: "04/12/2026 20:39:14").
_JS_ATUALIZADO = """() => {
  for (const w of document.querySelectorAll('.yui3-c-reportdashboardwidget')) {
    const t = w.querySelector('.yui3-c-reportdashboardwidget-reportLabel, .yui3-c-reportdashboardwidget-reportLink');
    if (!t || !/atualiza/i.test(t.getAttribute('title') || t.textContent || '')) continue;
    const vals = [];
    w.querySelectorAll('.gridTile .cell .captionWrapper').forEach(c => {
      const v = (c.textContent || '').trim();
      if (v && /\\d/.test(v) && !vals.includes(v)) vals.push(v);
    });
    return vals.join(' ');
  }
  return '';
}"""


# Índice do relatório cujo título casa com a regex (o do estoque vertical).
_JS_RELATORIO_POR_TITULO = """([sel, padrao]) => {
  const re = new RegExp(padrao, 'i');
  let achou = -1;
  document.querySelectorAll(sel).forEach((w, i) => {
    if (achou >= 0 || w.offsetParent === null) return;
    const t = w.querySelector('.yui3-c-reportdashboardwidget-reportLabel, .yui3-c-reportdashboardwidget-reportLink');
    if (t && re.test((t.getAttribute('title') || '') + ' ' + (t.textContent || ''))) achou = i;
  });
  return achou;
}"""


class RelatorioVazio(Exception):
    """O export veio só com o cabeçalho de filtros, sem a tabela (em 05/12 às
    16h30 o TOTVS devolveu assim uma vez, entre dois exports normais)."""


class SemNovidade(Exception):
    """O TOTVS não atualizou os dados desde o último upload."""


def exportar_xlsx(usuario: str, senha: str, dia: date, debug: bool,
                  ultimo: str = "", info: dict | None = None, estoque: bool = False) -> bytes:
    """estoque=True: aba Estoque - Vertical, exportada como está (sem filtro de
    data, sem interceptar nada)."""
    from playwright.sync_api import TimeoutError as PwTimeout
    from playwright.sync_api import sync_playwright

    dia_iso = dia.isoformat()
    estado = {"reescritas": 0, "exports": 0, "uri": None, "download": None, "corpos": []}
    diag: dict = {"posts": []}

    def interceptar(route, request):
        if request.method != "POST":
            return route.continue_()
        try:
            corpo = json.loads(request.post_data or "")
        except Exception:
            return route.continue_()
        estado["exports"] += 1
        if debug:
            estado["corpos"].append({"url": request.url, "antes": corpo})
        antes = json.dumps(corpo, sort_keys=True)
        n = aplicar_dia(corpo, dia_iso)
        estado["reescritas"] += n  # data garantida (trocada ou já era o dia)
        if debug:
            estado["corpos"][-1]["depois"] = corpo
        # Só reenvia o corpo se a data mudou de fato: senão a requisição vai
        # byte a byte como o TOTVS montou.
        if n and json.dumps(corpo, sort_keys=True) != antes:
            return route.continue_(post_data=json.dumps(corpo, ensure_ascii=False))
        return route.continue_()

    def ao_responder(resp):
        if debug and resp.request.method == "POST" and "/gdc/" in resp.url:
            diag["posts"].append(f"{resp.status} {resp.url.split('?')[0]}")
        if RE_URL_EXPORT.search(resp.url) and resp.request.method == "POST":
            try:
                dados = resp.json()
            except Exception:
                return
            uri = dados.get("uri") or (dados.get("exportResult") or {}).get("uri")
            if uri:
                estado["uri"] = uri

    with sync_playwright() as p:
        exe = os.environ.get("CHROMIUM_PATH") or None
        browser = p.chromium.launch(headless=True, executable_path=exe)
        ctx = browser.new_context(
            accept_downloads=True, locale="pt-BR", timezone_id="America/Sao_Paulo",
            viewport={"width": 1600, "height": 1000},
        )
        ctx.set_default_timeout(TIMEOUT_PAGINA_MS)
        page = ctx.new_page()
        nav = Navegador(page, debug)
        page.on("download", lambda d: estado.__setitem__("download", d))
        page.on("response", ao_responder)
        try:
            login(nav, usuario, senha)
            if estoque:
                url = url_aba_estoque(page)
            else:
                url = DASHBOARD_URL
                page.route(RE_URL_FILTROS, interceptar)
            page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_PAGINA_MS)
            try:
                page.wait_for_load_state("networkidle", timeout=TIMEOUT_PAGINA_MS)
            except PwTimeout:
                pass  # o dashboard às vezes mantém polling aberto
            try:
                page.locator(SEL_RELATORIO).first.wait_for(state="visible", timeout=60_000)
            except PwTimeout:
                nav.foto("dashboard")
                raise ExtracaoErro("dashboard", "relatório não apareceu no dashboard")
            page.wait_for_timeout(3000)
            idx = page.evaluate(_JS_MAIOR_RELATORIO, SEL_RELATORIO)
            nav.foto("dashboard")
            if estoque:
                # Sem filtro nenhum: a aba mostra a última carga do TOTVS e é
                # exportada como está. O relatório certo é achado pelo título.
                por_titulo = page.evaluate(_JS_RELATORIO_POR_TITULO,
                                           [SEL_RELATORIO, RE_ESTOQUE_RELATORIO.pattern])
                log.info("relatório do estoque vertical %s", "achado pelo título" if por_titulo >= 0
                         else "não achado pelo título — usando o maior da aba")
                if por_titulo >= 0:
                    idx = por_titulo
                periodo_ok = True
            else:
                try:
                    atualizado = (page.evaluate(_JS_ATUALIZADO) or "").strip()
                except Exception:
                    atualizado = ""
                if info is not None:
                    info["atualizado"] = atualizado
                log.info("TOTVS: última atualização %s", atualizado or "(não encontrada na tela)")
                if atualizado and atualizado == ultimo:
                    raise SemNovidade(atualizado)
                # PERÍODO: o dashboard guarda a última data escolhida (amanhã ainda
                # mostraria hoje). Se não é hoje, troca por cliques para "Hoje".
                periodo_ok = periodo_e_hoje(periodo_na_tela(page, dia), dia)
                if not periodo_ok:
                    periodo_ok = selecionar_hoje(nav, dia, diag)
                    idx = page.evaluate(_JS_MAIOR_RELATORIO, SEL_RELATORIO)
                elif debug:  # só para aprender a tela do filtro: abre, fotografa e fecha
                    b = nav.visivel([SEL_FILTRO_DATA], timeout_ms=2_000)
                    if b is not None:
                        b.click()
                        page.wait_for_timeout(1500)
                        nav.foto("filtro_data_aberto_so_olhar")
                        page.keyboard.press("Escape")
                        page.mouse.click(5, 600)  # clique fora fecha o overlay do YUI
                        page.wait_for_timeout(800)
            diag["periodo_na_tela_e_hoje"] = periodo_ok
            if idx < 0:
                raise ExtracaoErro("dashboard", "relatório não apareceu no dashboard")

            # Menu do relatório (hover) → XLSX; senão o "Exportar" do dashboard.
            item = menu_do_relatorio(nav, idx, diag) or menu_do_dashboard(nav, diag)
            nav.foto("menu")
            if item is None:
                raise ExtracaoErro("export", "opção XLSX não encontrada (nem no relatório nem no Exportar do dashboard)")
            item.click()
            confirmar = nav.por_texto(RE_BOTAO_CONFIRMAR, timeout_ms=15_000, papeis=["button"])
            nav.foto("modal")
            if confirmar is not None:
                confirmar.click()

            fim = time.monotonic() + TIMEOUT_EXPORT_S
            uri_desde = None
            while time.monotonic() < fim:
                if estado["download"] is not None:
                    break
                if estado["uri"] and uri_desde is None:
                    uri_desde = time.monotonic()
                # Sem evento de download 30 s depois do export criado: baixa direto.
                if uri_desde and time.monotonic() - uri_desde > 30:
                    break
                page.wait_for_timeout(1000)
            nav.foto("depois_export")

            # Data garantida por um dos dois: o filtro do corpo do export foi
            # trocado para hoje, ou o filtro PERÍODO da tela já mostrava hoje.
            if not estado["reescritas"] and not periodo_ok:
                raise ExtracaoErro(
                    "filtro", "não consegui garantir o filtro de data de hoje no export — "
                    "nada foi enviado ao estoque",
                )
            if estado["download"] is not None:
                destino = DEBUG_DIR.parent / ".extracao_tmp.xlsx"
                estado["download"].save_as(destino)
                conteudo = destino.read_bytes()
                destino.unlink(missing_ok=True)
            elif estado["uri"]:
                conteudo = _baixar_resultado(page, estado["uri"])
            else:
                raise ExtracaoErro("export", "o export não começou (nenhuma requisição de export)")
            if not conteudo or conteudo[:2] != b"PK":
                raise ExtracaoErro("export", "o arquivo baixado não é um XLSX")
            if estoque:
                log.info("XLSX do estoque vertical baixado: %d bytes", len(conteudo))
            else:
                log.info("XLSX baixado: %d bytes; filtro de data trocado no export: %d; "
                         "PERÍODO da tela = hoje: %s", len(conteudo), estado["reescritas"], periodo_ok)
            return conteudo
        except PwTimeout as e:
            nav.foto("timeout")
            raise ExtracaoErro("timeout", str(e).splitlines()[0][:160]) from e
        except ExtracaoErro:
            nav.foto("erro")
            raise
        finally:
            if debug:
                DEBUG_DIR.mkdir(exist_ok=True)
                (DEBUG_DIR / "export_requests.json").write_text(
                    json.dumps(estado["corpos"], ensure_ascii=False, indent=1), encoding="utf-8")
                (DEBUG_DIR / "diagnostico.json").write_text(
                    json.dumps(diag, ensure_ascii=False, indent=1), encoding="utf-8")
            ctx.close()
            browser.close()


# ══════════════════════════════════════════════════════════════════════════════
# Upload + resumo
# ══════════════════════════════════════════════════════════════════════════════

_PALAVRAS_CABECALHO = re.compile(
    r"^(GRUPO|PRODUTO|QTDD|QTD|QUANT|VENDID|ESTOQUE|CUSTO|C[OÓ]DIGO|DESCRI|FILIAL|PER[IÍ]ODO|"
    r"REGIONAL|FORNECEDOR|DATA|ROLLUP|TOTAL|SIG|VENDAS|UNIT|SALDO)", re.I)


# app_meta: quantos runs seguidos o relatório veio vazio (um por modo). O
# primeiro vazio só vai pro log; do segundo em diante avisa no Telegram.
META_VAZIO = {False: "totvs_vazio_seguidos", True: "totvs_estoque_vazio_seguidos"}
# Exports por run quando o relatório vem vazio, e a pausa entre eles.
TENTATIVAS_VAZIO = 3
PAUSA_VAZIO_S = 60


def _sem_tabela(xlsx: Path) -> bool:
    """Nenhuma célula 'Produto' na 1ª aba = o relatório não trouxe a tabela."""
    try:
        import pandas as pd
        df = pd.read_excel(xlsx, sheet_name=0, header=None)
    except Exception:
        return False
    return not any(str(v).strip().upper() == "PRODUTO" for v in df.values.ravel())


def _descrever_planilha(xlsx: Path) -> None:
    """Planilha não reconhecida: loga a ESTRUTURA (abas, tamanho, onde estão os
    cabeçalhos) sem nome de produto nem quantidade — o log é público."""
    try:
        import pandas as pd
        abas = pd.read_excel(xlsx, sheet_name=None, header=None)
    except Exception as e:
        log.error("planilha ilegível: %s", type(e).__name__)
        return
    for nome, df in abas.items():
        log.info("aba %r: %d linhas x %d colunas", str(nome)[:30], df.shape[0], df.shape[1])
        for i in range(min(len(df), 15)):
            celulas = []
            for v in df.iloc[i].tolist():
                if v is None or (isinstance(v, float) and v != v):
                    celulas.append("·")
                elif isinstance(v, (int, float)):
                    celulas.append("N")
                else:
                    t = str(v).strip()
                    celulas.append(repr(t[:30]) if _PALAVRAS_CABECALHO.match(t) else "T")
            log.info("  linha %2d: %s", i, " | ".join(celulas))


def subir_planilha(app: dict, xlsx: Path, agora_dt: datetime, dry_run: bool,
                   atualizado: str = "") -> dict:
    data_ref = agora_dt.date().isoformat()
    agora = agora_dt.strftime("%Y-%m-%d %H:%M:%S")
    ok, result, zerados = app["read_excel_to_records"](str(xlsx))
    if not ok and _sem_tabela(xlsx):
        raise RelatorioVazio()
    if not ok:
        _descrever_planilha(xlsx)
        raise ExtracaoErro("planilha", str(result)[:200])
    if not result:
        raise ExtracaoErro("planilha", "planilha vazia")
    com_venda = sum(1 for r in result if "qtd_vendida" in r)
    log.info("planilha: %d produtos (%d no formato vendas), %d zerados",
             len(result), com_venda, len(zerados or []))
    if not com_venda:
        raise ExtracaoErro("planilha", "a planilha não tem a coluna de quantidade vendida")
    if dry_run:
        return {"agora": agora, "produtos": len(result)}

    conn = _conectar(app)
    linhas = sorted(
        (str(r.get("codigo")), r.get("qtd_vendida"), r.get("qtd_sistema", r.get("qtd_estoque")))
        for r in list(result) + list(zerados or [])
    )
    impressao = hashlib.sha256(json.dumps([data_ref, linhas], default=str).encode()).hexdigest()
    if app["_meta_get"](conn, META_HASH) == impressao:  # réplica local: grátis
        log.info("planilha igual à do último upload: nada a fazer")
        return {"agora": agora, "produtos": len(result), "sem_novidade": True}

    ok_up, msg = app["upload_parcial"](
        result, zerados, do_sync=False, data_ref=data_ref, agora=agora,
    )
    if not ok_up:
        raise ExtracaoErro("upload", re.sub(r"<[^>]+>", "", str(msg))[:200])
    app["save_vendas_historico"](
        result, app["_GRUPO_MAP"], zerados, is_mestre=False,
        data_ref=data_ref, do_sync=False,
    )
    conn = app["get_db"]()
    app["_meta_set"](conn, META_HASH, impressao)
    if atualizado:
        app["_meta_set"](conn, META_ATUALIZADO, atualizado)
    conn.commit()
    try:
        app["sync_quantidades_from_estoque"](app["get_db"]())
    except Exception as e:
        log.warning("mapa do rack não sincronizado: %s", type(e).__name__)
    app["sync_db"]()
    # Mesmo efeito do pop("alertas_cache") do upload pela tela: entradas e
    # saídas sem venda entram na 📋 Contagem.
    try:
        app["_registrar_alertas_1x_dia"](forcar=True)
    except Exception as e:
        log.warning("alertas não registrados: %s", type(e).__name__)
    log.info("upload ok (%s)", agora)
    return {"agora": agora, "produtos": len(result)}


def subir_estoque(app: dict, xlsx: Path, agora_dt: datetime, dry_run: bool) -> dict:
    """Estoque vertical pelo MESMO caminho do upload manual "Parcial (estoque)"
    com "Dar baixa nos ausentes" marcado: pd.read_excel(sheet 0, sem cabeçalho)
    → parse_parcial_estoque → upload_parcial_estoque(zerar_ausentes=True) →
    mapa do rack → sync → alertas. Não grava vendas (o manual também não)."""
    import pandas as pd
    agora = agora_dt.strftime("%Y-%m-%d %H:%M:%S")
    try:
        df_raw = pd.read_excel(xlsx, sheet_name=0, header=None)
    except Exception as e:
        raise ExtracaoErro("planilha", f"planilha ilegível ({type(e).__name__})")
    ok, result = app["parse_parcial_estoque"](df_raw)
    if not ok and _sem_tabela(xlsx):
        raise RelatorioVazio()
    if not ok:
        _descrever_planilha(xlsx)
        raise ExtracaoErro("planilha", str(result)[:200])
    codigos = [str(r["codigo"]) for r in result]
    log.info("planilha do estoque: %d linhas, %d códigos distintos, %d sem código (AUTO_)",
             len(result), len(set(codigos)), sum(c.startswith("AUTO_") for c in codigos))
    if dry_run:
        return {"agora": agora, "produtos": len(result)}

    conn = _conectar(app)
    # Impressão digital das células como vieram (sem arredondar: 49.59 ≠ 49).
    impressao = hashlib.sha256(
        json.dumps(df_raw.astype(str).values.tolist(), ensure_ascii=False).encode()
    ).hexdigest()
    if app["_meta_get"](conn, META_HASH_ESTOQUE) == impressao:  # réplica local: grátis
        log.info("planilha do estoque igual à do último upload: nada a fazer")
        return {"agora": agora, "produtos": len(result), "sem_novidade": True}

    # Trava: o zerar ausentes é automático aqui, então um export cortado
    # zeraria meio estoque. Muito ausente de uma vez = não sobe nada.
    ausentes = app["detectar_ausentes_na_planilha"](result, conn)
    n_saldo = int(conn.execute(
        "SELECT COUNT(*) FROM estoque_mestre WHERE qtd_sistema > 0").fetchone()[0] or 0)
    limite = max(AUSENTES_MAX_ABS, int(n_saldo * AUSENTES_MAX_FRAC))
    log.info("ausentes na planilha (vão zerar): %d de %d com saldo (limite %d)",
             len(ausentes), n_saldo, limite)
    if len(ausentes) > limite:
        raise ExtracaoErro(
            "trava", f"{len(ausentes)} de {n_saldo} produtos sumiram da planilha — "
            "parece export incompleto; nada foi enviado ao estoque")

    ok_up, msg = app["upload_parcial_estoque"](
        result, do_sync=False, zerar_ausentes=True, agora=agora,
    )
    if not ok_up:
        raise ExtracaoErro("upload", re.sub(r"<[^>]+>", "", str(msg))[:200])
    conn = app["get_db"]()
    app["_meta_set"](conn, META_HASH_ESTOQUE, impressao)
    conn.commit()
    try:
        app["sync_quantidades_from_estoque"](app["get_db"]())
    except Exception as e:
        log.warning("mapa do rack não sincronizado: %s", type(e).__name__)
    app["sync_db"]()
    try:  # mesmo efeito do pop("alertas_cache") do upload pela tela
        app["_registrar_alertas_1x_dia"](forcar=True)
    except Exception as e:
        log.warning("alertas não registrados: %s", type(e).__name__)
    log.info("upload do estoque ok (%s)", agora)
    return {"agora": agora, "produtos": len(result)}


def _nome(produto: str) -> str:
    p = str(produto or "").strip()
    return p.split(" - ", 1)[-1] if " - " in p else p


def montar_resumo(app: dict, agora: str) -> tuple:
    """(vendidos, entradas, saídas sem venda) deste upload."""
    conn = app["get_db"]()
    expr = app["_SQL_ENTRADA"]
    linhas = conn.execute(
        f"SELECT codigo, produto, qtd_anterior, qtd_atual, delta, "
        f"COALESCE(vendido_periodo, 0), {expr} "
        "FROM variacao_estoque WHERE detectado_em = ? ORDER BY produto",
        (agora,),
    ).fetchall()

    entradas = [
        {"codigo": c, "produto": p, "de": int(a or 0), "para": int(b or 0),
         "vendido": int(v or 0), "entrada": int(e or 0)}
        for c, p, a, b, d, v, e in linhas if int(e or 0) > 0
    ]

    # Saídas sem venda: o grupo (código, dia) tem de estar suspeito pela regra
    # da aba Movimentações, E a queda DESTE upload não pode ser explicada pela
    # venda do mesmo período (senão o mesmo grupo seria avisado a cada 2 h).
    app["checar_saidas_sem_venda"].clear()
    key = app["_codigo_key"]
    suspeitos = {
        (key(g["codigo"]), g["dia"]): g
        for g in app["checar_saidas_sem_venda"](apenas_pendentes=False)
    }
    tol = app["_TOL_SAIDA_VENDA"]
    saidas = []
    for c, p, a, b, d, v, e in linhas:
        d, v = int(d or 0), int(v or 0)
        sem_venda = -(d + v)
        if d < 0 and sem_venda > tol and (key(c), agora[:10]) in suspeitos:
            saidas.append({"codigo": c, "produto": p, "de": int(a or 0), "para": int(b or 0),
                           "saiu": -d, "vendido": v, "sem_venda": sem_venda})
    # Vendido desde a extração anterior (toda linha com venda no período é
    # gravada: a venda mexe no saldo ou, se compensada por entrada, gera entrada).
    vendidos = sorted(
        ({"codigo": c, "produto": p, "vendido": int(v or 0)}
         for c, p, a, b, d, v, e in linhas if int(v or 0) > 0),
        key=lambda x: -x["vendido"],
    )
    return vendidos, entradas, saidas


# Primeira palavra que só diz o tipo do produto: sai do nome curto.
_TIPOS = {  # só tipos que não fazem parte do nome (ÓLEO/ADUBO/REGULADOR ficam)
    "HERBICIDA", "INSETICIDA", "FUNGICIDA", "ADJUVANTE", "ACARICIDA", "NEMATICIDA",
    "FORMICIDA", "CUPINICIDA", "MOLUSCICIDA", "BACTERICIDA", "CARRAPATICIDA",
    "ESPALHANTE", "INOCULANTE",
}
_RE_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")


def _nome_curto(produto: str) -> str:
    """'272314 - HERBICIDA VIANCE 20L' → 'VIANCE 20L'."""
    p = _nome(produto)
    partes = p.split(" ", 1)
    if len(partes) == 2 and partes[0].upper() in _TIPOS:
        p = partes[1]
    return p.strip()


def _qtd(app: dict, produto: str, n: int, caixas: bool) -> str:
    """Quantidade na embalagem física, sem emoji. Caixa (5L x 4) só quando pedida
    e inteira — '0.5 cx' na pulseira mais atrapalha do que ajuda."""
    q = _RE_EMOJI.sub("", app["_bp_fmt_qtd"](produto, n)).strip()

    def cx(m):
        v = float(m.group(1))
        return f" ({v:g} cx)" if caixas and v == int(v) else ""
    return re.sub(r" \(([\d.]+) cx [^)]*\)", cx, q).strip()


def formatar_mensagem(app: dict, agora: str, vendidos: list, entradas: list, saidas: list) -> str:
    """Texto simples, uma linha por produto, o NOME primeiro: a notificação
    aparece cortada na pulseira (Mi Band), então nada de cabeçalho antes."""
    linhas = []
    for v in vendidos:
        linhas.append(f"🛒 Vendeu {_qtd(app, v['produto'], v['vendido'], False)} · {_nome_curto(v['produto'])}")
    for e in entradas:
        linhas.append(f"📥 Chegou {_qtd(app, e['produto'], e['entrada'], True)} · {_nome_curto(e['produto'])}")
    for s in saidas:
        linhas.append(f"⚠️ Saiu sem venda {_qtd(app, s['produto'], s['sem_venda'], True)} · {_nome_curto(s['produto'])}")
    return html.escape("\n".join(linhas))


# ══════════════════════════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--xlsx", help="usa este arquivo em vez de extrair do TOTVS")
    ap.add_argument("--dry-run", action="store_true", help="só lê a planilha; não grava nem avisa")
    ap.add_argument("--debug", action="store_true", help="salva prints e requisições em extracao_debug/")
    ap.add_argument("--sem-telegram", action="store_true", help="imprime a mensagem em vez de enviar")
    ap.add_argument("--estoque", action="store_true",
                    help="estoque vertical (aba Estoque - Vertical, sem filtro de data)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    debug = args.debug or os.environ.get("EXTRACAO_DEBUG", "").lower() in ("1", "true", "yes")

    def avisar(texto: str) -> None:
        if args.sem_telegram or args.dry_run:
            print(texto)
        else:
            enviar_telegram(texto)

    agora_dt = datetime.now(tz=BRT).replace(microsecond=0)
    titulo_falha = "Extração estoque falhou" if args.estoque else "Extração TOTVS falhou"
    info: dict = {}
    etapa = "início"
    try:
        etapa = "app"
        sanear_credenciais_turso()
        app = carregar_app()
        if args.xlsx:
            xlsx = Path(args.xlsx)
        else:
            usuario = os.environ.get("ANALYTICS_USER", "").strip()
            senha = os.environ.get("ANALYTICS_PASS", "")
            if not usuario or not senha:
                raise ExtracaoErro("config", "ANALYTICS_USER/ANALYTICS_PASS não configurados")
            etapa = "extração"
            # Réplica local em dia; ler app_meta dela não gasta a cota do Turso.
            ultimo = ""  # o horário do TOTVS não decide mais (ver META_HASH)
            xlsx = AQUI / f".totvs_{agora_dt:%Y%m%d_%H%M}.xlsx"
            # O TOTVS às vezes devolve o relatório vazio (só o cabeçalho de
            # filtros) e na tentativa seguinte vem normal: o usuário faz igual
            # na mão. Até TENTATIVAS_VAZIO exports, com uma pausa entre eles.
            for tentativa in range(1, TENTATIVAS_VAZIO + 1):
                try:
                    conteudo = exportar_xlsx(usuario, senha, agora_dt.date(), debug, ultimo, info,
                                             estoque=args.estoque)
                except SemNovidade as e:
                    log.info("TOTVS não atualizou desde o último upload (%s): nada a fazer", e)
                    return 0
                xlsx.write_bytes(conteudo)
                if tentativa == TENTATIVAS_VAZIO or not _sem_tabela(xlsx):
                    break
                log.info("relatório veio sem dados — nova tentativa em %d s (%d/%d)",
                         PAUSA_VAZIO_S, tentativa + 1, TENTATIVAS_VAZIO)
                time.sleep(PAUSA_VAZIO_S)
        etapa = "upload"
        chave_vazio = META_VAZIO[args.estoque]
        try:
            if args.estoque:
                res = subir_estoque(app, xlsx, agora_dt, args.dry_run)
            else:
                res = subir_planilha(app, xlsx, agora_dt, args.dry_run, info.get("atualizado", ""))
        except RelatorioVazio:
            if args.dry_run:
                log.info("dry-run: relatório veio sem dados")
                return 0
            conn = _conectar(app)
            n = int(app["_meta_get"](conn, chave_vazio) or 0) + 1
            app["_meta_set"](conn, chave_vazio, str(n))
            conn.commit()
            log.warning("relatório veio sem dados (%dª vez seguida): nada foi gravado", n)
            if n >= 2:
                avisar(f"⚠️ <b>{titulo_falha}</b> (sem dados · {agora_dt:%d/%m %H:%M})\n"
                       f"O TOTVS devolveu o relatório vazio {n} vezes seguidas.")
            return 0
        finally:
            if not args.xlsx:
                xlsx.unlink(missing_ok=True)
        if not args.dry_run:  # export com dados: zera a contagem de vazios
            conn = app["get_db"]()
            if app["_meta_get"](conn, chave_vazio) not in ("", "0", None):
                app["_meta_set"](conn, chave_vazio, "0")
                conn.commit()
        if args.dry_run:
            log.info("dry-run: %d produtos lidos, nada gravado", res["produtos"])
            return 0
        if res.get("sem_novidade"):
            return 0
        etapa = "resumo"
        vendidos, entradas, saidas = montar_resumo(app, res["agora"])
        if args.estoque:
            vendidos = []  # o estoque vertical não traz venda: só chegada e saída
        log.info("resumo: %d vendido(s), %d entrada(s), %d saída(s) sem venda",
                 len(vendidos), len(entradas), len(saidas))
        if vendidos or entradas or saidas:
            avisar(formatar_mensagem(app, res["agora"], vendidos, entradas, saidas))
        return 0
    except ExtracaoErro as e:
        log.error("falhou em %s: %s", e.etapa, e.msg)
        avisar(f"⚠️ <b>{titulo_falha}</b> ({html.escape(e.etapa)} · {agora_dt:%d/%m %H:%M})\n"
               f"{html.escape(e.msg[:300])}")
        return 1
    except Exception as e:
        log.exception("erro inesperado em %s", etapa)
        primeira = (str(e).splitlines() or [""])[0][:200]
        avisar(f"⚠️ <b>{titulo_falha}</b> ({html.escape(etapa)} · {agora_dt:%d/%m %H:%M})\n"
               f"{html.escape(type(e).__name__)}: {html.escape(primeira)}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
